"""End-to-end test against a local Mumble server using the simulated audio/PTT/COS backends.

    python tests/e2e_local_murmur.py HOST PORT SERVER_PASSWORD SUPERUSER_PASSWORD

1. radio -> mesh: the gateway "hears" a 1 kHz tone with COS active (2-5 s);
   a listener client in channel Radio must receive ~3 s of 1 kHz.
2. mesh -> radio: a talker client sends 2 s of 600 Hz; the gateway must key
   PTT, wait TX_DELAY, play 600 Hz into SIM_OUTPUT_WAV, then send its CW ID.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave

import numpy as np
import pymumble_py3 as pymumble
from pymumble_py3.constants import PYMUMBLE_CLBK_SOUNDRECEIVED, PYMUMBLE_CLBK_TEXTMESSAGERECEIVED

HOST, PORT, PW, SUPW = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
SR = 48000
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def client(name, password=PW):
    m = pymumble.Mumble(HOST, name, port=PORT, password=password)
    m.set_receive_sound(True)
    m.start()
    m.is_ready()
    return m


def dominant_hz(x):
    spec = np.abs(np.fft.rfft(x * np.hanning(x.size)))
    return np.argmax(spec) * SR / x.size


def tone(seconds, hz, dbfs=-10):
    t = np.arange(int(seconds * SR))
    return (np.sin(2 * np.pi * hz * t / SR) * 32767 * 10 ** (dbfs / 20)).astype(np.int16)


# --- setup: channel "Radio" (as SuperUser)
su = client("SuperUser", SUPW)
if not any(c["name"] == "Radio" for c in su.channels.values()):
    su.channels.new_channel(0, "Radio", temporary=False)
    time.sleep(1)
su.stop()

tmp = tempfile.mkdtemp()
inwav, outwav = os.path.join(tmp, "in.wav"), os.path.join(tmp, "out.wav")
sig = np.concatenate([np.zeros(2 * SR, np.int16), tone(3, 1000), np.zeros(30 * SR, np.int16)])
with wave.open(inwav, "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR); w.writeframes(sig.tobytes())

listener = client("listener")
listener.channels.find_by_name("Radio").move_in()
heard = []
listener.callbacks.set_callback(PYMUMBLE_CLBK_SOUNDRECEIVED, lambda u, c: heard.append((u["name"], c.pcm)))
texts = []
listener.callbacks.set_callback(PYMUMBLE_CLBK_TEXTMESSAGERECEIVED, lambda m: texts.append(m.message))

env = dict(os.environ, GATEWAY_NAME="RG-Test", MUMBLE_NODES=f"{HOST}:{PORT}", MUMBLE_PASSWORD=PW,
           MUMBLE_CHANNEL="Radio", AUDIO_BACKEND="sim", PTT_TYPE="sim", COS_TYPE="sim",
           SIM_INPUT_WAV=inwav, SIM_OUTPUT_WAV=outwav, SIM_COS_SCHEDULE="2-5", DATA_DIR=tmp,
           CWID_CALLSIGN="N0CALL", HEALTH_BIND="127.0.0.1:18088", ANNOUNCE="all", LOG_LEVEL="INFO", PYTHONPATH=ROOT)
AUTOPTT = os.environ.get("E2E_MODE") == "aprs-k1-pro"
if AUTOPTT:  # BTECH APRS-K1 PRO style: cable keys on audio, COS from VOX
    env.update(PTT_TYPE="audio", COS_TYPE="vox", AUTOPTT_KEEPALIVE_HZ="25", AUTOPTT_KEEPALIVE_DBFS="-30",
               TX_PEAK_DBFS="-9")  # test needs the voice well above the keep-alive to measure it
gw = subprocess.Popen([sys.executable, "-m", "gateway"], env=env, cwd=ROOT,
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
try:
    time.sleep(7)  # gateway connects (~1 s) then its sim clock reaches COS window 2-5 s
    st = json.load(urllib.request.urlopen("http://127.0.0.1:18088/health", timeout=3))
    print("health:", {k: st[k] for k in ("connected", "node", "state", "counters", "channel_users")})
    assert st["connected"] and st["healthy"]

    got = np.frombuffer(b"".join(p for n, p in heard if n == "RG-Test"), np.int16)
    print(f"radio->mesh: listener got {got.size / SR:.2f}s, dominant {dominant_hz(got):.0f} Hz")
    assert 2.5 < got.size / SR < (4.3 if AUTOPTT else 3.8), got.size / SR  # VOX adds its hang time
    assert abs(dominant_hz(got) - 1000) < 20

    talker = client("talker")
    talker.channels.find_by_name("Radio").move_in()
    time.sleep(0.5)
    talker.sound_output.add_sound(tone(2, 600).tobytes())
    time.sleep(10)  # 2 s audio + hang + CW ID, then the over ends and is announced
    comment = " | ".join(json.load(urllib.request.urlopen("http://127.0.0.1:18088/status", timeout=3))["last_heard"])
    talker.stop()
finally:
    gw.terminate()
    out_log = gw.communicate(timeout=10)[0]
    listener.stop()

print("channel texts:", texts)
print("bridge last_heard / comment:", comment)
assert any("radio traffic" in t for t in texts), "no radio-traffic announcement"
assert any("sent to radio: talker" in t for t in texts), "no mesh->radio announcement naming the talker"
assert "Last radio traffic" in comment and "Last sent to radio: talker" in comment
print("---- gateway log ----")
print(out_log)
with wave.open(outwav) as w:
    out = np.frombuffer(w.readframes(w.getnframes()), np.int16)
active = np.flatnonzero(np.abs(out) > 1000)
print(f"output wav {out.size / SR:.1f}s")
assert active.size, "gateway played nothing to the radio"
voice = out[active[0]:active[0] + int(1.5 * SR)]
print(f"mesh->radio: {active.size / SR:.2f}s of audio out, dominant {dominant_hz(voice):.0f} Hz")
assert abs(dominant_hz(voice) - 600) < 20
peak_db = 20 * np.log10(np.abs(voice).max() / 32767)
print(f"mesh->radio peak {peak_db:.1f} dBFS (talker sent -10 dBFS; TX ceiling -9 + keep-alive)")
assert peak_db < -8.0, "TX audio above the peak ceiling"
assert "tx_lead -> tx" in out_log and "tx -> cwid" in out_log
if AUTOPTT:
    # keep-alive must fill every gap from first keyup to the end of the ID (no unkey mid-transmission)
    keyed = out[active[0]:]
    blocks = keyed[: keyed.size // 960 * 960].reshape(-1, 960)
    last = np.flatnonzero(np.abs(blocks).max(axis=1) > 0)[-1]
    assert (np.abs(blocks[: last + 1]).max(axis=1) > 0).all(), "silent gap while keyed"
else:
    assert "SIM PTT KEYED" in out_log
    assert out_log.count("SIM PTT KEYED") == 1, "PTT should stay keyed from voice straight into the ID"
print("E2E OK")
