"""
One-day test of ICICI's live 5-minute candles, beside the scanner. It only receives.

The scanner starts it as a separate low-priority process. On DAY it waits for the
day's ICICI login, joins the Nifty 500 in steps (to see if ICICI has a limit) and
writes down every candle message with the time it arrived. After the close it loads
the same candles from Dhan, slowly and with the scanner's saved token, and compares
them. The summary is at /api/icici/live. Nothing here places orders, logs in, or is
read by the scan. On any other day it ends at once.
"""
import base64
import csv
import io
import json
import logging
import os
import re
import statistics
import sys
import threading
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import httpx

import universe
from candles import now_ist
from config import cfg
from dhan import Dhan, DhanError
from icici_candles import MASTER, parse_codes

log = logging.getLogger("icici_live")
DAY = "2026-12-31"
SERVER, PATH = "https://breezeapi.icicidirect.com", "ohlcvstream"
EVENT = "5MIN"
STEPS = ((0, 50), (15, 150), (30, 300), (45, 10_000))      # minutes after the first join (from 09:15), stocks
OPEN, STOP, COMPARE = "09:15", "15:32", "15:45"
MAX_MESSAGES = 1_000_000            # about 90 MB; a safety stop for the scanner's disk
RESULT = "icici-live.json"


def parse_tokens(blob):
    """{ICICI short code: NSE token}"""
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = next(n for n in z.namelist() if re.search(r"(^|/)NSE\w*\.txt$", n, re.I))
        rows = csv.reader(io.StringIO(z.read(name).decode("utf-8", "replace")), skipinitialspace=True)
    head = [h.strip(' "').lower() for h in next(rows)]
    at, out = [head.index(c) for c in ("token", "shortname", "series")], {}
    for row in rows:
        if len(row) > max(at):
            token, code, series = (row[i].strip(' "').upper() for i in at)
            if code and token not in ("", "0") and (series == "EQ" or code not in out):
                out[code] = token
    return out


def candle(text):
    """(code, time on the candle, (open, high, low, close, volume)) or None."""
    p = [x.strip() for x in str(text).split(",")]
    try:
        low, high, opened, close, volume = map(float, p[2:7])
        return p[1].upper(), datetime.fromisoformat(p[7]), (opened, high, low, close, volume)
    except (ValueError, IndexError):
        return None


def spread(values):
    v = sorted(values)
    return {"median": round(statistics.median(v), 1), "p95": round(v[int(0.95 * (len(v) - 1))], 1),
            "max": round(v[-1], 1)} if v else None


class LiveTest:
    def __init__(self, clock=now_ist, sleep=time.sleep, server=SERVER, folder=None):
        self.clock, self.sleep, self.server = clock, sleep, server
        self.folder = Path(folder or cfg.DATA_DIR)
        self.raw = self.folder / f"icici-live-{DAY}.csv"
        self.lock = threading.Lock()
        self.stocks, self.joined, self.secret = [], [], []      # stocks: (symbol, code, token)
        self.joined_at = 0.0
        self.first_join, self.steps, self.events, self.odd = None, [], [], {}
        self.seen, self.messages, self.samples = {}, 0, []      # (code, time): [first, last, count, values]
        self.compared = None
        self.out = None
        self.cap, self.drops = 10_000, 0         # fewer stocks after ICICI keeps closing a bigger set

    # ------------------------------------------------------------ messages
    def note(self, text):
        for s in self.secret:
            text = text.replace(s, "***")
        log.info("%s", text)
        self.events = [*self.events, f"{self.clock():%H:%M:%S} {text[:200]}"][-200:]

    def take(self, arrived, text):
        got = candle(text)
        if not got:
            self.odd["unreadable"] = self.odd.get("unreadable", 0) + 1
            return
        code, at, values = got
        old = self.seen.get((code, at))
        self.seen[code, at] = [old[0] if old else arrived, arrived, old[2] + 1 if old else 1, values]
        self.messages += 1

    def on_candle(self, data, *_):
        arrived, text = self.clock(), str(data).replace("\n", " ")
        with self.lock:
            if self.messages >= MAX_MESSAGES:
                return
            self.take(arrived, text)
            if len(self.samples) < 20:
                self.samples.append(f"{arrived:%H:%M:%S.%f} {text[:200]}")
            if self.out:
                self.out.write(f"{arrived.isoformat()} {text}\n")

    def reload(self):
        """Messages from before a restart on the same day."""
        if self.raw.exists():
            for line in self.raw.read_text().splitlines():
                when, _, text = line.partition(" ")
                try:
                    self.take(datetime.fromisoformat(when), text)
                except ValueError:
                    pass

    # ------------------------------------------------------------- summary
    def labelled(self):
        """Is the time on a candle its start or its end? Told from how long after it the message came."""
        lags = [(v[1] - at).total_seconds() for (_c, at), v in self.seen.items()]
        return None if not lags else "start" if statistics.median(lags) >= 240 else "end"

    def summary(self):
        with self.lock:
            seen, label = dict(self.seen), self.labelled()
        ends = timedelta(minutes=5 if label == "start" else 0)
        bars = {}
        for (code, at), v in seen.items():
            if at.date().isoformat() == DAY:
                bars.setdefault(at, []).append(((v[0] - at - ends).total_seconds(), (v[1] - at - ends).total_seconds(),
                                                v[2]))
        return {"day": DAY, "updated": self.clock().isoformat(timespec="seconds"), "stocks": len(self.stocks),
                "joined": len(self.joined), "steps": self.steps, "messages": self.messages,
                "stocks_seen": len({c for c, _ in seen}), "time_on_candle_is": label,
                "silent": sorted(s for s, c, _t in self.joined if c not in {k[0] for k in seen})[:60],
                "bars": [{"time": f"{at:%H:%M}", "stocks": len(r), "messages": sum(x[2] for x in r),
                          "first_seconds": spread([x[0] for x in r]), "last_seconds": spread([x[1] for x in r])}
                         for at, r in sorted(bars.items())],
                "samples": self.samples, "other_messages": self.odd, "events": self.events, "dhan": self.compared}

    def save(self):
        if self.out:
            with self.lock:
                self.out.flush()
        tmp = self.folder / (RESULT + ".tmp")
        tmp.write_text(json.dumps(self.summary()))
        tmp.replace(self.folder / RESULT)

    # ---------------------------------------------------------- connection
    def session(self):
        """(user, key) of today's ICICI login, or None. The scanner writes this file."""
        try:
            d = json.loads((self.folder / "icici_session.json").read_text())
            user, _, key = base64.b64decode(d["token"]).decode("ascii").partition(":")
            return (user, key) if d["day"] == DAY and user and key else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def load_stocks(self):
        blob = httpx.get(MASTER, timeout=90, follow_redirects=True).raise_for_status().content
        codes, tokens = parse_codes(blob), parse_tokens(blob)
        names = sorted(universe.nifty500())
        names = [n for i in range(10) for n in names[i::10]]        # each step gets a mix of the alphabet
        self.stocks = [(n, codes[n], tokens[codes[n]]) for n in names if tokens.get(codes.get(n))]
        self.note(f"{len(self.stocks)} of {len(names)} stocks have an ICICI token")

    def wanted(self):
        now = self.clock()
        if self.first_join is None:
            self.first_join = now
        start = max(self.first_join, datetime.fromisoformat(f"{DAY} {OPEN}"))
        minutes = (now - start).total_seconds() / 60
        return min(self.cap, len(self.stocks), max(n for after, n in STEPS if after <= max(minutes, 0)))

    def join_more(self, sio):
        n = self.wanted()
        if n > len(self.joined):
            for s in self.stocks[len(self.joined):n]:
                sio.emit("join", "4.1!" + s[2])
                self.joined.append(s)
                self.sleep(0.02)
            self.joined_at = time.monotonic()
            if n > max((s["stocks"] for s in self.steps), default=0):
                self.steps.append({"time": f"{self.clock():%H:%M:%S}", "stocks": n})
            self.note(f"Joined {n} stocks")

    def connect(self, who):
        import socketio
        self.secret = list(who)
        sio = socketio.Client(reconnection=False, logger=False, engineio_logger=False)
        sio.on(EVENT, self.on_candle)

        @sio.on("*")
        def other(event, *_):
            self.odd[str(event)[:40]] = self.odd.get(str(event)[:40], 0) + 1

        sio.connect(self.server, socketio_path=PATH, headers={"User-Agent": "python-socketio[client]/socket"},
                    auth={"user": who[0], "token": who[1]}, transports=["websocket"], wait_timeout=10)
        return sio

    def dropped(self):
        """Three quick endings after joining the same number: go back to the step before."""
        n = len(self.joined)
        self.drops = self.drops + 1 if n and time.monotonic() - self.joined_at < 90 else 0
        smaller = [k for _, k in STEPS if k < n]
        if self.drops >= 3 and smaller:
            self.cap, self.drops = max(smaller), 0
            self.note(f"ICICI kept closing {n} stocks; going on with {self.cap}")

    def at(self, hhmm):
        return self.clock() >= datetime.fromisoformat(f"{DAY} {hhmm}")

    def receive(self):
        """Until STOP. A lost connection is opened again with whatever login is current."""
        saved, fails, waiting = 0.0, 0, False
        while not self.at(STOP):
            who = self.session()
            if not who:
                if not waiting:
                    self.note("Waiting for today's ICICI login")
                    self.save()
                waiting = True
                self.sleep(5)
                continue
            waiting, sio = False, None
            try:
                sio = self.connect(who)
                self.note("Connected to ICICI's candle feed")
                self.joined, began = [], time.monotonic()
                while sio.connected and not self.at(STOP) and self.session() == who:
                    self.join_more(sio)
                    if time.monotonic() - saved > 30:
                        saved = time.monotonic()
                        self.save()
                    if time.monotonic() - began > 60:
                        fails = 0
                    self.sleep(1)
                if not self.at(STOP):
                    self.note(f"Connection ended with {len(self.joined)} stocks joined")
                    self.dropped()
            except Exception as exc:            # a test must never take the scanner's log hostage
                self.note(f"{type(exc).__name__}: {exc}")
            finally:
                if sio:
                    try:
                        sio.disconnect()
                    except Exception:
                        pass
            self.save()
            fails += 1
            if not self.at(STOP):
                self.sleep(min(5 * 2 ** min(fails, 6), 300))

    # ------------------------------------------------------------- compare
    def compare(self, dhan):
        """ICICI's last message for each candle against Dhan's candle, for both readings of ICICI's time."""
        token = dhan._saved()
        if not token or not dhan._works(token):
            raise DhanError("waiting for the scanner's Dhan login")
        ids, _ = dhan.instruments()
        shifts = {"start": timedelta(0), "end": timedelta(minutes=5)}
        tally = {k: {"compared": 0, "ohlc_same": 0, "ohlc_within_0.05%": 0, "volume_same": 0, "volume_within_1%": 0,
                     "open_same": 0, "high_same": 0, "low_same": 0, "close_same": 0, "examples": []} for k in shifts}
        missing, expected, failed, used = 0, 0, [], 0
        first_day = datetime.fromisoformat(DAY)
        got = {}
        for (code, at), v in self.seen.items():
            got.setdefault(code, {})[at] = v[3]
        label = self.labelled() or "start"
        for sym, code, _t in self.stocks:
            if code not in got or sym not in ids:
                continue
            try:
                f = dhan.candles(ids[sym][0], first_day.replace(hour=9, minute=15), first_day.replace(hour=15, minute=30))
            except DhanError as exc:
                if getattr(exc, "is_auth", False):
                    raise
                failed.append(sym)
                continue
            used += 1
            begun = min(got[code])
            for row in f.itertuples(index=False):
                d, at = (row.open, row.high, row.low, row.close, row.volume), row.timestamp.to_pydatetime()
                if at + shifts[label] >= begun:
                    expected += 1
                    missing += at + shifts[label] not in got[code]
                for k, shift in shifts.items():
                    i = got[code].get(at + shift)
                    if i:
                        self.score(tally[k], sym, at, i, d)
        self.compared = {"stocks": used, "failed": failed, "candles_expected": expected, "missing_at_icici": missing,
                         "time_read_as": max(tally, key=lambda k: tally[k]["ohlc_same"]), "result": tally}

    @staticmethod
    def score(t, sym, at, i, d):
        same = [abs(a - b) < 0.001 for a, b in zip(i, d)]
        t["compared"] += 1
        for name, ok in zip(("open", "high", "low", "close", "volume"), same):
            t[name + "_same"] += ok
        t["ohlc_same"] += all(same[:4])
        t["ohlc_within_0.05%"] += all(abs(a - b) <= 0.0005 * b for a, b in zip(i[:4], d[:4]))
        t["volume_within_1%"] += abs(i[4] - d[4]) <= 0.01 * max(d[4], 1)
        if not all(same) and len(t["examples"]) < 40 and t["compared"] % 7 == 0:
            t["examples"].append([sym, f"{at:%H:%M}", list(i), [float(x) for x in d]])

    def finished(self):
        try:
            d = json.loads((self.folder / RESULT).read_text())
            return d["day"] == DAY and bool(d["dhan"])
        except (OSError, ValueError, KeyError):
            return False

    def retry(self, what, wait, tries=20):
        for _ in range(tries):
            try:
                what()
                return True
            except Exception as exc:
                self.note(f"{type(exc).__name__}: {exc}")
                self.save()
                self.sleep(wait)
        return False

    def run(self, dhan=None):
        if self.clock().date().isoformat() > DAY or self.finished():
            return
        while not self.at("08:30"):
            self.sleep(60)
        self.reload()
        if not self.retry(self.load_stocks, 60):
            return
        with open(self.raw, "a", buffering=1 << 16) as self.out:
            self.receive()
        self.out = None
        while not self.at(COMPARE):
            self.sleep(10)
        if self.seen:
            self.retry(lambda: self.compare(dhan or Dhan()), 120)
        self.save()


if __name__ == "__main__":
    os.nice(19)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    for noisy in ("httpx", "socketio", "engineio", "websocket"):
        logging.getLogger(noisy).setLevel(logging.ERROR)
    LiveTest().run()
