"""Tiny local web server for the HUD: serves the page, streams events (SSE), accepts typed commands.

Only listens on 127.0.0.1. Requests must carry the per-run token baked into the page and a localhost
Host header, so other websites you visit can't read the HUD or send Jarvis commands.
"""
from __future__ import annotations

import json
import queue
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .bus import bus

STATIC = Path(__file__).parent / "static"
TOKEN_FILE = Path(__file__).resolve().parents[2] / "data" / "hud_token"


def _token() -> str:
    """Kept between runs (readable only by you) so an open dashboard tab reconnects after a restart."""
    try:
        t = TOKEN_FILE.read_text().strip()
        if len(t) >= 32:
            return t
    except FileNotFoundError:
        pass
    TOKEN_FILE.parent.mkdir(exist_ok=True)
    t = secrets.token_urlsafe(24)
    TOKEN_FILE.touch(mode=0o600)
    TOKEN_FILE.write_text(t)
    return t


TOKEN = _token()
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json",
         ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


class Handler(BaseHTTPRequestHandler):
    server_version = "JarvisHUD"

    def log_message(self, *args):  # keep the terminal clean
        pass

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _token_ok(self, given: str) -> bool:
        return secrets.compare_digest(given or "", TOKEN)

    def _send(self, code: int, body: bytes = b"", ctype: str = "text/plain; charset=utf-8") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, b"forbidden")
        path = self.path.split("?")[0]
        if path == "/events":
            return self._events()
        if path.startswith("/visual-file/"):
            return self._visual_file(path.rsplit("/", 1)[1])
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        file = (STATIC / name).resolve()
        if STATIC.resolve() not in file.parents or not file.is_file():
            return self._send(404, b"not found")
        body = file.read_bytes()
        if file.name == "index.html":
            body = body.replace(b"{{TOKEN}}", TOKEN.encode())
        self._send(200, body, TYPES.get(file.suffix, "application/octet-stream"))

    def _visual_file(self, vid: str):
        """An image Jarvis put on the HUD stage (hud/visuals.py registers it). Needs the token,
        because <img> can't send headers it comes as ?token=."""
        from . import visuals
        query = dict(p.split("=", 1) for p in self.path.partition("?")[2].split("&") if "=" in p)
        if not self._token_ok(query.get("token", "")):
            return self._send(403, b"forbidden")
        file = visuals.FILES.get(vid)
        if not file or not file.is_file():
            return self._send(404, b"not found")
        self._send(200, file.read_bytes(), visuals.IMAGE_TYPES.get(file.suffix.lower(), "application/octet-stream"))

    def _events(self):
        query = dict(p.split("=", 1) for p in self.path.partition("?")[2].split("&") if "=" in p)
        if not self._token_ok(query.get("token", "")):
            return self._send(403, b"forbidden")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        q = bus.subscribe()
        try:
            while True:
                try:
                    ev = q.get(timeout=15)
                    data = json.dumps(ev, default=str)
                    self.wfile.write(f"data: {data}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            bus.unsubscribe(q)

    def do_POST(self):
        if not self._host_ok() or not self._token_ok(self.headers.get("X-Jarvis-Token", "")):
            return self._send(403, b"forbidden")
        if self.path not in ("/api/command", "/api/approve", "/api/screen-stop", "/api/emg"):
            return self._send(404, b"not found")
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 10_000)
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._send(400, b"bad request")
        if self.path == "/api/screen-stop":
            bus.request_screen_stop()
            return self._send(204)
        if self.path == "/api/emg":  # keys on the live EMG panel (hud/emg_live.py)
            from . import emg_live
            ok = emg_live.command(str(body.get("c", ""))[:20], str(body.get("arg", ""))[:10])
            return self._send(204 if ok else 409)
        if self.path == "/api/approve":
            ok = bus.answer(str(body.get("id", "")), body.get("ok") is True)
            return self._send(204 if ok else 409)
        text = str(body.get("text", "")).strip()
        if text:
            bus.commands.put(text)
        self._send(204)


def start(port: int = 8765) -> str:
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="hud-server", daemon=True).start()
    return f"http://localhost:{srv.server_address[1]}/"
