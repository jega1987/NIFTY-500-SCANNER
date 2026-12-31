"""
The way back from ICICI's login page, /icici/return or /icici/ret: the Redirect URL of the Breeze app.

ICICI sends the browser here with the day's session key, in the address or in a form. The page is
public, so a key is used at once only in the browser where ADMIN_PIN has just opened ICICI's login
(a one-time cookie proves it). In any other browser the page asks for the PIN first. Either way the
session must belong to the ICICI account that logged in before.
"""
import logging
import secrets
import threading
import time
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qs, urlsplit

from breeze import BreezeError, session_key

log = logging.getLogger("icici")
PATHS, FINISH = ("/icici/return", "/icici/ret"), "/icici/finish"    # ICICI saved only 60 characters of the address
COOKIE, LASTS = "__Host-icici-login", 900       # seconds to finish ICICI's login and OTP
PAGE = """<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Finish the ICICI login</title><style>body{font:16px/1.5 system-ui;max-width:26rem;margin:2rem auto;padding:0 1rem}
input,button{font:inherit;padding:.6rem;margin:.3rem 0 1rem}input{width:100%;box-sizing:border-box}</style>
<h1>Finish the ICICI login</h1><p>__TEXT__</p><form method="post" action="/icici/finish">
<input type="hidden" name="key" value="__KEY__"><label>Admin PIN<input type="password" name="pin" inputmode="numeric" autocomplete="off" required autofocus></label>
<button>Finish</button></form><script>history.replaceState(null,"","/icici/return")</script>"""


def returned_key(path, body=""):
    """The session key in the address or the form, or None."""
    for text in (body, urlsplit(path).query):
        got = {k.lower().replace("_", ""): v[0] for k, v in parse_qs(text).items()}
        if got.get("apisession"):
            return session_key(got["apisession"])
    return None


class Return:
    def __init__(self, icici, clock=time.time):
        self.icici, self.clock = icici, clock
        self.open, self.lock = {}, threading.Lock()     # {cookie value: (valid until, page to show afterwards)}

    def start(self, page="/"):
        """After the PIN check: the cookie that lets this browser come back with a key."""
        token = secrets.token_urlsafe(32)
        with self.lock:
            now = self.clock()
            self.open = {k: v for k, v in self.open.items() if v[0] > now}
            self.open[token] = (now + LASTS, page)
        # SameSite=None, because ICICI may return with a form, and browsers then hold back other cookies.
        return f"{COOKIE}={token}; Path=/; Max-Age={LASTS}; Secure; HttpOnly; SameSite=None"

    def _started(self, header):
        try:
            token = SimpleCookie(header or "")[COOKIE].value
        except (CookieError, KeyError):
            return None, None
        with self.lock:
            until, page = self.open.get(token, (0, None))
        return (token, page) if until > self.clock() else (None, None)

    def back(self, path, body, cookies):
        """ICICI's return. (HTTP status, page, address to go to, page that started the login or None)"""
        key = returned_key(path, body)
        if not key:
            return 303, "", "/?icici=nokey", None
        token, page = self._started(cookies)
        if not token:
            return 200, self.form(key, "This browser did not start the login, or it took over 15 minutes."), None, None
        why = self.use(key)
        if not why:
            with self.lock:
                self.open.pop(token, None)
        return 303, "", f"/?icici={why}" if why or page == "/" else page, None if why else page

    def finish(self, form, no=None):
        """The PIN form's answer. `no` is what the PIN check said."""
        key = session_key(form.get("key", ""))
        if not key:
            return 303, "", "/?icici=nokey"
        if no:
            return no[0], self.form(key, no[1] + "."), None
        return 303, "", f"/?icici={self.use(key)}"

    def use(self, key):
        """Log in. The reason it failed, or an empty text."""
        try:
            self.icici.login(key, same_account=True)
        except BreezeError as exc:
            log.warning("ICICI login not accepted: %s", str(exc).replace(key, "***"))
            return "account" if exc.code == "account" else "noanswer" if exc.code == "network" else "refused"
        return ""

    @staticmethod
    def form(key, text):
        return PAGE.replace("__TEXT__", text).replace("__KEY__", key)      # a key is letters and digits only
