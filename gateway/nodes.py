"""Mesh node discovery and latency ranking.

Candidates come from MUMBLE_NODES (explicit host[:port] list, e.g. NetBird
names/IPs) or, by default, every A/AAAA record behind MUMBLE_HOST. At a site
with its own Technitium server, mumble.radiomesh.me already resolves to the
local node; off-site it resolves to the live public nodes kept in Cloudflare.
Each candidate is probed with the Mumble UDP ping (falls back to TCP connect
time when UDP is filtered) and the fastest one wins.
"""
from __future__ import annotations

import logging
import random
import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

log = logging.getLogger("gateway.nodes")


@dataclass
class Node:
    host: str           # what we connect to (IP or name)
    port: int
    label: str          # what the user configured / DNS name
    rtt_ms: float | None = None
    method: str = ""
    users: int | None = None
    max_users: int | None = None

    def __str__(self) -> str:
        r = f"{self.rtt_ms:.1f} ms/{self.method}" if self.rtt_ms is not None else "unreachable"
        return f"{self.label}->{self.host}:{self.port} ({r})"

    @property
    def key(self) -> tuple[str, int]:
        return (self.host, self.port)


def _split_hostport(s: str, default_port: int) -> tuple[str, int]:
    if s.startswith("["):  # [v6]:port
        host, _, rest = s[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") else default_port
    if s.count(":") == 1:
        h, p = s.split(":")
        return h, int(p)
    return s, default_port


def resolve(name: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        log.warning("DNS lookup for %s failed: %s", name, e)
        return []
    seen, out = set(), []
    for fam, *_ , sa in infos:
        if sa[0] not in seen:
            seen.add(sa[0])
            out.append(sa[0])
    return out


def candidates(cfg) -> list[Node]:
    nodes: list[Node] = []
    specs = cfg.mumble_nodes or [f"{cfg.mumble_host}:{cfg.mumble_port}"]
    for spec in specs:
        host, port = _split_hostport(spec, cfg.mumble_port)
        for ip in resolve(host, port):
            nodes.append(Node(host=ip, port=port, label=host))
    uniq = {n.key: n for n in nodes}
    return list(uniq.values())


def udp_ping(host: str, port: int, timeout: float = 1.0, tries: int = 3) -> tuple[float, int, int] | None:
    """Mumble legacy UDP ping: 12 bytes out, 24 bytes back (version, ident, users, max, bw)."""
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    best = None
    with socket.socket(fam, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        for _ in range(tries):
            ident = random.getrandbits(64)
            t0 = time.perf_counter()
            try:
                s.sendto(struct.pack(">IQ", 0, ident), (host, port))
                while True:
                    data, _ = s.recvfrom(64)
                    if len(data) >= 24 and struct.unpack(">Q", data[4:12])[0] == ident:
                        break
            except OSError:
                continue
            rtt = (time.perf_counter() - t0) * 1000
            users, mx = struct.unpack(">II", data[12:20])
            if best is None or rtt < best[0]:
                best = (rtt, users, mx)
    return best


def tcp_ping(host: str, port: int, timeout: float = 2.0) -> float | None:
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    t0 = time.perf_counter()
    try:
        with socket.socket(fam, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect((host, port))
    except OSError:
        return None
    return (time.perf_counter() - t0) * 1000


def probe(node: Node) -> Node:
    r = udp_ping(node.host, node.port)
    if r:
        node.rtt_ms, node.users, node.max_users = r
        node.method = "udp"
        return node
    t = tcp_ping(node.host, node.port)
    if t is not None:
        node.rtt_ms, node.method = t, "tcp"
    return node


def rank(cfg) -> list[Node]:
    cands = candidates(cfg)
    if not cands:
        return []
    with ThreadPoolExecutor(max_workers=min(16, len(cands))) as ex:
        probed = list(ex.map(probe, cands))
    live = [n for n in probed if n.rtt_ms is not None]
    # A TCP connect() takes one round trip, so both methods measure ~1 RTT and can be compared.
    live.sort(key=lambda n: n.rtt_ms)
    for n in probed:
        log.debug("probe %s", n)
    return live
