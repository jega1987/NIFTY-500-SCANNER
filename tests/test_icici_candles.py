import json
import threading
from datetime import date, datetime, timedelta

import httpx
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
        f = self.frames.get(q["stock_code"], history(1, 0).iloc[:0])
        f = f[(f["timestamp"] >= q["from_date"][:10]) & (f["timestamp"] < str(pd.Timestamp(q["to_date"][:10]) + timedelta(days=1)))]
        assert len(f) <= 1000
        return httpx.Response(200, json={"Error": None, "Success": [
            {"datetime": str(r.timestamp), "open": r.open, "high": r.high, "low": r.low, "close": r.close,
             "volume": r.volume} for r in f.itertuples()]})


class FakeDhan:
    def __init__(self, frames):
        self.frames, self.good = frames, True

    def _saved(self):
        return "t"

    def _works(self, token):
        return self.good

    def instruments(self):
        return {s: (s, 1) for s in self.frames}, {"NIFTYBANK": "BANK"}

    def candles(self, sid, begin, end, index=False):
        f = self.frames[sid]
        return f[(f["timestamp"] >= begin) & (f["timestamp"] <= end)].reset_index(drop=True)


@pytest.fixture
def desk(monkeypatch, tmp_path):
    frames = {"AAA": history(65, 5), "BBB": history(65, 11), "CCC": history(65, 6), "BANK": history(65, 3)}
    days = sorted({str(d) for d in frames["AAA"]["timestamp"].dt.date})
    head = {"start": "x", "end": "y", "members": {"HDFCBANK": "Financial Services", "BIG": "Power", "NOCODE": "Power"},
            "nifty": dict.fromkeys(days, 1.0), "vix": {}, "sectors": {"HDFCBANK": "NIFTY BANK", "BIG": None, "NOCODE": None}}
    (tmp_path / "backtest.jsonl").write_text(json.dumps(head) + "\n")
    monkeypatch.setenv("BREEZE_API_KEY", "key")
    monkeypatch.setattr(ic, "GROUPS", 5)
    monkeypatch.setattr(ic, "GAP", 0)
    monkeypatch.setattr(ic.cfg, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ic, "now_ist", lambda: datetime(2026, 4, 10, 13, 0))
    monkeypatch.setattr(ic, "parse_codes", lambda blob: {"HDFCBANK": "AAA", "BIG": "BBB"})
    monkeypatch.setattr(ic.httpx, "get", lambda *a, **k: httpx.Response(200, content=b"", request=httpx.Request("GET", "http://x")))
    site = Icici({"AAA": frames["AAA"], "BBB": frames["BBB"]}, days)
    store = ic.Store(str(tmp_path / "c.db"))
    b = ic.Breeze(store, httpx.Client(transport=httpx.MockTransport(site)), sleep=lambda s: None)
    dhan = FakeDhan({"NOCODE": frames["CCC"], "HDFCBANK": frames["AAA"], "BIG": frames["BBB"], "BANK": frames["BANK"]})
    job = ic.Job(store, b, dhan, sleep=lambda s: None)
    return job, site, frames


def state(job, part):
    return job.store.get("status " + part)["state"]


def results(tmp_path):
    return [json.loads(x) for x in (tmp_path / ic.RESULTS).read_text().splitlines()]


def test_download_resumes_and_saves_exact_candles(desk, monkeypatch):
    job, site, frames = desk
    job.icici()
    assert "login" in state(job, "icici") and not site.asked        # nothing is asked before the login
    job.breeze.login("https://127.0.0.1/?apisession=12345678")
    monkeypatch.setattr(ic, "DAY_CALLS", 7)
    job.icici()
    job.icici()
    first_day = list(site.asked)
    assert job.breeze.calls() == 7 and "tomorrow" in state(job, "icici")
    monkeypatch.setattr(ic, "DAY_CALLS", 100)
    site.busy = 2                                                   # refused calls are repeated
    for _ in range(4):
        job.icici()
    assert state(job, "icici") == "ICICI part finished"
    assert not set(first_day) & set(site.asked[len(first_day):])    # nothing is fetched twice
    pd.testing.assert_frame_equal(job.store.candles("HDFCBANK"), frames["AAA"], check_dtype=False)


def test_an_expired_session_asks_for_a_new_login(desk):
    job, site, _ = desk
    job.breeze.login("12345678")
    site.good = "other"
    with pytest.raises(ic.Refused) as e:
        job.icici()
    assert e.value.kind == "login" and job.breeze.token() is None


def test_a_bad_key_is_refused(desk):
    job, _, _ = desk
    for bad in ("", "a b", "https://x/?other=1", "999999"):
        with pytest.raises(ic.Refused):
            job.breeze.login(bad)
    assert job.breeze.token() is None


def test_both_sources_together_match_the_same_candles_tested_directly(desk, monkeypatch, tmp_path):
    job, _, frames = desk
    monkeypatch.setattr(ic.cfg, "MIN_COMPOSITE", 0.7)
    job.from_dhan()
    job.test()
    assert [r["symbol"] for r in results(tmp_path)[1:]] == ["NOCODE"]       # Dhan's part does not wait for ICICI
    job.breeze.login("12345678")
    job.icici()
    job.test()
    rows = results(tmp_path)
    days = sorted(set(frames["AAA"]["timestamp"].dt.date))
    got = {(x["symbol"], t["opened"], t["r"]) for x in rows[1:-1] for t in x["setups"]}
    want = {(s, t["opened"], t["r"]) for s, c in (("HDFCBANK", "AAA"), ("BIG", "BBB"), ("NOCODE", "CCC"))
            for t in ic.backtest.test_stock(s, frames[c], days[13], days)}
    assert got == want and got and "done" in rows[-1]
    assert {x["symbol"]: x["source"] for x in rows[1:-1]} == {"BIG": "ICICI", "HDFCBANK": "ICICI", "NOCODE": "Dhan"}
    assert job.store.get("compared")[0]["worst_pct"] == 0


def test_entries_are_compared_once_a_year_is_done(desk, monkeypatch, tmp_path):
    job, _, _ = desk
    monkeypatch.setattr(ic.cfg, "MIN_COMPOSITE", 0.7)
    job.breeze.login("12345678")
    for work in (job.from_dhan, job.icici, job.test):
        work()
    ic.compare_entries([job], sleep=lambda s: pytest.fail("waited"))
    path = tmp_path / ("entries-" + ic.RESULTS)
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    live = {r["symbol"]: r["setups"] for r in results(tmp_path) if "setups" in r}
    assert {r["symbol"]: r["entries"]["5m"] for r in rows[1:-1]} == live and "done" in rows[-1]
    path.write_text("\n".join(path.read_text().splitlines()[:3]) + '\n{"symb')       # a restart in the middle
    ic.compare_entries([job], sleep=lambda s: None)
    again = [json.loads(x) for x in path.read_text().splitlines()]
    assert sorted(r["symbol"] for r in again[1:-1]) == sorted(live) and "done" in again[-1]


def test_a_price_jump_in_icici_is_tested_on_dhan_candles(desk, tmp_path):
    job, site, frames = desk
    f = frames["AAA"].copy()
    late = f["timestamp"] >= pd.Timestamp(site.days[30])
    f.loc[late, ["open", "high", "low", "close"]] /= 2
    site.frames["AAA"] = f
    job.breeze.login("12345678")
    for work in (job.from_dhan, job.icici, job.test, job.from_dhan, job.test):
        work()
    rows = {x.get("symbol"): x for x in results(tmp_path)}
    assert rows["HDFCBANK"]["source"] == "Dhan" and not rows["HDFCBANK"]["data"]["jumps"]


def test_a_lost_dhan_token_waits_without_logging_in(desk):
    job, _, _ = desk
    job.dhan.good = False
    assert job.from_dhan() == 60 and "Waiting" in state(job, "dhan")


def test_a_new_listing_needs_no_calls_before_its_first_day(desk):
    job, site, frames = desk
    f = frames["BBB"]
    site.frames["BBB"] = f[f["timestamp"] >= pd.Timestamp(site.days[-13])]
    job.breeze.login("12345678")
    job.icici()
    job.icici()
    assert sum(c == "BBB" for c, _ in site.asked) == 3 and state(job, "icici") == "ICICI part finished"


def test_the_earlier_year_ends_where_the_first_begins(desk, monkeypatch, tmp_path):
    job, _, frames = desk
    old = history(320, 7)
    old["timestamp"] -= old["timestamp"].iloc[-1].normalize() - pd.Timestamp("2026-04-20")
    monkeypatch.setattr(ic.cfg, "MIN_COMPOSITE", 0.7)
    job.dhan.frames = {**dict.fromkeys(("NOCODE", "HDFCBANK", "BIG", "BANK", "NIFTY"), old)}
    job.dhan.instruments = lambda: ({s: (s, 1) for s in ("NOCODE", "HDFCBANK", "BIG")},
                                    {"NIFTYBANK": "BANK", "NIFTY": "NIFTY", "INDIAVIX": "VIX"})
    job.dhan.daily_closes = lambda sid, a, b: [(d, 10.0 + i % 7) for i, d in enumerate(sorted(set(old["timestamp"].dt.date)))]
    base = {**job.plan(), "sessions": ["2026-04-01"] * 65}
    e = ic.EarlierYear(ic.Store(str(tmp_path / "e.db")), job.dhan, lambda: base, sleep=lambda s: None)
    p = e.plan()
    assert p["sessions"][-1] < "2026-04-01" and p["head"]["start"] == p["sessions"][13] >= "2025-04-01"
    e.from_dhan()
    e.test()
    rows = [json.loads(x) for x in (tmp_path / e.results).read_text().splitlines()]
    assert rows[0]["end"] == p["sessions"][-1] and "done" in rows[-1] and len(rows) == 5
    assert all(p["head"]["start"] <= t["opened"][:10] <= rows[0]["end"] for r in rows[1:-1] for t in r["setups"])
    assert e.biases is not job.biases and not (tmp_path / ic.RESULTS).exists()


def test_page_needs_the_pin_and_never_shows_the_key(desk, monkeypatch):
    job, _, _ = desk
    monkeypatch.setenv("ADMIN_PIN", "24682468")
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(ic.cfg, "PORT", port)
    monkeypatch.setattr(web, "Desk", lambda: ic.Desk(job.breeze))
    orders = type("Orders", (), {"token": None, "ready": lambda self: False,
                                 "adopt": lambda self, token: setattr(self, "token", token)})()
    threading.Thread(target=web.serve, args=(type("Worker", (), {"icici": orders})(),), daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    with httpx.Client(transport=httpx.HTTPTransport(retries=5)) as c:
        assert "key" not in c.get(base + "/api/icici").text
        assert c.post(base + "/icici/open", data={"pin": "1"}).status_code == 403
        r = c.post(base + "/icici/open", data={"pin": "24682468"})
        assert r.status_code == 303 and r.headers["location"].endswith("api_key=key")
        assert c.post(base + "/icici/session", data={"pin": "1", "pasted": "12345678"}).status_code == 403
        assert job.breeze.token() is None and orders.token is None
        assert c.post(base + "/icici/session", data={"pin": "24682468", "pasted": "12345678"}).status_code == 200
        assert job.breeze.token() == "tok" == orders.token       # one login serves candles and orders
