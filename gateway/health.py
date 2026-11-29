"""Tiny JSON status endpoint used by the Docker healthcheck and `gateway status`."""
from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("gateway.health")


def serve(bind: str, status_fn) -> ThreadingHTTPServer | None:
    if not bind or bind.lower() == "off":
        return None
    host, _, port = bind.rpartition(":")

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            st = status_fn()
            body = json.dumps(st, indent=2).encode()
            code = 200 if st.get("healthy") or self.path.startswith("/status") else 503
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer((host or "127.0.0.1", int(port)), H)
    threading.Thread(target=srv.serve_forever, name="health", daemon=True).start()
    log.info("status endpoint on http://%s/health", bind)
    return srv
