"""
DhanHQ v2: login, candles, prices, orders. Adapted from the F&O scanner's dhan_data.py.

Login, in order: DHAN_ACCESS_TOKEN if it still works, the token saved in
data/token.json, then a new one from DHAN_CLIENT_ID + DHAN_PIN + DHAN_TOTP_SECRET.
Tokens last up to 24 hours, so only PIN + TOTP runs unattended from day to day.

A new login cancels the account's previous token. When another bot uses the same
account, set TOKEN_SHARE_URL and TOKEN_SHARE_SECRET: the token then comes only
from that bot, and this scanner never logs in itself.

Dhan accepts order requests only from a static IP registered with it. When this
machine does not have one, set ORDER_PROXY to a proxy that does; candles and
prices never use it.
"""
import csv
import io
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pandas as pd

from candles import COLS, session_only
from config import cfg

log = logging.getLogger("dhan")
# The login URL carries the PIN and code, so request logging stays off.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

API, AUTH = "https://api.dhan.co/v2", "https://auth.dhan.co"
MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
AUTH_CODES = {"DH-901", "807", "808", "809", "810"}
RATE_CODES = {"DH-904", "805"}
IST = timedelta(hours=5, minutes=30)


class DhanError(RuntimeError):
    def __init__(self, message, code="", status=0):
        super().__init__(message)
        self.code, self.status = str(code), status

    @property
    def is_auth(self):
        # A token cancelled by a login elsewhere answers "Invalid Token", under other codes too.
        return self.code in AUTH_CODES or self.status == 401 or "invalid token" in str(self).lower()

    @property
    def uncertain(self):
        """The request may have been carried out: no answer, or a server error."""
        return self.status == 0 or self.status >= 500


def proxy_url():
    p = os.getenv("ORDER_PROXY", "").strip()
    return p if not p or "://" in p else "http://" + p


class NoWay:
    """In place of a client when ORDER_PROXY cannot be used: every order request fails, the scanner runs on."""
    def request(self, *_a, **_kw):
        raise httpx.ProxyError("ORDER_PROXY cannot be used")


def order_client():
    """The client for order requests: through ORDER_PROXY, or None when it is not set."""
    proxy = proxy_url()
    if not proxy:
        return None
    try:
        return httpx.Client(timeout=20, proxy=proxy)
    except Exception as exc:                # never shown: the address holds a password
        log.error("ORDER_PROXY cannot be used (%s). It must look like http://user:password@address:port",
                  type(exc).__name__)
        return NoWay()


def norm(name):
    return re.sub(r"[^A-Z0-9]", "", (name or "").upper().replace("&", "AND"))


class Dhan:
    name = "Dhan"

    def __init__(self, http=None, sleep=time.sleep):
        self.client_id = os.getenv("DHAN_CLIENT_ID", "").strip()
        self.http = http or httpx.Client(timeout=20)
        self.order_http = order_client() or self.http
        self.sleep = sleep
        self.token = ""
        self.token_file = Path(cfg.DATA_DIR) / "token.json"
        self._next, self._gate = {}, threading.Lock()
        self.throttled = 0                  # how often Dhan said "too many requests"

    # ---------------------------------------------------------------- login
    def login(self):
        if not self.client_id:
            raise DhanError("DHAN_CLIENT_ID is not set")
        if self.shares():
            return self._borrow()
        for token in (os.getenv("DHAN_ACCESS_TOKEN", "").strip(), self._saved()):
            if token and self._works(token):
                return
        pin, secret = os.getenv("DHAN_PIN", "").strip(), os.getenv("DHAN_TOTP_SECRET", "").strip()
        if not (pin and secret):
            raise DhanError("No working Dhan token. Set DHAN_PIN and DHAN_TOTP_SECRET, or a fresh "
                            "DHAN_ACCESS_TOKEN")
        import pyotp
        totp = pyotp.TOTP(secret.replace(" ", ""))
        # A code used in the first or last seconds of its 30 is refused when the clocks differ slightly.
        # The daily login starts at 08:45:00 exactly, when a new code has just begun.
        at = time.time() % 30
        if not 4 <= at <= 26:
            self.sleep((4 - at) % 30)
        try:
            r = self.http.post(f"{AUTH}/app/generateAccessToken",
                               params={"dhanClientId": self.client_id, "pin": pin, "totp": totp.now()})
            body = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise DhanError(f"Dhan login did not answer ({type(exc).__name__})") from None
        token = body.get("accessToken") if isinstance(body, dict) else None
        if not token:
            why = (body.get("message") or body.get("errorMessage")) if isinstance(body, dict) else ""
            # "Token can be generated once every 2 minutes": another bot has just logged in. Nothing is wrong
            # with the PIN or the code, so this may be tried again soon.
            soon = "every 2 minutes" in str(why).lower()
            raise DhanError(f"Dhan login failed: {why or r.status_code}", "soon" if soon else "login")
        if not self._works(token):
            raise DhanError("Dhan rejected the new token", "login")
        self._save(token)

    @staticmethod
    def shares():
        """Both settings are needed, so that a half-finished set-up does not stop the scanner."""
        return all(os.getenv(k, "").strip() for k in ("TOKEN_SHARE_URL", "TOKEN_SHARE_SECRET"))

    def _borrow(self):
        """Use the token of the bot that owns the login; ask it to check its token if Dhan rejects it."""
        url = os.getenv("TOKEN_SHARE_URL").strip()
        why = "Dhan rejected its token"
        for fresh in ({}, {"fresh": "1"}):
            try:
                r = self.http.get(url, params=fresh, timeout=60, headers={
                    "X-Token-Secret": os.getenv("TOKEN_SHARE_SECRET", "").strip()})
                body = r.json()
            except (httpx.HTTPError, ValueError) as exc:
                why = type(exc).__name__
                continue
            token = body.get("token") if isinstance(body, dict) else None
            if not token:
                why = f"HTTP {r.status_code}"
            elif str(body.get("client_id")) != self.client_id:
                raise DhanError("The shared Dhan token belongs to another client ID", "share")
            elif self._works(token):
                return self._save(token)
        raise DhanError(f"No Dhan token from the bot that shares it ({why})", "share")

    def _save(self, token):
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.touch(mode=0o600)
        self.token_file.write_text(json.dumps({"client": self.client_id, "token": token}))

    def _saved(self):
        try:
            d = json.loads(self.token_file.read_text())
            return d["token"] if d.get("client") == self.client_id else None
        except (OSError, ValueError, KeyError):
            return None

    def _works(self, token):
        self.token = token
        try:
            self.profile = self.call("GET", "/profile", lane="other", retries=2) or {}
            return True
        except DhanError as exc:
            if exc.is_auth or 400 <= exc.status < 500:
                return False
            raise

    # ----------------------------------------------------------------- http
    def call(self, method, path, body=None, lane="data", retries=4):
        gap = {"data": 1 / cfg.DATA_CALLS_PER_SEC, "quote": 1.05, "order": 0.12, "other": 0.06}[lane]
        client = self.order_http if lane == "order" else self.http
        last = None
        for attempt in range(retries):
            with self._gate:                    # each request takes the next free slot of its lane
                now = time.monotonic()
                at = max(now, self._next.get(lane, 0))
                self._next[lane] = at + gap
            if at > now:
                self.sleep(at - now)
            try:
                r = client.request(method, API + path, json=body, headers={
                    "access-token": self.token, "client-id": self.client_id,
                    "Accept": "application/json"})
            except httpx.HTTPError as exc:
                last = DhanError(f"Dhan did not answer ({type(exc).__name__})", "network")
            else:
                try:
                    data = r.json() if r.content else {}
                except ValueError:
                    data = None
                failed = isinstance(data, dict) and str(data.get("status", "")).lower() in ("failure", "failed")
                if r.status_code < 300 and data is not None and not failed:
                    return data
                code, msg = self._why(data, r)
                last = DhanError(msg, code, r.status_code)
                busy = code in RATE_CODES or r.status_code == 429
                if not (busy or r.status_code >= 500):
                    raise last
                if busy:
                    with self._gate:            # the other threads slow down too
                        self.throttled += 1
                        self._next[lane] = max(self._next[lane], time.monotonic() + 1)
            if attempt + 1 < retries:
                self.sleep(1 + attempt * 1.5)
        raise last

    @staticmethod
    def _why(data, r):
        if isinstance(data, dict):
            if data.get("errorCode") or data.get("errorMessage"):
                return str(data.get("errorCode", "")), str(data.get("errorMessage") or data.get("errorType"))
            rem = data.get("remarks") or data.get("data")
            if isinstance(rem, dict) and rem:
                code, msg = next(iter(rem.items()))
                return str(rem.get("error_code", code)), str(rem.get("error_message", msg))
            if rem:
                return "", str(rem)
        return str(r.status_code), f"Dhan answered HTTP {r.status_code}"

    # ----------------------------------------------------------- market data
    def instruments(self):
        """({symbol: (security id, tick)}, {normalised index name: security id})"""
        r = self.http.get(MASTER_URL, timeout=120, follow_redirects=True)
        r.raise_for_status()
        return self.parse_master(r.text)

    @staticmethod
    def parse_master(text):
        stocks, indices = {}, {}
        for row in csv.DictReader(io.StringIO(text)):
            seg = (row.get("SEM_SEGMENT") or "").strip().upper()
            sid = (row.get("SEM_SMST_SECURITY_ID") or "").strip()
            sym = (row.get("SEM_TRADING_SYMBOL") or "").strip().upper()
            if (row.get("SEM_EXM_EXCH_ID") or "").strip().upper() != "NSE" or not sid or not sym:
                continue
            if seg == "E":
                series = (row.get("SEM_SERIES") or "EQ").strip().upper()
                if series == "EQ" or (series in ("BE", "BZ", "RR", "IV") and sym not in stocks):
                    try:
                        tick = float(row.get("SEM_TICK_SIZE") or 0) / 100     # paise
                    except ValueError:
                        tick = 0.0
                    stocks[sym] = (sid, tick)
            elif seg == "I":
                for name in (sym, row.get("SM_SYMBOL_NAME"), row.get("SEM_CUSTOM_SYMBOL")):
                    if norm(name):
                        indices.setdefault(norm(name), sid)
        return stocks, indices

    def candles(self, sid, start, end, index=False):
        """5-minute candles. Dhan serves up to 90 days per request."""
        d = self.call("POST", "/charts/intraday", {
            "securityId": str(sid), "exchangeSegment": "IDX_I" if index else "NSE_EQ",
            "instrument": "INDEX" if index else "EQUITY", "interval": "5", "oi": False,
            "fromDate": start.strftime("%Y-%m-%d %H:%M:%S"), "toDate": end.strftime("%Y-%m-%d %H:%M:%S")})
        return session_only(self._frame(d))

    def daily_closes(self, sid, start, end):
        """[(date, close)] of an index."""
        d = self.call("POST", "/charts/historical", {
            "securityId": str(sid), "exchangeSegment": "IDX_I", "instrument": "INDEX", "expiryCode": 0,
            "oi": False, "fromDate": start.isoformat(), "toDate": end.isoformat()})
        f = self._frame(d)
        return list(zip(f["timestamp"].dt.date, f["close"]))

    @staticmethod
    def _frame(d):
        if isinstance(d.get("data"), dict):
            d = d["data"]
        ts = d.get("timestamp") or []
        if not ts:
            return pd.DataFrame({c: pd.Series(dtype="datetime64[ns]" if c == "timestamp" else float)
                                 for c in COLS})
        f = pd.DataFrame({c: d[c] for c in COLS[1:]}, dtype=float)
        f.insert(0, "timestamp", (pd.to_datetime(pd.Series(ts, dtype=float), unit="s") + IST)
                 .dt.round("s").astype("datetime64[ns]"))
        return (f.dropna(subset=COLS[1:5]).drop_duplicates("timestamp", keep="last")
                .sort_values("timestamp").reset_index(drop=True))

    def prices(self, sids, indices=(), volumes=None):
        """
        {security id: last price}, up to 1,000 in one request. Indices share the
        first request and are keyed ("IDX_I", id), because their ids repeat stock ids.
        A `volumes` dict is filled with each stock's volume today, from the fuller quote.
        """
        out = {}
        for i in range(0, max(len(sids), 1), 990):
            ask = {"NSE_EQ": [int(s) for s in sids[i:i + 990]]} if sids else {}
            if indices and i == 0:
                ask["IDX_I"] = [int(s) for s in indices]
            d = self.call("POST", f"/marketfeed/{'ltp' if volumes is None else 'quote'}", ask, lane="quote",
                          retries=4)
            for segment, rows in (d.get("data") or {}).items():
                for sid, row in (rows or {}).items():
                    if float(row.get("last_price") or 0) > 0:
                        out[str(sid) if segment == "NSE_EQ" else (segment, str(sid))] = float(row["last_price"])
                    if volumes is not None and segment == "NSE_EQ":
                        volumes[str(sid)] = float(row.get("volume") or 0)
        return out

    # ---------------------------------------------------------------- orders
    # Placing is never retried here: orders.py first looks up what happened.
    def place(self, sid, side, qty, kind, price, trigger, ref):
        d = self.call("POST", "/orders", {
            "dhanClientId": self.client_id, "correlationId": ref, "transactionType": side,
            "exchangeSegment": "NSE_EQ", "productType": "CNC", "orderType": kind, "validity": "DAY",
            "securityId": str(sid), "quantity": int(qty), "disclosedQuantity": 0,
            "price": price, "triggerPrice": trigger, "afterMarketOrder": False}, lane="order", retries=1)
        return str(d.get("orderId") or "")

    def modify_stop(self, oid, qty, price, trigger):
        self.call("PUT", f"/orders/{oid}", {
            "dhanClientId": self.client_id, "orderId": oid, "orderType": "STOP_LOSS", "legName": "",
            "quantity": int(qty), "price": price, "disclosedQuantity": 0, "triggerPrice": trigger,
            "validity": "DAY"}, lane="order", retries=1)

    def cancel(self, oid):
        self.call("DELETE", f"/orders/{oid}", lane="order", retries=1)

    def ready(self):
        return True                 # worker.py logs in by itself

    def code(self, _symbol, sid):
        return sid

    def find(self, o):
        """The order that was sent without an answer, by our own reference."""
        return self.order(ref=o["ref"])

    def order(self, oid=None, ref=None):
        d = self.call("GET", f"/orders/{oid}" if oid else f"/orders/external/{ref}", lane="order", retries=2)
        if isinstance(d, dict) and isinstance(d.get("data"), (dict, list)):
            d = d["data"]
        if isinstance(d, list):
            d = d[0] if d else {}
        return d or {}

    def funds(self):
        d = self.call("GET", "/fundlimit", lane="other")
        return float(d.get("availabelBalance") or d.get("availableBalance") or 0)   # Dhan's spelling
