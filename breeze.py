"""
ICICI Direct's Breeze API: the daily login and orders. Market data stays with Dhan.

ICICI has no unattended login. Each trading day you sign in on ICICI's page with
an OTP. ICICI returns to the scanner with a session key (icici_return.py), or you
paste it into the dashboard. It lasts until midnight, or 24 hours when that is sooner.

ICICI accepts orders only from the static IP registered for the API key, so every
request here goes through ORDER_PROXY when it is set. It allows 100 calls a minute
and 5,000 a day, so all working orders are read together, in one order-list call.
"""
import base64
import csv
import hashlib
import io
import json
import logging
import os
import re
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlparse

import httpx

from candles import now_ist
from config import cfg
from dhan import DhanError, order_client

log = logging.getLogger("breeze")
API = "https://api.icicidirect.com/breezeapi/api/v1/"
LOGIN = "https://api.icicidirect.com/apiuser/login?api_key="
MASTER_URL = "https://directlink.icicidirect.com/MotherAppMaster/SecurityMaster.zip"
WORKING_AGE, RESTING_AGE = 3, 15        # seconds an order list is reused: just after an order, and otherwise
STATUS = {"executed": "TRADED", "cancelled": "CANCELLED", "rejected": "REJECTED", "expired": "EXPIRED",
          "partially executed and cancelled": "CANCELLED", "partially executed and expired": "EXPIRED",
          "partially executed": "PART_TRADED"}


class BreezeError(DhanError):
    is_auth = False         # never a reason to log in to Dhan again


def number(v):
    try:
        return float(str(v or 0).replace(",", ""))
    except ValueError:
        return 0.0


def remark(ref):
    """ICICI allows only letters and digits in an order's remark."""
    return re.sub(r"[^A-Za-z0-9]", "", ref)


def session_key(pasted):
    """The key alone, or the whole address ICICI sent the browser to. None when it is neither."""
    pasted = str(pasted).strip()
    if "apisession=" in pasted.lower():
        query = {k.lower(): v for k, v in parse_qs(urlparse(pasted).query).items()}
        pasted = query.get("apisession", [""])[0]
    return pasted if re.fullmatch(r"[A-Za-z0-9]{4,64}", pasted) else None


def account(session):
    """The ICICI user a session belongs to: its token is the user and a key, in base64."""
    try:
        user, colon, _ = base64.b64decode(session["token"], validate=True).decode("ascii").partition(":")
    except (TypeError, KeyError, ValueError):
        return None
    return user if colon and user else None


class Breeze:
    name = "ICICI"

    def __init__(self, http=None, clock=now_ist, sleep=time.sleep):
        self.key = os.getenv("BREEZE_API_KEY", "").strip()
        self.secret = os.getenv("BREEZE_SECRET_KEY", "").strip()
        self.http = http or order_client() or httpx.Client(timeout=20)
        self.clock, self.sleep = clock, sleep
        self.file = Path(cfg.DATA_DIR) / "icici_session.json"
        self.codes_file = Path(cfg.DATA_DIR) / "icici_codes.json"
        self.session, self.codes, self.codes_day = self._saved(), {}, None
        self._list, self._listed_at, self._busy_until, self._failed = None, 0.0, 0.0, (0.0, None)
        self._ours = set()
        self.probed = None                  # (session token, worked, why, when) of the last connection check

    # ---------------------------------------------------------------- login
    def ready(self):
        return bool(self.key and self.secret and self.session
                    and self.session["day"] == self.clock().date().isoformat())

    def login_url(self):
        if not (self.key and self.secret):
            raise BreezeError("Set BREEZE_API_KEY and BREEZE_SECRET_KEY in the settings first", status=400)
        return LOGIN + quote_plus(self.key)

    def login(self, pasted, same_account=False):
        """
        Exchange the day's session key (or the whole address it came in) for a session.
        `same_account` refuses any ICICI user but the one of the last login.
        """
        self.login_url()
        key = session_key(pasted)
        if not key:
            raise BreezeError("That does not look like a session key", status=400)
        d = self._request("GET", "customerdetails", {"SessionToken": key, "AppKey": self.key}, signed=False)
        token = d.get("session_token") if isinstance(d, dict) else None
        if not token:
            raise BreezeError("ICICI gave no session for this key", status=400)
        known = account(self.session)
        if same_account and known and account({"token": token}) != known:
            raise BreezeError("This login belongs to another ICICI account", "account", 400)
        self.adopt(token)
        try:
            self.load_codes()
        except BreezeError as exc:              # logged in all the same; code() asks again before an order
            log.warning("%s", exc)

    def adopt(self, token):
        """Use a session that was opened today, here or on the page /icici."""
        self.session = {"day": self.clock().date().isoformat(), "key": self.key, "token": token}
        self._forget()
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.touch(mode=0o600)
        self.file.write_text(json.dumps(self.session))

    def probe(self):
        """Ask ICICI for the funds, to know that today's login still works. The amount is not kept."""
        if not self.ready():
            self.probed = None
            return
        token = self.session["token"]
        try:
            self.funds()
            ok, why = True, ""
        except DhanError as exc:
            # The dashboard is public, so it gets a plain reason and not ICICI's own words.
            ok, why = False, "ICICI is not answering" if exc.code == "network" else "ICICI refused the request"
            log.warning("ICICI connection check failed: %s", exc)
        self.probed = (token, ok, why, self.clock())

    def link(self):
        """{"state": off, checking, ok or bad, "why", "at"} for the dashboard."""
        if not self.ready():
            return {"state": "off", "why": "", "at": None}
        p = self.probed
        if not p or p[0] != self.session["token"]:
            return {"state": "checking", "why": "", "at": None}
        return {"state": "ok" if p[1] else "bad", "why": p[2], "at": p[3].isoformat(timespec="seconds")}

    def watch(self):
        """Check at once after a login, then every 5 minutes, or every minute while it fails."""
        while True:
            try:
                link = self.link()
                age = (self.clock() - self.probed[3]).total_seconds() if self.probed else 0
                if link["state"] == "checking" or age >= {"ok": 300, "bad": 60}.get(link["state"], 1e9):
                    self.probe()
            except Exception:
                log.exception("ICICI connection check stopped")
                self.sleep(60)
            self.sleep(3)

    def _saved(self):
        try:
            d = json.loads(self.file.read_text())
            return d if d["key"] == self.key and d["token"] and d["day"] else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    # ----------------------------------------------------------------- http
    def _request(self, method, path, body, signed=True):
        text = json.dumps(body, separators=(",", ":"))
        headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
        if signed:
            if not self.ready():
                raise BreezeError("Log in to ICICI first", status=401)
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            headers |= {"X-Checksum": "token " + hashlib.sha256((stamp + text + self.secret).encode()).hexdigest(),
                        "X-Timestamp": stamp, "X-AppKey": self.key, "X-SessionToken": self.session["token"]}
        try:
            r = self.http.request(method, API + path, content=text, headers=headers)
        except httpx.HTTPError as exc:
            raise BreezeError(f"ICICI did not answer ({type(exc).__name__})", "network") from None
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            # Below 400 this is a page instead of an answer: the request may have been carried out.
            raise BreezeError(f"ICICI answered HTTP {r.status_code}", status=r.status_code if r.status_code >= 400 else 0)
        code, why = int(number(data.get("Status"))) or r.status_code, data.get("Error")
        if why or code >= 300 or r.status_code >= 300:
            why = str(why or f"ICICI answered {code}")
            if re.search(r"\bip\b", why, re.I):
                code = 403                      # refused at the door, never an order
            raise BreezeError(why, status=code if code >= 400 else 500)
        return data.get("Success")

    # ---------------------------------------------------------- stock codes
    def load_codes(self):
        """{NSE symbol: ICICI's own short code}, refreshed daily; the last good copy is kept."""
        try:
            r = httpx.get(MASTER_URL, timeout=60, follow_redirects=True).raise_for_status()
            codes = self.parse_master(r.content)
            self.codes_file.parent.mkdir(parents=True, exist_ok=True)
            self.codes_file.write_text(json.dumps(codes))
        except (httpx.HTTPError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            log.warning("ICICI stock codes not downloaded: %s", type(exc).__name__)
            try:
                codes = json.loads(self.codes_file.read_text())
            except (OSError, ValueError):
                raise BreezeError("ICICI's stock code list is not available", status=400) from None
        self.codes, self.codes_day = codes, self.clock().date()

    @staticmethod
    def parse_master(blob):
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            name = next((n for n in z.namelist() if re.search(r"(^|/)NSE\w*\.txt$", n, re.I)), None)
            if not name:
                raise ValueError("no NSE file")
            text = z.read(name).decode("utf-8", "replace")
        rows = csv.reader(io.StringIO(text), skipinitialspace=True)
        head = [h.strip(' "').lower() for h in next(rows)]
        short, symbol, series = head.index("shortname"), head.index("exchangecode"), head.index("series")
        out = {}
        for row in rows:
            if len(row) <= max(short, symbol, series):
                continue
            s, code, kind = (row[i].strip(' "').upper() for i in (symbol, short, series))
            if s and code and (kind == "EQ" or (kind in ("BE", "BZ", "RR", "IV") and s not in out)):
                out[s] = code
        if len(out) < 1000:
            raise ValueError(f"only {len(out)} stocks")
        return out

    def code(self, symbol, _sid):
        if self.codes_day != self.clock().date():
            self.load_codes()
        if symbol not in self.codes:
            raise BreezeError(f"ICICI has no code for {symbol}", status=400)
        return self.codes[symbol]

    # --------------------------------------------------------------- orders
    # Placing is never retried here: orders.py first looks up what happened.
    # A stop-loss order is a limit order with a trigger in "stoploss". Its documented order type "stoploss" was
    # refused for shares on 29 Dec 2026: "Invalid Market/Limit indicator".
    def place(self, code, side, qty, _kind, price, trigger, ref, product="cash"):
        self._forget()
        d = self._request("POST", "order", {
            "stock_code": code, "exchange_code": "NSE", "product": product, "action": side.lower(),
            "order_type": "limit", "quantity": str(int(qty)),
            "price": f"{price:.2f}", "validity": "day", "stoploss": f"{trigger:.2f}" if trigger else "",
            "disclosed_quantity": "0", "expiry_date": "", "right": "", "strike_price": "",
            "user_remark": remark(ref)})
        oid = str((d or {}).get("order_id") or "") if isinstance(d, dict) else ""
        self._ours.add(oid)
        return oid

    def modify_stop(self, oid, qty, price, trigger):
        self._forget()
        try:
            self._request("PUT", "order", {
                "order_id": oid, "exchange_code": "NSE", "order_type": "limit", "stoploss": f"{trigger:.2f}",
                "quantity": str(int(qty)), "price": f"{price:.2f}", "validity": "day", "disclosed_quantity": "0"})
        except BreezeError as exc:
            if exc.status == 0:
                raise
            raise BreezeError(str(exc), status=400) from None       # ICICI's answer was no

    def cancel(self, oid):
        self._forget()
        self._request("DELETE", "order", {"exchange_code": "NSE", "order_id": oid})

    def order(self, oid):
        row = next((r for r in self._orders() if str(r.get("order_id")) == oid), None)
        if row is None:         # an earlier day's order is not in today's list
            rows = self._request("GET", "order", {"exchange_code": "NSE", "order_id": oid})
            row = rows[0] if isinstance(rows, list) and rows else None
        if row is None:
            raise BreezeError(f"ICICI does not show order {oid}", status=0)
        return self._plain(row)

    def find(self, o):
        """The order that was sent without an answer, or {}. ICICI may not echo the remark back."""
        self._list = None
        rows = [r for r in self._orders() if str(r.get("order_id")) not in self._ours]
        row = next((r for r in rows if r.get("user_remark") == remark(o["ref"])), None)
        row = row or next((r for r in rows if not r.get("user_remark") and self._same(r, o)), None)
        if row is None:
            return {}
        self._ours.add(str(row["order_id"]))
        return self._plain(row)

    def _same(self, r, o):
        if (str(r.get("stock_code")).upper() != o["code"] or number(r.get("quantity")) != o["qty"]
                or str(r.get("action")).lower() != ("buy" if o["kind"] == "buy" else "sell")
                or abs(number(r.get("price")) - o["price"]) > 0.001):
            return False
        try:
            at = datetime.strptime(str(r.get("order_datetime")), "%d-%b-%Y %H:%M")
        except ValueError:
            return True
        return at.timestamp() >= o["at"] - 60      # ICICI gives the time to the minute

    def funds(self):
        """Only money allocated to Equity at ICICI can buy shares."""
        d = self._request("GET", "funds", {}) or {}
        return number(d.get("allocated_equity")) - number(d.get("block_by_trade_equity"))

    def shown(self, oid):
        """How ICICI itself lists an order, to see whether it understood the trigger."""
        r = next((r for r in self._orders() if str(r.get("order_id")) == oid), {})
        return ", ".join(f"{k} {r[k]}" for k in ("action", "order_type", "price", "stoploss", "SLTP_price", "status")
                         if r.get(k) not in (None, "")) or "nothing"

    # -------------------------------------------------------- reading orders
    def orders_today(self):
        self._list = None
        return self._orders()

    def _forget(self):
        """An order is about to change, so look closely for the next minute."""
        self._list, self._busy_until = None, time.monotonic() + 60

    def _orders(self):
        now = time.monotonic()
        if self._list is not None and now - self._listed_at < (WORKING_AGE if now < self._busy_until else RESTING_AGE):
            return self._list
        if self._failed[1] and now - self._failed[0] < 5:
            raise self._failed[1]               # do not spend the call limit on repeats
        day = self.clock().date().isoformat()
        try:
            rows = self._request("GET", "order", {"exchange_code": "NSE", "from_date": f"{day}T00:00:00.000Z",
                                                  "to_date": f"{day}T23:59:59.000Z"}) or []
        except BreezeError as exc:
            if not re.search(r"no (data|record|order)", str(exc), re.I):
                self._failed = (now, exc)
                raise
            rows = []
        self._list, self._listed_at, self._failed = rows, now, (0.0, None)
        return rows

    def _plain(self, r):
        """ICICI's order in the form orders.py reads."""
        text = " ".join(str(r.get("status") or "").lower().split())
        qty, filled, avg = int(number(r.get("quantity"))), 0, number(r.get("average_price"))
        if text == "executed":
            filled = qty
        elif text.startswith("partially"):
            left = int(max(number(r.get("pending_quantity")), number(r.get("cancelled_quantity"))))
            filled = qty - left
            if not 0 < filled < qty:            # the list does not say, so add up the trades
                rows = self._request("GET", "trades", {"exchange_code": "NSE", "order_id": str(r["order_id"])}) or []
                filled = int(sum(number(x.get("executed_quantity")) for x in rows))
                if not filled:
                    raise BreezeError("ICICI does not say how many shares were filled", status=0)
                avg = sum(number(x.get("executed_quantity")) * number(x.get("execution_price")) for x in rows) / filled
        return {"orderId": str(r.get("order_id") or ""), "orderStatus": STATUS.get(text, "PENDING"),
                "filledQty": filled, "averageTradedPrice": avg}
