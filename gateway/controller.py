"""Half-duplex radio <-> mesh controller (repeater-controller style state machine).

    IDLE ──COS──▶ RX (radio audio → mesh) ──COS drops + RX_HANG──▶ IDLE
    IDLE ──mesh audio──▶ TX_LEAD (PTT keyed, TX_DELAY) ──▶ TX (mesh audio → radio)
    TX ──mesh quiet for TX_HANG──▶ [CWID if due] ──▶ IDLE (COS ignored for COS_IGNORE_AFTER_TX)
    Time-out timers: RX_TIMEOUT locks out a stuck COS until it drops; TX_TIMEOUT unkeys and
    ignores the mesh until it has been quiet for TX_HANG.
"""
from __future__ import annotations

import enum
import logging
import threading
import time

import numpy as np

from .dsp import Agc, Chain, Mixer, ToneGen, cw_samples, level_dbfs
from .hardware import COS, PTT, Debounced

log = logging.getLogger("gateway.ctl")


class State(str, enum.Enum):
    IDLE = "idle"
    RX = "rx"            # radio is receiving; we transmit into the mesh
    TX_LEAD = "tx_lead"  # PTT keyed, waiting TX_DELAY before audio
    TX = "tx"            # we transmit mesh audio on the radio
    CWID = "cwid"


class Controller:
    def __init__(self, cfg, ptt: PTT, cos: COS, mixer: Mixer, send, clock=time.monotonic):
        self.cfg = cfg
        self.ptt, self.cos_src, self.mixer, self.send = ptt, cos, mixer, send
        self.clock = clock
        self.cos = Debounced(cos, cfg.cos_debounce_ms)
        self.rx_chain = Chain(cfg.rx_hpf_hz, cfg.rx_gain_db)
        self.tx_chain = Chain(cfg.tx_hpf_hz, cfg.tx_gain_db,
                              agc=Agc(cfg.tx_agc_target_dbfs, cfg.tx_agc_max_gain_db) if cfg.tx_agc else None,
                              ceiling_dbfs=cfg.tx_peak_dbfs)
        self.state = State.IDLE
        self.lock = threading.RLock()
        now = clock()
        self.since = now
        self.last_cos = -1e9
        self.last_mesh = -1e9
        self.cos_ignore_until = 0.0
        self.rx_locked = False
        self.tx_locked = False
        self.last_id: float | None = None
        self.tx_since_id = False
        self.cw: np.ndarray | None = None
        self.cw_pos = 0
        self.in_dbfs = -120.0
        self.out_dbfs = -120.0
        self.cos_raw = False
        self.tx_peak = 0.0
        self.keepalive = (ToneGen(cfg.autoptt_keepalive_hz, cfg.autoptt_keepalive_dbfs)
                          if cfg.ptt_type == "audio" and cfg.autoptt_keepalive_hz > 0 else None)
        self.counters = {"rx": 0, "tx": 0, "rx_timeouts": 0, "tx_timeouts": 0, "ids": 0}

    # ------------------------------------------------------------------ helpers
    def _go(self, st: State, now: float) -> None:
        if st != self.state:
            log.info("%s -> %s", self.state.value, st.value)
            self.state, self.since = st, now

    def _key(self, on: bool) -> None:
        if self.ptt.keyed != on:
            self.ptt.set(on)

    def _id_due(self, now: float) -> bool:
        if not self.cfg.cwid_callsign or not self.tx_since_id:
            return False
        return self.last_id is None or now - self.last_id >= self.cfg.cwid_interval_s

    def _start_id(self, now: float) -> None:
        self.cw = cw_samples(self.cfg.cwid_callsign, self.cfg.cwid_wpm, self.cfg.cwid_tone_hz,
                             self.cfg.cwid_level_dbfs)
        self.cw_pos = 0
        self._key(True)
        self._go(State.CWID, now)

    def _unkey_to_idle(self, now: float) -> None:
        self._key(False)
        self.cos_ignore_until = now + self.cfg.cos_ignore_after_tx_ms / 1000
        self.tx_chain.hpf.reset()
        self._go(State.IDLE, now)

    # ------------------------------------------------------------------ control loop (~100 Hz)
    def tick(self, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        with self.lock:
            self._tick(now)

    def _tick(self, now: float) -> None:
        c = self.cfg
        keyed_states = (State.TX_LEAD, State.TX, State.CWID)
        raw_cos = self.cos.update(now)
        self.cos_raw = raw_cos
        cos = raw_cos and self.state not in keyed_states and now >= self.cos_ignore_until
        if cos:
            self.last_cos = now
        mesh = self.mixer.active(now)
        if mesh:
            self.last_mesh = now

        # lockouts clear once the offending source goes quiet
        if self.rx_locked and not raw_cos:
            log.info("RX lockout cleared")
            self.rx_locked = False
        if self.tx_locked and now - self.last_mesh >= c.tx_hang_ms / 1000:
            log.info("TX lockout cleared")
            self.tx_locked = False
        if self.tx_locked:
            self.mixer.discard()

        st = self.state
        if st == State.IDLE:
            if cos and not self.rx_locked:
                self.counters["rx"] += 1
                self.rx_chain.hpf.reset()
                self._go(State.RX, now)
            elif mesh and not self.tx_locked:
                self.counters["tx"] += 1
                self._key(True)
                self.tx_since_id = True
                self._go(State.TX_LEAD, now)
            elif self._id_due(now) and not mesh and not raw_cos:
                self._start_id(now)

        elif st == State.RX:
            if c.priority == "radio":
                self.mixer.discard()  # radio has the floor; drop mesh audio rather than queue it
            elif mesh and not self.tx_locked:
                self.counters["tx"] += 1
                self._key(True)
                self.tx_since_id = True
                self._go(State.TX_LEAD, now)
                return
            if now - self.since >= c.rx_timeout_s:
                log.warning("RX timeout after %ss (stuck COS?) - locking out until COS drops", c.rx_timeout_s)
                self.counters["rx_timeouts"] += 1
                self.rx_locked = True
                self._go(State.IDLE, now)
            elif now - self.last_cos >= c.rx_hang_ms / 1000:
                self._go(State.IDLE, now)

        elif st == State.TX_LEAD:
            if now - self.since >= c.tx_delay_ms / 1000:
                self._go(State.TX, now)

        elif st == State.TX:
            if now - self.since >= c.tx_timeout_s:
                log.warning("TX timeout after %ss - unkeying and ignoring mesh until it goes quiet", c.tx_timeout_s)
                self.counters["tx_timeouts"] += 1
                self.tx_locked = True
                self.mixer.discard()
                self._unkey_to_idle(now)
            elif now - self.last_mesh >= c.tx_hang_ms / 1000:
                if self._id_due(now):
                    self._start_id(now)  # stay keyed straight into the ID
                else:
                    self._unkey_to_idle(now)

        elif st == State.CWID:
            if self.cw is None or self.cw_pos >= self.cw.size:
                self.counters["ids"] += 1
                self.last_id, self.tx_since_id, self.cw = now, False, None
                self._unkey_to_idle(now)

    # ------------------------------------------------------------------ audio callback (every 20 ms)
    def process(self, inblock: np.ndarray) -> np.ndarray:
        n = inblock.size
        now = self.clock()
        self.in_dbfs = level_dbfs(inblock)
        self.cos_src.feed_level(self.in_dbfs, now)
        st = self.state

        if st == State.RX:
            self.send(self.rx_chain(inblock))

        if st == State.TX:
            out = self.tx_chain(self.mixer.pull(n))
        elif st == State.CWID and (cw := self.cw) is not None:  # local ref: tick() may clear self.cw
            out = cw[self.cw_pos:self.cw_pos + n]
            self.cw_pos += n
            if out.size < n:
                out = np.concatenate([out, np.zeros(n - out.size, np.int16)])
        else:
            out = np.zeros(n, np.int16)
        if self.keepalive is not None and st in (State.TX_LEAD, State.TX, State.CWID):
            out = np.clip(out.astype(np.float32) + self.keepalive.next(n), -32768, 32767).astype(np.int16)
        if st in (State.TX_LEAD, State.TX, State.CWID):
            pk = int(np.max(np.abs(out.astype(np.int32)))) if n else 0
            self.tx_peak = max(self.tx_peak * 0.97, pk)
        self.out_dbfs = level_dbfs(out)
        return out

    # ------------------------------------------------------------------ status
    def status(self) -> dict:
        return {
            "state": self.state.value,
            "state_for_s": round(self.clock() - self.since, 1),
            "ptt": self.ptt.keyed,
            "cos": self.cos_raw,
            "rx_locked": self.rx_locked,
            "tx_locked": self.tx_locked,
            "in_dbfs": round(self.in_dbfs, 1),
            "out_dbfs": round(self.out_dbfs, 1),
            "talkers": self.mixer.current_talkers(),
            "tx_peak_dbfs": round(20 * np.log10(self.tx_peak / 32767), 1) if self.tx_peak > 0 else None,
            "tx_agc_gain_db": round(self.tx_chain.agc.gain_db, 1) if self.tx_chain.agc else None,
            "tx_limited_blocks": self.tx_chain.limited_blocks,
            "mesh_underruns": self.mixer.underruns,
            "jitter_ms": self.mixer.jitter_ms(),
            "counters": dict(self.counters),
        }

    def shutdown(self) -> None:
        with self.lock:
            self._key(False)
            self.state = State.IDLE
