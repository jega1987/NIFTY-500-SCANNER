from datetime import datetime, timedelta

import numpy as np
import pandas as pd

import backtest
import rules
import run
from candles import closed_by
from config import cfg
from dhan import DhanError


def history(days, seed):
    """Quiet hours broken by trends on heavy volume, so coils form and break."""
    rng = np.random.default_rng(seed)
    stamps = [d + timedelta(minutes=555 + 5 * i) for d in pd.bdate_range("2026-01-05", periods=days) for i in range(75)]
    n, vol, drift, sigma, load = len(stamps), [], [], [], []
    while len(vol) < n:
        for size, s, m, v in ((rng.integers(500, 900), .0006, 0, 1), (rng.integers(20, 60), .0015, rng.choice([-1, 1, 1]) * .0008, 4)):
            vol += [v] * size
            drift += [m] * size
            sigma += [s] * size
    c = 500 * np.exp(np.cumsum(np.array(drift[:n]) + rng.normal(0, 1, n) * np.array(sigma[:n])))
    o = np.r_[c[0], c[:-1]]
    wick = np.abs(rng.normal(0, .0005, (2, n))) * c
    return pd.DataFrame({"timestamp": pd.Series(stamps).astype("datetime64[ns]"), "open": o.round(2),
                         "high": (np.maximum(o, c) + wick[0]).round(2), "low": (np.minimum(o, c) - wick[1]).round(2),
                         "close": c.round(2), "volume": (rng.lognormal(9, .4, n) * np.array(vol[:n])).round()})


def bar_by_bar(df, days, sessions):
    out = set()
    for i in range(len(df) - 1):
        mark = df["timestamp"][i] + pd.Timedelta(minutes=5)
        if mark.date() not in days or not "09:20" <= f"{mark:%H:%M}" <= "15:15":
            continue
        setup, _w, _m = rules.check("X", closed_by(df.iloc[max(0, i - 1200):i + 5], mark))
        levels = setup and rules.price(setup, float(df["open"][i + 1]))[0]
        if levels:
            t = run.follow(rules.new_trade(setup, levels, mark.to_pydatetime()), df,
                           df[df["timestamp"] >= mark], sessions)
            out.add((t["opened"], t["entry"], t["sl"], t["r"], t["exit_reason"]))
    return out


def test_finds_what_a_bar_by_bar_check_finds(monkeypatch):
    """The quick preselection must not lose or add a setup."""
    monkeypatch.setattr(cfg, "MIN_COMPOSITE", 0.7)      # random candles rarely sweep a low first
    for seed, days in ((5, slice(29, 33)), (11, slice(35, 37))):
        df = history(60, seed)
        sessions = sorted(set(df["timestamp"].dt.date))
        got = {(t["opened"], t["entry"], t["sl"], t["r"], t["exit_reason"])
               for t in backtest.test_stock("X", df, sessions[0], sessions)
               if datetime.fromisoformat(t["opened"]).date() in sessions[days]}
        assert got and got == bar_by_bar(df, sessions[days], sessions)


def test_other_ways_of_entering_wait_for_the_hour(monkeypatch):
    monkeypatch.setattr(cfg, "MIN_COMPOSITE", 0.0)
    monkeypatch.setattr(cfg, "HARD_FAIL_FACTORS", ["direction", "squeeze"])
    monkeypatch.setattr(cfg, "GAP_FILTER", False)
    n = {"confirm": 0, "hour": 0}
    for seed in (5, 11):
        df = history(60, seed)
        day = sorted(set(df["timestamp"].dt.date))[20]
        start = df["timestamp"].dt.normalize() + pd.Timedelta(hours=9, minutes=15)
        hour = start + (df["timestamp"] - start) // pd.Timedelta(hours=1) * pd.Timedelta(hours=1)
        closes = df.groupby(hour)["close"].last()
        five = [(df["timestamp"][i] + pd.Timedelta(minutes=5), x["hi"]) for i, x in backtest.entries("X", df, day, "5m")]
        # By hand: an hour with a signal is bought at its close when that is above the box of a signal in it.
        want = {h + pd.Timedelta(hours=1) for h, c in closes.items()
                if any(h < m <= h + pd.Timedelta(hours=1) and c > hi for m, hi in five)}
        got = [df["timestamp"][i] + pd.Timedelta(minutes=5) for i, _x in backtest.entries("X", df, day, "confirm")]
        assert set(got) == {w for w in want if w.time() <= datetime(2026, 1, 1, 15, 30).time()} and len(got) == len(set(got))
        n["confirm"] += len(got)
        for i, x in backtest.entries("X", df, day, "hour"):
            h = hour[i]
            before = closes[closes.index < h]
            assert df["timestamp"][i] == h + pd.Timedelta(minutes=55)
            assert closes[h] > x["hi"] >= before.iloc[-1]       # the first 1-hour close above the box
            n["hour"] += 1
    assert min(n.values()) > 3, n


class Market:
    def __init__(self, frames, now):
        self.frames, self.now, self.fail = frames, now, 1

    def _saved(self):
        return "token"

    def _works(self, token):
        return True

    def instruments(self):
        return {s: (s, 0.05) for s in self.frames if s != "NIFTY"}, {"NIFTY": "NIFTY", "INDIAVIX": "V"}

    def daily_closes(self, *a):
        return [((self.now - timedelta(days=400 - i)).date(), 10 + i % 7) for i in range(400)]

    def candles(self, sid, start, end, index=False):
        if sid == "B" and self.fail:
            self.fail -= 1
            raise DhanError("busy", "805", 429)
        f = self.frames[sid]
        return f[(f["timestamp"] >= start) & (f["timestamp"] <= end)].reset_index(drop=True)


def test_run_retries_resumes_and_stops_when_done(monkeypatch, tmp_path):
    frames = {s: history(60, 5) for s in ("A", "B", "NIFTY")}
    now = datetime(2026, 3, 28, 12, 0)
    monkeypatch.setattr(backtest, "OUT", tmp_path / "out.jsonl")
    monkeypatch.setattr(backtest, "now_ist", lambda: now)
    monkeypatch.setattr(backtest, "scanner_idle", lambda: True)
    monkeypatch.setattr(backtest.time, "sleep", lambda s: None)
    monkeypatch.setattr(backtest, "YEAR", 30)
    monkeypatch.setattr(backtest.universe, "nifty500", lambda: {"A": "", "B": "", "GONE": ""})
    backtest.run(Market(frames, now))
    rows = backtest.written()
    assert [r.get("symbol") for r in rows[1:-1]] == ["A", "GONE", "B"] and rows[-1]["done"]
    assert "CAPITAL_PER_TRADE" not in rows[0]["settings"] and rows[0]["settings"]["MIN_COMPOSITE"] == 0.75
    text = backtest.OUT.read_text().splitlines()
    backtest.OUT.write_text("\n".join(text[:-2]) + "\n" + text[-2][:40])      # killed while writing B
    backtest.run(Market(frames, now))
    again = backtest.written()
    assert [r.get("symbol") for r in again[1:-1]] == ["A", "GONE", "B"] and again[-1]["done"]


def test_stays_out_of_market_hours():
    at = lambda d, h, m: backtest.quiet(datetime(2026, 12, d, h, m))
    assert at(27, 11, 0) and at(28, 8, 14) and at(28, 15, 45)
    assert not (at(28, 8, 15) or at(28, 9, 30) or at(28, 15, 44))
