"""The dashboard: a page anyone with the link can read, and controls that need ADMIN_PIN."""
import hmac
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote

from config import cfg
from dhan import DhanError
from icici_candles import RESULTS, YEARS, Desk
from icici_return import FINISH, PATHS, Return
from manual import ManualDesk
from ordertest import OrderDesk
from why import explain

SAVED_RESULTS = {"/api/icici/backtest": RESULTS, "/api/entries/first": "entries-" + RESULTS,
                 "/api/icici/live": "icici-live.json",
                 **{f"/api/{y}/backtest": f"backtest-{y}.jsonl" for y in YEARS},
                 **{f"/api/entries/{y}": f"entries-backtest-{y}.jsonl" for y in YEARS}}
PAGE = Path(__file__).with_name("dashboard.html")
_wrong = []             # (time, address) of recent wrong PINs
_guard = threading.Lock()


def pin_problem(given, who):
    """(status, text) when the PIN is refused, else None. Wrong guesses are limited."""
    pin = os.getenv("ADMIN_PIN", "").strip()
    if not pin:
        return 403, "Set ADMIN_PIN in the settings first"
    with _guard:
        now = time.time()
        _wrong[:] = [w for w in _wrong if now - w[0] < 3600]
        # Per address, so that a stranger's guesses do not lock the owner out at once.
        if sum(a == who and now - t < 300 for t, a in _wrong) >= 5:
            return 429, "Too many wrong PINs. Try again in 5 minutes"
        if len(_wrong) >= 30:
            return 429, "Too many wrong PINs. Try again within an hour"
        if not hmac.compare_digest(str(given).encode(), pin.encode()):
            _wrong.append((now, who))
            return 403, "Wrong PIN"
    return None


def control(worker, req, who=""):
    """Apply one dashboard button. Returns (HTTP status, message)."""
    action = req.get("action")
    no = pin_problem(req.get("pin", ""), who)
    if no:
        return no
    if action == "shadow":
        worker.store.set("mode", "shadow")
        return 200, "New signals are Shadow only. Real positions already open are still managed."
    if action == "real":
        if worker.orders.capital() <= 0:
            return 400, "Set the rupees per trade first: P&L tab, Real"
        if cfg.ORDER_BROKER == "icici" and not worker.icici.ready():
            return 400, "Log in to ICICI first"
        worker.store.set("mode", "real")
        return 200, f"New signals will send real buy orders to {'ICICI' if cfg.ORDER_BROKER == 'icici' else 'Dhan'}"
    if action == "capital":
        amount = req.get("amount")
        if type(amount) is not int or not 1000 <= amount <= cfg.LIVE_MAX_CAPITAL:
            return 400, f"Enter whole rupees from 1,000 to {cfg.LIVE_MAX_CAPITAL / 1e5:g} lakh"
        worker.store.set("capital", amount)
        logging.getLogger("web").info("Rupees per real trade set to %s", amount)
        return 200, f"New real trades use up to Rs {amount} each"
    if action == "kill":
        worker.store.set("paused", True)
        worker.store.set("close_all", True)
        return 200, "Closing every open trade. No new signals until you resume"
    if action == "resume":
        worker.store.set("paused", False)
        return 200, "Signals are on again"
    try:
        if action == "icici_link":
            return 200, worker.icici.login_url()
        if action == "icici_login":
            worker.icici.login(req.get("key", ""))
            return 200, "Logged in to ICICI until midnight"
    except DhanError as exc:
        return 400, str(exc)
    return 400, "Unknown action"


def serve(worker):
    desk, order_desk, manual, back = Desk(), OrderDesk(worker), ManualDesk(worker), Return(worker.icici)
    if desk.breeze.token() and not worker.icici.ready():
        worker.icici.adopt(desk.breeze.token())     # one ICICI login a day serves candles and orders

    threading.Thread(target=manual.watch, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, body, kind="application/json", goto=None, cookie=None):
            self.send_response(code)
            if goto:
                self.send_header("Location", goto)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                return self.reply(200, b'{"ok": true}')
            if self.path.split("?")[0] in PATHS:
                return self.icici_back("")
            if self.path.split("?")[0] == "/":
                self.reply(200, PAGE.read_bytes(), "text/html")
            elif self.path == "/api/state":
                self.reply(200, json.dumps(worker.view(), default=str).encode())
            elif self.path.startswith("/api/why/"):
                code, got = explain(worker, unquote(self.path[9:]).upper())
                self.reply(code, json.dumps(got).encode())
            elif self.path == "/api/ticks":
                self.reply(200, json.dumps(worker.ticks()).encode())
            elif self.path == "/api/pnl":
                self.reply(200, json.dumps(worker.pnl()).encode())
            elif self.path == "/api/backtest":
                done = Path(cfg.DATA_DIR) / "backtest.jsonl"
                self.reply(200, done.read_bytes() if done.exists() else b"", "text/plain")
            elif self.path == "/icici":
                self.reply(200, desk.page().encode(), "text/html")
            elif self.path == "/orders":
                self.reply(200, order_desk.page().encode(), "text/html")
            elif self.path == "/api/icici":
                self.reply(200, json.dumps(desk.status()).encode())
            elif self.path in SAVED_RESULTS:
                done = Path(cfg.DATA_DIR) / SAVED_RESULTS[self.path]
                self.reply(200, done.read_bytes() if done.exists() else b"", "text/plain")
            else:
                self.reply(404, b"{}")

        def icici_back(self, body):
            code, page, goto, asked = back.back(self.path, body, self.headers.get("Cookie"))
            if asked == "/icici":               # the candle page asked for this login
                desk.breeze.adopt(worker.icici.session["token"])
            self.reply(code, page.encode(), "text/html", goto)

        def form(self, size):
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode("utf-8", "replace")).items()}
            no = pin_problem(form.get("pin", ""), self.headers.get("X-Real-IP") or self.client_address[0])
            if self.path.startswith("/orders/"):
                code, page = (no[0], order_desk.page(f'<p class="note">{no[1]}.</p>')) if no else order_desk.post(self.path, form)
                return self.reply(code, page.encode(), "text/html")
            if self.path == FINISH:
                code, page, goto = back.finish(form, no)
                return self.reply(code, page.encode(), "text/html", goto)
            code, page, goto = (no[0], desk.page(no[1] + "."), None) if no else desk.post(self.path, form)
            if self.path == "/icici/session" and code == 200:
                worker.icici.adopt(desk.breeze.token())
            cookie = back.start("/icici") if self.path == "/icici/open" and code == 303 else None
            self.reply(code, page.encode(), "text/html", goto, cookie)

        def do_POST(self):
            size = int(self.headers.get("Content-Length") or 0)
            if size <= 4000 and self.path.split("?")[0] in PATHS:
                return self.icici_back(self.rfile.read(size).decode("utf-8", "replace"))
            if size <= 4000 and self.path in ("/icici/open", "/icici/session", "/orders/check", "/orders/quote",
                                              "/orders/confirm", FINISH):
                return self.form(size)
            if (self.path not in ("/api/control", "/api/manual") or size > 2000
                    or self.headers.get("Content-Type", "").split(";")[0] != "application/json"):
                return self.reply(400, b"{}")
            try:
                req = json.loads(self.rfile.read(size))
                who = self.headers.get("X-Real-IP") or self.client_address[0]
                if self.path == "/api/manual":
                    no = pin_problem(req.get("pin", ""), who)
                    code, got = (no[0], {"message": no[1], "pin": True}) if no else manual.post(req)
                    return self.reply(code, json.dumps(got).encode())
                code, msg = control(worker, req, who)
                cookie = back.start() if req.get("action") == "icici_link" and code == 200 else None
            except (ValueError, AttributeError):
                code, msg, cookie = 400, "Bad request", None
            self.reply(code, json.dumps({"message": msg}).encode(), cookie=cookie)

        def log_message(self, *a):
            pass

    logging.getLogger("web").info("Dashboard on http://%s:%s", cfg.HOST, cfg.PORT)
    ThreadingHTTPServer((cfg.HOST, cfg.PORT), Handler).serve_forever()
