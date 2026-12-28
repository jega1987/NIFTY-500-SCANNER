import json
import threading
from datetime import date, datetime, timedelta

import httpx
import numpy as np
import pandas as pd
import pytest
from test_backtest import history

import icici_candles as ic
import web


class Icici:
    """A stand-in for Breeze: serves saved frames, at most 1,000 candles a call."""
    def __init__(self, frames, days):
        self.frames, self.days, self.asked, self.good, self.busy = frames, days, [], "tok", 0

    def __call__(self, req):
        if req.url.path.endswith("customerdetails"):
            ok = json.loads(req.content)["SessionToken"] == "12345678"
            return httpx.Response(200, json={"Success": {"session_token": "tok"} if ok else None, "Status": 200 if ok else 500,
                                             "Error": None if ok else "Public Key does not exist."})
        q = dict(req.url.params)
        self.asked.append((q["stock_code"], q["from_date"][:10]))
        if req.headers["x-sessiontoken"] != self.good:
            return httpx.Response(200, json={"Success": None, "Status": 500, "Error": "Session key is expired."})
        if self.busy:
            self.busy -= 1
            return httpx.Response(503, json={"Success": None, "Error": "Service unavailable"})
        if q["interval"] == "1day":
            return httpx.Response(200, json={"Success": [{"datetime": f"{d} 00:00:00"} for d in self.days], "Error": None})
        f = self.frames.get(q["stock_code"], history(1, 0).iloc[:0])
        f = f[(f["timestamp"] >= q["from_date"][:10]) & (f["timestamp"] < str(pd.Timestamp(q["to_date"][:10]) + timedelta(days=1)))]
        assert len(f) <= 1000
        return httpx.Response(200, json={"Error": None, "Success": [
            {"datetime": str(r.timestamp), "open": r.open, "high": r.high, "low": r.low, "close": r.close,
             "volume": r.volume} for r in f.itertuples()]})


@pytest.fixture
def desk(monkeypatch, tmp_path):
    frames = {"AAA": history(65, 5), "BBB": history(65, 11), "CNXBAN": history(65, 3)}
    days = sorted({str(d) for d in frames["AAA"]["timestamp"].dt.date})
    monkeypatch.setenv("BREEZE_API_KEY", "key")
    monkeypatch.setattr(ic, "GROUPS", 5)
    monkeypatch.setattr(ic, "GAP", 0)
    monkeypatch.setattr(ic, "now_ist", lambda: datetime(2026, 4, 10, 16, 0))
    monkeypatch.setattr(ic.universe, "nifty500", lambda: {"HDFCBANK": "Financial Services", "BIG": "Power", "NOCODE": "Power"})
    monkeypatch.setattr(ic, "parse_codes", lambda blob: {"HDFCBANK": "AAA", "BIG": "BBB"})
    monkeypatch.setattr(ic.httpx, "get", lambda *a, **k: httpx.Response(200, content=b"", request=httpx.Request("GET", "http://x")))
    site = Icici(frames, days)
    store = ic.Store(str(tmp_path / "c.db"))
    b = ic.Breeze(store, httpx.Client(transport=httpx.MockTransport(site)), sleep=lambda s: None)
    return ic.Job(store, b, sleep=lambda s: None), site, frames


def test_download_resumes_and_saves_exact_candles(desk, monkeypatch):
    job, site, frames = desk
    job.step()
    assert "login" in job.state and not site.asked          # nothing is asked before the login
    job.breeze.login("https://127.0.0.1/?apisession=12345678")
    monkeypatch.setattr(ic, "DAY_CALLS", 10)
    monkeypatch.setattr(job, "backtest", lambda: None)
    job.step()
    job.step()
    first_day = list(site.asked)
    assert job.breeze.calls() == 10 and "tomorrow" in job.state
    monkeypatch.setattr(ic, "DAY_CALLS", 100)
    site.busy = 2                                           # refused calls are repeated
    for _ in range(5):
        job.step()
    assert job.state == "Finished: all candles are saved"
    assert not set(first_day[1:]) & set(site.asked[len(first_day):])     # nothing is fetched twice
    assert first_day[1][1] > first_day[-1][1]               # newest first
    got = job.store.candles("HDFCBANK")
    pd.testing.assert_frame_equal(got, frames["AAA"], check_dtype=False)


def test_an_expired_session_asks_for_a_new_login(desk):
    job, site, _ = desk
    job.breeze.login("12345678")
    site.good = "other"
    with pytest.raises(ic.Refused) as e:
        job.step()
    assert e.value.kind == "login" and job.breeze.token() is None


def test_a_bad_key_is_refused(desk):
    job, _, _ = desk
    for bad in ("", "a b", "https://x/?other=1", "999999"):
        with pytest.raises(ic.Refused):
            job.breeze.login(bad)
    assert job.breeze.token() is None


def test_backtest_matches_the_same_candles_tested_directly(desk, monkeypatch, tmp_path):
    job, _, frames = desk
    monkeypatch.setattr(ic.cfg, "MIN_COMPOSITE", 0.7)
    monkeypatch.setattr(ic.cfg, "DATA_DIR", str(tmp_path))
    job.breeze.login("12345678")
    job.step()
    job.step()
    lines = [json.loads(x) for x in (tmp_path / "backtest-icici.jsonl").read_text().splitlines()]
    got = {(x["symbol"], t["opened"], t["r"]) for x in lines[1:-1] for t in x["setups"]}
    days = sorted(set(frames["AAA"]["timestamp"].dt.date))
    want = {(s, t["opened"], t["r"]) for s, c in (("HDFCBANK", "AAA"), ("BIG", "BBB"))
            for t in ic.backtest.test_stock(s, frames[c], days[13], days)}
    assert got == want and got and lines[-1] == {"done": True}


def test_a_new_listing_needs_no_calls_before_its_first_day(desk, monkeypatch):
    job, site, frames = desk
    monkeypatch.setattr(job, "backtest", lambda: None)
    f = frames["BBB"]
    site.frames["BBB"] = f[f["timestamp"] >= pd.Timestamp(site.days[-13])]
    job.breeze.login("12345678")
    job.step()
    job.step()
    assert sum(c == "BBB" for c, _ in site.asked) == 3 and job.state == "Finished: all candles are saved"


def test_no_latest_candles_counts_as_refused(desk, monkeypatch):
    job, site, _ = desk
    monkeypatch.setattr(job, "backtest", lambda: None)
    site.frames["BBB"] = site.frames["BBB"].iloc[:0]
    job.breeze.login("12345678")
    for _ in range(8):
        job.step()
    assert "except 1 parts" in job.state


def test_sector_estimate_follows_its_members():
    f = history(5, 1).set_index("timestamp")
    move, start = f["close"].pct_change(), f["open"] / f["close"].shift() - 1
    e = ic.estimate(pd.DataFrame({"a": move, "b": move}), pd.DataFrame({"a": start, "b": start}), pd.Series({"a": 1.0, "b": 3.0}))
    assert np.allclose(e["close"] / 1000, f["close"] / f["close"].iloc[0])


def test_page_needs_the_pin_and_never_shows_the_key(desk, monkeypatch):
    job, _, _ = desk
    monkeypatch.setenv("ADMIN_PIN", "24682468")
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(ic.cfg, "PORT", port)
    monkeypatch.setattr(web, "Desk", lambda: ic.Desk(job.breeze))
    threading.Thread(target=web.serve, args=(None,), daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    with httpx.Client(transport=httpx.HTTPTransport(retries=5)) as c:
        assert "key" not in c.get(base + "/api/icici").text
        assert c.post(base + "/icici/open", data={"pin": "1"}).status_code == 403
        r = c.post(base + "/icici/open", data={"pin": "24682468"})
        assert r.status_code == 303 and r.headers["location"].endswith("api_key=key")
        assert c.post(base + "/icici/session", data={"pin": "1", "pasted": "12345678"}).status_code == 403
        assert job.breeze.token() is None
        assert c.post(base + "/icici/session", data={"pin": "24682468", "pasted": "12345678"}).status_code == 200
        assert job.breeze.token() == "tok"
