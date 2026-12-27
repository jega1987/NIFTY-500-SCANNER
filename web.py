"""The dashboard: one page, its data, and the PIN-protected controls."""
import base64
import hmac
import json
import logging
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from config import cfg

PAGE = Path(__file__).with_name("dashboard.html")
_wrong = []


def control(worker, req):
    """Apply one dashboard button. Returns (HTTP status, message)."""
    action = req.get("action")
    if action == "shadow":                      # always allowed, never needs the PIN
        worker.store.set("mode", "shadow")
        return 200, "New signals are Shadow only. Real positions already open are still managed."
    pin = os.getenv("ADMIN_PIN", "").strip()
    if not pin:
        return 403, "Set ADMIN_PIN in the settings first"
    _wrong[:] = [w for w in _wrong if time.time() - w < 300]
    if len(_wrong) >= 5:
        return 429, "Too many wrong PINs. Try again in 5 minutes"
    if not hmac.compare_digest(str(req.get("pin", "")).encode(), pin.encode()):
        _wrong.append(time.time())
        return 403, "Wrong PIN"
    if action == "real":
        if cfg.CAPITAL_PER_TRADE <= 0:
            return 400, "Set CAPITAL_PER_TRADE in the settings first"
        worker.store.set("mode", "real")
        return 200, "New signals will send real buy orders to Dhan"
    if action == "kill":
        worker.store.set("paused", True)
        worker.store.set("close_all", True)
        return 200, "Closing every open trade. No new signals until you resume"
    if action == "resume":
        worker.store.set("paused", False)
        return 200, "Signals are on again"
    return 400, "Unknown action"


def refused(header):
    """(status, text) when this visitor may not see the page, else None."""
    want = os.getenv("DASHBOARD_PASSWORD", "").strip()
    if not want:
        if cfg.HOST in ("127.0.0.1", "localhost"):
            return None
        return 503, "Set DASHBOARD_PASSWORD to open the dashboard"
    try:
        kind, _, code = (header or "").partition(" ")
        given = base64.b64decode(code).partition(b":")[2] if kind.lower() == "basic" else b""
    except ValueError:
        given = b""
    return None if hmac.compare_digest(given, want.encode()) else (401, "Password needed")


def serve(worker):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, body, kind="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def blocked(self):
            no = refused(self.headers.get("Authorization"))
            if no:
                body = no[1].encode()
                self.send_response(no[0])
                if no[0] == 401:
                    self.send_header("WWW-Authenticate", 'Basic realm="Scanner", charset="UTF-8"')
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            return bool(no)

        def do_GET(self):
            if self.path == "/health":
                return self.reply(200, b'{"ok": true}')
            if self.blocked():
                return
            if self.path == "/":
                self.reply(200, PAGE.read_bytes(), "text/html")
            elif self.path == "/api/state":
                self.reply(200, json.dumps(worker.view(), default=str).encode())
            else:
                self.reply(404, b"{}")

        def do_POST(self):
            if self.blocked():
                return
            size = int(self.headers.get("Content-Length") or 0)
            if (self.path != "/api/control" or size > 1000
                    or self.headers.get("Content-Type", "").split(";")[0] != "application/json"):
                return self.reply(400, b"{}")
            try:
                req = json.loads(self.rfile.read(size))
                code, msg = control(worker, req)
            except (ValueError, AttributeError):
                code, msg = 400, "Bad request"
            self.reply(code, json.dumps({"message": msg}).encode())

        def log_message(self, *a):
            pass

    logging.getLogger("web").info("Dashboard on http://%s:%s", cfg.HOST, cfg.PORT)
    ThreadingHTTPServer((cfg.HOST, cfg.PORT), Handler).serve_forever()
