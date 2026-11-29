"""Small audio DSP helpers: gain, limiter, FFT high-pass, level meter, CW ID, mixer."""
from __future__ import annotations

import math
import threading
import time
from collections import deque

import numpy as np

SR = 48000  # Mumble native rate
BLOCK = 960  # 20 ms


def db_to_lin(db: float) -> float:
    return 10.0 ** (db / 20.0)


def level_dbfs(x: np.ndarray) -> float:
    if x.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean((x.astype(np.float32) / 32768.0) ** 2)))
    return 20.0 * math.log10(rms) if rms > 1e-6 else -120.0


def to_int16(x: np.ndarray) -> np.ndarray:
    """Soft-knee limiter above -1 dBFS, then convert float32 [-32768..] to int16."""
    lim = 32768.0 * 0.89
    y = x.astype(np.float32)
    over = np.abs(y) > lim
    if over.any():
        y[over] = np.sign(y[over]) * (lim + (32767.0 - lim) * np.tanh((np.abs(y[over]) - lim) / (32767.0 - lim)))
    return np.clip(y, -32768, 32767).astype(np.int16)


class HighPass:
    """Linear-phase FIR high-pass (windowed sinc), applied by FFT overlap-add.

    2047 taps @ 48 kHz (~21 ms delay) gives a ~80 Hz transition band: with a
    300 Hz setting CTCSS tones up to ~200 Hz are attenuated by 30-50 dB while
    voice from 300 Hz up passes flat.
    """

    def __init__(self, cutoff_hz: float, taps: int = 2047, sr: int = SR):
        self.enabled = cutoff_hz > 0
        if not self.enabled:
            return
        fc = (cutoff_hz - 40.0) / sr  # centre the transition band below the cutoff
        n = np.arange(taps) - (taps - 1) / 2
        lp = 2 * fc * np.sinc(2 * fc * n) * np.hamming(taps)
        lp /= lp.sum()
        hp = -lp
        hp[(taps - 1) // 2] += 1.0
        self.taps = taps
        self.h = hp.astype(np.float64)
        self._nfft = 0
        self._H = None
        self.overlap = np.zeros(taps - 1)

    def process(self, x: np.ndarray) -> np.ndarray:
        if not self.enabled:
            return x.astype(np.float32)
        n = x.size + self.taps - 1
        if n > self._nfft:
            self._nfft = 1 << (n - 1).bit_length()
            self._H = np.fft.rfft(self.h, self._nfft)
        y = np.fft.irfft(np.fft.rfft(x.astype(np.float64), self._nfft) * self._H, self._nfft)[:n]
        y[: self.taps - 1] += self.overlap
        self.overlap = y[x.size:].copy()
        return y[: x.size].astype(np.float32)

    def reset(self) -> None:
        if self.enabled:
            self.overlap[:] = 0


class Chain:
    """HPF -> gain -> limiter, int16 in / int16 out."""

    def __init__(self, hpf_hz: float, gain_db: float):
        self.hpf = HighPass(hpf_hz)
        self.gain = db_to_lin(gain_db)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        return to_int16(self.hpf.process(x) * self.gain)


# --------------------------------------------------------------------------- CW ID
MORSE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.", "G": "--.", "H": "....",
    "I": "..", "J": ".---", "K": "-.-", "L": ".-..", "M": "--", "N": "-.", "O": "---", "P": ".--.",
    "Q": "--.-", "R": ".-.", "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..", "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-",
    "5": ".....", "6": "-....", "7": "--...", "8": "---..", "9": "----.", "/": "-..-.", "?": "..--..",
    ".": ".-.-.-", ",": "--..--", "=": "-...-",
}


def cw_samples(text: str, wpm: int = 20, tone_hz: float = 800.0, level_dbfs: float = -12.0,
               sr: int = SR) -> np.ndarray:
    """Render `text` as Morse code (PARIS timing) with 5 ms raised-cosine keying."""
    unit = 1.2 / max(wpm, 5)
    amp = 32767 * db_to_lin(level_dbfs)
    ramp_n = int(0.005 * sr)
    ramp = 0.5 - 0.5 * np.cos(np.linspace(0, np.pi, ramp_n))
    pieces: list[np.ndarray] = []
    phase = 0.0

    def tone(units: float) -> None:
        nonlocal phase
        n = int(units * unit * sr)
        t = np.arange(n)
        s = np.sin(phase + 2 * np.pi * tone_hz * t / sr)
        phase += 2 * np.pi * tone_hz * n / sr
        env = np.ones(n)
        k = min(ramp_n, n // 2)
        env[:k] = ramp[:k]
        env[n - k:] = ramp[:k][::-1]
        pieces.append(s * env * amp)

    def gap(units: float) -> None:
        pieces.append(np.zeros(int(units * unit * sr)))

    gap(2)
    for wi, word in enumerate(text.upper().split()):
        if wi:
            gap(7)
        for ci, ch in enumerate(word):
            code = MORSE.get(ch)
            if not code:
                continue
            if ci:
                gap(3)
            for si, sym in enumerate(code):
                if si:
                    gap(1)
                tone(1 if sym == "." else 3)
    gap(2)
    return np.concatenate(pieces).astype(np.int16) if pieces else np.zeros(0, np.int16)


def test_tone(seconds: float, hz: float = 1000.0, level_dbfs: float = -10.0, sr: int = SR) -> np.ndarray:
    t = np.arange(int(seconds * sr))
    return (np.sin(2 * np.pi * hz * t / sr) * 32767 * db_to_lin(level_dbfs)).astype(np.int16)


class ToneGen:
    """Phase-continuous sine, block by block (auto-PTT keep-alive)."""

    def __init__(self, hz: float, dbfs: float, sr: int = SR):
        self.w = 2 * np.pi * hz / sr
        self.amp = 32767 * db_to_lin(dbfs)
        self.phase = 0.0

    def next(self, n: int) -> np.ndarray:
        s = np.sin(self.phase + self.w * np.arange(n)) * self.amp
        self.phase = (self.phase + self.w * n) % (2 * np.pi)
        return s.astype(np.float32)


# --------------------------------------------------------------------------- mesh -> radio mixer
class _Stream:
    __slots__ = ("buf", "size", "primed", "last")

    def __init__(self):
        self.buf: deque[np.ndarray] = deque()
        self.size = 0
        self.primed = False
        self.last = 0.0


class Mixer:
    """Per-talker jitter buffers for audio arriving from Mumble, mixed on demand."""

    def __init__(self, jitter_ms: int = 60, max_ms: int = 2000):
        self.jitter = int(SR * jitter_ms / 1000)
        self.max = int(SR * max_ms / 1000)
        self.streams: dict[int, _Stream] = {}
        self.lock = threading.Lock()
        self.last_push = -1e9
        self.talkers: dict[int, str] = {}

    def push(self, session: int, pcm: bytes, name: str = "") -> None:
        a = np.frombuffer(pcm, dtype=np.int16)
        now = time.monotonic()
        with self.lock:
            s = self.streams.get(session)
            if s is None:
                s = self.streams[session] = _Stream()
            s.buf.append(a)
            s.size += a.size
            s.last = now
            while s.size > self.max and s.buf:  # drop oldest if we fall far behind
                s.size -= s.buf.popleft().size
            if s.size >= self.jitter:
                s.primed = True
            self.last_push = now
            self.talkers[session] = name

    def active(self, now: float, quiet_ms: int = 100) -> bool:
        """True while any talker has buffered audio or sent a packet recently."""
        with self.lock:
            if any(s.size for s in self.streams.values()):
                return True
        return (now - self.last_push) * 1000 < quiet_ms

    def pull(self, n: int) -> np.ndarray:
        out = np.zeros(n, dtype=np.float32)
        now = time.monotonic()
        with self.lock:
            for sess in list(self.streams):
                s = self.streams[sess]
                # start a talker once its jitter buffer fills, or if its packets stopped coming
                if not s.primed and s.size and now - s.last > self.jitter / SR:
                    s.primed = True
                if not s.primed:
                    continue
                need, pos = n, 0
                while need and s.buf:
                    chunk = s.buf[0]
                    take = min(need, chunk.size)
                    out[pos:pos + take] += chunk[:take]
                    if take == chunk.size:
                        s.buf.popleft()
                    else:
                        s.buf[0] = chunk[take:]
                    s.size -= take
                    pos += take
                    need -= take
                if s.size == 0:
                    s.primed = False  # underrun: re-buffer before resuming
                    if now - s.last > 1.0:
                        del self.streams[sess]
                        self.talkers.pop(sess, None)
        return out

    def discard(self) -> None:
        with self.lock:
            self.streams.clear()

    def current_talkers(self) -> list[str]:
        now = time.monotonic()
        with self.lock:
            return sorted({self.talkers.get(k, "?") for k, s in self.streams.items() if now - s.last < 0.5})
