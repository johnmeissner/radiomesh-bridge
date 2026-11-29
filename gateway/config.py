"""Configuration, read from environment variables (Docker Compose .env)."""
from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field, asdict


def _s(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else v.strip()


def _b(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on", "y")


def _i(name: str, default: int) -> int:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else int(v.strip(), 0)


def _f(name: str, default: float) -> float:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else float(v.strip())


def _l(name: str) -> list[str]:
    return [p.strip() for p in _s(name).split(",") if p.strip()]


def _autoptt() -> bool:
    """PTT_TYPE=audio (BTECH APRS-K1 PRO style cable): some defaults differ, tuned on real hardware."""
    return _s("PTT_TYPE", "cm108").lower() == "audio"


@dataclass
class Config:
    # identity
    gateway_name: str = field(default_factory=lambda: _s("GATEWAY_NAME", f"RG-{socket.gethostname()}"))
    data_dir: str = field(default_factory=lambda: _s("DATA_DIR", "/data"))
    log_level: str = field(default_factory=lambda: _s("LOG_LEVEL", "INFO").upper())

    # mumble mesh
    mumble_host: str = field(default_factory=lambda: _s("MUMBLE_HOST", "mumble.radiomesh.me"))
    mumble_port: int = field(default_factory=lambda: _i("MUMBLE_PORT", 64738))
    mumble_nodes: list[str] = field(default_factory=lambda: _l("MUMBLE_NODES"))
    mumble_password: str = field(default_factory=lambda: _s("MUMBLE_PASSWORD"))
    mumble_channel: str = field(default_factory=lambda: _s("MUMBLE_CHANNEL", "Radio"))
    mumble_tokens: list[str] = field(default_factory=lambda: _l("MUMBLE_TOKENS"))
    mumble_ignore_users: list[str] = field(default_factory=lambda: _l("MUMBLE_IGNORE_USERS"))
    mumble_comment: str = field(default_factory=lambda: _s("MUMBLE_COMMENT", "Radio gateway"))
    mumble_bitrate: int = field(default_factory=lambda: _i("MUMBLE_BITRATE", 40000))
    node_reselect_interval_s: int = field(default_factory=lambda: _i("NODE_RESELECT_INTERVAL", 900))
    node_reselect_margin_ms: float = field(default_factory=lambda: _f("NODE_RESELECT_MARGIN_MS", 20.0))

    # audio
    audio_backend: str = field(default_factory=lambda: _s("AUDIO_BACKEND", "alsa").lower())
    audio_device: str = field(default_factory=lambda: _s("AUDIO_DEVICE", "auto"))
    audio_mic_level: str = field(default_factory=lambda: _s("AUDIO_MIC_LEVEL"))
    # Hardware playback level. Blank: 100% for auto-PTT cables (they need a strong signal to key;
    # voice level is then set in software with TX_PEAK_DBFS), otherwise left as is.
    audio_speaker_level: str = field(default_factory=lambda: _s(
        "AUDIO_SPEAKER_LEVEL", "100%" if _autoptt() else ""))
    audio_disable_agc: bool = field(default_factory=lambda: _b("AUDIO_DISABLE_AGC", True))
    rx_gain_db: float = field(default_factory=lambda: _f("RX_GAIN_DB", 0.0))   # radio -> mesh
    tx_gain_db: float = field(default_factory=lambda: _f("TX_GAIN_DB", 0.0))   # mesh -> radio
    rx_hpf_hz: float = field(default_factory=lambda: _f("RX_HPF_HZ", 300.0))   # strip CTCSS from radio audio
    tx_hpf_hz: float = field(default_factory=lambda: _f("TX_HPF_HZ", 300.0))   # keep CTCSS band clear on TX
    jitter_ms: int = field(default_factory=lambda: _i("JITTER_MS", 100))
    jitter_max_ms: int = field(default_factory=lambda: _i("JITTER_MAX_MS", 300))
    audio_latency_ms: int = field(default_factory=lambda: _i("AUDIO_LATENCY_MS", 80))
    # mesh -> radio level control: AGC to a target RMS, then a hard peak ceiling
    tx_agc: bool = field(default_factory=lambda: _b("TX_AGC", True))
    tx_agc_target_dbfs: float = field(default_factory=lambda: _f("TX_AGC_TARGET_DBFS", -24.0))
    tx_agc_max_gain_db: float = field(default_factory=lambda: _f("TX_AGC_MAX_GAIN_DB", 12.0))
    tx_peak_dbfs: float = field(default_factory=lambda: _f("TX_PEAK_DBFS", -36.0 if _autoptt() else -9.0))

    # PTT
    # cm108 | serial | audio (cable/radio keys itself on audio, e.g. BTECH APRS-K1 PRO) | none | sim
    ptt_type: str = field(default_factory=lambda: _s("PTT_TYPE", "cm108").lower())
    ptt_device: str = field(default_factory=lambda: _s("PTT_DEVICE", "auto"))
    ptt_cm108_gpio: int = field(default_factory=lambda: _i("PTT_CM108_GPIO", 3))
    ptt_serial_line: str = field(default_factory=lambda: _s("PTT_SERIAL_LINE", "RTS").upper())
    ptt_invert: bool = field(default_factory=lambda: _b("PTT_INVERT", False))
    # PTT_TYPE=audio: tone mixed under the audio while keyed so the cable's auto-PTT stays keyed
    # through pauses (and during TX_DELAY). 0 = off.
    autoptt_keepalive_hz: float = field(default_factory=lambda: _f("AUTOPTT_KEEPALIVE_HZ", 12000.0 if _autoptt() else 0.0))
    autoptt_keepalive_dbfs: float = field(default_factory=lambda: _f("AUTOPTT_KEEPALIVE_DBFS", -36.0))
    # Lower the keep-alive by this many dB while voice is present (0 = off). Only safe if speech
    # alone keeps the cable keyed; test before relying on it.
    autoptt_keepalive_duck_db: float = field(default_factory=lambda: _f("AUTOPTT_KEEPALIVE_DUCK_DB", 0.0))

    # COS / carrier detect
    cos_type: str = field(default_factory=lambda: _s("COS_TYPE", "cm108").lower())  # cm108|serial|vox|none|sim
    cos_device: str = field(default_factory=lambda: _s("COS_DEVICE", "auto"))
    cos_cm108_mask: int = field(default_factory=lambda: _i("COS_CM108_MASK", 0x02))  # VOLDN pin
    cos_serial_line: str = field(default_factory=lambda: _s("COS_SERIAL_LINE", "CTS").upper())
    cos_invert: bool = field(default_factory=lambda: _b("COS_INVERT", False))
    cos_debounce_ms: int = field(default_factory=lambda: _i("COS_DEBOUNCE_MS", 40))
    vox_threshold_dbfs: float = field(default_factory=lambda: _f("VOX_THRESHOLD_DBFS", -35.0))
    vox_hang_ms: int = field(default_factory=lambda: _i("VOX_HANG_MS", 600))

    # timing (repeater-controller style)
    rx_hang_ms: int = field(default_factory=lambda: _i("RX_HANG_MS", 250))
    rx_timeout_s: int = field(default_factory=lambda: _i("RX_TIMEOUT_S", 180))
    tx_delay_ms: int = field(default_factory=lambda: _i("TX_DELAY_MS", 300 if _autoptt() else 200))
    tx_hang_ms: int = field(default_factory=lambda: _i("TX_HANG_MS", 600))
    tx_timeout_s: int = field(default_factory=lambda: _i("TX_TIMEOUT_S", 180))
    cos_ignore_after_tx_ms: int = field(default_factory=lambda: _i("COS_IGNORE_AFTER_TX_MS", 400))
    priority: str = field(default_factory=lambda: _s("PRIORITY", "radio").lower())  # radio|mesh

    # CW identification
    cwid_callsign: str = field(default_factory=lambda: _s("CWID_CALLSIGN"))
    cwid_interval_s: int = field(default_factory=lambda: _i("CWID_INTERVAL_S", 600))
    cwid_wpm: int = field(default_factory=lambda: _i("CWID_WPM", 20))
    cwid_tone_hz: float = field(default_factory=lambda: _f("CWID_TONE_HZ", 800.0))
    cwid_level_dbfs: float = field(default_factory=lambda: _f("CWID_LEVEL_DBFS", -12.0))

    # diagnostics: stereo WAV per transmission (see controller.Recorder)
    debug_record: bool = field(default_factory=lambda: _b("DEBUG_RECORD", False))
    debug_record_dir: str = field(default_factory=lambda: _s("DEBUG_RECORD_DIR", "/data/recordings"))
    debug_record_keep: int = field(default_factory=lambda: _i("DEBUG_RECORD_KEEP", 20))

    # "who transmitted last": channel text message after each over and/or a line in the bridge's comment
    announce: str = field(default_factory=lambda: _s("ANNOUNCE", "radio").lower())  # off|radio|all
    announce_min_s: float = field(default_factory=lambda: _f("ANNOUNCE_MIN_S", 1.5))
    announce_comment: bool = field(default_factory=lambda: _b("ANNOUNCE_COMMENT", True))

    # health endpoint
    health_bind: str = field(default_factory=lambda: _s("HEALTH_BIND", "127.0.0.1:8088"))

    # simulation backends (testing without hardware)
    sim_input_wav: str = field(default_factory=lambda: _s("SIM_INPUT_WAV"))
    sim_output_wav: str = field(default_factory=lambda: _s("SIM_OUTPUT_WAV"))
    sim_cos_schedule: str = field(default_factory=lambda: _s("SIM_COS_SCHEDULE"))

    @property
    def tx_agc_effective_target(self) -> float:
        """AGC target kept >= 15 dB under the ceiling so speech peaks fit instead of being squashed."""
        return min(self.tx_agc_target_dbfs, self.tx_peak_dbfs - 15.0)

    def validate(self) -> None:
        if not self.mumble_host and not self.mumble_nodes:
            raise ValueError("MUMBLE_HOST or MUMBLE_NODES must be set")
        if self.ptt_type not in ("cm108", "serial", "audio", "none", "sim"):
            raise ValueError(f"PTT_TYPE must be cm108|serial|audio|none|sim, got {self.ptt_type!r}")
        if self.cos_type not in ("cm108", "serial", "vox", "none", "sim"):
            raise ValueError(f"COS_TYPE must be cm108|serial|vox|none|sim, got {self.cos_type!r}")
        if self.audio_backend not in ("alsa", "sim"):
            raise ValueError(f"AUDIO_BACKEND must be alsa|sim, got {self.audio_backend!r}")
        if self.announce not in ("off", "radio", "all"):
            raise ValueError("ANNOUNCE must be off|radio|all")
        if self.priority not in ("radio", "mesh"):
            raise ValueError("PRIORITY must be radio|mesh")
        if self.ptt_serial_line not in ("RTS", "DTR"):
            raise ValueError("PTT_SERIAL_LINE must be RTS|DTR")
        if self.cos_serial_line not in ("CTS", "DSR", "CD", "RI"):
            raise ValueError("COS_SERIAL_LINE must be CTS|DSR|CD|RI")
        if not 1 <= self.ptt_cm108_gpio <= 8:
            raise ValueError("PTT_CM108_GPIO must be 1..8")

    def redacted(self) -> dict:
        d = asdict(self)
        if d["mumble_password"]:
            d["mumble_password"] = "***"
        if d["mumble_tokens"]:
            d["mumble_tokens"] = ["***"] * len(d["mumble_tokens"])
        return d
