import asyncio
import base64
import io
import json
import threading
import time
import zipfile
from datetime import datetime, timedelta

import pandas as pd
import pytest

import icici_live
from icici_live import DAY, LiveTest, candle, parse_tokens


def line(code, at, close=101.0, volume=500):
    return f"NSE,{code},99.0,102.0,100.0,{close},{volume},{DAY} {at}:00,5MIN"


class Clock:
    def __init__(self, at):
        self.now = datetime.fromisoformat(f"{DAY} {at}")

    def __call__(self):
        return self.now


def login(folder, day=DAY):
    token = base64.b64encode(b"USER77:SECRETKEY").decode()
    (folder / "icici_session.json").write_text(json.dumps({"day": day, "key": "k", "token": token}))


def test_reads_tokens_and_candles():
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w") as z:
        z.writestr("NSEScripMaster.txt", '"Token", "ShortName", "Series"\n"0","ACRTEC","EQ"\n"7","ABC","BE"\n"8","ABC","EQ"\n')
        z.writestr("FONSEScripMaster.txt", '"Token", "ShortName", "Series"\n"9","ABC","EQ"\n')
    assert parse_tokens(blob.getvalue()) == {"ABC": "8"}
    assert candle(line("ABC", "09:15")) == ("ABC", datetime.fromisoformat(f"{DAY} 09:15"), (100, 102, 99, 101, 500))
    assert candle("nothing") is None


def test_only_todays_login_counts(tmp_path):
    t = LiveTest(Clock("09:00"), folder=tmp_path)
    assert t.session() is None
    login(tmp_path, "2026-12-30")
    assert t.session() is None
    login(tmp_path)
    assert t.session() == ("USER77", "SECRETKEY")


def test_steps_and_going_back_when_icici_closes_a_bigger_set(tmp_path):
    clock = Clock("08:50")
    t = LiveTest(clock, folder=tmp_path)
    t.stocks = [(str(i), str(i), str(i)) for i in range(480)]
    sizes = []
    for at in ("08:50", "09:15", "09:30", "09:45", "10:00"):
        clock.now = datetime.fromisoformat(f"{DAY} {at}")
        sizes.append(t.wanted())
    assert sizes == [50, 50, 150, 300, 480]
    t.joined, t.joined_at = t.stocks, time.monotonic()
    for _ in range(3):
        t.dropped()
    assert t.wanted() == 300


@pytest.mark.parametrize("late,label", [(302, "start"), (2, "end")])
def test_delay_is_measured_from_the_close(tmp_path, late, label):
    clock = Clock("09:15")
    t = LiveTest(clock, folder=tmp_path)
    for at in ("09:20", "09:25"):
        clock.now = datetime.fromisoformat(f"{DAY} {at}") + timedelta(seconds=late)
        t.on_candle(line("ABC", at))
    s = t.summary()
    assert s["time_on_candle_is"] == label
    assert [b["last_seconds"]["median"] for b in s["bars"]] == [2, 2]


class FakeDhan:
    calls = 0

    def _saved(self):
        return "t"

    def _works(self, _):
        return True

    def instruments(self):
        return {"AAA": ("1", 0.05), "BBB": ("2", 0.05)}, {}

    def candles(self, sid, start, end):
        self.calls += 1
        assert sid in ("1", "2") and start.date().isoformat() == DAY
        at = pd.date_range(f"{DAY} 09:15", periods=3, freq="5min")
        return pd.DataFrame({"timestamp": at, "open": 100.0, "high": 102.0, "low": 99.0,
                             "close": [101.0, 101.0, 101.5], "volume": [500.0, 500.0, 502.0]})


def test_compare_and_restart(tmp_path):
    t = LiveTest(Clock("15:40"), folder=tmp_path)
    t.raw.write_text("".join(f"{DAY}T{h}:01 {line(c, a)}\n" for c in ("AA", "BB")
                             for a, h in (("09:15", "09:20"), ("09:20", "09:25"), ("09:25", "09:30"))
                             if (c, a) != ("BB", "09:20")) + "torn li")
    t.reload()
    t.stocks = [("AAA", "AA", "1"), ("BBB", "BB", "2")]
    t.compare(FakeDhan())
    c = t.compared
    assert (c["time_read_as"], c["candles_expected"], c["missing_at_icici"], c["failed"]) == ("start", 6, 1, [])
    r = c["result"]["start"]
    assert (r["compared"], r["ohlc_same"], r["volume_same"], r["volume_within_1%"]) == (5, 3, 3, 5)
    t.save()
    assert LiveTest(folder=tmp_path).finished()


def test_other_days_do_nothing(tmp_path):
    clock = Clock("09:00")
    clock.now += timedelta(days=1)
    LiveTest(clock, folder=tmp_path).run()
    assert not list(tmp_path.iterdir())


def test_against_a_simulated_feed(tmp_path, monkeypatch):
    """A real Socket.IO server: login passed, joins received, one lost connection, nothing secret kept."""
    web = pytest.importorskip("aiohttp.web")
    import socketio
    sio, joins, logins, port = socketio.AsyncServer(async_mode="aiohttp"), [], [], []

    @sio.event
    async def connect(sid, environ, auth):
        logins.append(auth)
        if auth["token"] != "SECRETKEY":
            raise ConnectionRefusedError("bad token " + auth["token"])

    @sio.on("join")
    async def join(sid, room):
        joins.append(room)
        await sio.emit("5MIN", line("C" + room[4:], "09:15"), to=sid)
        if len(joins) == 5:
            await sio.disconnect(sid)

    async def serve():
        app = web.Application()
        sio.attach(app, socketio_path=icici_live.PATH)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port.append(site._server.sockets[0].getsockname()[1])
        await asyncio.Event().wait()

    threading.Thread(target=lambda: asyncio.run(serve()), daemon=True).start()
    while not port:
        time.sleep(0.05)
    clock = Clock("09:20")
    t = LiveTest(clock, sleep=lambda s: time.sleep(min(s, 0.05)), server=f"http://127.0.0.1:{port[0]}", folder=tmp_path)
    t.stocks = [(f"S{i}", f"C{i}", str(i)) for i in range(5)]
    login(tmp_path)
    with open(t.raw, "a") as t.out:
        worker = threading.Thread(target=t.receive)
        worker.start()
        end = time.time() + 15
        while len(joins) < 10 and time.time() < end:
            time.sleep(0.05)
        time.sleep(0.3)
        clock.now = datetime.fromisoformat(f"{DAY} 15:33")
        worker.join(5)
    assert not worker.is_alive()
    assert joins == [f"4.1!{i}" for i in range(5)] * 2 and logins[0] == {"user": "USER77", "token": "SECRETKEY"}
    s = t.summary()
    assert s["stocks_seen"] == 5 and s["messages"] >= 9 and not s["silent"]
    assert any("Connection ended" in e for e in s["events"])
    kept = "".join(p.read_text() for p in tmp_path.iterdir() if p.name != "icici_session.json")
    assert "SECRETKEY" not in kept and "USER77" not in kept
