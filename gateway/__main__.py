"""radiomesh-radio-gateway: bridge an analog radio (USB audio interface) into the Mumble mesh.

usage: python -m gateway [run|detect|ptt-test SECONDS|tone SECONDS [HZ]|meter [SECONDS]|keepalive-probe [HZ ...]|level-probe|status]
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


# =========================================================================== announcements
def format_event(cfg: Config, kind: str, seconds: float, names: list[str], when: float | None = None) -> str:
    import html
    ts = time.strftime("%H:%M:%S", time.localtime(when))
    gw = html.escape(cfg.gateway_name)
    if kind == "rx":
        return f"📻 <b>{gw}</b> radio traffic · {ts} · {seconds:.0f}s"
    who = html.escape(", ".join(names)) if names else "mesh audio"
    return f"🔊 <b>{gw}</b> sent to radio: {who} · {ts} · {seconds:.0f}s"


def make_announcer(cfg: Config, link):
    """Controller event hook -> channel text message and 'last heard' comment lines."""
    if cfg.announce == "off" and not cfg.announce_comment:
        return None
    last = {"rx": None, "tx": None}

    def on_event(kind: str, seconds: float, names: list[str]) -> None:
        if seconds < cfg.announce_min_s:  # kerchunks / squelch bursts
            return
        import html
        line = format_event(cfg, kind, seconds, names)
        ts = time.strftime("%H:%M:%S")
        if kind == "rx":
            last["rx"] = f"📻 Last radio traffic: {ts} · {seconds:.0f}s"
        else:
            who = html.escape(", ".join(names)) if names else "mesh audio"
            last["tx"] = f"🔊 Last sent to radio: {who} · {ts} · {seconds:.0f}s"
        if cfg.announce_comment:
            link.comment_lines = [v for v in (last["rx"], last["tx"]) if v]
        text = line if cfg.announce == "all" or (cfg.announce == "radio" and kind == "rx") else None
        if text or cfg.announce_comment:
            link.post(text, update_comment=cfg.announce_comment)

    return on_event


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
    mixer = Mixer(cfg.jitter_ms, jitter_max_ms=cfg.jitter_max_ms)
    link = MumbleLink(cfg, mixer.push)
    ctl = Controller(cfg, ptt, cos, mixer, link.send, on_event=make_announcer(cfg, link))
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
            "audio_xruns": getattr(audio, "xruns", 0),
            "last_heard": list(link.comment_lines),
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
        from .audio import mixer_controls
        print("== mixer controls on that card (AUDIO_SPEAKER_LEVEL / AUDIO_MIC_LEVEL apply by capability)")
        for c in mixer_controls(card):
            lvl = next((t for t in c["text"] if "%" in t), "")
            print(f"  {c['name']!r}: {' '.join(sorted(c['caps']))}  {lvl}")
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


def _tone_level(cfg: Config) -> float:
    """The TX peak ceiling: nothing the bridge sends can be louder, so calibrate deviation on it."""
    return cfg.tx_peak_dbfs


def tone(cfg: Config, seconds: float, hz: float) -> int:
    """Key up and send a tone at the TX ceiling: set max deviation with AUDIO_SPEAKER_LEVEL."""
    from .dsp import ToneGen
    card = _card(cfg)
    ptt = make_ptt(cfg, card)
    level = _tone_level(cfg)
    t = test_tone(seconds, hz, level)
    ka = (ToneGen(cfg.autoptt_keepalive_hz, cfg.autoptt_keepalive_dbfs)
          if cfg.ptt_type == "audio" and cfg.autoptt_keepalive_hz > 0 else None)
    lead = int(cfg.tx_delay_ms / 1000 * 48000) if ka is not None else 0
    t = np.concatenate([np.zeros(lead, np.int16), t])
    pos = [0]

    def proc(inb):
        out = t[pos[0]:pos[0] + inb.size]
        pos[0] += inb.size
        if out.size < inb.size:
            out = np.concatenate([out, np.zeros(inb.size - out.size, np.int16)])
        if ka is not None and pos[0] <= t.size:
            out = np.clip(out + ka.next(inb.size), -32768, 32767).astype(np.int16)
        return out

    audio = _audio(cfg, card, proc)
    print(f"keying and sending {hz:.0f} Hz at {level:.1f} dBFS (TX_PEAK_DBFS: the loudest the bridge ever sends) "
          f"for {seconds}s ...\nset AUDIO_SPEAKER_LEVEL so this reads ~90% of the radio's max deviation")
    try:
        ptt.set(True)
        time.sleep(cfg.tx_delay_ms / 1000)
        audio.start()
        time.sleep(seconds)
    finally:
        ptt.set(False)
        audio.stop()
    return 0


# Least audible on the air first: far above the radio's voice low-pass (and the receiver's de-emphasis),
# then just above it, then below the mic high-pass.
PROBE_FREQS = (12000.0, 9000.0, 7000.0, 6000.0, 4500.0, 3500.0, 60.0, 40.0)
PROBE_LEVELS = (-48.0, -42.0, -36.0, -30.0, -24.0, -18.0, -12.0)
VOICE_LEVELS = (-9.0, -12.0, -15.0, -18.0, -21.0, -24.0, -27.0, -30.0, -33.0, -36.0)


def keepalive_probe(cfg: Config, freqs: tuple[float, ...] = PROBE_FREQS) -> int:
    """Interactive: find the least audible tone that keys an auto-PTT cable (APRS-K1 PRO).

    Frequencies are tried in order of preference; the first one that keys wins.
    """
    from .dsp import ToneGen
    card = _card(cfg)
    cur: list = [None]

    def proc(inb):
        g = cur[0]
        return g.next(inb.size).astype(np.int16) if g is not None else np.zeros(inb.size, np.int16)

    audio = _audio(cfg, card, proc)
    audio.start()
    print("Watch the radio's TX LED. Each test plays a tone for 2 s. Answer y if the radio keyed\n"
          "and STAYED keyed for the whole 2 s, n if not, s to skip to the next frequency, q to stop.\n")
    found = []
    try:
        for hz in freqs:
            if found:
                break
            for db in PROBE_LEVELS:
                input(f"[enter] to play {hz:.0f} Hz at {db:.0f} dBFS ")
                cur[0] = ToneGen(hz, db)
                time.sleep(2.0)
                cur[0] = None
                ans = input("  keyed the whole time? [y/N/q] ").strip().lower()
                if ans == "q":
                    raise KeyboardInterrupt
                if ans == "s":
                    break
                if ans == "y":
                    found.append((hz, db))
                    break
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        cur[0] = None
        audio.stop()
    print()
    if not found:
        print("No out-of-band tone keyed the cable. Leave AUTOPTT_KEEPALIVE_HZ=0, or use a CM108/serial\n"
              "interface with real PTT for voice.")
        return 1
    hz, db = found[0]
    print(f"  {hz:.0f} Hz keys at {db:.0f} dBFS")
    print("\nPut this in .env (6 dB margin over the threshold), then listen on a second radio while\n"
          "someone talks from the mesh. If the tone is still audible, run keepalive-probe again and\n"
          "answer s at this frequency to try the next one, or try AUTOPTT_KEEPALIVE_DUCK_DB (README).\n")
    print(f"AUTOPTT_KEEPALIVE_HZ={hz:.0f}\nAUTOPTT_KEEPALIVE_DBFS={min(db + 6, -12):.0f}\nTX_DELAY_MS=300")
    return 0


def level_probe(cfg: Config) -> int:
    """Interactive: step a 1 kHz tone down until it sounds clean on a second radio -> TX_PEAK_DBFS."""
    from .dsp import ToneGen
    if cfg.ptt_type == "audio" and cfg.autoptt_keepalive_hz <= 0:
        print("PTT_TYPE=audio without a keep-alive: quiet test tones won't key the cable.\n"
              "Run keepalive-probe first and put its lines in .env.")
        return 1
    card = _card(cfg)
    ptt = make_ptt(cfg, card)
    ka = (ToneGen(cfg.autoptt_keepalive_hz, cfg.autoptt_keepalive_dbfs)
          if cfg.ptt_type == "audio" else None)
    cur: list = [None]

    def proc(inb):
        out = np.zeros(inb.size, np.float32)
        if cur[0] is not None:
            out += cur[0].next(inb.size)
            if ka is not None:
                out += ka.next(inb.size)
        return np.clip(out, -32768, 32767).astype(np.int16)

    audio = _audio(cfg, card, proc)
    audio.start()
    print(f"Listen on a second radio. Hardware level AUDIO_SPEAKER_LEVEL={cfg.audio_speaker_level or 'unchanged'}.\n"
          "Each step keys up and plays 1 kHz for 3 s, starting loud. Answer y at the FIRST level that\n"
          "sounds clean (a pure whistle, no buzz/rasp, radio keyed the whole time), q to stop.\n")
    chosen = None
    try:
        for db in VOICE_LEVELS:
            input(f"[enter] to play {db:.0f} dBFS ")
            ptt.set(True)
            time.sleep(cfg.tx_delay_ms / 1000 if ka is None else 0)
            if ka is not None:
                cur[0] = ToneGen(0.0, -120.0)        # keep-alive only for the lead-in
                time.sleep(max(cfg.tx_delay_ms, 300) / 1000)
            cur[0] = ToneGen(1000.0, db)
            time.sleep(3.0)
            cur[0] = None
            ptt.set(False)
            ans = input("  clean and keyed the whole time? [y/N/q] ").strip().lower()
            if ans == "q":
                break
            if ans == "y":
                chosen = db
                break
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        cur[0] = None
        ptt.set(False)
        audio.stop()
    print()
    if chosen is None:
        print("No level chosen. If even -36 dBFS distorts, the problem is not level: check the cable seating\n"
              "in the K1 jack and try a second radio.")
        return 1
    peak = chosen - 3  # 3 dB headroom under the first clean level
    print(f"Put this in .env (voice peaks will never exceed it; speech averages ~15 dB lower):\n\n"
          f"TX_PEAK_DBFS={peak:.0f}")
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
    try:
        return _tool(cfg, cmd, argv)
    except RuntimeError as e:
        print(f"error: {e}")
        return 1


def _tool(cfg: Config, cmd: str, argv: list[str]) -> int:
    if cmd == "detect":
        return detect(cfg)
    if cmd == "ptt-test":
        return ptt_test(cfg, float(argv[1]) if len(argv) > 1 else 2.0)
    if cmd == "tone":
        return tone(cfg, float(argv[1]) if len(argv) > 1 else 5.0, float(argv[2]) if len(argv) > 2 else 1000.0)
    if cmd == "level-probe":
        return level_probe(cfg)
    if cmd == "keepalive-probe":
        return keepalive_probe(cfg, tuple(float(a) for a in argv[1:]) or PROBE_FREQS)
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
