"""
Checks that real orders can work at ICICI, on the page /orders. Every button needs ADMIN_PIN.

check()   the proxy, its address, today's login, funds and the order list. It sends no order.
quote()   what a 1-share test would do, for the owner to read and confirm.
begin()   after that confirmation: buy 1 share, place its stop-loss order, move it, cancel it, sell.

The test runs through orders.py in the worker's own loop, exactly like a signal's real orders, and is saved
at every step. It works while the scanner is on Shadow and needs neither CAPITAL_PER_TRADE nor ORDER_BROKER.
"""
import html
import ipaddress
import re
import secrets
from datetime import datetime
from urllib.parse import urlparse

import httpx

import rules
from candles import hhmm
from dhan import DhanError, proxy_url
from orders import snap, tick_for

STOCK = "NHPC"                      # low-priced and heavily traded
MAX_PRICE = 500.0                   # a test never buys a share above this
ROOM_PCT = 1.0                      # the confirmed price may be this far above the last one
STOP_PCT = 3.0
STALE_SEC = 45                      # prices older than this: the scanner is stuck, usually on its Dhan login
CONFIRM_SEC, START_SEC = 90, 90     # to confirm a quote, and for the worker to act on it
SETTLE_LOOKS = 3                    # the stop-loss order must be seen working this often, before and after its move
GIVE_UP_SEC = 180
ADDRESS = "https://api.ipify.org"
NO_ORDER = "20000101N000000000"     # an order number that cannot exist


# ---------------------------------------------------------------- the check
def check(b):
    """[(True / False / None for no verdict, what, detail)]"""
    out = []

    def say(ok, what, detail):
        out.append((ok, what, detail))
        return ok

    keys = say(bool(b.key and b.secret), "ICICI keys", "BREEZE_API_KEY and BREEZE_SECRET_KEY are set" if b.key and b.secret
               else "Set BREEZE_API_KEY and BREEZE_SECRET_KEY in Railway")
    proxy = proxy_url()
    if say(bool(proxy), "ORDER_PROXY", "Set" if proxy else "Not set, so orders would leave from Railway's changing address"):
        _address(b, proxy, say)
    if not keys:
        return out
    if not say(b.ready(), "Today's ICICI login", "Done" if b.ready() else "Not done today. Log in first, then check again"):
        return out
    for what, ask in (("Funds", lambda: f"Rs {b.funds():,.2f} allocated to Equity and free"),
                      ("Order list", lambda: f"ICICI answers, {len(b.orders_today())} orders today"),
                      ("Stock code", lambda: f"{STOCK} is {b.code(STOCK, None)} at ICICI")):
        try:
            say(True, what, ask())
        except DhanError as exc:
            say(False, what, str(exc))
    # ICICI checks the address on order requests only. Cancelling an order that does not exist is one.
    try:
        b.cancel(NO_ORDER)
        answer = "accepted the request"
    except DhanError as exc:
        answer = str(exc)
        if re.search(r"\bip\b", answer, re.I) or exc.uncertain and exc.status == 0:
            say(False, "Order requests", answer)
            return out
    say(None, "Order requests", f"Cancelling an order that does not exist: ICICI said \"{answer}\". It did not object to "
                                "the address, but only the 1-share test proves that orders are accepted")
    return out


def _address(b, proxy, say):
    try:
        r = b.http.request("GET", ADDRESS)
        seen = str(ipaddress.ip_address(r.text.strip())) if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as exc:
        return say(None if isinstance(exc, ValueError) else False, "Address orders leave from",
                   f"Not known: the proxy did not pass the question on ({type(exc).__name__})")
    if not seen:
        return say(None, "Address orders leave from", f"Not known: the proxy answered HTTP {r.status_code}")
    same = seen == urlparse(proxy).hostname
    return say(True if same else None, "Address orders leave from",
               f"{seen}{', the proxy itself' if same else ''}. It must be the Primary IP registered at ICICI")


# ------------------------------------------------------------- the test trade
def problem(w, symbol, now):
    """Why a test cannot start now, or None."""
    if not w.icici.ready():
        return "Log in to ICICI first"
    if w.day != now.date() or now.weekday() >= 5 or w.sessions[-1:] != [now.date()] or not (
            hhmm("09:20") <= now.time() < hhmm("15:10")):
        return "The test runs from 09:20 to 15:10 on a trading day"
    if not w.priced_at or (now - w.priced_at).total_seconds() > STALE_SEC:
        return ("The scanner has no fresh prices from Dhan, so it cannot run a test now. It is probably waiting to log "
                "in to Dhan again. Try again when the error on the dashboard is gone")
    if w.store.get("paused"):
        return "The kill switch is on. Resume signals first"
    if any(t.get("mode") == "test" for t in w.trades):
        return "A test is already running"
    if symbol not in w.stocks or not w.prices.get(symbol):
        return f"{symbol or 'That'} is not a Nifty 500 stock with a price"
    if any(t["symbol"] == symbol for t in w.trades):
        return f"{symbol} has an open trade. Choose another stock"
    if w.prices[symbol] > MAX_PRICE:
        return f"{symbol} costs more than Rs {MAX_PRICE:,.0f}. Choose a cheaper stock"
    return None


def quote(w, symbol, now):
    ltp, tick = w.prices[symbol], w.stocks[symbol]["tick"]
    top = ltp * (1 + ROOM_PCT / 100)
    stop = ltp * (1 - STOP_PCT / 100)
    return {"symbol": symbol, "ltp": ltp, "max": snap(top, tick_for(top, tick), up=False),
            "stop": snap(stop, tick_for(stop, tick), up=False), "at": now.timestamp()}


def begin(w, req, now):
    """In the worker's thread, with fresh prices. The price must still be within what was confirmed."""
    sym = req["symbol"]
    why = problem(w, sym, now)
    if not why and now.timestamp() - req["at"] > START_SEC:
        why = "The scanner was busy for too long"
    if not why:
        limit = w.orders.limit("buy", w.prices[sym], w.stocks[sym]["tick"])
        if limit > req["max"]:
            why = f"The price moved: the buy limit would be {limit}, you confirmed up to {req['max']}"
    if why:
        w.store.set("test_note", f"{now:%d %b %H:%M} Nothing was sent. {why}.")
        return
    ltp, stop = w.prices[sym], quote(w, sym, now)["stop"]
    t = {"symbol": sym, "mode": "test", "opened": now.isoformat(timespec="seconds"), "score": 0.0, "entry": ltp,
         "sl": stop, "stop": stop, "tp1": ltp * 2, "tp2": ltp * 2, "tp3": ltp * 2, "status": "OPEN", "tp1_hit": False,
         "tp2_hit": False, "open_part": 1.0, "realized_r": 0.0, "r": 0.0, "exit": None, "exit_reason": None,
         "closed": None, "ltp": ltp, "live": None, "looks": 0, "moved": False, "stop_ok": None, "steps": []}
    w.store.set("test_note", None)
    w.store.save(t)
    with w.lock:
        w.trades.append(t)
    w.orders.open(t, w.stocks[sym]["sid"], w.stocks[sym]["tick"], w.trades, now, qty=1, name="icici")
    _record(t, now)
    w.store.save(t)


def advance(w, t, now, days=0):
    """One look at the test: move the stop-loss order once it is seen working, then sell. Or sell if it is refused."""
    v, o = t["live"], t["live"]["order"]
    if t["status"] != "CLOSED":
        if o and o["kind"] == "stop" and o["id"]:
            t["looks"] += 1
            if t["looks"] == SETTLE_LOOKS and not t.get("moved"):
                try:
                    t["steps"].append([f"{now:%H:%M:%S}", f"ICICI shows: {w.icici.shown(o['id'])}"])
                except DhanError:
                    pass
                t["moved"], t["stop"] = True, t["stop"] * 1.005     # a trailing stop moves like this
        if t["looks"] >= 2 * SETTLE_LOOKS:
            t["stop_ok"] = True
        elif v["held"] and not o and v["fails"]:
            t["stop_ok"] = False
        late = (now - datetime.fromisoformat(t["opened"])).total_seconds() > GIVE_UP_SEC
        if v["done"] or t["stop_ok"] is not None or late:
            rules.close(t, t["ltp"], "Order test", now)
    w.orders.sync(t, now, days)
    _record(t, now)
    w.store.save(t)


def _record(t, now):
    note = t["live"]["note"]
    if not t["steps"] or t["steps"][-1][1] != note:
        t["steps"].append([f"{now:%H:%M:%S}", note])


def verdict(t):
    v = t["live"]
    if not v:
        return "Starting." if t["status"] != "CLOSED" else "Stopped before anything was sent."
    if not v["done"]:
        return "Running." if t["status"] != "CLOSED" else "Selling the share."
    if not v["bought"]:
        return "No share was bought."
    notes = [n for _at, n in t["steps"]]
    if t["stop_ok"]:
        if any(n.startswith("Stop moved") for n in notes):
            return "It works: the buy, the stop-loss order, moving it, cancelling it and the sell all went through."
        return "The stop-loss order works, but it could not be moved. See the steps."
    if any(n.startswith("Stop-loss filled") for n in notes):
        return "The stop-loss order sold the share. If the price had not fallen to the stop, ICICI ignored the trigger."
    return "The buy and the sell went through, but the stop-loss order was not confirmed. See the steps."


# ------------------------------------------------------------------- the page
PAGE = """<!DOCTYPE html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">__FRESH__
<title>Order check</title><style>:root{color-scheme:light dark}body{font:16px/1.5 system-ui;max-width:40rem;margin:2rem auto;padding:0 1rem}
input{font:inherit;width:100%;box-sizing:border-box;padding:.6rem;margin:.3rem 0 1rem}button{font:inherit;padding:.6rem 1.2rem}
.note{background:#8882;padding:.8rem;border-radius:.4rem}li{margin:.4rem 0}</style><p><a href="/">Scanner</a></p>
<h1>ICICI order check</h1>__TOP__"""
PIN = '<label>ADMIN_PIN<input type="password" name="pin" autocomplete="off" required></label>'


class OrderDesk:
    """The page. A test starts only from a quote that was shown here and confirmed with the PIN."""
    def __init__(self, worker):
        self.w, self.offers = worker, {}

    def page(self, top="", fresh=False):
        w, e = self.w, html.escape
        login = "Logged in to ICICI for today." if w.icici.ready() else \
            'Not logged in to ICICI today. <a href="/icici">Log in</a>, then come back.'
        tests = [t for t in w.store.trades() if t.get("mode") == "test"][:1]
        last = w.store.get("test_note")
        shown = f"<p>{e(last)}</p>" if last else ""
        if w.store.get("test_buy"):
            shown, fresh = "<p><b>Confirmed, but not sent yet. Waiting for the scanner.</b></p>" + shown, True
        if tests:
            t = tests[0]
            shown += (f"<p><b>{e(t['symbol'])}, {e(t['opened'][:16].replace('T', ' '))}. {e(verdict(t))}</b></p><ol>"
                      + "".join(f"<li>{e(at)} {e(note)}</li>" for at, note in t["steps"]) + "</ol>")
            fresh = fresh or t["status"] != "CLOSED" or bool(t["live"] and not t["live"]["done"])
        body = f"""{top}<p class="note">{login}</p>
<h2>1. Check the connection</h2><p>Sends no order.</p><form method="post" action="/orders/check">{PIN}<button>Check</button></form>
<h2>2. Test with 1 share</h2><p>Uses real money. You see the stock, quantity and price before anything is sent.</p>
<form method="post" action="/orders/quote"><label>Stock<input name="symbol" value="{STOCK}" autocomplete="off" required></label>{PIN}
<button>Show the order</button></form><h2>Last test</h2>{shown or "<p>None yet.</p>"}"""
        return PAGE.replace("__FRESH__", '<meta http-equiv="refresh" content="5;url=/orders">' if fresh else "").replace(
            "__TOP__", body)

    def post(self, path, form):
        """After the PIN check. Returns (HTTP status, page)."""
        w, now, e = self.w, self.w.clock(), html.escape
        if path == "/orders/check":
            mark = {True: "OK", False: "PROBLEM", None: "NOTE"}
            rows = "".join(f"<li><b>{mark[ok]}</b> {e(what)}: {e(text)}.</li>" for ok, what, text in check(w.icici))
            return 200, self.page(f'<div class="note"><b>No order was sent.</b><ul>{rows}</ul></div>')
        if path == "/orders/quote":
            sym = form.get("symbol", "").strip().upper()
            why = problem(w, sym, now)
            if why:
                return 400, self.page(f'<p class="note">{e(why)}.</p>')
            q, key = quote(w, sym, now), secrets.token_urlsafe(16)
            self.offers = {key: q}              # only the latest one can be confirmed
            return 200, PAGE.replace("__FRESH__", "").replace("__TOP__", f"""<h2>Confirm a real order</h2><ul>
<li>Stock: <b>{e(sym)}</b> on NSE, last price Rs {q['ltp']:,.2f}</li><li>Quantity: <b>1 share</b></li>
<li>Buy price: <b>at most Rs {q['max']:,.2f}</b></li></ul>
<p>After the buy, a stop-loss order at Rs {q['stop']:,.2f} is placed, moved up a little and cancelled, then the share is sold near the market price.
It takes about a minute. ICICI's brokerage and charges come on top.</p>
<form method="post" action="/orders/confirm"><input type="hidden" name="offer" value="{key}">{PIN}
<button>Send the real order</button></form><p><a href="/orders">Cancel</a></p>""")
        q = self.offers.pop(form.get("offer", ""), None)
        if not q or now.timestamp() - q["at"] > CONFIRM_SEC:
            return 400, self.page('<p class="note">That quote is too old. Nothing was sent. Ask for a new one.</p>')
        why = problem(w, q["symbol"], now)
        if why:
            return 400, self.page(f'<p class="note">Nothing was sent. {e(why)}.</p>')
        w.store.set("test_buy", {"symbol": q["symbol"], "max": q["max"], "at": now.timestamp()})
        w.next_poll = 0.0
        return 200, self.page('<p class="note">Confirmed. This page follows the test.</p>', fresh=True)
