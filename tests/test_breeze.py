"""ICICI orders against a stand-in for the Breeze API, built from its published request and response formats."""
import hashlib
import io
import json
import zipfile
from datetime import datetime, timedelta

import httpx
import pytest

import breeze
import rules
import web
from breeze import Breeze, BreezeError
from config import cfg
from orders import Orders
from store import Store
from test_scanner import T0, trade


class Icici:
    """ICICI's side: checks each signature and keeps an order book."""
    def __init__(self, desk):
        self.desk, self.book, self.calls, self.fill, self.fail = desk, [], [], True, {}

    def __call__(self, req):
        body, path = json.loads(req.content), req.url.path.rsplit("/", 1)[1]
        self.calls.append((req.method, path, body))
        if path == "customerdetails":
            good = body == {"SessionToken": "12345678", "AppKey": "app+key"}
            return self.say({"session_token": "dXNlcjprZXk="} if good else None, None if good else "Invalid session.")
        h = req.headers
        sign = hashlib.sha256((h["X-Timestamp"] + req.content.decode() + "sec").encode()).hexdigest()
        assert h["X-Checksum"] == "token " + sign and h["X-SessionToken"] == "dXNlcjprZXk=" and h["X-AppKey"] == "app+key"
        fail = self.fail.pop((req.method, path), None)
        if isinstance(fail, str):
            return self.say(None, fail)
        out = getattr(self, f"{req.method}_{path}")(body)
        if fail:
            raise httpx.ReadTimeout("slow")
        return out

    @staticmethod
    def say(success, error=None):
        return httpx.Response(200, json={"Success": success, "Status": 500 if error else 200, "Error": error})

    def GET_funds(self, body):
        return self.say({"allocated_equity": 200000.0, "block_by_trade_equity": "50,000.0", "unallocated_balance": "9"})

    def POST_order(self, b):
        if b["order_type"] != "limit":          # what ICICI answered on 29 Dec 2026
            return self.say(None, "Invalid Market/Limit indicator:")
        assert b["user_remark"].isalnum() and b["stock_code"] == "ACMLTD" and b["exchange_code"] == "NSE"
        if b["action"] == "sell":
            days = (self.desk.now.date() - T0.date()).days
            if b["product"] != ("btst" if days == 1 else "cash"):
                return self.say(None, "Insufficient holdings")
        o = {"order_id": f"2026N{len(self.book) + 1}", "stock_code": b["stock_code"], "action": b["action"].title(),
             "product": b["product"], "order_type": b["order_type"], "stoploss": b["stoploss"], "quantity": b["quantity"],
             "price": b["price"], "average_price": "0", "cancelled_quantity": "0", "pending_quantity": b["quantity"],
             "status": "Ordered", "user_remark": "", "order_datetime": f"{self.desk.now:%d-%b-%Y %H:%M}"}
        self.book.append(o)
        if not b["stoploss"] and self.fill:
            self.execute(o)
        return self.say({"order_id": o["order_id"], "message": "placed", "user_remark": None})

    @staticmethod
    def execute(o):
        o.update(status="Executed", pending_quantity="0", average_price=o["price"])

    def GET_order(self, b):
        rows = [o for o in self.book if o["order_id"] == b["order_id"]] if "order_id" in b else [
            o for o in self.book if o["order_datetime"][:11] == f"{self.desk.now:%d-%b-%Y}"]
        return self.say(rows) if rows else self.say(None, "No Data Found")

    def PUT_order(self, b):
        o = next(o for o in self.book if o["order_id"] == b["order_id"])
        assert b["order_type"] == "limit" and float(b["stoploss"]) > 0
        o.update(stoploss=b["stoploss"], price=b["price"])
        return self.say({"message": "Successfully Modified the order", "order_id": b["order_id"]})

    def DELETE_order(self, b):
        o = next(o for o in self.book if o["order_id"] == b["order_id"])
        if o["status"] == "Ordered":
            o.update(status="Cancelled", cancelled_quantity=o["quantity"], pending_quantity="0")
        return self.say({"message": "cancelled", "order_id": b["order_id"]})

    def GET_trades(self, b):
        return self.say(self.trades)

    def working(self):
        return [o for o in self.book if o["status"] == "Ordered"]


class Desk:
    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setenv("BREEZE_API_KEY", "app+key")
        monkeypatch.setenv("BREEZE_SECRET_KEY", "sec")
        monkeypatch.setattr(cfg, "DATA_DIR", str(tmp_path))
        monkeypatch.setattr(cfg, "ORDER_BROKER", "icici")
        monkeypatch.setattr(breeze.time, "monotonic", lambda: self.now.timestamp())
        monkeypatch.setattr(Breeze, "load_codes", self.codes)
        self.now, self.bank, self.store = T0, Icici(self), Store(":memory:")
        self.b, self.t = self.client(), trade()
        self.orders = Orders(None, self.store, self.b)
        self.store.save(self.t)

    def codes(self):
        self.b.codes, self.b.codes_day = {"ACME": "ACMLTD"}, self.now.date()

    def client(self):
        return Breeze(httpx.Client(transport=httpx.MockTransport(self.bank)), clock=lambda: self.now)

    def open(self):
        self.orders.open(self.t, "1", 0.05, [], self.now)

    def at(self, price, steps=6, days=0):
        for _ in range(steps):
            self.now += timedelta(seconds=2)
            self.t["ltp"] = price
            if self.t["status"] != "CLOSED":
                rules.manage(self.t, price, self.now)
            self.orders.sync(self.t, self.now, days)

    @property
    def live(self):
        return self.t["live"]


@pytest.fixture
def desk(tmp_path, monkeypatch):
    return Desk(tmp_path, monkeypatch)


def test_login_takes_the_key_or_the_whole_address(desk):
    assert not desk.b.ready() and desk.b.login_url().endswith("api_key=app%2Bkey")
    with pytest.raises(BreezeError, match="Invalid session"):
        desk.b.login("99999999")
    with pytest.raises(BreezeError, match="session key"):
        desk.b.login("https://127.0.0.1/?other=1")
    desk.b.login("https://127.0.0.1/?apisession=12345678")
    assert desk.b.ready() and desk.client().ready()         # a restart keeps the login
    desk.now += timedelta(days=1)
    assert not desk.b.ready() and not desk.client().ready()


def test_no_order_without_a_login(desk):
    desk.open()
    assert "Log in to ICICI" in desk.live["note"] and desk.live["done"] and not desk.bank.calls


def test_trade_from_buy_to_t3(desk):
    desk.b.login("12345678")
    desk.open()
    desk.at(100)
    buy, stop = desk.bank.book
    assert (buy["action"], buy["quantity"], buy["product"], buy["price"]) == ("Buy", "500", "cash", "100.50")
    assert (stop["order_type"], stop["stoploss"], stop["price"], stop["quantity"]) == ("limit", "98.00", "97.00", "500")
    desk.at(103, steps=10)
    assert desk.live["held"] == 250 and [o["stoploss"] for o in desk.bank.working()] == ["100.00"]
    desk.at(104, steps=1)
    desk.t["stop"] = 101.0
    desk.at(104)
    assert [o["stoploss"] for o in desk.bank.working()] == ["101.00"]
    desk.at(105, steps=10)
    desk.at(108, steps=10)
    assert desk.live["done"] and desk.live["held"] == 0 and not desk.bank.working()


@pytest.mark.parametrize("days", [1, 2])
def test_overnight_needs_a_login_and_the_right_product(desk, days):
    desk.b.login("12345678")
    desk.open()
    desk.at(103, steps=15)
    desk.bank.working()[0]["status"] = "Expired"
    desk.now += timedelta(days=days)
    before = len(desk.bank.calls)
    desk.at(103, days=days)
    assert "UNPROTECTED" in desk.live["note"] and len(desk.bank.calls) == before and desk.live["fails"] == 0
    desk.b.login("12345678")
    desk.at(103, days=days)
    assert [(o["product"], o["quantity"]) for o in desk.bank.working()] == [("btst" if days == 1 else "cash", "250")]
    assert "stop-loss at" in desk.live["note"]


def test_refused_sell_tries_the_other_product(desk):
    desk.b.login("12345678")
    desk.open()
    desk.at(103, steps=15)
    desk.bank.working()[0]["status"] = "Expired"
    desk.now += timedelta(days=1)
    desk.b.login("12345678")
    desk.at(103, steps=40, days=2)          # one session more than ICICI counts
    assert [o["product"] for o in desk.bank.working()] == ["btst"]


def test_unanswered_buy_is_found_without_its_remark(desk):
    desk.b.login("12345678")
    desk.bank.fail["POST", "order"] = True
    desk.open()
    assert "CHECK ICICI" in desk.live["note"]
    desk.at(100)
    assert [o["action"] for o in desk.bank.book] == ["Buy", "Sell"] and desk.live["held"] == 500


def test_refused_buy_keeps_the_reason_and_is_not_repeated(desk):
    desk.b.login("12345678")
    desk.bank.fail["POST", "order"] = "Stock is not enabled for trading"
    desk.open()
    desk.at(100, steps=20)
    assert not desk.bank.book and desk.live["done"] and "not enabled" in desk.live["note"]


def test_wrong_ip_is_a_plain_refusal(desk):
    desk.b.login("12345678")
    desk.bank.fail["POST", "order"] = "Request Denied: The IP address used does not match with the static IP declared"
    desk.open()
    assert "IP address" in desk.live["note"] and desk.live["order"] is None


def test_partly_filled_buy(desk):
    desk.b.login("12345678")
    desk.bank.fill = False
    desk.open()
    desk.bank.book[0].update(status="Partially Executed And Cancelled", cancelled_quantity="380", pending_quantity="0",
                             average_price="100.2")
    desk.at(100)
    assert desk.live["held"] == 120 and desk.bank.working()[0]["quantity"] == "120"
    row = dict(desk.bank.book[0], cancelled_quantity="0")
    desk.bank.trades = [{"executed_quantity": "100", "execution_price": "100"}, {"executed_quantity": "20", "execution_price": "106"}]
    assert desk.b._plain(row)["filledQty"] == 120 and desk.b._plain(row)["averageTradedPrice"] == 101
    desk.bank.trades = []
    with pytest.raises(BreezeError) as e:
        desk.b._plain(row)
    assert e.value.uncertain


def test_stays_within_the_call_limits(desk):
    """Five open positions, looked at every 2 seconds for an hour."""
    desk.b.login("12345678")
    desk.open()
    desk.at(100)
    before = len(desk.bank.calls)
    for _ in range(1800):
        desk.now += timedelta(seconds=2)
        for _ in range(5):
            desk.b.order(desk.live["order"]["id"])
    assert (len(desk.bank.calls) - before) * 6.25 < 2500


def test_a_trade_stays_with_the_broker_that_bought_it(desk, monkeypatch):
    desk.b.login("12345678")
    desk.open()
    monkeypatch.setattr(cfg, "ORDER_BROKER", "dhan")
    desk.at(100)
    assert desk.live["held"] == 500 and len(desk.bank.working()) == 1


def test_stock_codes():
    rows = ['"Token", "ShortName", "Series", "CompanyName", "ExchangeCode"'] + [
        f'"{i}", "S{i}", "EQ", "Company, {i}", "SYM{i}"' for i in range(1100)] + [
        '"7", "RELIND", "EQ", "RELIANCE INDUSTRIES", "RELIANCE"', '"8", "OTHER", "N1", "A bond", "RELIANCE"']
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w") as z:
        z.writestr("FONSEScripMaster.txt", "x")
        z.writestr("NSEScripMaster.txt", "\n".join(rows))
    codes = Breeze.parse_master(blob.getvalue())
    assert codes["RELIANCE"] == "RELIND" and len(codes) == 1101


def test_dashboard_login_needs_the_pin(desk, monkeypatch):
    w = type("W", (), {"store": desk.store, "icici": desk.b, "orders": Orders(None, desk.store, desk.b)})()
    web._wrong.clear()
    monkeypatch.setenv("ADMIN_PIN", "4321")
    assert web.control(w, {"action": "icici_link", "pin": "1"})[0] == 403
    assert web.control(w, {"action": "real", "pin": "4321"}) == (400, "Log in to ICICI first")
    assert "api_key=" in web.control(w, {"action": "icici_link", "pin": "4321"})[1]
    assert web.control(w, {"action": "icici_login", "pin": "4321", "key": "bad!"})[0] == 400
    assert web.control(w, {"action": "icici_login", "pin": "4321", "key": "12345678"})[0] == 200
    assert web.control(w, {"action": "real", "pin": "4321"})[0] == 200
    web._wrong.clear()


def test_connection_status_for_the_dashboard(monkeypatch, tmp_path):
    from breeze import Breeze, BreezeError
    monkeypatch.setattr(cfg, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BREEZE_API_KEY", "k")
    monkeypatch.setenv("BREEZE_SECRET_KEY", "s")
    now = [datetime(2026, 12, 29, 9, 0)]
    b = Breeze(http=object(), clock=lambda: now[0])
    b.probe()
    assert b.link()["state"] == "off"
    b.adopt("one")
    assert b.link()["state"] == "checking"
    monkeypatch.setattr(b, "funds", lambda: 123456.0)
    b.probe()
    assert b.link() == {"state": "ok", "why": "", "at": "2026-12-29T09:00:00"} and "123456" not in str(b.probed)

    def refuse():
        raise BreezeError("secret detail", status=401)
    monkeypatch.setattr(b, "funds", refuse)
    b.probe()
    assert b.link()["state"] == "bad" and "secret" not in str(b.link())
    b.adopt("two")                              # a new login is checked again
    assert b.link()["state"] == "checking"
    now[0] += timedelta(days=1)
    assert b.link()["state"] == "off"
