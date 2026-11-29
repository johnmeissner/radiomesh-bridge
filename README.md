# radiomesh-bridge

Connects an analog radio to the **radiomesh Mumble mesh** (radiomesh server apps) through a USB audio interface.
The bridge joins a mesh channel as a normal Mumble user. It sends what the radio hears into the channel, and it
transmits what people in the channel say. The mesh already links same-named rooms across nodes, so a radio at one
site can be heard by radios and app users at every other site.

```
  radio ──RX audio──▶ USB interface ──▶ radiomesh-bridge ──TLS──▶ nearest mesh node (mumble.radiomesh.me)
  radio ◀─TX audio/PTT─             ◀──                  ◀──      └─ linked rooms on every other node
```

Like the mesh nodes, it runs entirely in Docker Compose (NetBird included, as an optional profile). Images for
amd64 and arm64 (Raspberry Pi 4/5) are built by GitHub Actions: `ghcr.io/johnmeissner/radiomesh-bridge`.

## Supported interfaces

| Interface | PTT | Carrier detect | Settings |
|---|---|---|---|
| **BTECH APRS-K1 PRO** (default) | cable keys the radio on audio | VOX on RX audio | `PTT_TYPE=audio` `COS_TYPE=vox` |
| CM108/CM119 fob (AllStar RIM/URI style) | GPIO over hidraw | HID input (VOLDN) | `PTT_TYPE=cm108` `COS_TYPE=cm108` |
| USB sound card + USB-serial | RTS/DTR | CTS/DSR/CD/RI | `PTT_TYPE=serial` `COS_TYPE=serial` |
| Anything + radio's own VOX | radio VOX | VOX | `PTT_TYPE=none` `COS_TYPE=vox` |

## Features

- **Auto-detection:** finds the USB sound card, preferring C-Media; for CM108 it pairs the hidraw on the same USB
  device. The card is opened through an ALSA `plug` PCM, so its native rate and channel count don't matter.
- **Node selection:** resolves every A/AAAA record of `mumble.radiomesh.me` (or an explicit `MUMBLE_NODES` list,
  e.g. NetBird addresses) and probes each one with the Mumble UDP ping (TCP connect as a fallback). It connects to
  the fastest node and fails over to the next one. While idle it re-checks every 15 min and moves only if another
  node is faster by more than a set margin.
- **Repeater-controller logic:** half-duplex arbitration (radio or mesh priority), TX delay, hang times, debounced
  COS, a COS-ignore window after unkey, and RX/TX time-out timers with lockout. A stuck COS or a runaway talker
  can't hold the channel.
- **Audio:** per-talker adaptive jitter buffers that mix several simultaneous mesh talkers. Transmit AGC so every
  talker goes out at the same level, and a hard peak ceiling so nothing over-deviates. 300 Hz linear-phase
  high-pass filters strip CTCSS from receive audio and keep it out of transmit audio.
- **Auto-PTT keep-alive** (optional, for cables like the APRS-K1 PRO): a low tone held under the audio while keyed,
  so the cable doesn't drop PTT between words.
- **CW ID** (optional): sent at the end of a transmission when due, or as a pending ID once the interval passes.
  Uses standard 10-minute rules.
- **Ops:** persistent client certificate (stable identity that can be registered), JSON status endpoint, Docker
  healthcheck. On hardware loss (interface unplugged) it releases PTT and exits so Docker restarts it.

## BTECH APRS-K1 PRO

The APRS-K1 PRO plugs into the radio's Kenwood K1 two-pin jack and the host's USB-C port. It has a built-in
auto-PTT: whenever the bridge plays audio, the cable keys the radio. It has no carrier-detect line, so the bridge
decides the radio is receiving when the audio level rises (VOX). The defaults in `.env.example` are set for it.

**Radio settings** (Baofeng/BTECH menu names):

- **Radio VOX off.** The cable does the keying.
- **Dual watch (TDR) off.** The bridge should hear only its own channel.
- **Squelch 3–5, and use CTCSS/DCS tone squelch** on the receive channel. With VOX-based COS, anything that opens
  the squelch (noise, other users, intermod) is sent to the mesh. Tone squelch keeps that out.
- **STE (squelch tail elimination) on**, roger beep off, key beep off, voice prompts off. Otherwise these get
  sent to the mesh.
- **Radio TOT** a little longer than `TX_TIMEOUT_S` (e.g. 240 s) as a backstop.
- **Volume knob:** this sets the receive level into the bridge. Set it once with `meter`, then leave it.

**Defaults that work** with the APRS-K1 PRO on a Baofeng: `AUDIO_SPEAKER_LEVEL=100%`,
`AUTOPTT_KEEPALIVE_HZ=12000`, `AUTOPTT_KEEPALIVE_DBFS=-36`, `TX_PEAK_DBFS=-36` and `TX_DELAY_MS=300`. These are
the built-in defaults with `PTT_TYPE=audio`. The probes below are for checking a different radio or cable.

**Setup**, in this order. The tools need the sound card to themselves, so stop the service first.

The cable needs a **strong** signal to key and the radio needs a **weak** one for clean audio, so the two are set
separately. The cable's hardware level stays at 100% (`AUDIO_SPEAKER_LEVEL=100%`). An out-of-band keep-alive tone
does the keying, and the voice level is set in software with `TX_PEAK_DBFS`. Don't turn `AUDIO_SPEAKER_LEVEL`
down: below the cable's trigger level nothing transmits at all.

```bash
docker compose stop radio-gateway
docker compose run --rm radio-gateway detect           # cable = USB sound card, its 'PCM' control at 100%
docker compose run --rm radio-gateway keepalive-probe  # 1) a tone that keys the cable -> 3 lines for .env
docker compose run --rm radio-gateway level-probe      # 2) voice level, loud to quiet -> TX_PEAK_DBFS for .env
docker compose run --rm radio-gateway meter            # 3) receive level / VOX
docker compose up -d
```

1. **`keepalive-probe`** plays out-of-band tones at rising levels, least audible first: 12, 9, 7 and 6 kHz (far
   above the radio's voice filter), then 4.5/3.5 kHz, then 60/40 Hz. Answer y when the radio stays keyed for the
   whole 2 s. It stops at the first frequency that works and prints `AUTOPTT_KEEPALIVE_HZ`,
   `AUTOPTT_KEEPALIVE_DBFS` and `TX_DELAY_MS`. This fixes cut-off first words and drop-outs.

   Then listen on a second radio while someone talks from the mesh:
   - **The tone is audible:** run the probe again and answer `s` to skip that frequency. To test one frequency
     directly: `keepalive-probe 10000`.
   - **Only the lower frequencies key the cable:** try `AUTOPTT_KEEPALIVE_DUCK_DB=20`. The tone then drops back
     while someone is talking and only fills the pauses. Check for mid-sentence drop-outs afterwards: ducking
     works only if speech alone holds the cable keyed.
2. **`level-probe`** keys up and plays a 1 kHz tone from -9 dBFS downwards. Answer y at the first step that sounds
   like a pure whistle on a second radio, with no buzz or rasp and keyed the whole time. It prints `TX_PEAK_DBFS`
   (3 dB under that step). Voice peaks never exceed it, and the AGC keeps average speech about 15 dB lower.
3. **Receive level:** run `meter` with squelch closed. The level should sit well below `VOX_THRESHOLD_DBFS`
   (-35 dBFS). On a received signal, voice peaks should reach about -12 dBFS; adjust the volume knob, then
   `AUDIO_MIC_LEVEL` / `RX_GAIN_DB`.

**Still clipping?** `docker compose exec radio-gateway python -m gateway status` shows what's happening:

| Field | Meaning |
|---|---|
| `tx_limited_blocks` climbing | mesh audio is hitting the ceiling; normal for loud talkers. If it sounds distorted, lower `TX_PEAK_DBFS` |
| `tx_agc_gain_db` | how much the AGC is boosting or cutting the current talker |
| `mesh_underruns` climbing, `jitter_ms` near 300 | the link to the node is bursty; gaps are network, not radio. Check node latency in `detect` |
| `audio_xruns` climbing | sound-card buffer underruns (crackles); raise `AUDIO_LATENCY_MS` to 150 |

To find where the clipping happens, set `DEBUG_RECORD=true` and restart. Each transmission is saved as a stereo WAV
in `./data/recordings`: the left channel is the mesh audio as it arrived, and the right channel is exactly what
was sent to the cable.

- **Left channel already clipped:** the problem is upstream: the talker's mic/app, or the mesh links.
- **Left clean, right clipped:** the bridge is overdriving the audio; lower `TX_PEAK_DBFS`.
- **Both clean but the radio sounds clipped:** the level after the cable is too hot. Lower `TX_PEAK_DBFS`
  (for auto-PTT cables, not `AUDIO_SPEAKER_LEVEL`).

## Wiring a CM108 fob

| Fob signal | Radio | Notes |
|---|---|---|
| Speaker out | Mic / data-in | Set the level with `tone` |
| Mic in | Speaker / discriminator / data-out | Set the level with `meter` |
| GPIO3 → NPN transistor/opto | PTT to ground | `PTT_CM108_GPIO` if you use another GPIO |
| VOLDN input | COS / squelch-open | `COS_CM108_MASK=0x02`; flip `COS_INVERT` if it reads backwards |

Use `TX_DELAY_MS=200` with real PTT so the radio is keyed before audio starts.

## Quick start

```bash
git clone https://github.com/johnmeissner/radiomesh-bridge && cd radiomesh-bridge
cp .env.example .env        # set GATEWAY_NAME, MUMBLE_PASSWORD, MUMBLE_CHANNEL
docker compose pull         # or: docker compose build
docker compose run --rm radio-gateway detect
docker compose up -d
docker compose logs -f radio-gateway
docker compose exec radio-gateway python -m gateway status
```

## How it fits the mesh

- **At a site with a node:** the site's Technitium server resolves `mumble.radiomesh.me` to the local node. The
  bridge finds it on the LAN with near-zero latency, so nothing extra is needed.
- **At a site without a node, with internet:** public DNS (Cloudflare, self-healing records) returns the live
  public nodes. The bridge pings them all and picks the closest.
- **At a site that can only reach private LAN nodes:** run `docker compose --profile netbird up -d` with
  `NB_SETUP_KEY` set. NetBird's DNS forwarder sends `radiomesh.me` queries to the nodes' Technitium servers. You
  can also list the nodes explicitly: `MUMBLE_NODES=rn1.radiomesh.me,rn2.radiomesh.me`.
- **Channels:** set `MUMBLE_CHANNEL` to a mesh room, e.g. `Radio`, `Trunk`, `Crivitz`, `De Pere`. Use a path for
  nested channels (`Sites/Crivitz`).
- **Identity:** each bridge needs a unique `GATEWAY_NAME`. Its certificate lives in `./data`. You can register
  the user on the nodes, or grant it ACLs (e.g. priority speaker), like any other user.

**Avoiding loops:** two bridges in the same room whose radios can hear each other on RF form an audio loop. Put
co-channel radios in different rooms, or list the other bridge in `MUMBLE_IGNORE_USERS`.

## Several radios on one host

Copy `.env` to `radio2.env` and change `GATEWAY_NAME`, `AUDIO_DEVICE` (card id or number from `detect`) and
`HEALTH_BIND` (another port). Then uncomment the `radio-gateway-2` service in `docker-compose.yml`. Two
APRS-K1 PROs look identical, so pick them by card number or id.

## Locking down device access

The default `privileged: true` with `/dev` bind-mounted survives hot-plugs, since device numbers change when an
interface is replugged. On a shared host you can drop `privileged` and use cgroup rules instead:

```yaml
    privileged: false
    device_cgroup_rules:
      - "c 116:* rmw"   # ALSA
      - "c 188:* rmw"   # ttyUSB
      - "c 166:* rmw"   # ttyACM
      - "c 241:* rmw"   # hidraw - check: grep hidraw /proc/devices
```

## Who transmitted last

After each transmission the bridge posts a message in its channel, and keeps the latest one of each kind in its
Mumble comment (hover over or click the bridge user):

```
📻 RG-DePere-MURS radio traffic · 15:02:11 · 8s
🔊 RG-DePere-MURS sent to radio: alice · 15:03:40 · 12s
```

- **`ANNOUNCE=radio`** (default) posts only radio traffic into the mesh. Mumble users already see who is
  talking on the mesh side.
- **`ANNOUNCE=all`** also posts each mesh→radio over, with the names of the mesh users who were transmitted.
- **`ANNOUNCE=off`** stops channel messages. `ANNOUNCE_COMMENT=false` stops comment updates.
- **`ANNOUNCE_MIN_S`** (default 1.5 s) skips kerchunks and squelch bursts.

Analog FM doesn't carry the caller's identity, so radio traffic is reported by bridge, time and length.
Talkers relayed from other nodes show up under the mesh link user's name (e.g. `[link]rn1.radio`).

## Status endpoint

`GET http://127.0.0.1:8088/health` returns 200 when the bridge is connected and audio is running, otherwise 503.
`/status` always returns 200. Both return the same JSON: node + latency, channel users, state
(`idle/rx/tx_lead/tx/cwid`), PTT/COS, levels, current mesh talkers, `last_heard`, counters.

## Configuration

Every setting is in [`.env.example`](.env.example) with comments. The most used ones:

| Variable | Default | |
|---|---|---|
| `GATEWAY_NAME` | `RG-<hostname>` | Mumble user name, unique on the mesh |
| `MUMBLE_HOST` / `MUMBLE_NODES` | `mumble.radiomesh.me` / – | where to find nodes |
| `MUMBLE_PASSWORD`, `MUMBLE_CHANNEL`, `MUMBLE_TOKENS` | – / `Radio` / – | server password, room, ACL tokens |
| `PTT_TYPE` / `COS_TYPE` | `audio` / `vox` (APRS-K1 PRO) | see the interface table |
| `AUTOPTT_KEEPALIVE_HZ`, `AUTOPTT_KEEPALIVE_DBFS` | 12000 / -36 with `PTT_TYPE=audio` | holds auto-PTT cables keyed (`keepalive-probe`) |
| `AUDIO_SPEAKER_LEVEL` | 100% for auto-PTT | hardware level; keep high so the cable keys |
| `TX_PEAK_DBFS` | -36 with `PTT_TYPE=audio`, else -9 | voice volume / max transmit level (`level-probe`) |
| `TX_AGC`, `TX_AGC_TARGET_DBFS` | on / -24 | levels mesh talkers |
| `VOX_THRESHOLD_DBFS`, `VOX_HANG_MS` | -35 / 600 | VOX carrier detect |
| `RX_GAIN_DB`, `TX_GAIN_DB`, `AUDIO_MIC_LEVEL` | 0 / 0 / – | trims |
| `TX_DELAY_MS`, `TX_HANG_MS`, `RX_HANG_MS` | 300 (audio) or 200 / 600 / 250 | timing |
| `TX_TIMEOUT_S`, `RX_TIMEOUT_S` | 180 | time-out timers |
| `PRIORITY` | `radio` | who wins on doubling |
| `CWID_CALLSIGN` | – | enables CW ID |

## Development

```bash
pip install -r requirements.txt pytest
pytest tests                                   # controller, DSP, CM108, auto-PTT, node ping, sysfs pairing
# end to end against any Mumble server that has a "Radio" channel (simulated audio/PTT/COS):
python tests/e2e_local_murmur.py 127.0.0.1 64738 <server-password> <superuser-password>
E2E_MODE=aprs-k1-pro python tests/e2e_local_murmur.py ...     # auto-PTT + VOX + keep-alive
```

`AUDIO_BACKEND=sim`, `PTT_TYPE=sim` and `COS_TYPE=sim` (with `SIM_INPUT_WAV`, `SIM_OUTPUT_WAV` and
`SIM_COS_SCHEDULE="2-5"`) run the whole bridge without hardware. CI runs the unit tests on every push and publishes
the image from `main` and from `v*` tags.

Known limit: pymumble sends voice over the TCP control channel (no UDP voice). On LAN/NetBird this works fine.
When a node dies without closing its socket, the drop is detected through Mumble's 10-second keepalive.
