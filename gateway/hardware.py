"""USB radio interface discovery plus PTT / COS (carrier detect) drivers.

Supported interfaces
--------------------
* C-Media CM108/CM108B/CM119/CM119A based fobs (AllStar RIM, DMK URI, RA-35,
  Masters Communications, home-made "CM108 mod"): PTT on a GPIO pin written over
  hidraw, COS read from the HID volume-button inputs (VOLDN by default).
* Any USB sound card + USB serial adapter: PTT on RTS/DTR, COS on CTS/DSR/CD/RI.
* VOX: COS derived from audio level (no wiring needed for COS).
"""
from __future__ import annotations

import glob
import logging
import os
import re
import threading
import time
from dataclasses import dataclass

log = logging.getLogger("gateway.hw")

# USB vendor IDs of C-Media and common clones that expose the CM108 HID GPIO interface.
CM108_VENDORS = {"0d8c"}
_USB_DEV_RE = re.compile(r"^\d+-[\d.]+$")


# --------------------------------------------------------------------------- sysfs helpers
def _usb_device_path(sys_path: str) -> str | None:
    """Return the sysfs path of the USB *device* (e.g. .../1-1.3) an interface hangs off."""
    real = os.path.realpath(sys_path)
    parts = real.split("/")
    for i in range(len(parts) - 1, -1, -1):
        if _USB_DEV_RE.match(parts[i]):
            return "/".join(parts[: i + 1])
    return None


def _read(path: str) -> str:
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ""


@dataclass
class SoundCard:
    index: int
    id: str
    name: str
    usb_path: str | None
    vendor: str
    product: str

    @property
    def is_cm108(self) -> bool:
        return self.vendor.lower() in CM108_VENDORS


@dataclass
class HidRaw:
    dev: str
    usb_path: str | None
    vendor: str
    product: str


def list_sound_cards() -> list[SoundCard]:
    cards = []
    for p in sorted(glob.glob("/sys/class/sound/card*")):
        m = re.search(r"card(\d+)$", p)
        if not m:
            continue
        idx = int(m.group(1))
        usb = _usb_device_path(os.path.join(p, "device"))
        cards.append(SoundCard(
            index=idx,
            id=_read(os.path.join(p, "id")),
            name=_read(f"/proc/asound/card{idx}/id") or _read(os.path.join(p, "id")),
            usb_path=usb,
            vendor=_read(os.path.join(usb, "idVendor")) if usb else "",
            product=_read(os.path.join(usb, "idProduct")) if usb else "",
        ))
    return cards


def list_hidraw() -> list[HidRaw]:
    out = []
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        usb = _usb_device_path(os.path.join(p, "device"))
        out.append(HidRaw(
            dev="/dev/" + os.path.basename(p),
            usb_path=usb,
            vendor=_read(os.path.join(usb, "idVendor")) if usb else "",
            product=_read(os.path.join(usb, "idProduct")) if usb else "",
        ))
    return out


def find_radio_card(spec: str) -> SoundCard:
    """Resolve AUDIO_DEVICE (auto | card index | card id) to a sound card."""
    cards = list_sound_cards()
    if not cards:
        raise RuntimeError("no ALSA sound cards found (is /dev/snd passed into the container?)")
    if spec in ("", "auto"):
        for c in cards:
            if c.is_cm108:
                return c
        for c in cards:
            if c.usb_path:
                return c
        raise RuntimeError("AUDIO_DEVICE=auto found no USB sound card; set AUDIO_DEVICE explicitly")
    for c in cards:
        if spec == str(c.index) or spec.lower() == c.id.lower():
            return c
    raise RuntimeError(f"sound card {spec!r} not found; available: {[ (c.index, c.id) for c in cards ]}")


def find_hidraw_for(card: SoundCard | None, spec: str) -> str:
    """Resolve PTT/COS_DEVICE=auto to the hidraw node on the same USB device as the sound card."""
    if spec not in ("", "auto"):
        return spec
    hids = list_hidraw()
    if card and card.usb_path:
        for h in hids:
            if h.usb_path == card.usb_path:
                return h.dev
    for h in hids:
        if h.vendor.lower() in CM108_VENDORS:
            return h.dev
    raise RuntimeError("no CM108 hidraw device found; set PTT_DEVICE/COS_DEVICE explicitly")


# --------------------------------------------------------------------------- CM108
def cm108_gpio_report(gpio: int, on: bool) -> bytes:
    """HID output report that drives CM108 GPIO<gpio> (1-based) high (on) or low.

    Layout: [report id=0, HID_OR0=0, HID_OR1=GPIO data, HID_OR2=GPIO direction mask, HID_OR3=0]
    """
    mask = 1 << (gpio - 1)
    return bytes([0x00, 0x00, mask if on else 0x00, mask, 0x00])


class CM108:
    """One shared hidraw handle per physical fob (PTT writes + COS reads)."""

    _instances: dict[str, "CM108"] = {}
    _lock = threading.Lock()

    @classmethod
    def open(cls, dev: str) -> "CM108":
        with cls._lock:
            if dev not in cls._instances:
                cls._instances[dev] = CM108(dev)
            return cls._instances[dev]

    def __init__(self, dev: str):
        self.dev = dev
        self.fd = os.open(dev, os.O_RDWR)
        self.inputs = 0
        self.last_report = 0.0
        self.error: Exception | None = None
        self._reader: threading.Thread | None = None
        log.info("opened CM108 HID %s", dev)

    def set_gpio(self, gpio: int, on: bool) -> None:
        os.write(self.fd, cm108_gpio_report(gpio, on))

    def start_reader(self) -> None:
        if self._reader:
            return
        self._reader = threading.Thread(target=self._read_loop, name="cm108-cos", daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        while True:
            try:
                data = os.read(self.fd, 8)
            except OSError as e:
                self.error = e
                log.error("CM108 read failed on %s: %s", self.dev, e)
                return
            if data:
                self.inputs = data[0]
                self.last_report = time.monotonic()


# --------------------------------------------------------------------------- PTT
class PTT:
    keyed = False

    def set(self, on: bool) -> None:
        raise NotImplementedError

    def close(self) -> None:
        try:
            self.set(False)
        except Exception:  # pragma: no cover - best effort on shutdown
            pass


class NullPTT(PTT):
    def set(self, on: bool) -> None:
        self.keyed = on


class SimPTT(PTT):
    def __init__(self):
        self.events: list[tuple[float, bool]] = []

    def set(self, on: bool) -> None:
        if on != self.keyed:
            self.events.append((time.monotonic(), on))
            log.info("SIM PTT %s", "KEYED" if on else "released")
        self.keyed = on


class CM108PTT(PTT):
    def __init__(self, dev: str, gpio: int, invert: bool):
        self.hid = CM108.open(dev)
        self.gpio, self.invert = gpio, invert
        self.set(False)

    def set(self, on: bool) -> None:
        self.hid.set_gpio(self.gpio, on != self.invert)
        self.keyed = on


class SerialPTT(PTT):
    def __init__(self, dev: str, line: str, invert: bool):
        self.port = SerialPort.open(dev)
        self.line, self.invert = line, invert
        self.set(False)

    def set(self, on: bool) -> None:
        level = on != self.invert
        if self.line == "RTS":
            self.port.rts = level
        else:
            self.port.dtr = level
        self.keyed = on


class SerialPort:
    _ports: dict = {}

    @classmethod
    def open(cls, dev: str):
        import serial
        if dev not in cls._ports:
            p = serial.Serial()
            p.port = dev
            p.rts = False
            p.dtr = False
            p.open()
            cls._ports[dev] = p
        return cls._ports[dev]


# --------------------------------------------------------------------------- COS
class COS:
    """Raw carrier-detect source. `active()` returns the instantaneous state."""

    def active(self) -> bool:
        raise NotImplementedError

    def feed_level(self, dbfs: float, now: float) -> None:  # only VOX uses audio level
        pass

    def healthy(self) -> bool:
        return True


class NoCOS(COS):
    def active(self) -> bool:
        return False


class CM108COS(COS):
    def __init__(self, dev: str, mask: int, invert: bool):
        self.hid = CM108.open(dev)
        self.mask, self.invert = mask, invert
        self.hid.start_reader()

    def active(self) -> bool:
        return bool(self.hid.inputs & self.mask) != self.invert

    def healthy(self) -> bool:
        return self.hid.error is None


class SerialCOS(COS):
    def __init__(self, dev: str, line: str, invert: bool):
        self.port = SerialPort.open(dev)
        self.attr = {"CTS": "cts", "DSR": "dsr", "CD": "cd", "RI": "ri"}[line]
        self.invert = invert

    def active(self) -> bool:
        return bool(getattr(self.port, self.attr)) != self.invert


class VoxCOS(COS):
    def __init__(self, threshold_dbfs: float, hang_ms: int):
        self.threshold, self.hang = threshold_dbfs, hang_ms / 1000.0
        self.last_hit = -1e9

    def feed_level(self, dbfs: float, now: float) -> None:
        if dbfs >= self.threshold:
            self.last_hit = now

    def active(self) -> bool:
        return (time.monotonic() - self.last_hit) <= self.hang


class SimCOS(COS):
    """SIM_COS_SCHEDULE="2-5,8.5-10": active during those seconds after start."""

    def __init__(self, schedule: str):
        self.t0 = time.monotonic()
        self.windows = []
        for part in filter(None, (p.strip() for p in schedule.split(","))):
            a, b = part.split("-")
            self.windows.append((float(a), float(b)))

    def active(self) -> bool:
        t = time.monotonic() - self.t0
        return any(a <= t < b for a, b in self.windows)


class Debounced:
    """Require the raw state to be stable for `ms` before reporting a change."""

    def __init__(self, src: COS, ms: int):
        self.src, self.window = src, ms / 1000.0
        self.state = False
        self._cand, self._since = False, 0.0

    def update(self, now: float) -> bool:
        raw = self.src.active()
        if raw != self._cand:
            self._cand, self._since = raw, now
        if self._cand != self.state and now - self._since >= self.window:
            self.state = self._cand
        return self.state


# --------------------------------------------------------------------------- factories
def make_ptt(cfg, card: SoundCard | None) -> PTT:
    if cfg.ptt_type == "cm108":
        return CM108PTT(find_hidraw_for(card, cfg.ptt_device), cfg.ptt_cm108_gpio, cfg.ptt_invert)
    if cfg.ptt_type == "serial":
        if cfg.ptt_device in ("", "auto"):
            raise RuntimeError("PTT_TYPE=serial needs PTT_DEVICE (e.g. /dev/ttyUSB0)")
        return SerialPTT(cfg.ptt_device, cfg.ptt_serial_line, cfg.ptt_invert)
    if cfg.ptt_type == "sim":
        return SimPTT()
    return NullPTT()  # "audio": the interface keys the radio itself when it hears audio; "none"


def make_cos(cfg, card: SoundCard | None) -> COS:
    if cfg.cos_type == "cm108":
        return CM108COS(find_hidraw_for(card, cfg.cos_device), cfg.cos_cm108_mask, cfg.cos_invert)
    if cfg.cos_type == "serial":
        if cfg.cos_device in ("", "auto"):
            raise RuntimeError("COS_TYPE=serial needs COS_DEVICE (e.g. /dev/ttyUSB0)")
        return SerialCOS(cfg.cos_device, cfg.cos_serial_line, cfg.cos_invert)
    if cfg.cos_type == "vox":
        return VoxCOS(cfg.vox_threshold_dbfs, cfg.vox_hang_ms)
    if cfg.cos_type == "sim":
        return SimCOS(cfg.sim_cos_schedule)
    return NoCOS()
