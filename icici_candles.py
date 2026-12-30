"""
A year of 5-minute candles for the Nifty 500, half from ICICI Direct and half from
Dhan so that it is ready in one day, and the backtest on them.

The scanner starts it as a separate low-priority process (`python icici_candles.py`)
with three threads: ICICI, Dhan and the backtest, which takes each stock as soon as
its year is complete. Candles are kept in data/candles.db, results in
data/backtest-icici.jsonl. There is no order code here.

ICICI allows 100 calls a minute, 5,000 a day and 1,000 candles a call, and needs an
OTP login each day: the scanner's page /icici takes the day's session key, guarded
by ADMIN_PIN, and hands it over through the database. Dhan is used with the
scanner's saved token only, at a pace that leaves room for the live scan.
ICICI's prices may not be adjusted for splits, so a stock with a jump is loaded
again from Dhan, and a few stocks are loaded from both to compare them.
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
import pandas as pd

import backtest
import rules
import universe
from candles import COLS, hhmm, now_ist, session_only
from config import cfg
from dhan import Dhan, DhanError, norm

log = logging.getLogger("icici")
CUSTOMER = "https://api.icicidirect.com/breezeapi/api/v1/customerdetails"
CHARTS = "https://breezeapi.icicidirect.com/api/v2/historicalcharts"
LOGIN = "https://api.icicidirect.com/apiuser/login?api_key="
MASTER = "https://directlink.icicidirect.com/MotherAppMaster/SecurityMaster.zip"
GROUP, GROUPS = 13, 20              # 13 sessions = 975 candles, one call; the first group is only warm-up
DAY_CALLS, GAP = 4950, 0.65
ICICI_STOCKS = 240                  # 240 x 20 calls fit in one day
RESULTS = "backtest-icici.jsonl"
YEARS = ("earlier", "older1", "older2")    # the years before the first one, newest first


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

    def have(self, symbol=None):
        return set(self.run("SELECT symbol, day FROM chunk WHERE ? IS NULL OR symbol = ?", (symbol, symbol)))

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

    def adopt(self, token):
        """Use the session of a login that came back through /icici/return."""
        self.store.set("session", {"day": self.today(), "token": token})

    def candles(self, code, first, last):
        try:
            rows = self._ask("GET", CHARTS, params={
                "interval": "5minute", "from_date": f"{first}T09:15:00.000Z", "to_date": f"{last}T15:30:00.000Z",
                "stock_code": code, "exch_code": "NSE", "product_type": "cash"},
                headers={"Content-Type": "application/json", "X-SessionToken": self.token() or "", "apikey": self.key})
        except Refused as exc:
            if exc.kind == "login":
                self.store.set("session", {})
            raise
        return rows or []


def split(members, codes):
    """(ICICI's stocks, Dhan's stocks): the first 240 by name that ICICI has a code for, and the rest."""
    icici = [s for s in sorted(members) if s in codes][:ICICI_STOCKS]
    return icici, sorted(set(members) - set(icici))


class Job:
    results = RESULTS

    def __init__(self, store, breeze, dhan=None, sleep=time.sleep):
        self.store, self.breeze, self.dhan, self.sleep = store, breeze, dhan, sleep
        self.refused = {}           # (symbol, first day) or symbol: times refused since the start
        self.ids = self.indices = None
        self.biases = {}

    def show(self, part, state, problem=None):
        self.store.set("status " + part, {"state": state, "problem": problem})

    def plan(self):
        """Fixed on the first run. Trading days, VIX and sectors come from the first backtest file."""
        p = self.store.get("plan")
        if not p:
            with open(Path(cfg.DATA_DIR) / "backtest.jsonl") as fh:
                head = json.loads(fh.readline())
            sessions = sorted(head["nifty"])[-GROUP * GROUPS:]
            if len(sessions) < GROUP * GROUPS:
                raise Refused(f"only {len(sessions)} trading days known")
            codes = parse_codes(httpx.get(MASTER, timeout=90, follow_redirects=True).raise_for_status().content)
            icici, dhan = split(head["members"], codes)
            p = {"head": head, "sessions": sessions, "icici": {s: codes[s] for s in icici}, "dhan": dhan,
                 "both": icici[::24]}
            self.store.set("plan", p)
            log.info("Plan: %d stocks from ICICI, %d from Dhan, %s to %s", len(icici), len(dhan), sessions[0],
                     sessions[-1])
        return p

    # --------------------------------------------------------------- ICICI
    def left(self, plan):
        """(symbol, code, first day, last day) still to fetch, newest first within a stock."""
        s, have = plan["sessions"], self.store.have()
        groups = [(s[i], s[i + GROUP - 1]) for i in range(0, len(s), GROUP)][::-1]
        return [(n, c, a, b) for n, c in sorted(plan["icici"].items()) for a, b in groups
                if (n, a) not in have and self.refused.get((n, a), 0) < 4]

    def icici(self):
        plan = self.plan()
        todo, newest, fails = self.left(plan), plan["sessions"][-GROUP], 0
        if not todo:
            self.show("icici", "ICICI part finished")
        elif self.breeze.calls() >= DAY_CALLS:
            self.show("icici", "Today's ICICI calls are used up. Log in again tomorrow for the rest")
        elif not self.breeze.token():
            self.show("icici", "Waiting for today's ICICI login")
        else:
            for i, (sym, code, first, last) in enumerate(todo):
                if self.breeze.calls() >= DAY_CALLS:
                    break
                if i % 20 == 0:
                    self.show("icici", f"Downloading from ICICI, {len(todo) - i} calls left")
                if (sym, first) in self.store.have(sym):
                    continue                # filled in below, from before the stock was listed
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
                        break
                    fails += 1
                    self.refused[sym, first] = self.refused.get((sym, first), 0) + 1
                    log.warning("ICICI, %s %s: %s", sym, first, exc)
                    if fails >= 20:
                        raise Refused(f"20 refusals in a row, the last: {exc}") from None
                    self.sleep(60 if exc.kind == "limit" else 3)
                    continue                # tried again on the next pass
                fails = 0
                if len(rows) >= 1000 or (len(f) and not first <= str(f["timestamp"].iloc[0].date()) <= last):
                    log.warning("ICICI, %s %s: %d candles from %s", sym, first, len(rows), rows[0].get("datetime"))
                self.store.save(sym, first, f)
                self.before_listing(plan, sym, first, f)
                if i % 250 == 0:
                    log.info("ICICI: %d calls left, %s %s gave %d candles", len(todo) - i, sym, first, len(f))
        return 5

    def before_listing(self, plan, sym, first, f):
        """Two empty groups in a row: the stock was not listed yet, so older groups need no call."""
        starts = plan["sessions"][::GROUP]
        at = starts.index(first)
        if f.empty and at + 1 < len(starts) and self.store.run(
                "SELECT 1 FROM chunk WHERE symbol = ? AND day = ? AND n = 0", (sym, starts[at + 1])):
            for day in starts[:at]:
                self.store.save(sym, day, f)

    # ---------------------------------------------------------------- Dhan
    def dhan_todo(self, plan):
        """Names in the store: sector indices, Dhan's stocks, then ICICI stocks wanted from Dhan as well."""
        sectors = sorted({"INDEX:" + x for x in plan["head"]["sectors"].values() if x})
        extra = ["DHAN:" + s for s in sorted({*plan["both"], *self.store.get("recheck", [])})]
        have = {s for s, _d in self.store.have()}
        return [n for n in sectors + plan["dhan"] + extra if n not in have and self.refused.get(n, 0) < 3]

    def from_dhan(self):
        plan = self.plan()
        todo = self.dhan_todo(plan)
        if not todo:
            self.show("dhan", "Dhan part finished")
            return 5
        token = self.dhan._saved()
        if not token or not self.dhan._works(token):
            self.show("dhan", "Waiting for the scanner's Dhan login")
            return 60
        if not self.ids:
            self.ids, self.indices = self.dhan.instruments()
        first, last = plan["sessions"][0], plan["sessions"][-1]
        begin = datetime.combine(datetime.fromisoformat(first).date(), hhmm("09:15"))
        end = datetime.combine(datetime.fromisoformat(last).date(), hhmm("15:30"))
        for i, name in enumerate(todo):
            if i % 5 == 0:
                self.show("dhan", f"Downloading from Dhan, {len(todo) - i} left")
            index = name.startswith("INDEX:")
            sid = self.indices.get(norm(name[6:])) if index else self.ids.get(name.replace("DHAN:", ""), [None])[0]
            try:
                f = backtest.history(self.dhan, sid, begin, end, index=index) if sid else None
            except DhanError as exc:
                log.warning("Dhan, %s: %s", name, exc)
                if exc.is_auth or "token" in str(exc).lower():
                    return 60               # the next round checks the token again
                self.refused[name] = self.refused.get(name, 0) + 1
                self.sleep(20)
                continue
            if f is None or f.empty:
                f = pd.DataFrame(columns=COLS)
            self.store.save(name, first, f)
            if i % 50 == 0:
                log.info("Dhan: %d left, %s gave %d candles", len(todo) - i, name, len(f))
        return 5

    # ------------------------------------------------------------ backtest
    def ready(self, plan, tested):
        """[(symbol, where its candles are)] whose year is complete and that are not tested yet."""
        have, groups = self.store.have(), plan["sessions"][::GROUP]
        saved, out = {s for s, _d in have}, []
        recheck = set(self.store.get("recheck", []))
        for sym in sorted(plan["head"]["members"]):
            name = plan["head"]["sectors"].get(sym)
            if sym in tested or (name and "INDEX:" + name not in saved):
                continue
            if "DHAN:" + sym in saved and sym in recheck:
                out.append((sym, "DHAN:" + sym))
            elif sym in recheck:
                continue
            elif sym in plan["icici"] and all((sym, g) in have for g in groups):
                out.append((sym, sym))
            elif sym not in plan["icici"] and sym in saved:
                out.append((sym, sym))
        return out

    def test(self):
        plan = self.plan()
        path = Path(cfg.DATA_DIR) / self.results
        rows = []
        for text in path.read_text().splitlines() if path.exists() else []:
            try:
                rows.append(json.loads(text))
            except ValueError:              # cut off by a restart: that stock runs again
                pass
        if any(r.get("done") for r in rows):
            return 60
        s = plan["sessions"]
        first, sessions = datetime.fromisoformat(s[GROUP]).date(), [datetime.fromisoformat(d).date() for d in s]
        tested = {r["symbol"] for r in rows if "symbol" in r}
        todo = self.ready(plan, tested)
        if not todo and len(tested) < len(plan["head"]["members"]):
            return 5
        # Written whole, so that a cut-off line never joins the next one.
        with open(path, "w") as out:
            def line(x):
                out.write(json.dumps(x, default=str) + "\n")
                out.flush()
            line({**plan["head"], "start": first, "end": s[-1]})
            for r in rows:
                if "symbol" in r:
                    line(r)
            for sym, place in todo:
                f = self.store.candles(place)
                source = "ICICI" if sym in plan["icici"] and place == sym else "Dhan"
                if f is None or f["timestamp"].iloc[-1].date() < first:
                    line({"symbol": sym, "missing": "no candles", "source": source})
                    tested.add(sym)
                    continue
                data = backtest.quality(f, first)
                if source == "ICICI" and data["jumps"]:
                    self.store.set("recheck", sorted({*self.store.get("recheck", []), sym}))
                    continue                # perhaps a split: tested on Dhan's candles instead
                name = plan["head"]["sectors"].get(sym)
                bias = self.bias("INDEX:" + name) if name else lambda mark: None
                line({"symbol": sym, "source": source, "data": data,
                      "setups": backtest.test_stock(sym, f, first, sessions, bias)})
                tested.add(sym)
                self.show("backtest", f"Backtest: {len(tested)} of {len(plan['head']['members'])} stocks tested")
            if len(tested) == len(plan["head"]["members"]):
                self.compare(plan)
                line({"done": now_ist().isoformat(timespec="seconds")})
                self.show("backtest", "Backtest finished")
                log.info("Backtest finished")
        return 5

    def bias(self, name):
        """The sector's bias at a moment, remembered."""
        if name not in self.biases:
            f, known = self.store.candles(name), {}

            def at(mark):
                if f is None:
                    return None
                if mark not in known:
                    known[mark] = rules.sector_bias(
                        f[(f["timestamp"] < mark) & (f["timestamp"] >= mark - pd.Timedelta(days=12))])
                return known[mark]
            self.biases[name] = at
        return self.biases[name]

    def compare(self, plan):
        """Stocks loaded from both sources, candle by candle."""
        out = []
        for sym in plan["both"]:
            a, b = self.store.candles(sym), self.store.candles("DHAN:" + sym)
            if a is None or b is None:
                continue
            m = a.merge(b, on="timestamp", suffixes=("_i", "_d"))
            off = (m["close_i"] / m["close_d"] - 1).abs()
            out.append({"symbol": sym, "icici": len(a), "dhan": len(b), "same_time": len(m),
                        "close_off_over_0.1pct": round(float((off > .001).mean()) * 100, 2),
                        "worst_pct": round(float(off.max()) * 100, 2),
                        "volume_ratio": round(float(m["volume_i"].sum() / max(m["volume_d"].sum(), 1)), 3)})
        self.store.set("compared", out)
        log.info("Compared: %s", json.dumps(out))

    # ---------------------------------------------------------------- loop
    def loop(self, part, work):
        while True:
            try:
                rest = work()
            except Refused as exc:
                log.error("%s: %s", part, exc)
                self.show(part, "Trying again shortly", str(exc))
                rest = 5 if exc.kind == "login" else 120
            except Exception as exc:
                log.exception("Unexpected error in the %s part", part)
                self.show(part, "Trying again shortly", type(exc).__name__)
                rest = 120
            self.sleep(rest)

    def prepare(self):
        while True:                         # the plan first, once, before the threads need it
            try:
                self.plan()
                break
            except Exception as exc:
                log.exception("No plan yet")
                self.show("backtest", "Preparing", type(exc).__name__)
                self.sleep(60)

    def run(self):
        self.prepare()
        for part, work in (("icici", self.icici), ("dhan", self.from_dhan)):
            threading.Thread(target=self.loop, args=(part, work), daemon=True).start()
        self.loop("backtest", self.test)


class EarlierYear(Job):
    """
    The year before the one of `base`, all from Dhan: a check of what later years
    suggested, on days that played no part in it. Same stocks, sectors and settings.
    """
    def __init__(self, store, dhan, base, sleep=time.sleep, results="backtest-earlier.jsonl"):
        super().__init__(store, None, dhan, sleep)
        self.base, self.results = base, results     # base: the plan of the year after

    def plan(self):
        p = self.store.get("plan")
        if p:
            return p
        until = datetime.fromisoformat(self.base()["sessions"][GROUP])
        begin, end = until - timedelta(days=365 + 45), until - timedelta(minutes=1)
        token = self.dhan._saved()
        if not token or not self.dhan._works(token):
            raise Refused("waiting for the scanner's Dhan login")
        _ids, indices = self.dhan.instruments()
        nifty = backtest.history(self.dhan, indices[norm("NIFTY")], begin, end, index=True)
        days = sorted(set(nifty["timestamp"].dt.date))
        year = [d for d in days if d >= (until - timedelta(days=365)).date()]
        before = [d for d in days if d < year[0]][-GROUP:]
        if len(before) < GROUP or len(year) < 200:
            raise Refused(f"only {len(before)} + {len(year)} trading days")
        vix = self.dhan.daily_closes(indices[norm("INDIA VIX")], begin.date() - timedelta(days=300), end.date())
        close = nifty.groupby(nifty["timestamp"].dt.date)["close"].last()
        head = {**self.base()["head"], "start": str(year[0]), "end": str(year[-1]),
                "vix": {str(d): rules.vix_percentile([c for x, c in vix if x < d]) for d in year},
                "nifty": {str(k): float(v) for k, v in close.items()}}
        p = {"head": head, "sessions": [str(d) for d in before + year], "icici": {}, "dhan": sorted(head["members"]),
             "both": []}
        self.store.set("plan", p)
        log.info("Earlier year: %s to %s, %d trading days", year[0], year[-1], len(year))
        return p

    def run(self):
        self.prepare()
        threading.Thread(target=self.loop, args=("dhan", self.from_dhan), daemon=True).start()
        self.loop("backtest", self.test)


def compare_entries(jobs, sleep=time.sleep):
    """
    The saved years again, with each way of entering (backtest.entries). One line per
    stock in data/entries-<results file>; starts when a year's own backtest is done.
    """
    for job in jobs:
        base, path = Path(cfg.DATA_DIR) / job.results, Path(cfg.DATA_DIR) / ("entries-" + job.results)
        while not (base.exists() and '{"done"' in base.read_text()[-200:]):
            sleep(60)
        plan, rows = job.plan(), []
        for text in path.read_text().splitlines() if path.exists() else []:
            try:
                rows.append(json.loads(text))
            except ValueError:              # cut off by a restart: that stock runs again
                pass
        if any("done" in r for r in rows):
            continue
        s = plan["sessions"]
        first, sessions = datetime.fromisoformat(s[GROUP]).date(), [datetime.fromisoformat(d).date() for d in s]
        todo = job.ready(plan, {r["symbol"] for r in rows if "symbol" in r})
        with open(path, "w") as out:
            def line(x):
                out.write(json.dumps(x, default=str) + "\n")
                out.flush()
            line({**plan["head"], "start": first, "end": s[-1]})
            for r in rows:
                if "symbol" in r:
                    line(r)
            log.info("Entries, %s: %d stocks", job.results, len(todo))
            for sym, place in todo:
                f = job.store.candles(place)
                if f is None or f["timestamp"].iloc[-1].date() < first:
                    line({"symbol": sym, "missing": "no candles"})
                    continue
                name = plan["head"]["sectors"].get(sym)
                bias = job.bias("INDEX:" + name) if name else lambda mark: None
                line({"symbol": sym, "data": backtest.quality(f, first), "entries": {
                    how: backtest.test_stock(sym, f, first, sessions, bias, how) for how in ("5m", "confirm", "hour")}})
            line({"done": now_ist().isoformat(timespec="seconds")})
        log.info("Entries, %s: finished", job.results)


PAGE = """<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>ICICI candles</title><style>body{font:16px/1.5 system-ui;max-width:34rem;margin:2rem auto;padding:0 1rem}
input{font:inherit;width:100%;box-sizing:border-box;padding:.6rem;margin:.3rem 0 1rem}
button{font:inherit;padding:.6rem 1.2rem}.note{background:#8882;padding:.8rem;border-radius:.4rem}</style>
<h1>Candles for the backtest</h1><p class="note">__STATUS__</p>
<h2>1. Log in to ICICI</h2><form method="post" action="/icici/open" target="_blank">
<label>ADMIN_PIN<input type="password" name="pin" autocomplete="off" required></label><button>Open ICICI login</button></form>
<h2>2. Paste the address, if needed</h2><p>Only if ICICI does not bring you back here by itself: copy the whole address of the page you land on.</p>
<form method="post" action="/icici/session"><label>Address<input name="pasted" autocomplete="off" required></label>
<label>ADMIN_PIN<input type="password" name="pin" autocomplete="off" required></label><button>Start download</button></form>"""


class Desk:
    """The scanner's side: the login page and the progress, over the same database."""
    def __init__(self, breeze=None):
        self.breeze = breeze or Breeze(Store(str(Path(cfg.DATA_DIR) / "candles.db")))
        self.years = {y: Store(str(Path(cfg.DATA_DIR) / f"candles-{y}.db")) for y in YEARS}

    def status(self):
        store = self.breeze.store
        plan = store.get("plan")
        return {"parts": {p: store.get("status " + p, {"state": "Starting", "problem": None})
                          for p in ("icici", "dhan", "backtest")},
                **{y: {p: st.get("status " + p, {"state": "Starting", "problem": None}) for p in ("dhan", "backtest")}
                   for y, st in self.years.items()},
                "logged_in": bool(self.breeze.token()), "calls_today": self.breeze.calls(),
                "candles": store.run("SELECT COALESCE(SUM(n), 0) FROM chunk")[0][0],
                "recheck": store.get("recheck", []), "compared": store.get("compared"),
                "stocks": {"icici": sorted(plan["icici"]), "dhan": plan["dhan"]} if plan else None}

    def page(self, message=""):
        s = self.status()
        text = [message] + [f"{p['state']}." + (f" Last problem: {p['problem']}." if p["problem"] else "")
                            for p in s["parts"].values()] + [f"{s['calls_today']:,} ICICI calls used today."]
        return PAGE.replace("__STATUS__", "<br>".join(html.escape(x) for x in text if x))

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
    first = Job(shared, Breeze(shared), Dhan())
    jobs = [first]
    for year in YEARS:
        jobs.append(EarlierYear(Store(str(Path(cfg.DATA_DIR) / f"candles-{year}.db")), Dhan(), jobs[-1].plan,
                                results=f"backtest-{year}.jsonl"))
        threading.Thread(target=jobs[-1].run, daemon=True).start()
    threading.Thread(target=compare_entries, args=(jobs,), daemon=True).start()
    first.run()
