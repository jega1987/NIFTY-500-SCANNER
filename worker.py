"""
The scanner's daily loop, one thread:

  08:45   log in, load the Nifty 500 list and 30 days of 5-minute candles
  +0:03   after every 5-minute mark (09:20-15:15): one price request covers all
          500 stocks; those above a squeeze box get their exact candles from
          Dhan and the full set of checks
  hourly  after each 1-hour bar completes, every stock's candles are refreshed,
          so its box is ready before the next mark
  always  prices every 10 seconds; open trades follow the exit rules
"""
import logging
import threading
import time
from datetime import datetime, timedelta

import pandas as pd

import rules
import universe
from candles import closed_by, hhmm, merge, now_ist
from config import cfg
from dhan import DhanError, norm
from orders import Orders

log = logging.getLogger("worker")
OPEN, CLOSE = hhmm("09:15"), hhmm("15:30")


class Worker:
    def __init__(self, dhan, store, clock=now_ist, sleep=time.sleep, get_list=universe.nifty500):
        self.dhan, self.store, self.clock, self.sleep, self.get_list = dhan, store, clock, sleep, get_list
        self.orders = Orders(dhan, store)
        self.lock = threading.RLock()       # guards what the dashboard reads
        self.day = self.ready_day = None
        self.stocks, self.frames, self.boxes, self.prices = {}, {}, {}, {}
        self.indices, self.index_frames, self.trends = {}, {}, {}
        self.queue, self.queued_hour, self.last_mark = [], None, None
        self.next_holiday_check = None
        self.vix, self.sessions = None, []
        self.next_poll = 0.0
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
                self.sleep(600 if exc.code == "login" else 30 if self.day is None else 3)
                if exc.is_auth and self.day:
                    try:
                        self.dhan.login()
                    except DhanError as again:
                        log.error("%s", again)
                        self.note(error=str(again))
                        self.sleep(600 if again.code == "login" else 30)
            except Exception as exc:
                log.exception("Unexpected error")
                self.note(error=f"{type(exc).__name__}: {exc}")
                self.sleep(10)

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
            self.queue = sorted(self.stocks, key=lambda s: s not in self.boxes)
        if self.queue:
            self.refresh_one(now)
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
        log.info("Logged in to Dhan")
        self.note("Loading the Nifty 500 list")
        members = self.get_list()
        ids, self.indices = self.dhan.instruments()
        self.stocks = {s: {"sid": ids[s][0], "tick": ids[s][1], "industry": ind}
                       for s, ind in members.items() if s in ids}
        missing = sorted(set(members) - set(ids))
        self.frames, self.boxes, self.index_frames, self.trends = {}, {}, {}, {}
        self.next_holiday_check = self.last_mark = None
        self.vix = self.load_vix(now)
        self.sessions = self.load_sessions(now)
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
        self.note("Ready", error=None, unmapped=missing, no_data=sorted(
            s for s in self.stocks if len(self.frames.get(s, ())) == 0))
        log.info("Ready: %d stocks, %d without candles", len(self.stocks), len(self.status["no_data"]))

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
        self.next_holiday_check = now + timedelta(minutes=2 if now.time() < hhmm("10:00") else 30)
        self.sessions = self.load_sessions(now)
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
        if df["close"].iloc[-1] >= cfg.MIN_STOCK_PRICE and turnover >= cfg.MIN_TURNOVER_CR:
            box = rules.coil_boxes(df, next_open)
        with self.lock:
            self.frames[sym] = df
            self.stocks[sym]["turnover"] = round(turnover, 1)
            if box:
                self.boxes[sym] = box
            else:
                self.boxes.pop(sym, None)
            self.prices.setdefault(sym, float(df["close"].iloc[-1]))
        return df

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
        self.note("Scanning")
        t0 = time.monotonic()
        self.update_prices()
        held = {t["symbol"] for t in self.trades if t["status"] != "CLOSED"}
        # A breakout must still be above its box at the live price to be taken,
        # so stocks at or below every box they could be breaking are done here.
        above = [s for s, bx in self.boxes.items() if s not in held
                 and self.prices.get(s, 0) > min(b["hi"] for b in bx) * 0.999]
        passed, late, bar = 0, list(above), pd.Timestamp(mark) - pd.Timedelta(minutes=5)
        for attempt in range(4):            # a candle can take a few seconds to appear at Dhan
            if attempt:
                self.sleep(4)
            pending, late, setups = late, [], []
            for sym in pending:
                try:
                    df = self.load(sym, self.clock())
                except DhanError as exc:
                    if exc.is_auth:
                        raise
                    late.append(sym)
                    continue
                df = closed_by(df, mark)
                if df.empty or df["timestamp"].iloc[-1] != bar:
                    late.append(sym)
                    continue
                setup, reason, meta = rules.check(sym, df)
                if setup:
                    setups.append(setup)
                elif meta.get("coil_state") == "breakout" and meta.get("direction") == "LONG":
                    self.store.decide(mark, sym, reason, meta["scores"].get("composite"))
            if setups:                      # do not hold these up for the late ones
                passed += len(setups)
                self.take(setups, mark)
            if not late:
                break
        for sym in late:
            self.store.decide(mark, sym, f"No {bar:%H:%M} candle from Dhan (no trades in it, or late)")
        self.note(error=None, last_scan=mark.isoformat(), scan={
            "stocks": len(self.stocks), "coils": len(self.boxes), "above": len(above),
            "passed": passed, "late": len(late), "secs": round(time.monotonic() - t0, 1)})

    def take(self, setups, mark):
        """Gates that need more than the stock itself, then record the signals."""
        for s in setups:
            s["sector"], s["bias"] = self.sector(s["symbol"], mark)
        # Same ranking as the F&O scanner: score, sector for / against, weak ADX.
        setups.sort(key=lambda s: -(s["score"] + 0.1 * (s["bias"] or 0) - 0.1 * bool(s["meta"].get("adx_low"))))
        self.update_prices()
        now = self.clock()
        today = len(self.store.trades(since=now.date().isoformat()))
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
        at, bias = self.index_frames.get(sid, (None, None))
        if at != mark:
            try:
                f = closed_by(self.dhan.candles(sid, mark - timedelta(days=12), mark, index=True), mark)
                bias = rules.sector_bias(f)
            except DhanError as exc:
                log.warning("%s not available: %s", name, exc)
                bias = None
            self.index_frames[sid] = (mark, bias)
        return name, bias

    # -------------------------------------------------------- open trades
    def update_prices(self):
        by_sid = {v["sid"]: s for s, v in self.stocks.items()}
        for t in self.trades:                    # a held stock can leave the index
            if t["symbol"] not in self.stocks and t.get("live"):
                by_sid[t["live"]["sid"]] = t["symbol"]
        got = self.dhan.prices(list(by_sid))
        with self.lock:
            self.prices.update({by_sid[sid]: p for sid, p in got.items() if sid in by_sid})

    def poll(self, now):
        self.update_prices()
        if self.store.get("close_all"):
            for t in self.trades:
                if t["status"] != "CLOSED":
                    rules.close(t, self.prices.get(t["symbol"], t["ltp"]), "Kill switch", now)
                    self.store.save(t)
            self.store.set("close_all", False)
        for t in list(self.trades):
            sym = t["symbol"]
            ltp = self.prices.get(sym)
            if ltp and t["status"] != "CLOSED":
                t["ltp"] = ltp
                held = sum(1 for d in self.sessions if d.isoformat() > t["opened"][:10])
                rules.manage(t, ltp, now, self.trend(sym, now), held)
                self.store.save(t)
            elif ltp:
                t["ltp"] = ltp
            if t.get("live"):
                self.orders.sync(t, now)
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

    def view(self):
        today = self.clock().date().isoformat()
        with self.lock:
            ready = []
            for sym, bx in self.boxes.items():
                b, p = next((x for x in bx if x["current"]), None), self.prices.get(sym)
                if b and p and b["lo"] <= p <= b["hi"]:
                    ready.append({"symbol": sym, "price": p, "hi": b["hi"], "lo": b["lo"], "bars": b["bars"],
                                  "dist": round((b["hi"] - p) / p * 100, 2),
                                  "since": b["start"].isoformat()})
            status = dict(self.status, vix=self.vix, count=len(self.stocks))
        ready.sort(key=lambda r: r["dist"])
        return {"now": self.clock().isoformat(timespec="seconds"), "status": status, "mode": self.mode(),
                "paused": bool(self.store.get("paused")), "capital": cfg.CAPITAL_PER_TRADE,
                "trades": self.store.trades()[:200], "ready": ready,
                "decisions": self.store.decisions(today)}
