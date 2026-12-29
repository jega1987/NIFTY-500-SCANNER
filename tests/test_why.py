from datetime import datetime

import numpy as np
import pandas as pd

import rules
from candles import closed_by
from store import Store
from why import explain


def candles(days=14):
    """Quiet sessions, then a breakout on heavy volume at 11:00 on the last one."""
    rng, rows, p = np.random.default_rng(4), [], 100.0
    for d in pd.bdate_range("2026-12-01", periods=days):
        last = d == pd.bdate_range("2026-12-01", periods=days)[-1]
        for i in range(75):
            ts = d + pd.Timedelta(minutes=555 + 5 * i)
            up = last and i >= 21
            new = p + (0.25 if up else 0.2 * (100 - p) + rng.normal(0, 0.08))
            rows.append((ts, p, max(p, new) + .03, min(p, new) - .03, new, 5000.0 if up else 1000.0))
            p = new
    return pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])


class W:
    def __init__(self, df, now):
        import threading
        self.lock, self.store, self.vix = threading.RLock(), Store(":memory:"), 40.0
        self.stocks, self.frames, self.clock = {"ACME": {"skip": False}, "NEW": {}}, {"ACME": df}, lambda: now


def test_why_shows_the_same_answers_as_the_live_rules():
    df = candles()
    day = df["timestamp"].iloc[-1].normalize()
    w = W(df, datetime(2026, 12, 18, 20, 0))
    w.store.decide(day.to_pydatetime().replace(hour=11, minute=5), "ACME", "Failed: volume", .8)
    w.store.decide(day.to_pydatetime().replace(hour=11, minute=5), "OTHER", "x", .8)
    code, got = explain(w, "ACME")
    assert code == 200 and len(got["checks"]) == 72 and got["checks"][0]["at"] == "09:20"
    assert [d["reason"] for d in got["recorded"]] == ["Failed: volume"]
    for c in got["checks"][::9]:
        setup, reason, _m = rules.check("ACME", closed_by(df, day + pd.Timedelta(c["at"] + ":00")))
        assert bool(setup) == c["passed"] and (setup or c["reason"] == reason)
    assert max(h["squeeze"] for h in got["hours"]) >= 6
    assert any(c["volume"] and c["volume"] > 2 for c in got["checks"])


def test_why_refuses_in_market_hours_and_for_unknown_stocks():
    w = W(candles(), datetime(2026, 12, 18, 11, 0))
    assert explain(w, "ACME")[0] == 409 and explain(w, "NOPE")[0] == 404
    w.clock = lambda: datetime(2026, 12, 18, 16, 0)
    assert explain(w, "NEW")[0] == 404
