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


def to_int16(x: np.ndarray, ceiling_dbfs: float = -1.0) -> np.ndarray:
    """Soft-knee peak limiter: output never exceeds `ceiling_dbfs`; knee starts 1 dB below it."""
    ceil = 32767.0 * db_to_lin(min(ceiling_dbfs, 0.0))
    knee = ceil * 0.89
    y = x.astype(np.float32)
    over = np.abs(y) > knee
    if over.any():
        y[over] = np.sign(y[over]) * (knee + (ceil - knee) * np.tanh((np.abs(y[over]) - knee) / (ceil - knee)))
    return np.clip(y, -32768, 32767).astype(np.int16)


class Agc:
    """Slow automatic gain control: brings each talker to `target_dbfs` RMS.

    Mumble talkers arrive at wildly different levels (phone AGC, desktop mics, other
    gateways). Only signal above the gate moves the gain, so pauses and noise are not
    pumped up; the gain ramps across each block so there is no zipper noise.
    """

    def __init__(self, target_dbfs: float = -24.0, max_gain_db: float = 12.0, min_gain_db: float = -30.0,
                 gate_dbfs: float = -50.0, attack_ms: float = 80.0, release_ms: float = 1500.0):
        self.target, self.max, self.min, self.gate = target_dbfs, max_gain_db, min_gain_db, gate_dbfs
        self.attack_ms, self.release_ms = attack_ms, release_ms
        self.gain_db = 0.0

    def process(self, x: np.ndarray) -> np.ndarray:
        n = x.size
        lvl = level_dbfs(x)
        new = self.gain_db
        if lvl > self.gate:
            want = min(self.max, max(self.min, self.target - lvl))
            tau = self.attack_ms if want < self.gain_db else self.release_ms
            new = self.gain_db + (want - self.gain_db) * (1 - math.exp(-(n / SR * 1000) / tau))
        ramp = np.linspace(db_to_lin(self.gain_db), db_to_lin(new), n, dtype=np.float32)
        self.gain_db = new
        return x.astype(np.float32) * ramp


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
    """HPF -> [AGC] -> gain -> peak limiter at `ceiling_dbfs`, int16 in / int16 out."""

    def __init__(self, hpf_hz: float, gain_db: float, agc: Agc | None = None, ceiling_dbfs: float = -1.0):
        self.hpf = HighPass(hpf_hz)
        self.gain = db_to_lin(gain_db)
        self.agc = agc
        self.ceiling = ceiling_dbfs
        self._ceil_lin = 32767.0 * db_to_lin(min(ceiling_dbfs, 0.0)) * 0.89
        self.limited_blocks = 0  # blocks where the limiter had to act (signal hotter than the ceiling)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        y = self.hpf.process(x)
        if self.agc is not None:
            y = self.agc.process(y)
        y = y * self.gain
        if y.size and float(np.max(np.abs(y))) > self._ceil_lin:
            self.limited_blocks += 1
        return to_int16(y, self.ceiling)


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
    __slots__ = ("buf", "size", "primed", "last", "target", "dry_at")

    def __init__(self, target: int):
        self.buf: deque[np.ndarray] = deque()
        self.size = 0
        self.primed = False
        self.last = 0.0
        self.target = target  # jitter buffer depth (samples); grows on underruns
        self.dry_at = 0.0     # when the buffer last ran empty


class Mixer:
    """Per-talker jitter buffers for audio arriving from Mumble, mixed on demand.

    pymumble carries voice over the TCP control connection, so packets arrive in bursts.
    Each talker starts with `jitter_ms` of buffering; every underrun while the talker is
    still sending adds 20 ms (up to `jitter_max_ms`) so a bursty link stops chopping.
    """

    def __init__(self, jitter_ms: int = 100, max_ms: int = 2000, jitter_max_ms: int = 300):
        self.jitter = int(SR * jitter_ms / 1000)
        self.jitter_max = max(self.jitter, int(SR * jitter_max_ms / 1000))
        self.underruns = 0
        self.max = int(SR * max_ms / 1000)
        self.streams: dict[int, _Stream] = {}
        self.lock = threading.Lock()
        self.last_push = -1e9
        self.talkers: dict[int, str] = {}
        self.heard: set[str] = set()  # names since the last take_names()

    def push(self, session: int, pcm: bytes, name: str = "") -> None:
        a = np.frombuffer(pcm, dtype=np.int16)
        now = time.monotonic()
        with self.lock:
            s = self.streams.get(session)
            if s is None:
                s = self.streams[session] = _Stream(self.jitter)
            if s.size == 0 and s.dry_at and now - s.dry_at < 0.5:
                # buffer ran dry and the talker resumed right after: the link is burstier than our buffer
                self.underruns += 1
                s.target = min(self.jitter_max, s.target + SR // 50)
                s.dry_at = 0.0
            s.buf.append(a)
            s.size += a.size
            s.last = now
            while s.size > self.max and s.buf:  # drop oldest if we fall far behind
                s.size -= s.buf.popleft().size
            if s.size >= s.target:
                s.primed = True
            self.last_push = now
            self.talkers[session] = name
            if name:
                self.heard.add(name)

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
                if not s.primed and s.size and now - s.last > s.target / SR:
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
                    if s.primed:
                        s.dry_at = now
                    s.primed = False  # re-buffer before resuming
                    if now - s.last > 1.0:
                        del self.streams[sess]
                        self.talkers.pop(sess, None)
        return out

    def discard(self) -> None:
        with self.lock:
            self.streams.clear()

    def take_names(self) -> list[str]:
        with self.lock:
            names, self.heard = sorted(self.heard), set()
        return names

    def jitter_ms(self) -> list[int]:
        with self.lock:
            return [int(s.target * 1000 / SR) for s in self.streams.values()]

    def current_talkers(self) -> list[str]:
        now = time.monotonic()
        with self.lock:
            return sorted({self.talkers.get(k, "?") for k, s in self.streams.items() if now - s.last < 0.5})
