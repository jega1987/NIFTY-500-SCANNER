"""
Downloads a year of 5-minute candles for the Nifty 500 from ICICI Direct's Breeze
API, keeps them in data/candles.db, and runs the backtest on them.

The scanner starts it as a separate low-priority process (`python icici_candles.py`).
It only reads market data: there is no order code here, and it never uses Dhan.

ICICI needs a login with an OTP each day. The scanner's page /icici takes the day's
session key, guarded by ADMIN_PIN, and hands it over through data/candles.db. ICICI allows 100 calls a minute and 5,000 a day, and
1,000 candles a call, so the year takes two days or a little more. The newest
candles come first, so the first day already gives about half a year.
"""
import csv
import html
import io
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import warnings
import zipfile
import zlib
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlparse

import httpx
import numpy as np
import pandas as pd

import backtest
import rules
import universe
from candles import COLS, now_ist, session_only
from config import cfg

log = logging.getLogger("icici")
CUSTOMER = "https://api.icicidirect.com/breezeapi/api/v1/customerdetails"
CHARTS = "https://breezeapi.icicidirect.com/api/v2/historicalcharts"
LOGIN = "https://api.icicidirect.com/apiuser/login?api_key="
MASTER = "https://directlink.icicidirect.com/MotherAppMaster/SecurityMaster.zip"
GROUP, GROUPS = 13, 20              # 13 sessions = 975 candles, one call; the first group is only warm-up
DAY_CALLS, GAP = 4950, 0.65
BANK = "INDEX:NIFTY BANK"           # the one sector index with a known ICICI code; checks the sector estimate


class Refused(RuntimeError):
    def __init__(self, text, kind="other"):
        super().__init__(text)
        self.kind = kind            # "login", "limit" or "other"


def kind_of(text, status):
    t = str(text).lower()
    if status == 401 or "session" in t or "unauthor" in t or "public key" in t:
        return "login"
    return "limit" if status == 429 or "limit" in t or "too many" in t else "other"


def session_key(pasted):
    """The key alone, or the whole address ICICI sent the browser to."""
    pasted = str(pasted).strip()
    if "apisession=" in pasted.lower():
        pasted = {k.lower(): v for k, v in parse_qs(urlparse(pasted).query).items()}.get("apisession", [""])[0]
    return pasted if re.fullmatch(r"[A-Za-z0-9]{4,64}", pasted) else None


def parse_codes(blob):
    """{NSE symbol: ICICI's short code}"""
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = next(n for n in z.namelist() if re.search(r"(^|/)NSE\w*\.txt$", n, re.I))
        rows = csv.reader(io.StringIO(z.read(name).decode("utf-8", "replace")), skipinitialspace=True)
    head = [h.strip(' "').lower() for h in next(rows)]
    at, out = [head.index(c) for c in ("exchangecode", "shortname", "series")], {}
    for row in rows:
        if len(row) > max(at):
            sym, code, series = (row[i].strip(' "').upper() for i in at)
            if sym and code and (series == "EQ" or (series in ("BE", "BZ") and sym not in out)):
                out[sym] = code
    return out


def frame(rows):
    f = pd.DataFrame([{**{c: r.get(c) for c in COLS[1:]}, "timestamp": r.get("datetime")} for r in rows], columns=COLS)
    f["timestamp"] = pd.to_datetime(f["timestamp"]).astype("datetime64[ns]")
    for c in COLS[1:]:
        f[c] = pd.to_numeric(f[c], errors="coerce")
    f["volume"] = f["volume"].fillna(0.0)
    return session_only(f.dropna().drop_duplicates("timestamp", keep="last").sort_values("timestamp")
                        .reset_index(drop=True))


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db, self.lock = sqlite3.connect(path, check_same_thread=False, timeout=30), threading.RLock()
        self.run("CREATE TABLE IF NOT EXISTS chunk (symbol TEXT, day TEXT, n INT, body BLOB, PRIMARY KEY (symbol, day))")
        self.run("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")

    def run(self, sql, args=()):
        with self.lock, self.db:
            return self.db.execute(sql, args).fetchall()

    def get(self, k, default=None):
        got = self.run("SELECT v FROM kv WHERE k = ?", (k,))
        return json.loads(got[0][0]) if got else default

    def set(self, k, v):
        self.run("INSERT OR REPLACE INTO kv VALUES (?, ?)", (k, json.dumps(v)))

    def save(self, symbol, day, f):
        body = zlib.compress(f.to_csv(index=False).encode())
        self.run("INSERT OR REPLACE INTO chunk VALUES (?, ?, ?, ?)", (symbol, day, len(f), body))

    def have(self):
        return set(self.run("SELECT symbol, day FROM chunk"))

    def candles(self, symbol):
        parts = [pd.read_csv(io.BytesIO(zlib.decompress(b)), parse_dates=["timestamp"])
                 for (b,) in self.run("SELECT body FROM chunk WHERE symbol = ? AND n > 0 ORDER BY day", (symbol,))]
        if not parts:
            return None
        f = pd.concat(parts, ignore_index=True)
        f["timestamp"] = f["timestamp"].astype("datetime64[ns]")
        return f.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)


class Breeze:
    def __init__(self, store, http=None, sleep=time.sleep):
        self.key = os.getenv("BREEZE_API_KEY", "").strip()
        self.store, self.http, self.sleep, self.next = store, http or httpx.Client(timeout=30), sleep, 0.0

    def today(self):
        return now_ist().date().isoformat()

    def token(self):
        s = self.store.get("session", {})
        return s.get("token") if s.get("day") == self.today() else None

    def calls(self):
        c = self.store.get("calls", {})
        return c.get("n", 0) if c.get("day") == self.today() else 0

    def _ask(self, method, url, **kw):
        wait = self.next - time.monotonic()
        if wait > 0:
            self.sleep(wait)
        self.next = time.monotonic() + GAP
        self.store.set("calls", {"day": self.today(), "n": self.calls() + 1})
        try:
            r = self.http.request(method, url, **kw)
            data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise Refused(f"ICICI did not answer properly ({type(exc).__name__})") from None
        why = data.get("Error") if isinstance(data, dict) else "unexpected answer"
        if why or r.status_code >= 300:
            raise Refused(str(why or f"HTTP {r.status_code}")[:200], kind_of(why, r.status_code))
        return data.get("Success")

    def login(self, pasted):
        key = session_key(pasted)
        if not key:
            raise Refused("That does not look like ICICI's address or session key", "login")
        d = self._ask("GET", CUSTOMER, headers={"Content-Type": "application/json"},
                      content=json.dumps({"SessionToken": key, "AppKey": self.key}))
        if not isinstance(d, dict) or not d.get("session_token"):
            raise Refused("ICICI gave no session for this key", "login")
        self.store.set("session", {"day": self.today(), "token": d["session_token"]})

    def candles(self, code, first, last, interval="5minute"):
        try:
            rows = self._ask("GET", CHARTS, params={
                "interval": interval, "from_date": f"{first}T09:15:00.000Z", "to_date": f"{last}T15:30:00.000Z",
                "stock_code": code, "exch_code": "NSE", "product_type": "cash"},
                headers={"Content-Type": "application/json", "X-SessionToken": self.token() or "", "apikey": self.key})
        except Refused as exc:
            if exc.kind == "login":
                self.store.set("session", {})
            raise
        return rows or []


class Job:
    def __init__(self, store, breeze, sleep=time.sleep):
        self.store, self.breeze, self.sleep = store, breeze, sleep
        self.state, self.problem = "Starting", None
        self.refused = {}           # (symbol, first day): times refused since the start

    def show(self, state, problem=None):
        self.state, self.problem = state, problem
        self.store.set("status", {"state": state, "problem": problem})

    # ------------------------------------------------------------ download
    def plan(self):
        """The stocks, their ICICI codes and the session groups, fixed on the first run."""
        p = self.store.get("plan")
        if p:
            return p
        members = universe.nifty500()
        codes = parse_codes(httpx.get(MASTER, timeout=90, follow_redirects=True).raise_for_status().content)
        end = now_ist().date() - timedelta(days=1)
        days = self.breeze.candles("NIFTY", end - timedelta(days=420), end, "1day")
        sessions = sorted({str(r["datetime"])[:10] for r in days})[-GROUP * GROUPS:]
        if len(sessions) < GROUP * GROUPS:
            raise Refused(f"ICICI listed only {len(sessions)} trading days")
        p = {"members": members, "sessions": sessions, "codes": {s: codes[s] for s in members if s in codes},
             "missing": sorted(s for s in members if s not in codes)}
        self.store.set("plan", p)
        log.info("Plan: %d stocks, %d without an ICICI code, %s to %s", len(p["codes"]), len(p["missing"]),
                 sessions[0], sessions[-1])
        return p

    @staticmethod
    def todo(plan, have):
        """(symbol, code, first day, last day), newest group first."""
        s = plan["sessions"]
        groups = [(s[i], s[i + GROUP - 1]) for i in range(0, len(s), GROUP)][::-1]
        names = [(BANK, "CNXBAN")] + sorted(plan["codes"].items())
        return [(n, c, a, b) for a, b in groups for n, c in names if (n, a) not in have]

    def download(self):
        """Fetch until done, or until the login or the day's calls run out. True when all is saved."""
        plan = self.plan()
        newest, fails = plan["sessions"][-GROUP], 0
        todo = self.left(plan)
        for i, (sym, code, first, last) in enumerate(todo):
            if self.breeze.calls() >= DAY_CALLS:
                return
            if i % 20 == 0:
                self.show(f"Downloading, {len(todo) - i} calls left")
            if self.store.run("SELECT 1 FROM chunk WHERE symbol = ? AND day = ?", (sym, first)):
                continue                    # filled in below, from before the stock was listed
            try:
                rows = self.breeze.candles(code, first, last)
                f = frame(rows)
                if first == newest and f.empty:
                    raise Refused(f"no candles for the latest days ({len(rows)} rows)")
            except Refused as exc:
                if exc.kind == "login":
                    raise
                if exc.kind == "limit" and self.breeze.calls() > 4000:
                    self.store.set("calls", {"day": self.breeze.today(), "n": DAY_CALLS})
                    continue
                fails += 1
                self.refused[sym, first] = self.refused.get((sym, first), 0) + 1
                log.warning("%s %s: %s", sym, first, exc)
                if fails >= 20:
                    raise Refused(f"Stopped after 20 refusals in a row, the last: {exc}") from None
                self.sleep(60 if exc.kind == "limit" else 3)
                continue                    # tried again on the next pass
            fails = 0
            if len(rows) >= 1000 or (len(f) and not first <= str(f["timestamp"].iloc[0].date()) <= last):
                log.warning("%s %s: %d candles, first %s", sym, first, len(rows), f["timestamp"].iloc[0] if len(f) else None)
            self.store.save(sym, first, f)
            self.before_listing(plan, sym, first, f)
            if i % 250 == 0:
                log.info("Download: %d calls left, %s %s gave %d candles", len(todo) - i, sym, first, len(f))

    def left(self, plan):
        """What is still to fetch, without the parts ICICI refused four times."""
        return [t for t in self.todo(plan, self.store.have()) if self.refused.get((t[0], t[2]), 0) < 4]

    def before_listing(self, plan, sym, first, f):
        """Two empty groups in a row: the stock was not listed yet, so older groups need no call."""
        starts = plan["sessions"][::GROUP]
        at = starts.index(first)
        if f.empty and at + 1 < len(starts) and self.store.run(
                "SELECT 1 FROM chunk WHERE symbol = ? AND day = ? AND n = 0", (sym, starts[at + 1])):
            for day in starts[:at]:
                self.store.save(sym, day, f)

    # ------------------------------------------------------------ backtest
    def sectors(self, plan):
        """
        5-minute sector indices estimated from their Nifty 500 members, weighted by
        traded value, because ICICI publishes no codes for NSE's sector indices.
        """
        groups = {}
        for sym in plan["codes"]:
            name = sector_name(sym, plan["members"][sym])
            if name:
                groups.setdefault(name, []).append(sym)
        out = {}
        for name, syms in groups.items():
            moves, opens, weights = {}, {}, {}
            for sym in syms:
                f = self.store.candles(sym)
                if f is None or len(f) < 500:
                    continue
                f = f.set_index("timestamp")
                before = f["close"].shift()
                moves[sym], opens[sym] = (f["close"] / before - 1).clip(-.2, .2), (f["open"] / before - 1).clip(-.2, .2)
                weights[sym] = float((f["close"] * f["volume"]).sum() / f.index.normalize().nunique())
            if moves:
                out[name] = estimate(pd.DataFrame(moves), pd.DataFrame(opens), pd.Series(weights))
        return out

    def backtest(self):
        """
        Writes data/backtest-icici.jsonl in the layout of backtest.py, over the newest
        unbroken run of saved groups. VIX and Nifty are not in it.
        """
        plan, have = self.store.get("plan"), self.store.have()
        s = plan["sessions"]
        starts, full = s[::GROUP], []
        for a in starts[::-1]:
            if sum((n, a) in have for n in plan["codes"]) < 0.99 * len(plan["codes"]):
                break
            full.insert(0, a)
        if len(full) < 3:
            return
        first = datetime.fromisoformat(full[1]).date()
        sessions = [datetime.fromisoformat(d).date() for d in s]
        self.show("Backtest: building the sector indices")
        index, bank, biases = self.sectors(plan), self.store.candles(BANK), {}

        def bias(name, mark, f):
            if (name, mark) not in biases:
                biases[name, mark] = rules.sector_bias(
                    f[(f["timestamp"] < mark) & (f["timestamp"] >= mark - pd.Timedelta(days=12))])
            return biases[name, mark]
        path = Path(cfg.DATA_DIR) / "backtest-icici.jsonl"
        part = path.with_suffix(".part")
        with open(part, "w") as out:
            def line(x):
                out.write(json.dumps(x, default=str) + "\n")
            line({"start": first, "end": s[-1], "members": plan["members"], "missing": plan["missing"],
                  "sessions": s, "source": "ICICI Direct", "settings": {
                      k: getattr(cfg, k) for k in dir(cfg) if k.isupper()
                      and isinstance(getattr(cfg, k), (int, float, bool))}})
            for i, sym in enumerate(sorted(plan["codes"])):
                if i % 10 == 0:
                    self.show(f"Backtest: stock {i + 1} of {len(plan['codes'])}")
                f = self.store.candles(sym)
                f = f[f["timestamp"] >= full[0]].reset_index(drop=True) if f is not None else f
                if f is None or f.empty or f["timestamp"].iloc[-1].date() < first:
                    line({"symbol": sym, "missing": "no candles"})
                    continue
                name = sector_name(sym, plan["members"][sym])
                got = index.get(name)
                found = backtest.test_stock(sym, f, first, sessions,
                                            (lambda m: bias(name, m, got)) if got is not None else lambda m: None)
                for t in found:
                    t["sector"] = name
                    if name == "NIFTY BANK" and bank is not None:
                        t["bias_real"] = bias(BANK, pd.Timestamp(t["opened"]), bank)
                line({"symbol": sym, "data": backtest.quality(f, first), "setups": found})
            line({"done": True})
        part.replace(path)
        self.store.set("tested", len(have))
        log.info("Backtest finished: %s to %s", first, s[-1])

    # ---------------------------------------------------------------- loop
    def step(self):
        """One round of work. Returns how long to rest."""
        plan = self.store.get("plan")
        if (plan is None or self.left(plan)) and self.breeze.calls() < DAY_CALLS:
            if self.breeze.token():
                self.download()
                return 5
            waiting = "Waiting for today's ICICI login"
        elif self.left(plan):
            waiting = "Today's ICICI calls are used up. Log in again tomorrow for the rest"
        else:
            gaps = len(self.todo(plan, self.store.have()))
            waiting = "Finished: all candles are saved" + (f", except {gaps} parts ICICI refused" if gaps else "")
        if plan and self.store.get("tested") != len(self.store.have()):
            self.backtest()
        self.show(waiting, self.problem)
        return 5

    def run(self):
        while True:
            try:
                rest = self.step()
            except Refused as exc:
                log.error("%s", exc)
                self.show(self.state, str(exc))
                rest = 5 if exc.kind == "login" else 120
            except Exception as exc:
                log.exception("Unexpected error")
                self.show(self.state, type(exc).__name__)
                rest = 120
            self.sleep(rest)


def sector_name(sym, industry):
    """The sector index the scanner uses for a stock, by its first name."""
    if sym in universe.BANKS:
        return "NIFTY BANK"
    return (universe.INDUSTRY_INDEX.get(industry.lower()) or [None])[0]


def estimate(moves, opens, weights):
    """Candles of an index that moves by the weighted average of its members' moves."""
    def average(x):
        w = x.notna().mul(weights, axis=1)
        return (x.mul(weights, axis=1).sum(axis=1) / w.sum(axis=1).replace(0, np.nan)).fillna(0)
    close = 1000 * (1 + average(moves)).cumprod()
    before = close.shift().fillna(1000.0)
    start = before * (1 + average(opens))
    return pd.DataFrame({"timestamp": close.index, "open": start.to_numpy(), "high": np.maximum(start, close).to_numpy(),
                         "low": np.minimum(start, close).to_numpy(), "close": close.to_numpy(), "volume": 0.0})


PAGE = """<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>ICICI candles</title><style>body{font:16px/1.5 system-ui;max-width:34rem;margin:2rem auto;padding:0 1rem}
input{font:inherit;width:100%;box-sizing:border-box;padding:.6rem;margin:.3rem 0 1rem}
button{font:inherit;padding:.6rem 1.2rem}.note{background:#8882;padding:.8rem;border-radius:.4rem}</style>
<h1>ICICI candles for the backtest</h1><p class="note">__STATUS__</p>
<h2>1. Log in to ICICI</h2><form method="post" action="/icici/open" target="_blank">
<label>ADMIN_PIN<input type="password" name="pin" autocomplete="off" required></label><button>Open ICICI login</button></form>
<h2>2. Paste the address</h2><p>After the OTP, the browser lands on a page that may not load. Copy its whole address.</p>
<form method="post" action="/icici/session"><label>Address<input name="pasted" autocomplete="off" required></label>
<label>ADMIN_PIN<input type="password" name="pin" autocomplete="off" required></label><button>Start download</button></form>"""


class Desk:
    """The scanner's side: the login page and the progress, over the same database."""
    def __init__(self, breeze=None):
        self.breeze = breeze or Breeze(Store(str(Path(cfg.DATA_DIR) / "candles.db")))

    def status(self):
        store = self.breeze.store
        saved, candles = store.run("SELECT COUNT(*), COALESCE(SUM(n), 0) FROM chunk")[0]
        plan = store.get("plan")
        return {**store.get("status", {"state": "Starting", "problem": None}), "logged_in": bool(self.breeze.token()),
                "calls_today": self.breeze.calls(), "saved": saved, "candles": candles,
                "of": (len(plan["codes"]) + 1) * GROUPS if plan else None}

    def page(self, message=""):
        s = self.status()
        text = [message, f"{s['state']}.", f"{s['saved']:,} of {s['of'] or '?'} parts saved, "
                f"{s['calls_today']:,} calls used today.", f"Last problem: {s['problem']}." if s["problem"] else ""]
        return PAGE.replace("__STATUS__", html.escape(" ".join(x for x in text if x)))

    def post(self, path, form):
        """After the PIN check. Returns (HTTP status, page, address to go to)."""
        if path == "/icici/open":
            if not self.breeze.key:
                return 400, self.page("BREEZE_API_KEY is not set in Railway."), None
            return 303, "", LOGIN + quote_plus(self.breeze.key)
        try:
            self.breeze.login(form.get("pasted", ""))
        except Refused as exc:
            return 400, self.page(f"Login not accepted: {exc}."), None
        return 200, self.page("Logged in to ICICI. The download starts within a few seconds."), None


if __name__ == "__main__":
    os.nice(19)                             # the scanner always goes first
    warnings.filterwarnings("ignore", category=DeprecationWarning)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    logging.getLogger("httpx").setLevel(logging.WARNING)    # its request lines carry addresses
    shared = Store(str(Path(cfg.DATA_DIR) / "candles.db"))
    Job(shared, Breeze(shared)).run()
