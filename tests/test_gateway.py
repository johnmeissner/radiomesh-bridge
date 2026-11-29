import socket
import struct
import threading

import numpy as np

from gateway.config import Config
from gateway.controller import Controller, State
from gateway.dsp import BLOCK, HighPass, Mixer, SR, cw_samples, level_dbfs, test_tone as make_tone
from gateway.hardware import COS, NullPTT, cm108_gpio_report
from gateway import nodes


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeCOS(COS):
    def __init__(self):
        self.on = False

    def active(self):
        return self.on


class FakeMixer(Mixer):
    """Mixer whose notion of 'active' follows a flag, driven by the fake clock."""

    def __init__(self):
        super().__init__(jitter_ms=0)
        self.flag = False
        self.discards = 0

    def active(self, now, quiet_ms=100):
        return self.flag

    def discard(self):
        self.discards += 1
        super().discard()


def make(monkeypatch, **env):
    base = dict(COS_DEBOUNCE_MS="0", RX_HANG_MS="200", TX_DELAY_MS="100", TX_HANG_MS="500",
                COS_IGNORE_AFTER_TX_MS="300", RX_TIMEOUT_S="10", TX_TIMEOUT_S="10", CWID_CALLSIGN="")
    base.update(env)
    for k, v in base.items():
        monkeypatch.setenv(k, v)
    cfg = Config()
    clk = FakeClock()
    cos, mix, ptt, sent = FakeCOS(), FakeMixer(), NullPTT(), []
    ctl = Controller(cfg, ptt, cos, mix, sent.append, clock=clk)
    return ctl, clk, cos, mix, ptt, sent


def step(ctl, clk, seconds, dt=0.01):
    for _ in range(int(round(seconds / dt))):
        clk.t += dt
        ctl.tick()


def test_rx_cycle(monkeypatch):
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch)
    cos.on = True
    step(ctl, clk, 0.05)
    assert ctl.state == State.RX and not ptt.keyed
    ctl.process(np.zeros(BLOCK, np.int16))
    assert len(sent) == 1
    cos.on = False
    step(ctl, clk, 0.1)
    assert ctl.state == State.RX  # still within RX hang
    step(ctl, clk, 0.2)
    assert ctl.state == State.IDLE


def test_tx_cycle_with_delay_hang_and_cos_ignore(monkeypatch):
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch)
    mix.flag = True
    step(ctl, clk, 0.02)
    assert ctl.state == State.TX_LEAD and ptt.keyed
    step(ctl, clk, 0.1)
    assert ctl.state == State.TX
    cos.on = True  # our own carrier / squelch tail must be ignored while keyed
    mix.flag = False
    step(ctl, clk, 0.4)
    assert ctl.state == State.TX and ptt.keyed
    step(ctl, clk, 0.15)
    assert ctl.state == State.IDLE and not ptt.keyed
    step(ctl, clk, 0.2)
    assert ctl.state == State.IDLE  # within COS_IGNORE_AFTER_TX
    step(ctl, clk, 0.2)
    assert ctl.state == State.RX


def test_radio_priority_discards_mesh(monkeypatch):
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch)
    cos.on = True
    step(ctl, clk, 0.05)
    mix.flag = True
    step(ctl, clk, 0.5)
    assert ctl.state == State.RX and not ptt.keyed and mix.discards > 0


def test_mesh_priority_preempts_radio(monkeypatch):
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch, PRIORITY="mesh")
    cos.on = True
    step(ctl, clk, 0.05)
    mix.flag = True
    step(ctl, clk, 0.05)
    assert ctl.state in (State.TX_LEAD, State.TX) and ptt.keyed


def test_tx_timeout_and_lockout(monkeypatch):
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch, TX_TIMEOUT_S="2")
    mix.flag = True
    step(ctl, clk, 2.3)
    assert ctl.state == State.IDLE and not ptt.keyed and ctl.tx_locked
    step(ctl, clk, 1.0)
    assert not ptt.keyed  # still locked while mesh keeps talking
    mix.flag = False
    step(ctl, clk, 0.6)
    assert not ctl.tx_locked
    mix.flag = True
    step(ctl, clk, 0.05)
    assert ptt.keyed


def test_rx_timeout_lockout(monkeypatch):
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch, RX_TIMEOUT_S="1")
    cos.on = True
    step(ctl, clk, 1.2)
    assert ctl.state == State.IDLE and ctl.rx_locked
    step(ctl, clk, 1.0)
    assert ctl.state == State.IDLE
    cos.on = False
    step(ctl, clk, 0.05)
    assert not ctl.rx_locked


def test_cwid_after_tx_then_interval(monkeypatch):
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch, CWID_CALLSIGN="N0CALL", CWID_INTERVAL_S="600")
    mix.flag = True
    step(ctl, clk, 0.5)
    mix.flag = False
    step(ctl, clk, 0.55)
    assert ctl.state == State.CWID and ptt.keyed  # first TX ever -> ID right away, still keyed
    while ctl.state == State.CWID:
        ctl.process(np.zeros(BLOCK, np.int16))
        step(ctl, clk, 0.02)
    assert not ptt.keyed and ctl.counters["ids"] == 1
    # another short TX: no ID needed yet, but one becomes pending and fires once the interval passes
    mix.flag = True
    step(ctl, clk, 0.3)
    mix.flag = False
    step(ctl, clk, 0.6)
    assert ctl.state == State.IDLE and not ptt.keyed
    clk.t += 600
    step(ctl, clk, 0.02)
    assert ctl.state == State.CWID


def test_cm108_report():
    assert cm108_gpio_report(3, True) == bytes([0, 0, 4, 4, 0])
    assert cm108_gpio_report(3, False) == bytes([0, 0, 0, 4, 0])
    assert cm108_gpio_report(1, True) == bytes([0, 0, 1, 1, 0])


def test_highpass_removes_ctcss_keeps_voice():
    hp = HighPass(300)
    def through(hz):
        x = make_tone(1.0, hz, -10)
        out = np.concatenate([hp.process(x[i:i + BLOCK]) for i in range(0, x.size, BLOCK)])
        hp.reset()
        return level_dbfs(out[SR // 2:]) - level_dbfs(x[SR // 2:])
    assert through(100) < -30      # CTCSS 100 Hz
    assert through(203.5) < -20    # high CTCSS tone
    assert abs(through(1000)) < 0.5
    assert abs(through(500)) < 1.0


def test_mixer_sums_and_jitter():
    m = Mixer(jitter_ms=40)
    a = (np.ones(960) * 1000).astype(np.int16).tobytes()
    m.push(1, a)
    assert not m.pull(960).any()           # not primed yet (20 ms < 40 ms)
    m.push(1, a)
    m.push(2, a)
    m.push(2, a)
    out = m.pull(960)
    assert np.allclose(out, 2000)


def test_cw_length():
    s = cw_samples("E", wpm=20)
    unit = 1.2 / 20
    assert abs(s.size / SR - 5 * unit) < 0.01  # 2 gap + dit + 2 gap


def test_udp_ping_against_fake_server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]

    def serve():
        for _ in range(3):
            data, addr = srv.recvfrom(64)
            _, ident = struct.unpack(">IQ", data)
            srv.sendto(struct.pack(">IQIII", 0x10500, ident, 3, 100, 72000), addr)
    threading.Thread(target=serve, daemon=True).start()
    r = nodes.udp_ping("127.0.0.1", port)
    srv.close()
    assert r is not None and r[1] == 3 and r[2] == 100


def test_hostport_parsing():
    assert nodes._split_hostport("rn1.radiomesh.me", 64738) == ("rn1.radiomesh.me", 64738)
    assert nodes._split_hostport("100.64.0.5:1234", 64738) == ("100.64.0.5", 1234)
    assert nodes._split_hostport("[fd00::1]:99", 64738) == ("fd00::1", 99)


def test_usb_parent_pairs_card_and_hidraw(tmp_path):
    from gateway.hardware import _usb_device_path
    dev = tmp_path / "devices/pci0000:00/0000:00:14.0/usb1/1-1/1-1.3"
    card = dev / "1-1.3:1.0/sound/card1"
    hid = dev / "1-1.3:1.3/0003:0D8C:013C.0001/hidraw/hidraw0"
    card.mkdir(parents=True)
    hid.mkdir(parents=True)
    (tmp_path / "card1").symlink_to(card)
    assert _usb_device_path(str(tmp_path / "card1")) == str(dev)
    assert _usb_device_path(str(hid)) == str(dev)


def test_autoptt_keepalive_only_while_keyed(monkeypatch):
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch, PTT_TYPE="audio", AUTOPTT_KEEPALIVE_HZ="25",
                                         AUTOPTT_KEEPALIVE_DBFS="-30")
    assert not ctl.process(np.zeros(BLOCK, np.int16)).any()      # idle: silence, cable stays unkeyed
    mix.flag = True
    step(ctl, clk, 0.02)
    assert ctl.state == State.TX_LEAD
    out = ctl.process(np.zeros(BLOCK, np.int16))
    assert -34 < level_dbfs(out) < -32  # keep-alive (-30 dBFS peak = -33 dBFS RMS) during lead-in
    mix.flag = False
    step(ctl, clk, 0.7)
    assert ctl.state == State.IDLE
    assert not ctl.process(np.zeros(BLOCK, np.int16)).any()


def test_autoptt_without_keepalive_is_silent_when_no_audio(monkeypatch):
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch, PTT_TYPE="audio", AUTOPTT_KEEPALIVE_HZ="0")
    mix.flag = True
    step(ctl, clk, 0.2)
    assert ctl.state == State.TX
    assert not ctl.process(np.zeros(BLOCK, np.int16)).any()


def _run_chain(chain, x):
    return np.concatenate([chain(x[i:i + BLOCK]) for i in range(0, x.size, BLOCK)])


def test_tx_agc_levels_talkers_and_respects_ceiling():
    from gateway.dsp import Agc, Chain
    for src_db in (-40, -24, -3):  # quiet phone, normal, very hot (would clip a radio mic input)
        ch = Chain(300, 0, agc=Agc(-24, 12), ceiling_dbfs=-9)
        x = make_tone(4.0, 800, src_db)
        y = _run_chain(ch, x)
        tail = y[3 * SR:]
        assert np.abs(y).max() <= 32767 * 10 ** (-9 / 20) + 1
        # -40 dBFS source is limited by max gain (+12): ~ -31 dBFS RMS; the others land on target
        want = -31 if src_db == -40 else -24
        assert abs(level_dbfs(tail) - want) < 1.5, (src_db, level_dbfs(tail))


def test_ceiling_limiter_without_agc():
    from gateway.dsp import Chain
    ch = Chain(0, 0, ceiling_dbfs=-9)
    y = ch(make_tone(0.1, 1000, 0)[:BLOCK])
    assert np.abs(y).max() <= 32767 * 10 ** (-9 / 20) + 1 and ch.limited_blocks == 1


def test_mixer_grows_jitter_on_bursty_link(monkeypatch):
    import gateway.dsp as dsp
    t = [100.0]
    monkeypatch.setattr(dsp.time, "monotonic", lambda: t[0])
    m = Mixer(jitter_ms=40, jitter_max_ms=100)
    pkt = (np.ones(960) * 1000).astype(np.int16).tobytes()
    for _ in range(6):            # bursty: 2 packets, then the buffer runs dry, then 2 more...
        m.push(1, pkt); m.push(1, pkt)
        m.pull(960); m.pull(960)
        t[0] += 0.04
        m.pull(960)               # dry
        t[0] += 0.02
    assert m.underruns >= 2
    assert m.jitter_ms()[0] > 40   # buffer deepened after the dry spells
    for _ in range(10):            # keeps growing on a bad link, but never past the cap
        t[0] += 0.03; m.push(1, pkt); t[0] += 0.03; m.pull(960); m.pull(960)
    assert m.jitter_ms()[0] <= 100


def test_mixer_controls_parsing(monkeypatch):
    import subprocess
    from gateway import audio
    from gateway.hardware import SoundCard
    sample = """Simple mixer control 'Speaker',0
  Capabilities: pvolume pswitch pswitch-joined
  Playback channels: Front Left - Front Right
  Front Left: Playback 151 [100%] [0.00dB] [on]
Simple mixer control 'Mic',0
  Capabilities: pvolume pvolume-joined cvolume cvolume-joined pswitch pswitch-joined cswitch cswitch-joined
  Mono: Playback 23 [74%] [0.00dB] [on] Capture 16 [100%] [23.81dB] [on]
Simple mixer control 'Auto Gain Control',0
  Capabilities: pswitch pswitch-joined
"""
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=sample if "scontents" in cmd else "", stderr="")
    monkeypatch.setattr(audio.subprocess, "run", fake_run)
    card = SoundCard(1, "Device", "Device", None, "0d8c", "0012")
    ctrls = audio.mixer_controls(card)
    assert [c["name"] for c in ctrls] == ["Speaker", "Mic", "Auto Gain Control"]

    class C:  # minimal cfg
        audio_disable_agc, audio_speaker_level, audio_mic_level = True, "40%", "60%"
    audio.apply_mixer(C, card)
    sets = [c[4:] for c in calls if "sset" in c]
    assert ["sset", "Speaker,0", "playback", "40%", "unmute"] in sets
    assert ["sset", "Mic,0", "playback", "0%", "mute"] in sets          # monitor path muted, never raised
    assert ["sset", "Mic,0", "capture", "60%", "cap"] in sets
    assert ["sset", "Auto Gain Control,0", "off"] in sets


def test_debug_recorder_writes_stereo_tx_file(monkeypatch, tmp_path):
    import glob, time as _t, wave
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch, DEBUG_RECORD="true", DEBUG_RECORD_DIR=str(tmp_path))
    mix.flag = True
    mix.push(1, (np.ones(960 * 20) * 3000).astype(np.int16).tobytes())
    for _ in range(15):
        step(ctl, clk, 0.02)
        ctl.process(np.zeros(BLOCK, np.int16))
    mix.flag = False
    step(ctl, clk, 0.7)
    for _ in range(50):
        files = glob.glob(str(tmp_path / "tx-*.wav"))
        if files:
            break
        _t.sleep(0.02)
    assert files
    _t.sleep(0.1)
    with wave.open(files[0]) as w:
        assert w.getnchannels() == 2 and w.getnframes() > 0
        x = np.frombuffer(w.readframes(w.getnframes()), np.int16).reshape(-1, 2)
    assert np.abs(x[:, 0]).max() >= 2999   # left: mesh audio as received


def test_autoptt_defaults_hardware_level_full_and_agc_fits_under_ceiling(monkeypatch):
    monkeypatch.setenv("PTT_TYPE", "audio")
    monkeypatch.delenv("AUDIO_SPEAKER_LEVEL", raising=False)
    monkeypatch.setenv("TX_PEAK_DBFS", "-27")
    cfg = Config()
    assert cfg.audio_speaker_level == "100%"
    assert cfg.tx_agc_effective_target == -42.0
    monkeypatch.setenv("PTT_TYPE", "cm108")
    assert Config().audio_speaker_level == ""


def test_keepalive_ducks_under_voice(monkeypatch):
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch, PTT_TYPE="audio", AUTOPTT_KEEPALIVE_HZ="12000",
                                         AUTOPTT_KEEPALIVE_DBFS="-36", AUTOPTT_KEEPALIVE_DUCK_DB="20",
                                         TX_HPF_HZ="0", TX_AGC="false")
    mix.flag = True
    step(ctl, clk, 0.2)
    assert ctl.state == State.TX

    def ka_level(out):
        spec = np.abs(np.fft.rfft(out.astype(np.float64)))
        return spec[int(12000 * out.size / SR)]

    quiet = ctl.process(np.zeros(BLOCK, np.int16))            # no voice: full keep-alive
    mix.push(1, make_tone(0.2, 1000, -15).tobytes())           # voice: keep-alive ducked
    for _ in range(3):
        loud = ctl.process(np.zeros(BLOCK, np.int16))
    assert ka_level(loud) < ka_level(quiet) / 5


def test_aprs_k1_pro_defaults(monkeypatch):
    for k in ("AUTOPTT_KEEPALIVE_HZ", "AUTOPTT_KEEPALIVE_DBFS", "TX_PEAK_DBFS", "TX_DELAY_MS", "AUDIO_SPEAKER_LEVEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PTT_TYPE", "audio")
    c = Config()
    assert (c.autoptt_keepalive_hz, c.autoptt_keepalive_dbfs, c.tx_peak_dbfs, c.tx_delay_ms, c.audio_speaker_level) \
        == (12000.0, -36.0, -36.0, 300, "100%")
    monkeypatch.setenv("PTT_TYPE", "cm108")
    c = Config()
    assert (c.autoptt_keepalive_hz, c.tx_peak_dbfs, c.tx_delay_ms) == (0.0, -9.0, 200)


def test_over_events_report_duration_and_talkers(monkeypatch):
    events = []
    ctl, clk, cos, mix, ptt, sent = make(monkeypatch)
    ctl.on_event = lambda *e: events.append(e)
    cos.on = True
    step(ctl, clk, 2.0)
    cos.on = False
    step(ctl, clk, 0.3)
    mix.push(7, np.zeros(960, np.int16).tobytes(), "alice")
    mix.push(8, np.zeros(960, np.int16).tobytes(), "[link]rn1.radio")
    mix.flag = True
    step(ctl, clk, 3.0)
    mix.flag = False
    step(ctl, clk, 0.7)
    assert events[0][0] == "rx" and 2.0 <= events[0][1] < 2.4
    assert events[1][0] == "tx" and 3.0 <= events[1][1] < 3.8 and events[1][2] == ["[link]rn1.radio", "alice"]


def test_announcer_filters_and_formats(monkeypatch):
    from gateway.__main__ import make_announcer

    class FakeLink:
        def __init__(self):
            self.posts, self.comment_lines = [], []

        def post(self, text, update_comment=False):
            self.posts.append((text, update_comment))
    monkeypatch.setenv("GATEWAY_NAME", "RG-DePere-MURS")
    monkeypatch.setenv("ANNOUNCE", "radio")
    link = FakeLink()
    ev = make_announcer(Config(), link)
    ev("rx", 0.5, [])                      # kerchunk: ignored
    ev("rx", 8.2, [])
    ev("tx", 5.0, ["alice"])               # ANNOUNCE=radio: comment only, no channel text
    assert len(link.posts) == 2
    assert "radio traffic" in link.posts[0][0] and "RG-DePere-MURS" in link.posts[0][0] and "8s" in link.posts[0][0]
    assert link.posts[1] == (None, True)
    assert any("alice" in l for l in link.comment_lines) and any("radio traffic" in l for l in link.comment_lines)
