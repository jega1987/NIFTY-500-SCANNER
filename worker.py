"""
The scanner's daily loop, one thread (a scan downloads its candles on a few more):

  08:45   log in, load the Nifty 500 list and 30 days of 5-minute candles
  +0:03   after every 5-minute mark (09:20-15:15): one price request covers all
          500 stocks; those above a squeeze box get their exact candles from
          Dhan and the full set of checks, the likeliest first, each decided at once
  hourly  after each 1-hour bar completes, every stock's candles are refreshed,
          so its box is ready before the next mark
  always  prices every 10 seconds; open trades follow the exit rules
"""
import logging
import threading
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta

import pandas as pd

import ordertest
import rules
import universe
from breeze import Breeze
from candles import closed_by, hhmm, merge, now_ist
from config import cfg
from dhan import DhanError, norm
from orders import Orders

log = logging.getLogger("worker")
OPEN, CLOSE = hhmm("09:15"), hhmm("15:30")


class Worker:
    def __init__(self, dhan, store, clock=now_ist, sleep=time.sleep, get_list=universe.nifty500, icici=None):
        self.dhan, self.store, self.clock, self.sleep, self.get_list = dhan, store, clock, sleep, get_list
        self.icici = icici or Breeze(clock=clock)
        self.orders = Orders(dhan, store, self.icici)
        self.lock = threading.RLock()       # guards what the dashboard reads
        self.day = self.ready_day = None
        self.stocks, self.frames, self.boxes, self.prices = {}, {}, {}, {}
        self.indices, self.index_frames, self.trends = {}, {}, {}
        self.queue, self.queued_hour, self.last_mark = [], None, None
        self.extras = []                    # dashboard-only work, done when nothing else waits
        self.checks, self.tape = {}, {}
        self.next_holiday_check = None
        self.vix, self.sessions = None, []
        self.next_poll = 0.0
        self.pool = ThreadPoolExecutor(cfg.SCAN_THREADS, thread_name_prefix="candles")
        self.volumes = (None, {})           # (mark, {symbol: volume today}) at the last scan
        self.has_volumes = True
        self.old_breaks = {}                # symbol: the last mark at which its breakout was too old
        self.priced_at = None               # when Dhan last answered with prices
        self.polled = []                    # index ids that share the price poll
        self.trades = store.trades(active=True)
        self.status = {"state": "Starting", "error": None, "last_scan": None, "scan": None,
                       "unmapped": [], "no_data": []}

    def note(self, state=None, error=False, **kw):
        with self.lock:
            if state:
                self.status["state"] = state
            if error is not False:
                self.status["error"] = error
            self.status.update(kw)

    # ------------------------------------------------------------ the loop
    def run(self):
        while True:
            try:
                self.sleep(self.step())
            except DhanError as exc:
                log.error("%s", exc)
                self.note(error=str(exc))
                # A refused PIN or code is not repeated quickly: Dhan can lock the account.
                self.sleep(self.pause(exc, 30 if self.day is None else 3))
                if exc.is_auth and self.day:
                    try:
                        self.dhan.login()
                    except DhanError as again:
                        log.error("%s", again)
                        self.note(error=str(again))
                        self.sleep(self.pause(again, 30))
            except Exception as exc:
                log.exception("Unexpected error")
                self.note(error=f"{type(exc).__name__}: {exc}")
                self.sleep(10)

    @staticmethod
    def pause(exc, normal):
        """Seconds to wait after a failure."""
        return {"login": 600, "soon": 125}.get(exc.code, normal)

    def step(self):
        """Do the most urgent thing. Returns how long to rest afterwards."""
        now = self.clock()
        if self.day != now.date():
            if now.weekday() >= 5 and self.ready_day:
                self.note("Weekend")
                return 60
            if now.time() < hhmm(cfg.PREMARKET) and self.ready_day:
                self.note("Waiting for the pre-market load")
                return 20
            self.start_day(now)
            return 0
        if now.weekday() >= 5 or not OPEN <= now.time() < CLOSE:
            if self.queue:
                self.refresh_one(now)
                return 0
            if self.extras:
                self.extra(now)
                return 0
            self.note("Market closed" if now.time() >= CLOSE or now.weekday() >= 5 else "Ready for the open")
            return 5
        if now.time() >= hhmm("09:21") and not self.traded_today(now):
            self.note("No trading today")
            return 20
        mark = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
        if (mark != self.last_mark and now >= mark + timedelta(seconds=cfg.SCAN_DELAY_SEC)
                and hhmm(cfg.FIRST_SCAN) <= mark.time() <= hhmm(cfg.LAST_SCAN)):
            self.scan(mark)                 # if this fails, the same mark is tried again
            self.last_mark = mark
            return 0
        if time.monotonic() >= self.next_poll:
            real = any(t.get("live") and not t["live"]["done"] for t in self.trades)
            self.next_poll = time.monotonic() + (2 if real else cfg.PRICE_POLL_SEC)
            self.poll(now)
            return 0
        hour = self.last_hour(now)
        if OPEN < hour.time() < hhmm(cfg.LAST_SCAN) and self.queued_hour != hour and mark == self.last_mark:
            self.queued_hour = hour
            self.queue = sorted((s for s, v in self.stocks.items() if not v.get("skip")),
                                key=lambda s: s not in self.boxes)
        if self.queue:
            self.refresh_one(now)
            return 0
        if self.extras:
            self.extra(now)
            return 0
        self.note("Scanning every 5 minutes")
        return 0.5

    @staticmethod
    def last_hour(now):
        """When the latest 1-hour bar completed (10:15, 11:15, ...)."""
        at = now.replace(minute=15, second=0, microsecond=0)
        return at if now >= at else at - timedelta(hours=1)

    # -------------------------------------------------------- start of day
    def start_day(self, now):
        began = now
        self.note("Logging in to Dhan")
        self.dhan.login()
        log.info("Logged in to Dhan%s", " with the shared login" if getattr(self.dhan, "shares", bool)() else "")
        self.note("Loading the Nifty 500 list")
        members = self.get_list()
        ids, self.indices = self.dhan.instruments()
        self.stocks = {s: {"sid": ids[s][0], "tick": ids[s][1], "industry": ind}
                       for s, ind in members.items() if s in ids}
        missing = sorted(set(members) - set(ids))
        self.frames, self.boxes, self.index_frames, self.trends = {}, {}, {}, {}
        self.extras, self.checks = [], {}
        self.next_holiday_check = self.last_mark = None
        self.vix = self.load_vix(now)
        self.sessions = self.load_sessions(now)
        self.load_tape(now)
        failed = []
        for i, sym in enumerate(self.stocks):
            if i % 10 == 0:
                self.note(f"Loading candles, {i} of {len(self.stocks)}")
                now = self.clock()
                if self.trades and now.weekday() < 5 and OPEN <= now.time() < CLOSE and self.traded_today(now):
                    self.poll(now)                 # a restart in market hours: open trades come first
            try:
                self.load(sym, now, now - timedelta(days=cfg.HISTORY_DAYS))
            except DhanError as exc:
                if exc.is_auth:
                    raise
                failed.append(sym)
        if len(failed) > len(self.stocks) / 2:
            raise DhanError(f"Dhan returned no candles for {len(failed)} of {len(self.stocks)} stocks")
        self.queue = list(failed)
        fresh = self.last_hour(began)       # an hour bar may have completed during a midday load
        self.queued_hour = fresh if fresh == self.last_hour(self.clock()) else None
        self.day = self.ready_day = now.date()
        self.plan_extras(now, fetch=False)
        self.note("Ready", error=None, unmapped=missing, no_data=sorted(
            s for s in self.stocks if len(self.frames.get(s, ())) == 0))
        log.info("Ready: %d stocks, %d skipped on price, %d without candles", len(self.stocks), self.skipped(),
                 len(self.status["no_data"]))

    def load_vix(self, now):
        sid = self.indices.get(norm("INDIA VIX"))
        try:
            rows = self.dhan.daily_closes(sid, now.date() - timedelta(days=260), now.date()) if sid else []
        except DhanError as exc:
            log.warning("India VIX not available: %s", exc)
            rows = []
        return rules.vix_percentile([c for d, c in rows if d < now.date()])

    def load_sessions(self, now):
        f = self.dhan.candles(self.indices[norm("NIFTY")], now - timedelta(days=20), now, index=True)
        return sorted(set(f["timestamp"].dt.date))

    def traded_today(self, now):
        """Holidays need no calendar: on one, the NIFTY has no candles."""
        if self.sessions and self.sessions[-1] == now.date():
            return True
        if self.next_holiday_check and now < self.next_holiday_check:
            return False
        self.sessions = self.load_sessions(now)     # if this fails, it is asked again, not taken for a holiday
        self.next_holiday_check = now + timedelta(minutes=2 if now.time() < hhmm("10:00") else 30)
        return self.sessions[-1:] == [now.date()]

    # ------------------------------------------------------------- candles
    def load(self, sym, now, start=None):
        """Fetch candles from `start` (default: this morning) and rebuild the box."""
        old = self.frames.get(sym)
        if start is None:
            start = now.replace(hour=9, minute=15, second=0, microsecond=0)
        new = closed_by(self.dhan.candles(self.stocks[sym]["sid"], start, now), now)
        df = merge(old, new)
        if df is None or df.empty:
            return df
        df = df.tail(cfg.HISTORY_BARS + 75).reset_index(drop=True)
        next_open = max(df["timestamp"].iloc[-1] + pd.Timedelta(minutes=5),
                        pd.Timestamp(now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)))
        days = df["timestamp"].dt.normalize()
        turnover = float((df["close"] * df["volume"]).sum() / days.nunique() / 1e7)
        box = []
        # Out of the price range means no box, so no new buys. Open trades do not use the box.
        skip = rules.tradable_price(df, now.date()) is False
        if not skip and turnover >= cfg.MIN_TURNOVER_CR:
            box = rules.coil_boxes(df, next_open)
        with self.lock:
            self.frames[sym] = df
            self.stocks[sym].update(turnover=round(turnover, 1), skip=skip, usual=float(df["volume"].mean()))
            if box:
                self.boxes[sym] = box
            else:
                self.boxes.pop(sym, None)
            self.prices.setdefault(sym, float(df["close"].iloc[-1]))
        return df

    def skipped(self):
        return sum(bool(v.get("skip")) for v in self.stocks.values())

    def refresh_one(self, now):
        sym = self.queue.pop(0)
        start = None if sym in self.frames else now - timedelta(days=cfg.HISTORY_DAYS)
        self.note(f"Refreshing 1-hour boxes, {len(self.queue)} left")
        try:
            self.load(sym, now, start)
        except DhanError as exc:
            if exc.is_auth:
                raise
            log.warning("%s not refreshed: %s", sym, exc)

    # ---------------------------------------------------------------- scan
    def scan(self, mark):
        """
        Check every stock above a box, the likeliest first, and decide on each as soon as its
        candle is in: a late decision can find the price back inside the box.
        """
        self.note("Scanning")
        t0, busy = time.monotonic(), getattr(self.dhan, "throttled", 0)
        volumes = {}
        self.update_prices(volumes)
        held = {t["symbol"] for t in self.trades if t["status"] != "CLOSED"}
        # A breakout must still be above its box at the live price to be taken,
        # so stocks at or below every box they could be breaking are done here.
        above = [s for s, bx in self.boxes.items() if s not in held
                 and self.prices.get(s, 0) > min(b["hi"] for b in bx) * 0.999]
        queue = deque(self.likeliest(above, mark, volumes))
        waiting, running, tries, late = [], {}, Counter(), []
        passed, first, took, bar = 0, None, [], pd.Timestamp(mark) - pd.Timedelta(minutes=5)
        try:
            while queue or waiting or running:
                now = time.monotonic()
                queue.extendleft([s for at, s in reversed(waiting) if at <= now])
                waiting = [w for w in waiting if w[0] > now]
                while queue and len(running) < cfg.SCAN_THREADS:
                    sym = queue.popleft()
                    running[self.pool.submit(self.timed_load, sym)] = sym
                if not running:
                    self.sleep(max(.05, min(at for at, _s in waiting) - now))
                    continue
                setups = []
                for job in wait(running, return_when=FIRST_COMPLETED)[0]:
                    sym = running.pop(job)
                    try:
                        df, secs = job.result()
                        took.append(secs)
                        df = closed_by(df, mark)
                    except DhanError as exc:
                        if exc.is_auth:
                            raise
                        df = None
                    if df is None or df.empty or df["timestamp"].iloc[-1] != bar:
                        # A candle can take a few seconds to appear at Dhan. The others go on meanwhile.
                        if tries[sym] < len(cfg.CANDLE_WAITS):
                            waiting.append((time.monotonic() + cfg.CANDLE_WAITS[tries[sym]], sym))
                            tries[sym] += 1
                        else:
                            late.append(sym)
                        continue
                    setup, reason, meta = rules.check(sym, df)
                    self.old_breaks[sym] = mark if meta.get("coil_state") == "stale" else None
                    if setup:
                        setups.append(setup)
                    elif meta.get("coil_state") == "breakout" and meta.get("direction") == "LONG":
                        self.store.decide(mark, sym, reason, meta["scores"].get("composite"))
                if setups:
                    passed += len(setups)
                    self.take(setups, mark)
                    first = first if first is not None else time.monotonic() - t0
        finally:
            for job in running:
                job.cancel()
        for sym in late:
            self.store.decide(mark, sym, f"No {bar:%H:%M} candle from Dhan (no trades in it, or late)")
        secs = time.monotonic() - t0
        self.note(error=None, last_scan=mark.isoformat(), scan={
            "stocks": len(self.stocks) - self.skipped(), "coils": len(self.boxes), "above": len(above),
            "passed": passed, "late": len(late), "secs": round(secs, 1)})
        if above:
            log.info("Scan %s: %d stocks in %.1fs%s; a request took %.2fs, %d asked again, %d never came, "
                     "Dhan was busy %d times", f"{mark:%H:%M}", len(above), secs,
                     "" if first is None else f", first decision after {first:.1f}s",
                     sum(took) / max(len(took), 1), sum(tries.values()), len(late),
                     getattr(self.dhan, "throttled", 0) - busy)
        self.plan_extras(mark)

    def timed_load(self, sym):
        t = time.monotonic()
        return self.load(sym, self.clock()), time.monotonic() - t

    def likeliest(self, above, mark, volumes):
        """
        The order of checking: new breakouts before those the last scan found too old, then by the
        volume since the last scan against the stock's usual 5 minutes. It only orders; all are checked.
        """
        by_sid = {v["sid"]: s for s, v in self.stocks.items()}
        now = {by_sid[sid]: v for sid, v in volumes.items() if sid in by_sid}
        at, before = self.volumes
        self.volumes = (mark, now)
        recent = at is not None and mark - at <= timedelta(minutes=10)
        opening = mark.time() <= hhmm("09:25")

        def surge(s):
            if s not in now or not (opening or recent):
                return 0.0
            return (now[s] - (before.get(s, 0) if recent else 0)) / max(self.stocks[s].get("usual", 0), 1)
        last = mark - timedelta(minutes=5)
        return sorted(above, key=lambda s: (self.old_breaks.get(s) == last, -surge(s)))

    def take(self, setups, mark):
        """Gates that need more than the stock itself, then record the signals."""
        for s in setups:
            s["sector"], s["bias"] = self.sector(s["symbol"], mark)
        # Same ranking as the F&O scanner: score, sector for / against, weak ADX.
        setups.sort(key=lambda s: -(s["score"] + 0.1 * (s["bias"] or 0) - 0.1 * bool(s["meta"].get("adx_low"))))
        self.update_prices()
        now = self.clock()
        today = sum(t.get("mode") != "test" for t in self.store.trades(since=now.date().isoformat()))
        for s in setups:
            levels, why = None, None
            if self.store.get("paused"):
                why = "Signals are paused (kill switch)"
            elif cfg.VIX_GATE and self.vix is not None and self.vix < cfg.VIX_PCT_MIN:
                why = f"India VIX is at the {self.vix:.0f}th percentile, below {cfg.VIX_PCT_MIN:.0f}"
            elif cfg.SECTOR_GATE and s["bias"] == -1:
                why = f"Sector against the trade ({s['sector']})"
            elif cfg.MAX_SIGNALS_PER_DAY and today >= cfg.MAX_SIGNALS_PER_DAY:
                why = f"Daily limit of {cfg.MAX_SIGNALS_PER_DAY} signals reached"
            else:
                levels, why = rules.price(s, self.prices[s["symbol"]])
            if not levels:
                self.store.decide(mark, s["symbol"], why, s["score"])
                continue
            t = rules.new_trade(s, levels, now)
            t["mode"] = self.mode()
            self.store.save(t)
            today += 1
            if t["mode"] == "real":
                info = self.stocks[s["symbol"]]
                self.orders.open(t, info["sid"], info["tick"], self.trades, self.clock())
            with self.lock:
                self.trades.append(t)
            log.info("BUY %s at %s, stop %s, targets %s / %s / %s (%s)", t["symbol"], t["entry"], t["sl"],
                     t["tp1"], t["tp2"], t["tp3"], t["mode"])

    def sector(self, sym, mark):
        name, sid = universe.sector_index(sym, self.stocks[sym]["industry"], self.indices)
        if not sid:
            return None, None
        at, bias, _change = self.index_frames.get(sid, (None, None, None))
        if at != mark:
            change = None
            try:
                f = closed_by(self.dhan.candles(sid, mark - timedelta(days=12), mark, index=True), mark)
                bias, change = rules.sector_bias(f), rules.day_change(f)
            except DhanError as exc:
                log.warning("%s not available: %s", name, exc)
                bias = None
            with self.lock:
                self.index_frames[sid] = (mark, bias, change)
        return name, bias

    # ------------------------------------------------- extras for the dashboard
    def plan_extras(self, mark, fetch=True):
        """Queue a refresh of the sector status and checks of the nearest breakouts."""
        near = [r["symbol"] for r in self.ready()[:cfg.READY_CHECKS]]
        self.extras = [("sector", s, mark) for s in near] + [("check", s, fetch) for s in near]

    def extra(self, now):
        kind, sym, arg = self.extras.pop(0)
        try:
            if kind == "sector":
                self.sector(sym, arg)       # one request per sector: the rest reuse it
                return
            df = self.load(sym, now) if arg else self.frames.get(sym)
            box = next((b for b in self.boxes.get(sym, []) if b["current"]), None)
            got = rules.readiness(df, box["hi"]) if box and df is not None else None
            with self.lock:
                self.checks[sym] = got
        except DhanError as exc:
            if exc.is_auth:
                raise
            log.warning("%s checks not refreshed: %s", sym, exc)

    def load_tape(self, now):
        """Nifty and Bank Nifty for the top of the page. Missing data only leaves them blank."""
        tape = {}
        for label, names in (("Nifty 50", ["NIFTY", "NIFTY 50"]), ("Bank Nifty", ["BANKNIFTY", "NIFTY BANK"])):
            sid = next((self.indices[norm(n)] for n in names if norm(n) in self.indices), None)
            if not sid:
                continue
            try:
                closes = self.dhan.daily_closes(sid, now.date() - timedelta(days=15), now.date())
            except DhanError as exc:
                log.warning("%s closes not available: %s", label, exc)
                closes = []
            tape[sid] = {"name": label, "closes": closes, "price": closes[-1][1] if closes else None,
                         "move": None, "at": None, "live": 0.0}
        with self.lock:
            self.tape = tape
        try:
            got = self.dhan.prices([], list(tape)) if tape else {}
        except DhanError as exc:
            log.warning("Index prices not available: %s", exc)
            got = {}
        self.polled = [s for s in tape if ("IDX_I", s) in got]      # only what Dhan answers joins the poll
        self.poll_tape(got)

    def index_ids(self):
        with self.lock:
            return list(self.tape)

    def tick(self, sid, price, live=True):
        with self.lock:
            t = self.tape.get(sid)
            if not t or price <= 0:
                return
            if live:
                t["live"] = time.monotonic()
            if t["price"] is not None and price != t["price"]:
                t["move"] = round(price - t["price"], 2)
            t["price"], t["at"] = price, self.clock().isoformat(timespec="seconds")

    def poll_tape(self, got):
        """The poll fills in only while the live feed is silent."""
        for sid in self.polled:
            if ("IDX_I", sid) in got and time.monotonic() - self.tape[sid]["live"] > 15:
                self.tick(sid, got["IDX_I", sid], live=False)

    def market_hours(self):
        now = self.clock()
        if now.weekday() >= 5 or not hhmm("09:00") <= now.time() < hhmm("15:35"):
            return False
        return now.time() < hhmm("09:21") or self.sessions[-1:] == [now.date()]

    def ticks(self):
        """What the page asks for every second."""
        with self.lock:
            out = []
            for t in self.tape.values():
                last = self.sessions[-1] if self.sessions else None
                prev = next((c for d, c in reversed(t["closes"]) if last and d < last), None)
                out.append({"name": t["name"], "price": t["price"], "prev": prev, "move": t["move"], "at": t["at"],
                            "live": bool(t["live"]) and time.monotonic() - t["live"] < 15})
        return out

    # -------------------------------------------------------- open trades
    def update_prices(self, volumes=None):
        by_sid = {v["sid"]: s for s, v in self.stocks.items()}
        for t in self.trades:                    # a held stock can leave the index
            if t["symbol"] not in self.stocks and t.get("live"):
                by_sid[t["live"]["sid"]] = t["symbol"]
        if volumes is None or not self.has_volumes:
            got = self.dhan.prices(list(by_sid), self.polled)
        else:
            try:
                got = self.dhan.prices(list(by_sid), self.polled, volumes)
            except DhanError as exc:
                if exc.is_auth or exc.uncertain or exc.status == 429:
                    raise
                log.warning("No volumes with the prices (%s): scans are ordered without them", exc)
                self.has_volumes = False
                got = self.dhan.prices(list(by_sid), self.polled)
        self.poll_tape(got)
        with self.lock:
            self.prices.update({by_sid[sid]: p for sid, p in got.items() if sid in by_sid})
        self.priced_at = self.clock()

    def poll(self, now):
        self.update_prices()
        if self.store.get("close_all"):
            for t in self.trades:
                if t["status"] != "CLOSED":
                    rules.close(t, self.prices.get(t["symbol"], t["ltp"]), "Kill switch", now)
                    self.store.save(t)
            self.store.set("close_all", False)
        wanted = self.store.get("test_buy")
        if wanted:
            self.store.set("test_buy", None)    # first, so that nothing can send it twice
            ordertest.begin(self, wanted, now)
        for t in list(self.trades):
            sym = t["symbol"]
            ltp = self.prices.get(sym)
            held = sum(1 for d in self.sessions if d.isoformat() > t["opened"][:10])
            if t.get("mode") == "test":
                t["ltp"] = ltp or t["ltp"]
                if t["live"]:
                    ordertest.advance(self, t, now, held)
                else:                           # stopped before anything was sent
                    rules.close(t, t["ltp"], "Order test", now)
            elif ltp and t["status"] != "CLOSED":
                t["ltp"] = ltp
                rules.manage(t, ltp, now, self.trend(sym, now), held)
                self.store.save(t)
            elif ltp:
                t["ltp"] = ltp
            if t.get("live") and t.get("mode") != "test":
                self.orders.sync(t, now, held)
            if t["status"] == "CLOSED" and not (t.get("live") and not t["live"]["done"]):
                self.store.save(t)
                with self.lock:
                    self.trades.remove(t)

    def trend(self, sym, now):
        """Supertrend on completed 15-minute bars, fetched once per bar for held stocks."""
        if sym not in self.stocks:
            return None
        bar = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
        at, value = self.trends.get(sym, (None, None))
        if at != bar and now >= bar + timedelta(seconds=cfg.SCAN_DELAY_SEC + 5):
            try:
                value = rules.trail(self.load(sym, now))
                self.trends[sym] = (bar, value)
            except DhanError as exc:
                if exc.is_auth:
                    raise
                log.warning("%s trail not updated: %s", sym, exc)
        return value

    # ------------------------------------------------------- the dashboard
    def mode(self):
        return self.store.get("mode", "shadow")

    def broker_state(self):
        """For the page: who gets real orders, and whether an ICICI login is missing."""
        held = any(t.get("live") and not t["live"]["done"] and t["live"].get("broker") == "icici" for t in self.trades)
        uses, ok = cfg.ORDER_BROKER == "icici" or held, self.icici.ready()
        return {"name": "ICICI" if cfg.ORDER_BROKER == "icici" else "Dhan", "icici": uses, "icici_ok": ok, "link": self.icici.link(),
                "icici_needed": not ok and (held or (cfg.ORDER_BROKER == "icici" and self.mode() == "real"))}

    def ready(self):
        """Stocks inside a qualifying box, nearest to an upside breakout first."""
        out = []
        with self.lock:
            for sym, bx in self.boxes.items():
                b, p = next((x for x in bx if x["current"]), None), self.prices.get(sym)
                if b and p and b["lo"] <= p <= b["hi"]:
                    name, sid = universe.sector_index(sym, self.stocks[sym]["industry"], self.indices)
                    _at, bias, change = self.index_frames.get(sid, (None, None, None))
                    out.append({"symbol": sym, "price": p, "hi": b["hi"], "lo": b["lo"], "bars": b["bars"],
                                "dist": round((b["hi"] - p) / p * 100, 2), "since": b["start"].isoformat(),
                                "checks": self.checks.get(sym), "sector": name, "bias": bias, "change": change})
        return sorted(out, key=lambda r: r["dist"])

    def pnl(self):
        """Every trade, cut down to what the P&L tab adds up."""
        keep = ("id", "symbol", "opened", "closed", "status", "mode", "entry", "sl", "exit", "ltp", "r", "exit_reason")
        rows = []
        for t in self.store.trades():
            if t.get("mode") == "test":
                continue
            row, v = {k: t.get(k) for k in keep}, t.get("live")
            if v:                           # a real trade: rupees actually paid and received
                row.update(bought=v["bought"], cash=round(v["cash"] + v["held"] * t["ltp"], 2), done=v["done"])
            rows.append(row)
        return {"trades": rows, "capital": self.orders.capital()}

    def view(self):
        today = self.clock().date().isoformat()
        with self.lock:
            status = dict(self.status, vix=self.vix, count=len(self.stocks), skipped=self.skipped(),
                          price_range=[cfg.MIN_STOCK_PRICE, cfg.MAX_STOCK_PRICE])
        ready = self.ready()
        return {"need": {"bars": cfg.MIN_SQUEEZE_BARS, "volume": cfg.VOLUME_MULT, "adx": cfg.ADX_THRESHOLD,
                         "score": cfg.MIN_COMPOSITE},
                "now": self.clock().isoformat(timespec="seconds"), "status": status, "mode": self.mode(),
                "paused": bool(self.store.get("paused")), "capital": self.orders.capital(),
                "broker": self.broker_state(), "ready": ready,
                "trades": [t for t in self.store.trades() if t.get("mode") != "test"][:200],
                "decisions": self.store.decisions(today)}
