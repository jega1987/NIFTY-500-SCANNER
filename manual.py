"""
Orders placed by hand on the dashboard's Orders tab, at ICICI Direct. Every request needs ADMIN_PIN (web.py).

quote()   checks what was typed and returns the exact order to confirm. It sends nothing.
send()    sends that order, once, within 90 seconds. An order is never sent again by itself.
cancel()  cancels an order that is still waiting.
follow()  every few seconds: looks up an order ICICI did not answer, and places the stop-loss
          order of a buy for the shares that were filled.

These orders work on Shadow and never become trades of the scanner: its rules, limits, kill switch and
P&L do not see them. A stock in which the scanner has real shares is refused here.
"Market" on the page means a limit order 0.5% beyond the last price, so a bad price in the book cannot fill it.
"""
import logging
import re
import secrets
import threading
import time

from breeze import STATUS, number as to_number
from candles import hhmm
from config import cfg
from dhan import DhanError
from orders import Orders, snap, tick_for
from ordertest import STALE_SEC

log = logging.getLogger("manual")
CONFIRM_SEC = 90
FAR_PCT = 20.0              # a price further than this from the last one is a typing mistake
LOOKUP_SEC = 20             # after this long without a trace, an unanswered order was never received
STOP_GAP_SEC = 10           # a buy that fills in pieces gets a stop-loss order at most this often
UNKNOWN = "No clear answer from ICICI. Looking it up. Do not send it again yet"
DONE = ("TRADED", "CANCELLED", "REJECTED", "EXPIRED")


class Refused(Exception):
    """What was typed cannot be sent. The text is for the page."""


def number(v, what):
    text = str(v if v is not None else "").replace(",", "").strip()
    if not re.fullmatch(r"\d{1,7}(\.\d{1,2})?", text) or float(text) <= 0:
        raise Refused(f"Enter {what} in rupees")
    return float(text)


class ManualDesk:
    def __init__(self, worker):
        self.w, self.offers, self.lock = worker, {}, threading.RLock()
        self.sending = set()                # references of orders on their way right now

    # ------------------------------------------------------------- the log
    def today(self):
        """Orders sent from this tab today, oldest first."""
        day = self.w.clock().date().isoformat()
        return [e for e in self.w.store.get("manual_orders", []) if e["day"] == day]

    def _save(self, entry):
        with self.lock:
            rows = [e for e in self.today() if e["ref"] != entry["ref"]] + [entry]
            self.w.store.set("manual_orders", sorted(rows, key=lambda e: e["at"]))

    # ------------------------------------------------------------ the order
    def quote(self, req):
        """The exact order for what was typed, to read and confirm."""
        w, now = self.w, self.w.clock()
        sym, side, kind = str(req.get("symbol", "")).strip().upper(), req.get("side"), req.get("type")
        if side not in ("buy", "sell") or kind not in ("market", "limit", "stop") or (side, kind) == ("buy", "stop"):
            raise Refused("Choose buy or sell, and a price")
        self._open(now)
        info, last = w.stocks.get(sym), w.prices.get(sym)
        if not info or not last:
            raise Refused(f"{sym or 'That'} is not a Nifty 500 stock with a price")
        if any(t["symbol"] == sym and t.get("live") and not t["live"]["done"] for t in list(w.trades)):
            raise Refused(f"The scanner has a real trade in {sym}. Selling or buying it here would confuse that trade")
        qty = req.get("qty")
        if type(qty) is not int or not 1 <= qty <= 100000:
            raise Refused("Enter a whole number of shares")
        fresh = bool(w.priced_at) and (now - w.priced_at).total_seconds() <= STALE_SEC
        notes, trigger, stop = [], 0.0, 0.0
        if kind == "market":
            if not fresh:
                raise Refused("There is no fresh price from Dhan now. Use a limit price instead")
            price = Orders.limit(side, last, info["tick"])
        else:
            price = number(req.get("price"), "the price")
            price = snap(price, tick_for(price, info["tick"]), up=side == "sell" and kind == "limit")
        if not fresh:
            notes.append("The last price is old: there are no fresh prices from Dhan now")
        self._near(price, last)
        if kind == "stop":
            if price >= last:
                raise Refused(f"A stop-loss must be below the last price, {last:,.2f}")
            trigger, price = price, self._below(price, info["tick"])
        elif kind == "limit" and (price > last * 1.03 if side == "buy" else price < last * 0.97):
            notes.append(f"Your price is {abs(price / last - 1) * 100:.1f}% {'above' if side == 'buy' else 'below'} the last "
                         "price, so it can fill at once")
        funds = None
        if side == "buy":
            if qty * price > cfg.LIVE_MAX_CAPITAL:
                raise Refused(f"One buy order here can be at most Rs {cfg.LIVE_MAX_CAPITAL:,.0f}")
            if req.get("stop") not in (None, ""):
                stop = number(req["stop"], "the stop-loss price")
                stop = snap(stop, tick_for(stop, info["tick"]), up=False)
                if stop >= min(price, last):
                    raise Refused("The stop-loss must be below the buy price and the last price")
                self._near(stop, last)
            funds = w.icici.funds()
            if funds < qty * price:
                raise Refused(f"Free funds for Equity at ICICI are Rs {funds:,.2f}, this order needs Rs {qty * price:,.2f}")
        product = "btst" if side == "sell" and req.get("yesterday") is True else "cash"
        if side == "sell":
            waiting = sum(o["left"] for o in self._rows() if o["symbol"] == sym and o["side"] == "sell" and o["working"])
            if waiting:
                notes.append(f"Sell orders for {waiting} {sym} are already waiting. Cancel them first if this is for the same shares")
        if qty > 1:
            notes.append("An order for more than 1 share has not been tried at ICICI yet")
        if product == "btst":
            notes.append("Selling shares bought on the previous trading day has not been tried at ICICI yet")
        if trigger or stop:
            notes.append("A stop-loss order was accepted at ICICI in the test, but none has been hit yet. It ends at today's close")
        if stop:
            notes.append("The stop-loss order goes out after the buy is filled, for the shares that were filled")
        order = {"symbol": sym, "code": w.icici.code(sym, info["sid"]), "side": side, "type": kind, "qty": qty,
                 "price": price, "trigger": trigger, "stop": stop, "tick": info["tick"], "product": product}
        key = secrets.token_urlsafe(16)
        with self.lock:
            self.offers = {key: (now.timestamp(), order)}       # only the latest one can be confirmed
        return {"offer": key, "last": last, "total": round(qty * price, 2), "funds": funds, "notes": notes,
                **{k: order[k] for k in ("symbol", "side", "type", "qty", "price", "trigger", "stop", "product")}}

    def send(self, key):
        """Send a confirmed order. Returns (ok, text)."""
        now = self.w.clock()
        with self.lock:
            at, order = self.offers.pop(str(key), (0, None))    # first, so that a second press finds nothing
        if not order or now.timestamp() - at > CONFIRM_SEC:
            raise Refused("That order is more than 90 seconds old. Nothing was sent. Review it again")
        self._open(now)
        if any(t["symbol"] == order["symbol"] and t.get("live") and not t["live"]["done"] for t in list(self.w.trades)):
            raise Refused(f"Nothing was sent. The scanner now has a real trade in {order['symbol']}")
        return self._place(order, now)

    def cancel(self, oid):
        oid = str(oid)
        if any((t.get("live") or {}).get("order") and t["live"]["order"]["id"] == oid for t in list(self.w.trades)):
            raise Refused("That order belongs to a trade of the scanner")
        if not any(o["id"] == oid and o["working"] for o in self._rows()):
            raise Refused("That order is no longer waiting")
        self.w.icici.cancel(oid)
        log.info("Cancel requested for %s", oid)
        return True, "ICICI has the cancel request. The list shows when it is done"

    def _open(self, now):
        w = self.w
        if not w.icici.ready():
            raise Refused("Log in to ICICI first")
        if w.day != now.date() or w.sessions[-1:] != [now.date()] or not hhmm("09:15") <= now.time() < hhmm("15:30"):
            raise Refused("Orders can be sent from about 09:21, when the scanner has seen the market open, to 15:30 on "
                          "trading days")

    @staticmethod
    def _near(price, last):
        if abs(price / last - 1) * 100 > FAR_PCT:
            raise Refused(f"{price:,.2f} is more than {FAR_PCT:.0f}% away from the last price, {last:,.2f}")

    @staticmethod
    def _below(trigger, tick):
        """The limit of a stop-loss order: it still sells when the price jumps a little past the trigger."""
        return Orders._sl_limit({"tick": tick}, trigger)

    def _place(self, order, now, parent=None):
        e = {**order, "day": now.date().isoformat(), "at": now.timestamp(), "time": f"{now:%H:%M}", "id": "", "kind": order["side"],
             "ref": f"man{now:%H%M%S}{secrets.token_hex(3)}", "state": "sent", "note": "", "covered": 0,
             "covered_at": 0.0, "stop_done": not order["stop"], "parent": parent}
        with self.lock:
            self.sending.add(e["ref"])
            self._save(e)                                       # on disk before the order leaves
        try:
            e["id"] = self.w.icici.place(e["code"], e["side"].upper(), e["qty"], "STOP_LOSS" if e["trigger"] else "LIMIT",
                                         e["price"], e["trigger"], e["ref"], product=e["product"])
        except DhanError as exc:
            # ICICI marks its refusals like server errors, so only its order list settles those.
            if not exc.uncertain:
                e.update(state="refused", note=f"ICICI refused it: {exc}", stop_done=True)
            elif exc.status:
                e.update(state="unknown", why=str(exc), note=f"ICICI said: {exc}. Checking that no order was placed")
        finally:
            if e["state"] == "sent" and not e["id"]:
                e.update(state="unknown", note=UNKNOWN)
            with self.lock:                                     # follow() may look at it from here on
                self._save(e)
                self.sending.discard(e["ref"])
        if e["state"] == "refused":
            self._no_stop(e)
        log.info("Manual %s %s x %s: %s %s", e["side"], e["qty"], e["symbol"], e["state"], e["note"])
        if e["state"] == "sent":
            return True, f"ICICI accepted the order ({e['id']})"
        return False, e["note"]

    # ------------------------------------------------------------ afterwards
    def follow(self):
        """One look at the orders that still need something. Runs in its own thread."""
        b = self.w.icici
        if not b.ready():
            return
        with self.lock:
            rows = [e for e in self.today() if e["ref"] not in self.sending]
        for e in rows:
            now = self.w.clock()
            try:
                if e["state"] == "sent" and not e["id"]:        # the scanner stopped while it was sending
                    e.update(state="unknown", note=UNKNOWN)
                if e["state"] == "unknown":
                    found = b.find(e)
                    if found.get("orderId"):
                        e.update(id=found["orderId"], state="sent", note="")
                    elif now.timestamp() - e["at"] > LOOKUP_SEC:
                        e.update(state="refused", stop_done=True,
                                 note=f"ICICI refused it: {e['why']}" if e.get("why") else "ICICI has no record of this order")
                        self._no_stop(e)
                    self._save(e)
                if e["state"] == "sent" and not e["stop_done"]:
                    self._protect(e, b.order(e["id"]), now)
            except DhanError as exc:
                log.warning("Manual order %s: %s", e["symbol"], exc)

    def _no_stop(self, e):
        """A refused stop-loss order is also written on its buy."""
        with self.lock:
            for buy in self.today():
                if buy["ref"] == e["parent"]:
                    self._save({**buy, "note": f"NO STOP-LOSS for {e['qty']} shares. {e['note']}"})

    def _protect(self, e, seen, now):
        filled, over = seen["filledQty"], seen["orderStatus"] in DONE
        new = filled - e["covered"]
        if new > 0 and (over or now.timestamp() - e["covered_at"] >= STOP_GAP_SEC):
            # Counted before it is sent: a stop-loss that may exist is never sent twice.
            e.update(covered=filled, covered_at=now.timestamp())
            e["stop_done"] = over
            self._save(e)
            self._place({**{k: e[k] for k in ("symbol", "code", "tick")}, "side": "sell", "type": "stop", "qty": new,
                                   "price": self._below(e["stop"], e["tick"]), "trigger": e["stop"], "stop": 0.0,
                                   "product": "cash"}, now, parent=e["ref"])
        elif over:
            e["stop_done"] = True
            self._save(e)

    def watch(self):
        """A failure here must never stop the dashboard."""
        while True:
            try:
                # After a restart, orders.py must not take one of these for its own unanswered order.
                self.w.icici._ours.update(e["id"] for e in self.today() if e["id"])
                self.follow()
            except Exception:
                log.exception("Following manual orders failed")
            time.sleep(3)

    # -------------------------------------------------------------- the page
    def _rows(self):
        """Today's orders at ICICI, wherever they were placed, newest first."""
        b = self.w.icici
        if b.codes_day != self.w.clock().date():
            b.load_codes()
        names, mine = {c: s for s, c in b.codes.items()}, {e["id"]: e for e in self.today() if e["id"]}
        out = []
        for r in b._orders():
            oid, text = str(r.get("order_id") or ""), str(r.get("status") or "")
            code, e = str(r.get("stock_code") or "").upper(), mine.get(str(r.get("order_id") or ""))
            f = {k: to_number(r.get(k)) for k in ("quantity", "price", "stoploss", "average_price", "pending_quantity")}
            working = STATUS.get(" ".join(text.lower().split())) in (None, "PART_TRADED")
            out.append({"id": oid, "symbol": e["symbol"] if e else names.get(code, code), "at": str(r.get("order_datetime") or "")[-5:],
                        "side": str(r.get("action") or "").lower(), "qty": int(f["quantity"]), "price": f["price"],
                        "trigger": f["stoploss"], "avg": f["average_price"], "status": text, "working": working,
                        "left": int(f["pending_quantity"] or f["quantity"]) if working else 0,
                        "note": e["note"] if e else "", "here": bool(e)})
        return sorted(out, key=lambda o: (o["at"], o["id"]), reverse=True)

    def orders(self):
        """The tab's data. Orders ICICI never listed are shown with the reason."""
        w = self.w
        with w.lock:
            prices = {s: w.prices[s] for s in w.stocks if s in w.prices}
        out = {"login": w.icici.ready(), "prices": prices, "problem": "", "orders": []}
        if not out["login"]:
            return out
        try:
            out["orders"] = self._rows()
        except DhanError as exc:
            out["problem"] = f"ICICI did not give the order list: {exc}"
        listed = {o["id"] for o in out["orders"]}
        lost = [{"id": e["id"], "symbol": e["symbol"], "at": e["time"], "side": e["side"],
                 "qty": e["qty"], "price": e["price"], "trigger": e["trigger"], "avg": 0.0, "working": False, "left": 0,
                 "status": {"refused": "Not placed", "unknown": "Checking", "sent": "Sent"}[e["state"]], "note": e["note"], "here": True}
                for e in self.today() if not e["id"] or e["id"] not in listed]
        out["orders"] = sorted(lost + out["orders"], key=lambda o: o["at"], reverse=True)
        return out

    def post(self, req):
        """After the PIN check. Returns (HTTP status, answer)."""
        try:
            action = req.get("action")
            if action == "orders":
                return 200, self.orders()
            if action == "quote":
                return 200, self.quote(req)
            if action in ("send", "cancel"):
                ok, text = self.send(req.get("offer", "")) if action == "send" else self.cancel(req.get("id", ""))
                return 200, {"ok": ok, "message": text}
        except Refused as exc:
            return 400, {"message": str(exc)}
        except DhanError as exc:
            return 400, {"message": f"ICICI: {exc}"}
        return 400, {"message": "Unknown action"}

