from datetime import datetime, timedelta

import pandas as pd
import pytest

import rules
import web
from config import cfg
from dhan import Dhan, DhanError
from filters import FilterEngine
from orders import Orders, snap, tick_for
from store import Store
from worker import Worker

T0 = datetime(2026, 12, 28, 10, 0)


def trade(**kw):
    t = {"symbol": "ACME", "opened": T0.isoformat(), "entry": 100.0, "sl": 98.0, "tp1": 103.0, "tp2": 105.0,
         "tp3": 108.0, "stop": 98.0, "status": "OPEN", "tp1_hit": False, "tp2_hit": False, "open_part": 1.0,
         "realized_r": 0.0, "r": 0.0, "exit": None, "exit_reason": None, "closed": None, "ltp": 100.0,
         "score": 0.8, "live": None}
    return {**t, **kw}


# ------------------------------------------------------------------ rules
def test_weights_match_the_document():
    """No sweep and neutral OI scores 0.71, so a stock needs a sweep."""
    soft = {k: w for k, w in cfg.FACTOR_WEIGHTS.items() if k not in cfg.HARD_FAIL_FACTORS}
    s = dict(rsi=1, structure=1, sweep=0, htf=1, oi=FilterEngine(cfg)._score_oi(None, "LONG"))
    assert sum(s[k] * w for k, w in soft.items()) / sum(soft.values()) == pytest.approx(0.7125)


def test_full_run_to_t3():
    t = trade()
    for p in (103, 105, 108):
        rules.manage(t, p, T0)
    assert (t["status"], t["exit_reason"]) == ("CLOSED", "T3")
    assert t["r"] == pytest.approx(.5 * 1.5 + .3 * 2.5 + .2 * 4)


def test_stop_moves_to_entry_then_t1():
    t = trade()
    rules.manage(t, 103.2, T0)
    assert t["stop"] == 100
    rules.manage(t, 105.1, T0)
    assert t["stop"] == 103
    rules.manage(t, 102.9, T0)
    assert t["exit_reason"] == "Stop after T1" and t["r"] == pytest.approx(.75 + .75 + .3)


def test_same_day_exit_only_without_t1():
    bell = T0.replace(hour=15, minute=20)
    t = trade()
    rules.manage(t, 101, bell)
    assert t["exit_reason"] == "T1 not reached on the signal day"
    t = trade()
    rules.manage(t, 103, T0)
    rules.manage(t, 103, bell)
    assert t["status"] == "RUNNING"
    rules.manage(t, 103, bell + timedelta(days=2), sessions_held=2)
    assert t["exit_reason"] == "Maximum hold"


def test_trail_waits_for_a_bar_after_entry():
    t = trade()
    rules.manage(t, 101, T0, (102, -1, pd.Timestamp(T0)))
    assert t["status"] == "OPEN"
    rules.manage(t, 101, T0, (99, 1, pd.Timestamp(T0 + timedelta(minutes=15))))
    assert t["stop"] == 99
    rules.manage(t, 101, T0, (102, -1, pd.Timestamp(T0 + timedelta(minutes=30))))
    assert t["exit_reason"] == "Supertrend flip"


# ------------------------------------------------------------ real orders
class Exchange:
    """A small stand-in for Dhan's order book."""
    name = "Dhan"

    def ready(self):
        return True

    def code(self, symbol, sid):
        return sid

    def find(self, o):
        return self.order(ref=o["ref"])

    def __init__(self):
        self.book, self.cash, self.fill, self.silent, self.reject = [], 1e6, True, False, None

    def funds(self):
        return self.cash

    def place(self, sid, side, qty, kind, price, trigger, ref):
        if self.reject and kind in self.reject:
            raise DhanError("not allowed", "DH-905", 400)
        o = dict(orderId=str(len(self.book) + 1), correlationId=ref, side=side, kind=kind, quantity=qty,
                 price=price, trigger=trigger, orderStatus="PENDING", filledQty=0, averageTradedPrice=0)
        self.book.append(o)
        if kind == "LIMIT" and self.fill:
            self.trade(o)
        if self.silent:
            self.silent = False
            raise DhanError("no answer", "network")
        return o["orderId"]

    def trade(self, o, qty=None):
        o["filledQty"] = qty or o["quantity"]
        o["averageTradedPrice"] = o["price"]
        o["orderStatus"] = "TRADED" if o["filledQty"] == o["quantity"] else "PART_TRADED"

    def cancel(self, oid):
        o = self.book[int(oid) - 1]
        if o["orderStatus"] in ("PENDING", "PART_TRADED"):
            o["orderStatus"] = "CANCELLED"

    def modify_stop(self, oid, qty, price, trigger):
        self.book[int(oid) - 1].update(price=price, trigger=trigger)

    def order(self, oid=None, ref=None):
        for o in self.book:
            if o["orderId"] == oid or (ref and o["correlationId"] == ref):
                return dict(o)
        raise DhanError("not found", "DH-906", 404)

    def shares(self):
        return sum(o["filledQty"] * (1 if o["side"] == "BUY" else -1) for o in self.book)

    def working(self):
        return [o for o in self.book if o["orderStatus"] in ("PENDING", "PART_TRADED")]


class Desk:
    def __init__(self):
        self.ex, self.store, self.now = Exchange(), Store(":memory:"), T0
        self.orders, self.t = Orders(self.ex, self.store), trade()
        self.store.save(self.t)

    def open(self):
        self.orders.open(self.t, "1", 0.05, [], self.now)

    def at(self, price, steps=6, seconds=2):
        for _ in range(steps):
            self.now += timedelta(seconds=seconds)
            self.t["ltp"] = price
            if self.t["status"] != "CLOSED":
                rules.manage(self.t, price, self.now)
            self.orders.sync(self.t, self.now)
            held = self.ex.shares()
            assert held >= 0
            assert sum(o["quantity"] - o["filledQty"] for o in self.ex.working() if o["side"] == "SELL") <= held


def test_real_trade_follows_the_shadow_trade():
    d = Desk()
    d.open()
    d.at(100)
    stop = d.ex.working()[0]
    assert d.ex.shares() == 500 and (stop["kind"], stop["trigger"], stop["quantity"]) == ("STOP_LOSS", 98, 500)
    d.at(103)
    assert d.ex.shares() == 250 and d.ex.working()[0]["trigger"] == 100
    d.at(105)
    assert d.ex.shares() == 100 and d.ex.working()[0]["trigger"] == 103
    d.at(108)
    assert d.ex.shares() == 0 and not d.ex.working() and d.t["live"]["done"]
    assert d.store.trades(active=True) == []


def test_stop_filled_at_the_exchange_is_not_sold_twice():
    d = Desk()
    d.open()
    d.at(100)
    d.ex.trade(d.ex.working()[0])
    d.at(97)
    assert d.ex.shares() == 0 and d.t["live"]["done"] and len(d.ex.book) == 2


def test_unanswered_buy_is_looked_up_not_repeated():
    d = Desk()
    d.ex.silent = True
    d.open()
    d.at(100)
    assert [o["side"] for o in d.ex.book].count("BUY") == 1 and d.ex.shares() == 500


def test_unfilled_buy_is_cancelled():
    d = Desk()
    d.ex.fill = False
    d.open()
    d.at(100, steps=30)
    assert d.t["live"]["done"] and "not traded" in d.t["live"]["note"] and not d.ex.working()


def test_partly_filled_buy_is_protected():
    d = Desk()
    d.ex.fill = False
    d.open()
    d.ex.trade(d.ex.book[0], 120)
    d.at(100, steps=30)
    assert d.ex.shares() == 120 and d.ex.working()[0]["quantity"] == 120


def test_partly_filled_stop_then_exit():
    d = Desk()
    d.open()
    d.at(100)
    d.ex.trade(d.ex.working()[0], 200)
    d.at(97.5)
    assert d.ex.shares() == 0 and d.t["live"]["done"]


def test_unfilled_sell_steps_down():
    d = Desk()
    d.open()
    d.at(100)
    d.ex.fill = False
    d.at(97, steps=40)
    prices = [o["price"] for o in d.ex.book if o["side"] == "SELL" and o["kind"] == "LIMIT"]
    assert len(prices) >= 3 and prices == sorted(prices, reverse=True) and prices[-1] < prices[0]
    d.ex.fill = True
    d.at(97, steps=40)
    assert d.ex.shares() == 0 and d.t["live"]["done"]


def test_rejected_stop_warns_and_still_exits():
    d = Desk()
    d.ex.reject = {"STOP_LOSS"}
    d.open()
    d.at(100)
    assert "UNPROTECTED" in d.t["live"]["note"]
    d.at(97, steps=40)
    assert d.ex.shares() == 0 and d.t["live"]["done"]


def test_stop_is_placed_again_next_morning():
    d = Desk()
    d.open()
    d.at(103)
    d.ex.working()[0]["orderStatus"] = "EXPIRED"
    d.at(103)
    assert d.ex.working()[0]["quantity"] == d.ex.shares() == 250


def test_refuses_without_funds_and_after_the_loss_limit():
    d = Desk()
    d.ex.cash = 100
    d.open()
    assert "Funds" in d.t["live"]["note"] and not d.ex.book
    d = Desk()
    lost = trade(live={"done": True, "cash": -6000.0, "held": 0}, status="CLOSED", closed=T0.isoformat())
    d.store.save(lost)
    d.open()
    assert "loss limit" in d.t["live"]["note"] and not d.ex.book


def test_ticks():
    assert tick_for(200) == .01 and tick_for(600) == .05 and tick_for(1500) == .1 and tick_for(600, .1) == .1
    assert snap(600.03, .05, True) == 600.05 and snap(600.03, .05, False) == 600.0 and snap(98, .05, False) == 98


# --------------------------------------------------------------- controls
def test_every_button_needs_the_pin(monkeypatch):
    s = Store(":memory:")
    w = type("W", (), {"store": s, "orders": Orders(None, s)})()
    web._wrong.clear()
    monkeypatch.delenv("ADMIN_PIN", raising=False)
    assert web.control(w, {"action": "real", "pin": ""})[0] == 403
    monkeypatch.setenv("ADMIN_PIN", "4321")
    assert web.control(w, {"action": "real", "pin": "1"})[0] == 403 and w.store.get("mode") is None
    assert web.control(w, {"action": "real", "pin": "4321"})[0] == 200 and w.store.get("mode") == "real"
    assert web.control(w, {"action": "shadow"})[0] == 403 and w.store.get("mode") == "real"
    assert web.control(w, {"action": "shadow", "pin": "4321"})[0] == 200 and w.store.get("mode") == "shadow"
    assert web.control(w, {"action": "kill"})[0] == 403 and not w.store.get("paused")


def test_wrong_pins_are_limited(monkeypatch):
    w = type("W", (), {"store": Store(":memory:")})()
    web._wrong.clear()
    monkeypatch.setenv("ADMIN_PIN", "4321")
    for _ in range(5):
        assert web.control(w, {"action": "kill", "pin": "0"}, "stranger")[0] == 403
    assert web.control(w, {"action": "kill", "pin": "4321"}, "stranger")[0] == 429
    assert web.control(w, {"action": "kill", "pin": "4321"}, "owner")[0] == 200
    for i in range(25):
        web.control(w, {"action": "kill", "pin": "0"}, f"other {i}")
    assert web.control(w, {"action": "kill", "pin": "0"}, "new address")[0] == 429
    web._wrong.clear()


# ------------------------------------------------------------ a whole day
def candles(days, price, vol, seed):
    import numpy as np
    r, rows = np.random.default_rng(seed), []
    for d in days:
        for i in range(75):
            o, price = price, price * (1 + r.normal(0, vol))
            rows.append([pd.Timestamp(d) + pd.Timedelta(minutes=555 + 5 * i), o, max(o, price) * 1.0004,
                         min(o, price) * .9996, price, 1000.0 + r.integers(0, 200)])
    return pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])


class Market:
    """Dhan with a clock: serves only what exists at `now`."""
    def __init__(self, frames, clock):
        self.frames, self.clock, self.calls, self.logins = frames, clock, 0, 0

    def login(self):
        self.logins += 1

    def instruments(self):
        return ({s: (s, .05) for s in self.frames if s != "IDX"},
                {"NIFTY": "IDX", "INDIAVIX": "VIX", "NIFTYIT": "IDX"})

    def daily_closes(self, *a):
        return [(T0.date() - timedelta(days=i), 12 + (i == 1)) for i in range(100, 0, -1)]

    def candles(self, sid, start, end, index=False):
        self.calls += 1
        f = self.frames[sid]
        return f[(f.timestamp >= start) & (f.timestamp <= min(end, self.clock()))].reset_index(drop=True)

    def prices(self, sids, indices=(), volumes=None):
        out = {("IDX_I", s): 100.0 for s in indices}
        for s in sids:
            f = self.frames[s]
            out[s] = float(f[f.timestamp <= self.clock()].close.iloc[-1])
        return out


def run_day(monkeypatch, frames, start, end, setup_for=None):
    now = [start]
    market = Market(frames, lambda: now[0])
    names = {s: "Information Technology" for s in frames if s != "IDX"}

    def sleep(s):
        now[0] += timedelta(seconds=max(s, .05))
    w = Worker(market, Store(":memory:"), clock=lambda: now[0], sleep=sleep, get_list=lambda: names)
    monkeypatch.setattr("worker.time.monotonic", lambda: now[0].timestamp())
    marks = []
    real_scan = w.scan
    monkeypatch.setattr(w, "scan", lambda m: (marks.append(m), real_scan(m)))
    if setup_for:
        monkeypatch.setattr(rules, "check", setup_for)
        monkeypatch.setattr(rules, "coil_boxes", lambda d5, n: [
            {"hi": 1.0, "lo": .5, "bars": 8, "start": d5.timestamp.iloc[0], "current": True}])
    while now[0] < end:
        sleep(w.step() + .2)
    return w, market, marks


def test_whole_day_scans_every_mark_and_refreshes_hourly(monkeypatch):
    days = pd.bdate_range("2026-12-07", "2026-12-28")
    frames = {s: candles(days, 100, .002, i) for i, s in enumerate(["IDX", "AAA", "BBB", "CCC"])}
    w, m, marks = run_day(monkeypatch, frames, datetime(2026, 12, 28, 8, 45), datetime(2026, 12, 28, 15, 40))
    assert [x.strftime("%H:%M") for x in marks[:2]] == ["09:20", "09:25"] and marks[-1].strftime("%H:%M") == "15:15"
    assert len(marks) == len(set(marks)) == 72
    assert w.status["error"] is None and m.logins == 1
    assert w.frames["AAA"].timestamp.iloc[-1] >= pd.Timestamp("2026-12-28 14:10")


def test_signal_is_recorded_once_and_closed_by_the_bell(monkeypatch):
    days = pd.bdate_range("2026-12-07", "2026-12-28")
    frames = {s: candles(days, 100, .0003, i) for i, s in enumerate(["IDX", "AAA", "BBB"])}
    # A sector index at its high keeps the sector gate open.
    last = frames["IDX"].timestamp >= "2026-12-28"
    frames["IDX"].loc[last, "close"] *= 1.02

    def fake(sym, d5):
        if sym != "AAA" or d5.timestamp.iloc[-1] < pd.Timestamp("2026-12-28 10:00"):
            return None, "no", {}
        c = float(d5.close.iloc[-1])
        return dict(symbol=sym, direction="LONG", score=.85, bar_time=d5.timestamp.iloc[-1], bar_close=c,
                    hi=c * .99, lo=c * .98, atr5=1.0, atr15=.5, atr60=.5, meta={"scores": {}}), "PASSED", {}
    w, _, _ = run_day(monkeypatch, frames, datetime(2026, 12, 28, 8, 45), datetime(2026, 12, 28, 15, 40), fake)
    ts = w.store.trades()
    assert ts and ts[-1]["opened"][11:16] == "10:05" and ts[-1]["mode"] == "shadow" and ts[-1]["live"] is None
    assert all(t["status"] == "CLOSED" for t in ts)
    assert w.view()["trades"]


@pytest.mark.parametrize("start,queued", [("11:14:58", None), ("11:40:00", "11:15")])
def test_restart_across_an_hour_mark_refreshes_again(start, queued):
    days = pd.bdate_range("2026-12-07", "2026-12-28")
    frames = {s: candles(days, 100, .002, i) for i, s in enumerate(["IDX", "AAA", "BBB"])}
    now = [datetime.fromisoformat("2026-12-28 " + start)]
    m = Market(frames, lambda: now[0])
    get = m.candles

    def slow(*a, **k):
        now[0] += timedelta(seconds=2)
        return get(*a, **k)
    m.candles = slow
    w = Worker(m, Store(":memory:"), clock=lambda: now[0], get_list=lambda: {"AAA": "", "BBB": ""})
    w.start_day(now[0])
    assert (w.queued_hour and w.queued_hour.strftime("%H:%M")) == queued and w.day and len(w.frames) == 2


def test_holiday_takes_no_signals(monkeypatch):
    days = pd.bdate_range("2026-12-07", "2026-12-25")
    frames = {s: candles(days, 100, .002, i) for i, s in enumerate(["IDX", "AAA"])}
    w, _, _ = run_day(monkeypatch, frames, datetime(2026, 12, 28, 9, 0), datetime(2026, 12, 28, 11, 0))
    assert w.status["state"] == "No trading today" and not w.store.trades()


# ------------------------------------------------------------ Dhan replies
def test_dhan_parsing():
    f = Dhan._frame({"timestamp": [1798429500], "open": [1], "high": [2], "low": [1], "close": [2], "volume": [5]})
    assert f.timestamp.iloc[0] == pd.Timestamp("2026-12-28 09:15")
    text = ("SEM_EXM_EXCH_ID,SEM_SEGMENT,SEM_SMST_SECURITY_ID,SEM_TRADING_SYMBOL,SEM_CUSTOM_SYMBOL,SEM_SERIES,"
            "SEM_TICK_SIZE,SM_SYMBOL_NAME\nNSE,E,2885,RELIANCE,Reliance,EQ,10.0000,RELIANCE\n"
            "BSE,E,9,RELIANCE,x,A,5,x\nNSE,I,13,NIFTY,Nifty 50,X,,NIFTY\nNSE,I,21,INDIA VIX,India VIX,X,,x\n")
    stocks, idx = Dhan.parse_master(text)
    assert stocks == {"RELIANCE": ("2885", .1)} and idx["NIFTY"] == "13" and idx["INDIAVIX"] == "21"


# ----------------------------------------------- the dashboard's extra numbers
def test_feed_packets():
    import struct
    import feed
    assert feed.parse(struct.pack("<BHBIfI", 2, 16, 0, 25, 51234.55, 1)) == ("tick", "25", 51234.55)
    assert feed.parse(struct.pack("<BHBIH", 50, 10, 0, 0, 807))[:2] == ("closed", "the token has expired")
    assert feed.parse(struct.pack("<BHBIfI", 6, 16, 0, 25, 1.0, 1)) is None and feed.parse(b"") is None


def test_feed_ticks_reach_the_tape_and_never_log_the_token(caplog):
    import struct
    import feed
    now = [datetime(2026, 12, 27, 21, 0)]       # a Sunday: one tick proves the feed, then it closes
    w = Worker(type("D", (), {"token": "SECRET", "client_id": "7"})(), Store(":memory:"), clock=lambda: now[0])
    w.tape = {"13": {"name": "Nifty 50", "closes": [(T0.date() - timedelta(days=3), 90.0)], "price": 100.0,
                     "move": None, "at": None, "live": 0.0}}
    w.sessions = [T0.date()]
    sent = []

    class Socket:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def send(self, m): sent.append(m)
        def recv(self, timeout): return struct.pack("<BHBIfI", 2, 16, 0, 13, 101.5, 1)
    f = feed.Feed(w, open_socket=lambda *a, **k: Socket())
    f.listen(w.index_ids())
    t = w.ticks()[0]
    assert (t["price"], t["move"], t["prev"], t["live"]) == (101.5, 1.5, 90.0, True) and '"13"' in sent[0]
    w.polled = ["13"]
    w.poll_tape({("IDX_I", "13"): 99.0})        # an older polled price does not replace a live one
    assert w.ticks()[0]["price"] == 101.5

    class Stop(Exception):
        pass

    def stop(_s):
        raise Stop
    f = feed.Feed(w, open_socket=lambda url, **k: (_ for _ in ()).throw(OSError(url)), sleep=stop)
    with pytest.raises(Stop):
        f.run()
    assert "OSError" in caplog.text and "SECRET" not in caplog.text


def test_index_prices_do_not_mix_with_stock_ids(monkeypatch):
    d = Dhan(http=object())
    asked = []

    def call(method, path, body=None, **k):
        asked.append(body)
        return {"data": {"NSE_EQ": {"25": {"last_price": 2500}}, "IDX_I": {"25": {"last_price": 51000}}}}
    monkeypatch.setattr(d, "call", call)
    assert d.prices(["25"], ["25"]) == {"25": 2500.0, ("IDX_I", "25"): 51000.0}
    assert asked == [{"NSE_EQ": [25], "IDX_I": [25]}]


def test_readiness_matches_the_scan_and_ready_rows_carry_it(monkeypatch):
    days = pd.bdate_range("2026-12-07", "2026-12-28")
    frames = {s: candles(days, 100, .002, i) for i, s in enumerate(["IDX", "AAA", "BBB"])}
    box = {"hi": 120.0, "lo": 60.0, "bars": 8, "start": pd.Timestamp("2026-12-28 09:15"), "current": True}
    monkeypatch.setattr(rules, "worth_checking", lambda b: False)
    w, _, _ = run_day(monkeypatch, frames, datetime(2026, 12, 28, 8, 45), datetime(2026, 12, 28, 9, 30))
    monkeypatch.setattr(rules, "coil_boxes", lambda d5, n: [box])
    w.boxes = {"AAA": [box], "BBB": [box]}
    w.plan_extras(datetime(2026, 12, 28, 9, 30))
    while w.extras:
        w.extra(w.clock())
    rows = w.view()["ready"]
    from indicators import adx
    df = w.frames["AAA"].tail(cfg.CHECK_BARS).reset_index(drop=True)
    row = next(r for r in rows if r["symbol"] == "AAA")
    assert row["checks"]["adx"] == round(float(adx(df, 14).iloc[-1]), 1) and row["sector"] == "NIFTY IT"
    assert row["checks"]["volume"] == round(df.volume.iloc[-1] / rules.opening_baseline(w.frames["AAA"]), 2)
    assert row["bias"] in (-1, 0, 1) and row["change"] is not None


def test_pnl_rows():
    w = Worker(None, Store(":memory:"), clock=lambda: T0)
    w.store.save(trade(status="CLOSED", closed=T0.isoformat(), r=1.2, mode="shadow"))
    w.store.save(trade(mode="real", ltp=110.0, live={"done": False, "bought": 5, "held": 5, "cash": -500.0}))
    real, shadow = w.pnl()["trades"]
    assert real["cash"] == 50.0 and real["bought"] == 5 and shadow["r"] == 1.2 and "cash" not in shadow


# ---------------------------------------------------------- the price range
def test_price_range_uses_the_previous_close():
    f = pd.DataFrame({"timestamp": pd.to_datetime(["2026-12-24 15:25", "2026-12-28 09:15"]), "close": [79.99, 85.0]})
    day = T0.date()
    assert rules.tradable_price(f, day) is False
    for close, ok in ((80.0, True), (8000.0, True), (8000.05, False)):
        assert rules.tradable_price(f.assign(close=[close, 100.0]), day) is ok
    assert rules.tradable_price(f.tail(1), day) is None


def test_stocks_outside_the_price_range_are_not_scanned_but_open_trades_are_managed(monkeypatch):
    days = pd.bdate_range("2026-12-07", "2026-12-28")
    price = {"IDX": 100, "AAA": 100, "LOW": 40, "HIGH": 20000}
    frames = {s: candles(days, p, .0003, i) for i, (s, p) in enumerate(price.items())}
    now = [datetime(2026, 12, 28, 11, 0)]
    monkeypatch.setattr(rules, "coil_boxes", lambda d5, n: [
        {"hi": 1.0, "lo": .5, "bars": 8, "start": d5.timestamp.iloc[0], "current": True}])
    asked = []
    monkeypatch.setattr(rules, "check", lambda sym, d5: (asked.append(sym), (None, "no", {}))[1])
    st = Store(":memory:")
    st.save(trade(symbol="LOW", opened="2026-12-28T10:00:00", entry=60.0, sl=55.0, stop=55.0, tp1=70.0, tp2=80.0,
                  tp3=90.0, ltp=60.0))
    w = Worker(Market(frames, lambda: now[0]), st, clock=lambda: now[0], sleep=lambda s: None,
               get_list=lambda: {s: "" for s in price if s != "IDX"})
    w.start_day(now[0])
    w.scan(datetime(2026, 12, 28, 11, 0))
    assert set(asked) == {"AAA"} == set(w.boxes) and w.status["scan"]["stocks"] == 1
    assert w.view()["status"]["skipped"] == 2 and w.view()["status"]["count"] == 3
    w.poll(now[0])
    t = st.trades()[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "Stop-loss"
    now[0] = datetime(2026, 12, 28, 11, 20)
    w.last_mark, w.next_poll = datetime(2026, 12, 28, 11, 20), float("inf")
    w.queue, w.queued_hour = [], None
    w.step()
    assert "LOW" not in w.queue and "HIGH" not in w.queue and w.queued_hour


def test_rupees_per_real_trade_from_the_dashboard(monkeypatch):
    monkeypatch.setenv("ADMIN_PIN", "4321")
    monkeypatch.setattr(web, "_wrong", [])
    monkeypatch.setattr(cfg, "CAPITAL_PER_TRADE", 0.0)
    w = Worker(Market({}, lambda: None), Store(":memory:"))
    put = lambda amount, pin="4321": web.control(w, {"action": "capital", "pin": pin, "amount": amount})[0]
    assert web.control(w, {"action": "real", "pin": "4321"})[0] == 400          # no amount yet
    assert put(25000, "1") == 403
    for bad in (None, 0, -5000, 999, 1000001, 2500.5, "25000", True, float("nan")):
        assert put(bad) == 400, bad
    assert w.orders.capital() == 0
    assert put(25000) == 200 and w.orders.capital() == 25000 == w.view()["capital"] == w.pnl()["capital"]
    assert w.mode() == "shadow"                                                 # it only sets the amount
    assert web.control(w, {"action": "real", "pin": "4321"})[0] == 200
    sent = []
    w.orders._send = lambda t, kind, qty, *a: sent.append((kind, qty))
    monkeypatch.setattr(w.dhan, "ready", lambda: True, raising=False)
    monkeypatch.setattr(w.dhan, "code", lambda s, sid: sid, raising=False)
    monkeypatch.setattr(w.dhan, "funds", lambda: 1e6, raising=False)
    w.orders.open(trade(entry=600.0), "1", 0.05, [], datetime(2026, 12, 16, 10, 5))
    assert sent == [("buy", 41)]                                                # 25,000 / 600


# ------------------------------------------------------------ order and speed of a scan
def scan_worker(monkeypatch, names, passes=(), candles_from=None):
    mark = datetime(2026, 12, 28, 10, 5)
    bar = pd.DataFrame({"timestamp": [pd.Timestamp(mark) - pd.Timedelta(minutes=5)], "close": [100.0]})
    clock, asked, taken = [0.0], [], []
    w = Worker(type("D", (), {"throttled": 0})(), Store(":memory:"), clock=lambda: mark,
               sleep=lambda s: clock.__setitem__(0, clock[0] + s))
    w.stocks = {s: {"sid": s, "usual": 100.0} for s in names}
    w.boxes = {s: [{"hi": 99.0, "lo": 90.0, "current": False}] for s in names}
    w.prices = {s: 100.0 for s in names}
    monkeypatch.setattr(cfg, "SCAN_THREADS", 1)
    monkeypatch.setattr("worker.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(w, "update_prices", lambda volumes=None: volumes is not None and volumes.update(w.day_volume))
    monkeypatch.setattr(w, "plan_extras", lambda mark: None)
    monkeypatch.setattr(w, "take", lambda setups, m: taken.append(([s["symbol"] for s in setups], len(asked))))
    w.day_volume = {}

    def load(sym, now):
        asked.append(sym)
        if asked.count(sym) <= (candles_from or {}).get(sym, 0):
            return bar.iloc[:0]
        return bar
    monkeypatch.setattr(w, "load", load)
    monkeypatch.setattr(rules, "check", lambda sym, df: (
        ({"symbol": sym}, "PASSED", {}) if sym in passes else (None, "x", {"coil_state": w.states.get(sym)})))
    w.states = {}
    return w, mark, asked, taken


def test_scan_checks_the_surge_first_and_old_breakouts_last(monkeypatch):
    w, mark, asked, taken = scan_worker(monkeypatch, "ABCD", passes="C")
    w.day_volume, w.states = {"A": 500, "B": 500, "C": 500, "D": 500}, {"A": "stale"}
    w.scan(mark)
    assert sorted(asked) == list("ABCD")
    asked.clear(), taken.clear()
    w.day_volume = {"A": 9999, "B": 600, "C": 1500, "D": 900}
    assert w.likeliest(list("ABCD"), mark + timedelta(minutes=5), w.day_volume) == ["C", "D", "B", "A"]


def test_scan_decides_at_once_and_waits_only_for_late_candles(monkeypatch):
    w, mark, asked, taken = scan_worker(monkeypatch, "ABCD", passes="AC", candles_from={"C": 2, "D": 99})
    w.scan(mark)
    assert taken[0] == (["A"], 1)                               # before B was even asked for
    assert taken[1][0] == ["C"] and asked.count("C") == 3
    assert asked.count("D") == 1 + len(cfg.CANDLE_WAITS)
    assert [d["symbol"] for d in w.store.decisions("2026-12-28")] == ["D"]
    assert w.status["scan"]["passed"] == 2 and w.status["scan"]["late"] == 1


def test_scan_stops_at_a_cancelled_login(monkeypatch):
    w, mark, _asked, _taken = scan_worker(monkeypatch, "AB")

    def refuse(sym, now):
        raise DhanError("Invalid Token", "x", 400)
    monkeypatch.setattr(w, "load", refuse)
    with pytest.raises(DhanError):
        w.scan(mark)


def test_no_daily_limit_unless_set():
    assert cfg.MAX_SIGNALS_PER_DAY == 0


def test_dhan_requests_from_many_threads_keep_the_rate(monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    at = []

    class Http:
        def request(self, *a, **k):
            at.append(time.monotonic())
            time.sleep(.2)
            body = {"data": {"NSE_EQ": {"7": {"last_price": 5, "volume": 90}}}}
            return type("R", (), {"status_code": 200, "content": b"x", "json": lambda s: body})()
    monkeypatch.setattr(cfg, "DATA_CALLS_PER_SEC", 20)
    d = Dhan(http=Http())
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _i: d.call("POST", "/charts/intraday"), range(12)))
    gaps = [b - a for a, b in zip(sorted(at), sorted(at)[1:])]
    assert min(gaps) > .03 and sorted(at)[-1] - min(at) < 1.2     # in turn it would take 2.2 seconds
    volumes = {}
    assert d.prices(["7"], (), volumes) == {"7": 5.0} and volumes == {"7": 90.0}


def test_scan_goes_on_when_dhan_gives_no_volumes():
    asked = []

    class D:
        def prices(self, sids, indices=(), volumes=None):
            asked.append(volumes is not None)
            if volumes is not None:
                raise DhanError("not subscribed", "806", 400)
            return {"1": 10.0}
    w = Worker(D(), Store(":memory:"), clock=lambda: T0)
    w.stocks = {"A": {"sid": "1"}}
    w.update_prices({}), w.update_prices({})
    assert asked == [True, False, False] and w.prices == {"A": 10.0}
