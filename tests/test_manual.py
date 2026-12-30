"""The Orders tab against a stand-in for ICICI: nothing leaves without a confirmed quote, and nothing leaves twice."""
from datetime import timedelta

import pytest

import web
from manual import ManualDesk
from test_ordertest import d, orders     # noqa: F401  (the fixture)


@pytest.fixture
def m(d):
    d.m = ManualDesk(d.w)
    return d


def ask(m, **kw):
    return m.m.post({"action": "quote", "symbol": "acme", "side": "buy", "type": "market", "qty": 2, **kw})


def send(m, **kw):
    code, q = ask(m, **kw)
    assert code == 200, q
    return m.m.post({"action": "send", "offer": q["offer"]})


def look(m, times=5):
    for _ in range(times):
        m.now += timedelta(seconds=3)
        m.m.follow()


def test_a_market_buy_is_shown_first_and_sent_once(m):
    code, q = ask(m)
    assert code == 200 and (q["qty"], q["price"], q["total"], q["funds"]) == (2, 100.5, 201.0, 150000.0)
    assert not orders(m)
    assert m.m.post({"action": "send", "offer": q["offer"]})[1]["ok"]
    assert m.m.post({"action": "send", "offer": q["offer"]})[0] == 400
    look(m)
    assert len(orders(m)) == 1 and m.bank.book[0]["price"] == "100.50"
    assert m.w.mode() == "shadow" and not m.w.trades and not m.w.pnl()["trades"] and not m.w.view()["trades"]
    row = m.m.orders()["orders"][0]
    assert (row["symbol"], row["status"], row["here"]) == ("ACME", "Executed", True)


def test_an_old_quote_is_refused(m):
    q = ask(m)[1]
    m.now += timedelta(seconds=91)
    assert m.m.post({"action": "send", "offer": q["offer"]})[0] == 400 and not orders(m)


def test_a_newer_quote_replaces_the_older(m):
    old = ask(m)[1]
    ask(m, qty=3)
    assert m.m.post({"action": "send", "offer": old["offer"]})[0] == 400 and not orders(m)


@pytest.mark.parametrize("bad", [
    {"qty": 0}, {"qty": 1.5}, {"qty": True}, {"qty": "2"}, {"side": "short"}, {"type": "stop"}, {"symbol": "NOPE"},
    {"type": "limit", "price": ""}, {"type": "limit", "price": "nan"}, {"type": "limit", "price": 1000}, {"type": "limit", "price": -5},
    {"qty": 1600}, {"stop": 101}, {"stop": 50}, {"side": "sell", "type": "stop", "price": 101}, {"side": "sell", "type": "stop", "price": 10}])
def test_bad_input(m, bad):
    assert ask(m, **bad)[0] == 400


def test_prices_are_rounded_in_the_owners_favour(m):
    m.w.prices["ACME"] = 300.0
    assert ask(m, type="limit", price="299.98")[1]["price"] == 299.95
    assert ask(m, side="sell", type="limit", price="300.02")[1]["price"] == 300.05


def test_stop_loss_follows_the_fill_once(m):
    m.bank.fill = False
    assert send(m, stop=97)[1]["ok"]
    look(m)
    assert len(orders(m)) == 1
    m.bank.execute(m.bank.book[0])
    look(m, 20)
    o = m.bank.book[1]
    assert len(orders(m)) == 2 and (o["action"], o["stoploss"], o["price"], o["quantity"]) == ("Sell", "97.00", "96.00", "2")


def test_stop_loss_covers_a_part_fill_then_cancel(m):
    m.bank.fill = False
    send(m, qty=10, stop=97)
    m.bank.book[0].update(status="Partially Executed", pending_quantity="6", average_price="100.5")
    look(m, 10)
    m.bank.book[0].update(status="Partially Executed And Cancelled", pending_quantity="0", cancelled_quantity="3")
    look(m, 20)
    assert [o["quantity"] for o in m.bank.book[1:]] == ["4", "3"]


def test_a_cancelled_buy_gets_no_stop(m):
    m.bank.fill = False
    send(m, stop=97)
    assert m.m.post({"action": "cancel", "id": "2026N1"})[1]["ok"]
    look(m, 20)
    assert len(orders(m)) == 1 and m.m.post({"action": "cancel", "id": "2026N1"})[0] == 400


def test_a_refused_stop_is_loud_and_not_repeated(m):
    m.bank.refuse_sl = True
    send(m, stop=97)
    look(m, 20)
    rows = m.m.orders()["orders"]
    assert len(orders(m)) == 2 and any("NO STOP-LOSS" in r["note"] for r in rows) and any(r["status"] == "Not placed" for r in rows)


def test_an_unanswered_order_is_found_not_repeated(m):
    m.bank.fail["POST", "order"] = True         # carried out, but the answer is lost
    got = send(m, stop=97)[1]
    assert not got["ok"] and "Do not send it again" in got["message"]
    look(m, 20)
    assert [o["action"] for o in m.bank.book] == ["Buy", "Sell"] and len(orders(m)) == 2


def test_an_order_that_never_arrived(m, monkeypatch):
    import httpx
    real = m.bank.POST_order
    monkeypatch.setattr(m.bank, "POST_order", lambda b: (_ for _ in ()).throw(httpx.ReadTimeout("x")))
    send(m, stop=97)
    monkeypatch.setattr(m.bank, "POST_order", real)
    look(m, 20)
    assert not m.bank.book and "no record" in m.m.orders()["orders"][0]["note"] and len(orders(m)) == 1


def test_an_order_on_its_way_is_left_alone(m, monkeypatch):
    real = m.bank.POST_order

    def slow(b):
        out = real(b)
        if b["action"] == "buy":
            m.now += timedelta(seconds=5)
            m.m.follow()                    # the other thread looks while this one waits
        return out
    monkeypatch.setattr(m.bank, "POST_order", slow)
    send(m, stop=97)
    look(m, 20)
    assert [o["action"] for o in m.bank.book] == ["Buy", "Sell"]


def test_restart_between_buy_and_stop(m):
    send(m, stop=97)
    m.m = ManualDesk(m.w)
    look(m, 20)
    assert len(orders(m)) == 2


def test_sells(m):
    assert send(m, side="sell", type="stop", price=98)[1]["ok"]
    assert m.bank.book[0]["stoploss"] == "98.00"
    assert any("already waiting" in x for x in ask(m, side="sell")[1]["notes"])
    m.bank.fail["POST", "order"] = "Insufficient holdings"
    assert "Insufficient holdings" in send(m, side="sell")[1]["message"]
    look(m, 10)
    row = next(r for r in m.m.orders()["orders"] if not r["id"])
    assert row["status"] == "Not placed" and "refused it: Insufficient holdings" in row["note"] and len(orders(m)) == 2
    q = ask(m, side="sell", yesterday=True)[1]
    assert q["product"] == "btst" and any("previous trading day" in x for x in q["notes"])


def test_the_scanners_real_trade_is_protected(m):
    q = ask(m)[1]
    m.w.trades = [{"symbol": "ACME", "live": {"done": False, "order": {"id": "2026N9"}}}]
    assert ask(m)[0] == 400 and m.m.post({"action": "send", "offer": q["offer"]})[0] == 400 and not orders(m)
    assert m.m.post({"action": "cancel", "id": "2026N9"})[0] == 400


def test_hours_login_and_old_prices(m):
    start = m.now
    m.now += timedelta(seconds=60)
    assert ask(m)[0] == 400                                     # market needs a fresh price
    code, q = ask(m, type="limit", price=100)
    assert code == 200 and "old" in q["notes"][0]
    m.now = start.replace(hour=15, minute=30)
    assert ask(m, type="limit", price=100)[0] == 400
    m.now = start + timedelta(days=1)
    assert "Log in" in ask(m)[1]["message"] and m.m.orders()["login"] is False


def test_over_http_the_pin_is_needed(m, monkeypatch):
    import json, threading, urllib.error, urllib.request
    from config import cfg
    monkeypatch.setenv("ADMIN_PIN", "4321")
    monkeypatch.setattr(cfg, "PORT", 18766)
    monkeypatch.setattr(cfg, "HOST", "127.0.0.1")
    monkeypatch.setattr(ManualDesk, "watch", lambda self: None)
    web._wrong.clear()
    threading.Thread(target=web.serve, args=(m.w,), daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(**body):
        r = urllib.request.Request("http://127.0.0.1:18766/api/manual", json.dumps(body).encode(), {"Content-Type": "application/json"})
        for _ in range(50):
            try:
                with opener.open(r) as a:
                    return a.status, json.loads(a.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())
            except urllib.error.URLError:
                __import__("time").sleep(.1)
    quote = {"action": "quote", "symbol": "ACME", "side": "buy", "type": "market", "qty": 1}
    assert call(action="orders")[0] == 403 and call(**quote, pin="1")[0] == 403
    key = call(**quote, pin="4321")[1]["offer"]
    assert call(action="send", offer=key, pin="1")[0] == 403 and not orders(m)
    assert call(action="send", offer=key, pin="4321")[1]["ok"] and len(orders(m)) == 1
    web._wrong.clear()
