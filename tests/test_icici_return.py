"""The way back from ICICI's login, through the real web server."""
import re
import socket
import threading

import httpx
import pytest

import icici_candles
import icici_return
import web
from config import cfg
from test_breeze import Desk

PIN = "4321"


@pytest.fixture
def site(tmp_path, monkeypatch):
    desk = Desk(tmp_path, monkeypatch)
    monkeypatch.setenv("ADMIN_PIN", PIN)
    web._wrong.clear()
    made = []
    monkeypatch.setattr(web, "Return", lambda icici: made.append(icici_return.Return(icici)) or made[-1])
    candles = icici_candles.Breeze(icici_candles.Store(str(tmp_path / "c.db")))
    monkeypatch.setattr(web, "Desk", lambda: icici_candles.Desk(candles))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        monkeypatch.setattr(cfg, "PORT", s.getsockname()[1])
    monkeypatch.setattr(web, "ManualDesk", lambda w: type("M", (), {"watch": lambda self: None})())
    worker = type("W", (), {"icici": desk.b, "store": desk.store})()
    threading.Thread(target=web.serve, args=(worker,), daemon=True).start()
    c = httpx.Client(base_url=f"http://127.0.0.1:{cfg.PORT}", transport=httpx.HTTPTransport(retries=5))
    c.get("/health")
    yield type("Site", (), {"c": c, "b": desk.b, "desk": desk, "back": made[0], "candles": candles})
    c.close()
    web._wrong.clear()


def start(site):
    """Press the button with the PIN; the cookie as the browser sends it back."""
    r = site.c.post("/api/control", json={"action": "icici_link", "pin": PIN})
    assert "api_key=" in r.json()["message"]
    cookie = r.headers["set-cookie"]
    assert all(x in cookie for x in ("__Host-", "Secure", "HttpOnly", "SameSite=None", "Path=/;"))
    return {"Cookie": cookie.split(";")[0]}


@pytest.mark.parametrize("path", ["/icici/return", "/icici/ret"])
@pytest.mark.parametrize("how", ["address", "form", "form with underscore"])
def test_one_step_login(site, how, path):
    h = start(site)
    r = (site.c.get(path + "?apisession=12345678", headers=h) if how == "address" else
         site.c.post(path, data={"apisession" if how == "form" else "API_Session": "12345678"}, headers=h))
    assert (r.status_code, r.headers["location"]) == (303, "/?icici=") and site.b.ready()
    assert "12345678" not in r.text and site.c.get("/?icici=").status_code == 200
    site.b.session = None                       # the cookie worked once
    assert "Admin PIN" in site.c.get("/icici/return?apisession=12345678", headers=h).text and not site.b.ready()


def test_no_cookie_without_the_pin(site):
    assert "set-cookie" not in site.c.post("/api/control", json={"action": "icici_link", "pin": "1"}).headers
    assert "set-cookie" not in site.c.post("/icici/open", data={"pin": "1"}).headers


def test_a_stranger_cannot_log_in(site):
    start(site)                                 # the owner is logging in elsewhere
    for h in ({}, {"Cookie": "__Host-icici-login=guess"}, {"Cookie": 'x="'}):
        assert "Admin PIN" in site.c.get("/icici/return?apisession=12345678", headers=h).text
        assert "Admin PIN" in site.c.post("/icici/return", data={"apisession": "12345678"}, headers=h).text
    assert not site.desk.bank.calls and not site.b.ready()
    r = site.c.post("/icici/finish", data={"key": "12345678", "pin": "1"})
    assert r.status_code == 403 and not site.b.ready()


def test_another_browser_finishes_with_the_pin(site):
    page = site.c.get("/icici/return?apisession=12345678").text
    key = re.search(r'name="key" value="(\w+)"', page)[1]
    r = site.c.post("/icici/finish", data={"key": key, "pin": PIN})
    assert r.headers["location"] == "/?icici=" and site.b.ready()


def test_a_late_return_asks_for_the_pin(site):
    h = start(site)
    late = site.back.clock() + 901
    site.back.clock = lambda: late
    assert "Admin PIN" in site.c.get("/icici/return?apisession=12345678", headers=h).text and not site.b.ready()


def test_another_account_is_refused(site):
    site.b.adopt("b3RoZXI6a2V5")                # other:key
    before = site.b.session
    r = site.c.get("/icici/return?apisession=12345678", headers=start(site))
    assert r.headers["location"] == "/?icici=account" and site.b.session is before
    assert site.c.post("/icici/finish", data={"key": "12345678", "pin": PIN}).headers["location"] == "/?icici=account"
    r = site.c.post("/api/control", json={"action": "icici_login", "pin": PIN, "key": "12345678"})
    assert r.status_code == 200 and site.b.session != before        # pasted with the PIN: the owner's choice


def test_bad_returns(site, caplog):
    h = start(site)
    assert site.c.get("/icici/return?apisession=99999999", headers=h).headers["location"] == "/?icici=refused"
    assert "99999999" not in caplog.text
    for q in ("", "?apisession=", '?apisession="><script>', "?other=1"):
        assert site.c.get("/icici/return" + q, headers=h).headers["location"] == "/?icici=nokey"
    assert not site.b.ready()
    assert site.c.get("/icici/return?apisession=12345678", headers=h).headers["location"] == "/?icici="


def test_the_candle_page_gets_its_login_too(site):
    r = site.c.post("/icici/open", data={"pin": PIN})
    assert r.status_code == 303
    r = site.c.get("/icici/return?apisession=12345678", headers={"Cookie": r.headers["set-cookie"].split(";")[0]})
    assert r.headers["location"] == "/icici" and site.candles.token() == site.b.session["token"]


def test_missing_stock_codes_do_not_undo_the_login(site, monkeypatch):
    def fail(self):
        raise icici_return.BreezeError("no list", status=400)
    monkeypatch.setattr(type(site.b), "load_codes", fail)
    site.b.login("12345678")
    assert site.b.ready()
