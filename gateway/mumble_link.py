"""Thin wrapper around pymumble: one connection to one mesh node at a time."""
from __future__ import annotations

import html
import logging
import os
import queue
import subprocess
import threading
import time

import numpy as np
import pymumble_py3 as pymumble
from pymumble_py3.constants import (
    PYMUMBLE_CLBK_DISCONNECTED,
    PYMUMBLE_CLBK_SOUNDRECEIVED,
    PYMUMBLE_CONN_STATE_CONNECTED,
    PYMUMBLE_CONN_STATE_FAILED,
)
from pymumble_py3.errors import ConnectionRejectedError

from .nodes import Node

log = logging.getLogger("gateway.mumble")


class _Mumble(pymumble.Mumble):
    """pymumble raises from its thread when a connection is refused; record it instead."""

    def run(self):
        try:
            super().run()
        except ConnectionRejectedError:
            self.connected = PYMUMBLE_CONN_STATE_FAILED
        except Exception as e:  # socket errors during handshake etc.
            log.debug("mumble thread ended: %r", e)
            self.connected = PYMUMBLE_CONN_STATE_FAILED


def ensure_certificate(data_dir: str, name: str) -> tuple[str, str]:
    """Persistent self-signed client cert so the gateway keeps one identity (can be registered)."""
    os.makedirs(data_dir, exist_ok=True)
    cert, key = os.path.join(data_dir, "client-cert.pem"), os.path.join(data_dir, "client-key.pem")
    if not (os.path.exists(cert) and os.path.exists(key)):
        log.info("generating client certificate in %s", data_dir)
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
             "-days", "7300", "-subj", f"/CN={name}"],
            check=True, capture_output=True,
        )
        os.chmod(key, 0o600)
    return cert, key


class MumbleLink:
    def __init__(self, cfg, on_audio):
        self.cfg = cfg
        self.on_audio = on_audio  # (session:int, pcm:bytes, name:str)
        self.m: _Mumble | None = None
        self.node: Node | None = None
        self.connected_at = 0.0
        self.lock = threading.Lock()
        self.ignore = {u.lower() for u in cfg.mumble_ignore_users}
        self.cert, self.key = ensure_certificate(cfg.data_dir, cfg.gateway_name)
        self.tx_seconds = 0.0
        self.comment_lines: list[str] = []
        self._outbox: "queue.Queue[tuple[str | None, bool]]" = queue.Queue(maxsize=50)
        threading.Thread(target=self._sender, name="mumble-text", daemon=True).start()

    # ------------------------------------------------------------------ connection
    def connect(self, node: Node, timeout: float = 15.0) -> bool:
        self.close()
        log.info("connecting to %s as %r", node, self.cfg.gateway_name)
        m = _Mumble(node.host, self.cfg.gateway_name, port=node.port, password=self.cfg.mumble_password,
                    certfile=self.cert, keyfile=self.key, reconnect=False, tokens=self.cfg.mumble_tokens,
                    client_type=1)
        m.set_application_string("radiomesh-radio-gateway")
        m.set_codec_profile("voip")
        m.set_receive_sound(True)
        m.callbacks.set_callback(PYMUMBLE_CLBK_SOUNDRECEIVED, self._sound)
        m.callbacks.set_callback(PYMUMBLE_CLBK_DISCONNECTED, lambda: log.warning("disconnected from %s", node))
        m.daemon = True
        m.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if m.connected == PYMUMBLE_CONN_STATE_CONNECTED:
                break
            if m.connected == PYMUMBLE_CONN_STATE_FAILED or not m.is_alive():
                log.warning("connection to %s refused/failed (check MUMBLE_PASSWORD and name uniqueness)", node)
                return False
            time.sleep(0.05)
        else:
            log.warning("timed out connecting to %s", node)
            self._stop(m)
            return False
        try:
            m.set_bandwidth(self.cfg.mumble_bitrate)
        except Exception:
            pass
        with self.lock:
            self.m, self.node, self.connected_at = m, node, time.monotonic()
        if not self._join_channel():
            self.close()
            return False
        self._set_comment()
        log.info("connected to %s, in channel %r", node, self.cfg.mumble_channel)
        return True

    def _find_channel(self):
        path = [p for p in self.cfg.mumble_channel.strip("/").split("/") if p]
        chans = self.m.channels
        current = chans[0]
        if not path:
            return current
        # a single name: match anywhere in the tree (first hit)
        if len(path) == 1:
            for c in chans.values():
                if c["name"].lower() == path[0].lower():
                    return c
            return None
        for name in path:
            nxt = None
            for c in chans.values():
                if c.get("parent") == current["channel_id"] and c["name"].lower() == name.lower() and c["channel_id"] != 0:
                    nxt = c
                    break
            if nxt is None:
                return None
            current = nxt
        return current

    def _join_channel(self) -> bool:
        ch = self._find_channel()
        if ch is None:
            names = sorted(c["name"] for c in self.m.channels.values())
            log.error("channel %r not found on %s; available: %s", self.cfg.mumble_channel, self.node, names)
            return False
        ch.move_in()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.m.users.myself and self.m.users.myself.get("channel_id") == ch["channel_id"]:
                return True
            time.sleep(0.05)
        log.error("server did not move us into %r (ACL? MUMBLE_TOKENS?)", self.cfg.mumble_channel)
        return False

    def _comment_html(self) -> str:
        head = html.escape(f"{self.cfg.mumble_comment} · {self.cfg.gateway_name}")
        return "<br>".join([head, *self.comment_lines])

    def _set_comment(self) -> None:
        try:
            self.m.users.myself.comment(self._comment_html())
        except Exception as e:
            log.debug("could not set comment: %s", e)

    # ------------------------------------------------------------------ text (never blocks the caller)
    def post(self, text_html: str | None, update_comment: bool = False) -> None:
        try:
            self._outbox.put_nowait((text_html, update_comment))
        except queue.Full:
            log.debug("text outbox full; dropping message")

    def _sender(self) -> None:
        while True:
            text, comment = self._outbox.get()
            if not self.is_connected():
                continue
            m = self.m
            try:
                if text:
                    me = m.users.myself
                    m.channels[me["channel_id"]].send_text_message(text)
                if comment:
                    m.users.myself.comment(self._comment_html())
            except Exception as e:
                log.warning("could not send channel text: %s", e)

    def _stop(self, m) -> None:
        try:
            m.stop()
        except Exception:
            pass

    def close(self) -> None:
        with self.lock:
            m, self.m, self.node = self.m, None, None
        if m:
            self._stop(m)

    def is_connected(self) -> bool:
        m = self.m
        return bool(m and m.is_alive() and m.connected == PYMUMBLE_CONN_STATE_CONNECTED)

    # ------------------------------------------------------------------ audio
    def _sound(self, user, chunk) -> None:
        name = user.get("name", "")
        if name.lower() in self.ignore or name == self.cfg.gateway_name:
            return
        self.on_audio(user["session"], chunk.pcm, name)

    def send(self, pcm: np.ndarray) -> None:
        m = self.m
        if m is None or m.connected != PYMUMBLE_CONN_STATE_CONNECTED or m.sound_output is None:
            return
        m.sound_output.add_sound(pcm.astype("<i2").tobytes())
        self.tx_seconds += pcm.size / 48000

    def flush(self) -> None:
        m = self.m
        if m and m.sound_output:
            m.sound_output.clear_buffer()

    def channel_users(self) -> list[str]:
        m = self.m
        if not self.is_connected():
            return []
        try:
            me = m.users.myself
            return sorted(u["name"] for u in m.users.values()
                          if u.get("channel_id") == me.get("channel_id") and u["session"] != me["session"])
        except Exception:
            return []
