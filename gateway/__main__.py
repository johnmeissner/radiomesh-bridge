"""radiomesh-radio-gateway: bridge an analog radio (USB audio interface) into the Mumble mesh.

usage: python -m gateway [run|detect|ptt-test SECONDS|tone SECONDS [HZ]|meter [SECONDS]|status]
"""
from __future__ import annotations

import glob
import json
import logging
import signal
import sys
import threading
import time
import urllib.request

import numpy as np

from . import __version__
from .config import Config
from .dsp import Mixer, level_dbfs, test_tone
from .hardware import find_radio_card, list_hidraw, list_sound_cards, make_cos, make_ptt, Debounced

log = logging.getLogger("gateway")


def _logging(level: str) -> None:
    logging.basicConfig(level=getattr(logging, level, logging.INFO),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")


def _card(cfg):
    if cfg.audio_backend == "sim" and cfg.ptt_type not in ("cm108",) and cfg.cos_type not in ("cm108",):
        return None
    try:
        return find_radio_card(cfg.audio_device)
    except RuntimeError:
        if cfg.audio_backend == "sim":
            return None
        raise


def _audio(cfg, card, process):
    if cfg.audio_backend == "sim":
        from .audio import SimAudio
        return SimAudio(cfg, process)
    from .audio import AlsaAudio
    return AlsaAudio(cfg, card, process)


# =========================================================================== run
def run(cfg: Config) -> int:
    from .controller import Controller, State
    from .health import serve
    from .mumble_link import MumbleLink
    from .nodes import rank

    log.info("radiomesh-radio-gateway %s starting as %r", __version__, cfg.gateway_name)
    log.debug("config: %s", cfg.redacted())
    card = _card(cfg)
    ptt = make_ptt(cfg, card)
    cos = make_cos(cfg, card)
    mixer = Mixer(cfg.jitter_ms)
    link = MumbleLink(cfg, mixer.push)
    ctl = Controller(cfg, ptt, cos, mixer, link.send)
    audio = _audio(cfg, card, ctl.process)

    stop = threading.Event()
    fatal: list[str] = []

    def _sig(signum, _frame):
        log.info("signal %d: shutting down", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    def control_loop():
        while not stop.is_set():
            try:
                ctl.tick()
            except Exception:
                log.exception("controller tick failed")
                fatal.append("controller error")
                stop.set()
            time.sleep(0.01)

    def hw_ok() -> bool:
        if not audio.healthy():
            fatal.append(f"audio: {getattr(audio, 'error', 'stopped')}")
        elif not cos.healthy():
            fatal.append("COS device error (unplugged?)")
        else:
            return True
        log.error("hardware failure: %s - exiting so Docker restarts us", fatal[-1])
        stop.set()
        return False

    def status() -> dict:
        node = link.node
        st = {
            "gateway": cfg.gateway_name,
            "version": __version__,
            "connected": link.is_connected(),
            "node": str(node) if node else None,
            "channel": cfg.mumble_channel,
            "channel_users": link.channel_users(),
            "audio_ok": audio.healthy(),
            **ctl.status(),
        }
        st["healthy"] = st["connected"] and st["audio_ok"]
        return st

    threading.Thread(target=control_loop, name="control", daemon=True).start()
    serve(cfg.health_bind, status)
    audio.start()

    backoff = 2.0
    try:
        while not stop.is_set():
            if not hw_ok():
                break
            ranked = rank(cfg)
            if not ranked:
                log.warning("no reachable mesh node for %s; retrying in %.0fs",
                            ", ".join(cfg.mumble_nodes) or cfg.mumble_host, backoff)
                stop.wait(backoff)
                backoff = min(backoff * 2, 60)
                continue
            log.info("node ranking: %s", "; ".join(str(n) for n in ranked))
            if not any(link.connect(n) for n in ranked if not stop.is_set()):
                stop.wait(backoff)
                backoff = min(backoff * 2, 60)
                continue
            backoff = 2.0
            last_check = time.monotonic()
            while not stop.is_set() and link.is_connected():
                if not hw_ok():
                    break
                iv = cfg.node_reselect_interval_s
                if iv > 0 and time.monotonic() - last_check >= iv and ctl.state == State.IDLE:
                    last_check = time.monotonic()
                    r = rank(cfg)
                    cur = next((n for n in r if link.node and n.key == link.node.key), None)
                    if r and link.node and r[0].key != link.node.key and (
                            cur is None or r[0].rtt_ms + cfg.node_reselect_margin_ms < cur.rtt_ms):
                        log.info("better node available (%s vs %s); moving", r[0], cur)
                        break
                stop.wait(1.0)
            if not stop.is_set():
                log.warning("mesh link down; reselecting node")
                mixer.discard()
    finally:
        ctl.shutdown()
        ptt.close()
        audio.stop()
        link.close()
        log.info("stopped")
    return 1 if fatal else 0


# =========================================================================== tools
def detect(cfg: Config) -> int:
    from .nodes import rank
    print("== ALSA sound cards")
    for c in list_sound_cards():
        tag = "  <- CM108-family" if c.is_cm108 else ""
        print(f"  card {c.index}: id={c.id!r} usb={c.vendor}:{c.product} path={c.usb_path}{tag}")
    print("== hidraw devices")
    for h in list_hidraw():
        print(f"  {h.dev}: usb={h.vendor}:{h.product} path={h.usb_path}")
    print("== serial ports")
    for p in sorted(set(glob.glob("/dev/serial/by-id/*") + glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))):
        print(f"  {p}")
    try:
        card = find_radio_card(cfg.audio_device)
        print(f"== AUDIO_DEVICE={cfg.audio_device!r} -> card {card.index} ({card.id})")
        if cfg.ptt_type == "cm108" or cfg.cos_type == "cm108":
            from .hardware import find_hidraw_for
            print(f"== CM108 HID for that card -> {find_hidraw_for(card, cfg.ptt_device)}")
    except RuntimeError as e:
        print(f"== AUDIO_DEVICE: {e}")
    print(f"== mesh nodes for {', '.join(cfg.mumble_nodes) or cfg.mumble_host}")
    r = rank(cfg)
    for n in r:
        extra = f" users={n.users}/{n.max_users}" if n.users is not None else ""
        print(f"  {n}{extra}")
    if not r:
        print("  none reachable")
    return 0


def ptt_test(cfg: Config, seconds: float) -> int:
    if cfg.ptt_type == "audio":
        # Auto-PTT cable: it keys on audio, so "keying" means playing audio. With
        # AUTOPTT_KEEPALIVE_HZ set, this plays only the keep-alive tone: if the radio keys,
        # that tone is enough to hold the cable's PTT through pauses.
        from .dsp import ToneGen
        card = _card(cfg)
        hz, db = ((cfg.autoptt_keepalive_hz, cfg.autoptt_keepalive_dbfs) if cfg.autoptt_keepalive_hz > 0
                  else (1000.0, -20.0))
        gen = ToneGen(hz, db)
        end = [None]

        def proc(inb):
            if end[0] is None or time.monotonic() > end[0]:
                return np.zeros(inb.size, np.int16)
            return gen.next(inb.size).astype(np.int16)

        audio = _audio(cfg, card, proc)
        print(f"PTT_TYPE=audio: playing {hz:.0f} Hz at {db:.0f} dBFS for {seconds}s - the radio should key ...")
        audio.start()
        end[0] = time.monotonic() + seconds
        try:
            time.sleep(seconds + 0.5)
        finally:
            audio.stop()
        print("done")
        return 0
    ptt = make_ptt(cfg, _card(cfg))
    print(f"keying PTT ({cfg.ptt_type}) for {seconds}s ...")
    try:
        ptt.set(True)
        time.sleep(seconds)
    finally:
        ptt.set(False)
    print("released")
    return 0


def tone(cfg: Config, seconds: float, hz: float) -> int:
    """Key up and send a tone: use with a deviation meter to set TX_GAIN_DB / AUDIO_SPEAKER_LEVEL."""
    card = _card(cfg)
    ptt = make_ptt(cfg, card)
    t = test_tone(seconds, hz, -10.0 + cfg.tx_gain_db)
    pos = [0]

    def proc(inb):
        out = t[pos[0]:pos[0] + inb.size]
        pos[0] += inb.size
        return np.concatenate([out, np.zeros(inb.size - out.size, np.int16)]) if out.size < inb.size else out

    audio = _audio(cfg, card, proc)
    print(f"keying and sending {hz:.0f} Hz at {-10 + cfg.tx_gain_db:.1f} dBFS for {seconds}s ...")
    try:
        ptt.set(True)
        time.sleep(cfg.tx_delay_ms / 1000)
        audio.start()
        time.sleep(seconds)
    finally:
        ptt.set(False)
        audio.stop()
    return 0


def meter(cfg: Config, seconds: float) -> int:
    """Live receive level + COS display for setting AUDIO_MIC_LEVEL / RX_GAIN_DB / COS polarity."""
    card = _card(cfg)
    cos = Debounced(make_cos(cfg, card), cfg.cos_debounce_ms)
    lvl = [-120.0]

    def proc(inb):
        lvl[0] = level_dbfs(inb.astype(np.float32) * 10 ** (cfg.rx_gain_db / 20))
        cos.src.feed_level(lvl[0], time.monotonic())
        return np.zeros(inb.size, np.int16)

    audio = _audio(cfg, card, proc)
    audio.start()
    end = time.monotonic() + seconds
    print("level (after RX_GAIN_DB); aim for voice peaks around -12 dBFS. Ctrl-C to stop.")
    try:
        while time.monotonic() < end:
            st = cos.update(time.monotonic())
            bar = "#" * max(0, int((lvl[0] + 60) / 1.5))
            print(f"\r{lvl[0]:6.1f} dBFS |{bar:<40}| COS={'ON ' if st else 'off'}", end="", flush=True)
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        audio.stop()
        print()
    return 0


def status(cfg: Config) -> int:
    host, _, port = cfg.health_bind.rpartition(":")
    url = f"http://{host or '127.0.0.1'}:{port}/status"
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            print(json.dumps(json.load(r), indent=2))
        return 0
    except Exception as e:
        print(f"gateway not responding at {url}: {e}")
        return 1


def healthcheck(cfg: Config) -> int:
    host, _, port = cfg.health_bind.rpartition(":")
    try:
        with urllib.request.urlopen(f"http://{host or '127.0.0.1'}:{port}/health", timeout=3) as r:
            return 0 if r.status == 200 else 1
    except Exception:
        return 1


def main(argv: list[str]) -> int:
    cfg = Config()
    cfg.validate()
    _logging(cfg.log_level)
    cmd = argv[0] if argv else "run"
    if cmd == "run":
        return run(cfg)
    if cmd == "detect":
        return detect(cfg)
    if cmd == "ptt-test":
        return ptt_test(cfg, float(argv[1]) if len(argv) > 1 else 2.0)
    if cmd == "tone":
        return tone(cfg, float(argv[1]) if len(argv) > 1 else 5.0, float(argv[2]) if len(argv) > 2 else 1000.0)
    if cmd == "meter":
        return meter(cfg, float(argv[1]) if len(argv) > 1 else 3600.0)
    if cmd == "status":
        return status(cfg)
    if cmd == "healthcheck":
        return healthcheck(cfg)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
