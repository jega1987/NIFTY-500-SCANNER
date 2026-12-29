import httpx
import pytest

from dhan import Dhan, DhanError


def desk(monkeypatch, tmp_path, tokens, good, client="1"):
    """A sharing bot that hands out `tokens` in turn, and a Dhan that accepts only `good`."""
    asked = []

    def answer(req):
        asked.append(str(req.url))
        if req.url.host == "bot":
            assert req.headers["x-token-secret"] == "s"
            token = tokens.pop(0)
            return httpx.Response(200 if token else 503, json={"token": token, "client_id": client})
        assert req.url.path == "/v2/profile"            # above all, never the login address
        ok = req.headers["access-token"] == good
        return httpx.Response(200 if ok else 401, json={} if ok else {"errorCode": "DH-901", "errorMessage": "bad"})
    for k, v in {"DHAN_CLIENT_ID": "1", "DHAN_PIN": "1", "DHAN_TOTP_SECRET": "A", "DHAN_ACCESS_TOKEN": "",
                 "TOKEN_SHARE_URL": "http://bot/t", "TOKEN_SHARE_SECRET": "s"}.items():
        monkeypatch.setenv(k, v)
    d = Dhan(http=httpx.Client(transport=httpx.MockTransport(answer)), sleep=lambda s: None)
    d.token_file = tmp_path / "token.json"
    return d, asked


def test_borrows_and_saves_the_token(monkeypatch, tmp_path):
    d, _ = desk(monkeypatch, tmp_path, ["good"], "good")
    d.login()
    assert d.token == d._saved() == "good"


def test_asks_for_a_fresh_one_when_dhan_rejects_it(monkeypatch, tmp_path):
    d, asked = desk(monkeypatch, tmp_path, ["old", "new"], "new")
    d.login()
    assert d.token == "new" and any("fresh=1" in a for a in asked)


def test_never_logs_in_itself(monkeypatch, tmp_path):
    d, asked = desk(monkeypatch, tmp_path, [None, None], "x")
    with pytest.raises(DhanError) as e:
        d.login()
    assert e.value.code == "share" and not any("auth.dhan.co" in a for a in asked)


def test_refuses_another_account(monkeypatch, tmp_path):
    d, _ = desk(monkeypatch, tmp_path, ["good"], "good", client="2")
    with pytest.raises(DhanError):
        d.login()


def test_a_cancelled_token_counts_as_a_login_problem():
    assert DhanError("Invalid Token", "DH-906", 400).is_auth
    assert not DhanError("Too many requests", "805", 429).is_auth


def test_a_failed_calendar_check_is_not_a_holiday():
    from datetime import datetime

    from worker import Worker
    w = Worker.__new__(Worker)
    now, w.sessions, w.next_holiday_check = datetime(2026, 12, 28, 9, 21), [], None

    def fail(at):
        raise DhanError("Invalid Token", "DH-906", 400)
    w.load_sessions = fail
    for _ in range(2):
        with pytest.raises(DhanError):
            w.traded_today(now)
    w.load_sessions = lambda at: [now.date()]
    assert w.traded_today(now)


def test_a_login_refused_for_two_minutes_is_retried_soon(monkeypatch, tmp_path):
    from dhan import Dhan
    from worker import Worker
    monkeypatch.setattr("dhan.cfg.DATA_DIR", str(tmp_path))
    for k, v in (("DHAN_CLIENT_ID", "1"), ("DHAN_PIN", "1"), ("DHAN_TOTP_SECRET", "JBSWY3DPEHPK3PXP")):
        monkeypatch.setenv(k, v)
    for k in ("TOKEN_SHARE_URL", "DHAN_ACCESS_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    for text, wait in (("Token can be generated once every 2 minutes.", 125), ("Invalid PIN", 600)):
        answer = type("R", (), {"status_code": 200, "json": lambda self, t=text: {"message": t}})()
        d = Dhan(http=type("H", (), {"post": lambda self, *a, **k: answer})(), sleep=lambda s: None)
        with pytest.raises(DhanError) as got:
            d.login()
        assert Worker.pause(got.value, 30) == wait
