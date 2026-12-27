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
