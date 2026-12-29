"""The page /orders: the check that sends nothing, and the confirmed 1-share test, through the real worker loop."""
import json
import re
from datetime import timedelta

import httpx
import pytest

import dhan
import ordertest
import rules
import web
from config import cfg
from dhan import Dhan
from ordertest import OrderDesk
from test_breeze import Desk, Icici
from worker import Worker


class Bank(Icici):
    """ICICI behind the proxy, which also answers which address it uses."""
    refuse_sl = False

    def __call__(self, req):
        if req.url.host == "api.ipify.org":
            return httpx.Response(200, text="10.1.2.3")
        return super().__call__(req)

    def POST_order(self, b):
        if b["stoploss"] and self.refuse_sl:
            return self.say(None, "Stop loss not allowed")
        return super().POST_order(b)

    def DELETE_order(self, b):
        if b["order_id"] == ordertest.NO_ORDER:
            return self.say(None, "Order not found")
        return super().DELETE_order(b)


@pytest.fixture
def d(tmp_path, monkeypatch):
    monkeypatch.setenv("ORDER_PROXY", "user:secret@10.1.2.3:3128")
    monkeypatch.setattr(cfg, "CAPITAL_PER_TRADE", 0.0)
    d = Desk(tmp_path, monkeypatch)
    monkeypatch.setattr(cfg, "ORDER_BROKER", "dhan")
    d.bank = Bank(d)
    d.b = d.client()
    d.store.db.execute("DELETE FROM trades")
    d.price = 100.0
    feed = type("Prices", (), {"prices": lambda self, sids, idx=(): {"1": d.price}})()
    d.w = Worker(feed, d.store, clock=lambda: d.now, icici=d.b)
    d.w.day, d.w.sessions = d.now.date(), [d.now.date()]
    d.w.stocks, d.w.prices = {"ACME": {"sid": "1", "tick": 0.05, "industry": "x"}}, {"ACME": 100.0}
    d.w.priced_at = d.now
    d.page = OrderDesk(d.w)
    monkeypatch.setattr(ordertest, "STOCK", "ACME")
    d.b.login("12345678")
    d.bank.calls.clear()
    return d


def run(d, steps=60):
    for _ in range(steps):
        d.now += timedelta(seconds=2)
        d.w.poll(d.now)


def offer(d):
    code, page = d.page.post("/orders/quote", {"symbol": "acme"})
    assert code == 200, page
    return re.search(r'name="offer" value="([^"]+)"', page)[1], page


def orders(d):
    return [c for c in d.bank.calls if c[:2] == ("POST", "order")]


def test_check_sends_no_order_and_hides_the_proxy_password(d):
    code, page = d.page.post("/orders/check", {})
    assert code == 200 and "PROBLEM" not in page and "10.1.2.3, the proxy itself" in page and "secret" not in page
    assert "150,000.00" in page and "Order not found" in page and not orders(d) and not d.bank.book


def test_check_names_a_wrong_address_and_a_missing_login(d, monkeypatch):
    d.bank.fail["DELETE", "order"] = "Request Denied: The IP address used does not match with the static IP declared"
    assert (False, "Order requests") in [r[:2] for r in ordertest.check(d.b)]
    monkeypatch.delenv("ORDER_PROXY")
    d.now += timedelta(days=1)
    assert [r[1] for r in ordertest.check(d.b) if r[0] is False] == ["ORDER_PROXY", "Today's ICICI login"]


def test_nothing_is_sent_before_the_confirmation(d):
    key, page = offer(d)
    assert "ACME" in page and "1 share" in page and "at most Rs 101.00" in page
    run(d)
    assert not orders(d)
    assert d.page.post("/orders/confirm", {"offer": "wrong"})[0] == 400
    d.now += timedelta(seconds=60)
    assert d.page.post("/orders/confirm", {"offer": key})[0] == 400         # older than 90 seconds
    run(d)
    assert not orders(d)


def test_one_share_round_trip_on_shadow_without_capital(d):
    key, _ = offer(d)
    assert d.page.post("/orders/confirm", {"offer": key})[0] == 200
    assert d.page.post("/orders/confirm", {"offer": key})[0] == 400         # one confirmation, one test
    run(d)
    assert [(o["action"], o["stoploss"], o["quantity"], o["status"]) for o in d.bank.book] == [
        ("Buy", "", "1", "Executed"), ("Sell", "97.45", "1", "Cancelled"), ("Sell", "", "1", "Executed")]
    assert "It works" in d.page.page() and "ICICI shows: action Sell, order_type limit, price 96.00, stoploss 97.00" in d.page.page()
    assert "Stop moved to 97.45" in d.page.page() and not d.w.trades and d.w.mode() == "shadow"
    assert d.w.view()["trades"] == [] and d.w.pnl()["trades"] == []
    json.dumps(d.w.view(), default=str)


def test_refused_stop_still_sells_the_share(d):
    d.bank.refuse_sl = True
    d.page.post("/orders/confirm", {"offer": offer(d)[0]})
    run(d)
    assert [o["action"] for o in d.bank.book] == ["Buy", "Sell"] and not d.w.trades
    assert "Stop loss not allowed" in d.page.page() and "was not confirmed" in d.page.page()


def test_a_stop_that_cannot_move_is_replaced(d):
    d.page.post("/orders/confirm", {"offer": offer(d)[0]})
    d.bank.fail["PUT", "order"] = "Modification not allowed"
    run(d)
    assert [o["status"] for o in d.bank.book] == ["Executed", "Cancelled", "Cancelled", "Executed"]
    assert "could not be moved" in d.page.page() and not d.w.trades


def test_an_ignored_trigger_is_named(d, monkeypatch):
    place = d.bank.POST_order
    monkeypatch.setattr(d.bank, "POST_order", lambda b: place({**b, "stoploss": ""}))
    d.page.post("/orders/confirm", {"offer": offer(d)[0]})
    run(d)
    assert len(d.bank.book) == 2 and "ignored the trigger" in d.page.page() and not d.w.trades


def test_unfilled_buy_is_cancelled(d):
    d.bank.fill = False
    d.page.post("/orders/confirm", {"offer": offer(d)[0]})
    run(d)
    assert [o["status"] for o in d.bank.book] == ["Cancelled"] and "No share was bought" in d.page.page()


def test_refused_buy_is_not_repeated(d):
    d.page.post("/orders/confirm", {"offer": offer(d)[0]})
    d.bank.fail["POST", "order"] = "The IP address used does not match"
    run(d)
    assert len(orders(d)) == 1 and "The IP address used" in d.page.page() and not d.w.trades


@pytest.mark.parametrize("change", ["price", "late", "paused"])
def test_begin_checks_again(d, change):
    d.page.post("/orders/confirm", {"offer": offer(d)[0]})
    if change == "price":
        d.price = 100.8
    elif change == "late":
        d.now += timedelta(seconds=120)
    else:
        d.store.set("paused", True)
    run(d)
    assert not orders(d) and "Nothing was sent" in d.page.page() and d.store.get("test_buy") is None


def test_a_stuck_scanner_takes_no_confirmation(d):
    """29 Dec 2026: the worker slept after a refused Dhan login while the page said Confirmed."""
    key, _ = offer(d)
    d.now += timedelta(seconds=60)                  # no prices since then, the quote itself is still valid
    code, page = d.page.post("/orders/confirm", {"offer": key})
    assert code == 400 and "Nothing was sent" in page and "Dhan" in page and not d.store.get("test_buy")
    assert d.page.post("/orders/quote", {"symbol": "ACME"})[0] == 400
    run(d, 1)
    assert d.page.post("/orders/confirm", {"offer": offer(d)[0]})[0] == 200
    assert "not sent yet" in d.page.page()
    run(d)
    assert "not sent yet" not in d.page.page() and len(orders(d)) == 3


def test_restart_in_the_middle_still_sells(d):
    d.page.post("/orders/confirm", {"offer": offer(d)[0]})
    run(d, 2)
    assert len(d.bank.book) >= 1
    w = Worker(d.w.dhan, d.store, clock=lambda: d.now, icici=d.client())
    w.day, w.sessions, w.stocks, w.prices = d.w.day, d.w.sessions, d.w.stocks, d.w.prices
    d.w = w
    run(d)
    assert [o["action"] for o in d.bank.book if o["status"] == "Executed"] == ["Buy", "Sell"] and not w.trades


def test_kill_switch_ends_the_test(d):
    d.page.post("/orders/confirm", {"offer": offer(d)[0]})
    run(d, 2)
    d.store.set("close_all", True)
    run(d)
    assert [o["action"] for o in d.bank.book if o["status"] == "Executed"] == ["Buy", "Sell"] and not d.w.trades


def test_outside_hours_or_with_an_open_trade(d):
    assert ordertest.problem(d.w, "ACME", d.now.replace(hour=15, minute=11))
    assert ordertest.problem(d.w, "ACME", d.now.replace(hour=9, minute=10))
    assert ordertest.problem(d.w, "<b>", d.now)
    d.w.trades = [{"symbol": "ACME", "status": "OPEN"}]
    assert "open trade" in ordertest.problem(d.w, "ACME", d.now)


@pytest.mark.parametrize("bad", ["socks5://1.2.3.4:1080", "http://[bad"])
def test_a_bad_proxy_never_stops_the_scanner_or_is_bypassed(monkeypatch, bad):
    monkeypatch.setenv("ORDER_PROXY", bad)
    d = Dhan()
    assert d.order_http is not d.http
    with pytest.raises(httpx.TransportError):
        d.order_http.request("GET", "https://example.com")
    monkeypatch.setenv("ORDER_PROXY", "1.2.3.4:3128")
    assert dhan.proxy_url() == "http://1.2.3.4:3128" and isinstance(Dhan().order_http, httpx.Client)


def test_the_page_over_http_needs_the_pin(d, monkeypatch):
    import threading
    import urllib.error
    import urllib.request
    monkeypatch.setenv("ADMIN_PIN", "4321")
    monkeypatch.setattr(cfg, "PORT", 18765)
    monkeypatch.setattr(cfg, "HOST", "127.0.0.1")
    web._wrong.clear()
    threading.Thread(target=web.serve, args=(d.w,), daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def ask(path, data=None):
        for _ in range(50):
            try:
                with opener.open("http://127.0.0.1:18765" + path, data) as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read().decode()
            except urllib.error.URLError:
                __import__("time").sleep(.1)
    assert ask("/orders")[0] == 200
    assert ask("/orders/quote", b"symbol=ACME&pin=1")[0] == 403 and ask("/orders/check", b"pin=")[0] == 403
    code, page = ask("/orders/quote", b"symbol=ACME&pin=4321")
    key = re.search(r'name="offer" value="([^"]+)"', page)[1]
    assert ask("/orders/confirm", f"offer={key}&pin=1".encode())[0] == 403 and not d.store.get("test_buy")
    assert ask("/orders/confirm", f"offer={key}&pin=4321".encode())[0] == 200 and d.store.get("test_buy")
    web._wrong.clear()
