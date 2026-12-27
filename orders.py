"""
Real orders (delivery buys on Dhan) that mirror a shadow trade.

The shadow trade decides; this module makes the shares held match it. Each
trade has at most ONE order working at a time, and sync() moves it one step:

  buy     limit 0.5% above the price, cancelled if not filled in 45 seconds
  stop    a stop-loss order at Dhan for all shares held, moved up with the trade
  sell    when the shadow trade books T1 / T2 or closes: cancel the stop, wait
          until Dhan confirms, then sell at a limit that steps down until filled

Every order carries our own reference, saved BEFORE it is sent. If Dhan does
not answer, the reference is looked up instead of sending the order again.
"""
import logging
import math
from datetime import date, timedelta

from config import cfg
from dhan import DhanError

log = logging.getLogger("orders")
FINAL = {"TRADED", "CANCELLED", "REJECTED", "EXPIRED"}


def tick_for(price, tick=0.0):
    """NSE tick size by price band, or the instrument's own when that is larger."""
    band = next((t for top, t in ((250, .01), (1000, .05), (5000, .1), (10000, .5), (20000, 1.0))
                 if price < top), 5.0)
    return max(band, tick or 0)


def snap(price, tick, up):
    n = price / tick
    return round((math.ceil(n - 1e-6) if up else math.floor(n + 1e-6)) * tick, 2)


class Orders:
    def __init__(self, dhan, store):
        self.dhan, self.store = dhan, store

    # ------------------------------------------------------------- opening
    def refusal(self, active, today):
        """Why a real order may not be sent now, or None."""
        live = [t for t in active if t.get("live") and not t["live"]["done"]]
        if len(live) >= cfg.LIVE_MAX_OPEN:
            return f"{len(live)} real positions already open"
        week = (date.fromisoformat(today) - timedelta(days=15)).isoformat()
        loss = sum(self.pnl(t) for t in self.store.trades(since=week) if t.get("live")
                   and (not t["live"]["done"] or max(t["opened"], t["closed"] or "") >= today))
        if loss <= -cfg.LIVE_DAILY_LOSS_LIMIT:
            return f"Daily loss limit reached (Rs {loss:,.0f})"
        return None

    @staticmethod
    def pnl(t):
        v = t["live"]
        return v["cash"] + v["held"] * t["ltp"]

    def open(self, t, sid, tick, active, now):
        """Attach real orders to a new shadow trade."""
        qty = int(cfg.CAPITAL_PER_TRADE // t["entry"])
        why = self.refusal(active, now.date().isoformat())
        if not why and qty < 1:
            why = f"One share costs more than Rs {cfg.CAPITAL_PER_TRADE:,.0f}"
        if not why:
            try:
                funds, need = self.dhan.funds(), qty * t["entry"] * 1.01
                if funds < need:
                    why = f"Funds Rs {funds:,.0f}, need Rs {need:,.0f}"
            except DhanError as exc:
                why = f"Could not read funds: {exc}"
        t["live"] = {"sid": sid, "tick": tick, "want_qty": qty, "bought": 0, "held": 0, "sold": 0,
                     "cash": 0.0, "order": None, "n": 0, "fails": 0, "retry_at": "", "buy_sent": False,
                     "done": bool(why), "note": f"Not traded: {why}" if why else "Buying"}
        self.store.save(t)
        if not why:
            self._send(t, "buy", qty, t["ltp"], now)

    # ----------------------------------------------------------- one step
    def target(self, t):
        """Shares the shadow trade says should still be held."""
        if t["status"] == "CLOSED":
            return 0
        q, (f1, f2, _) = t["live"]["bought"], cfg.SCALE_OUT
        return q - (int(q * f1) if t["tp1_hit"] else 0) - (int(q * f2) if t["tp2_hit"] else 0)

    def sync(self, t, now):
        v = t["live"]
        if not v or v["done"]:
            return
        before = str(v)
        try:
            self._step(t, v, now)
        except DhanError as exc:
            v["note"] = f"CHECK DHAN: {exc}"
            log.warning("%s: %s", t["symbol"], exc)
        if str(v) != before:
            self.store.save(t)

    def _step(self, t, v, now):
        o = v["order"]
        if o:
            if not self._read(t, v, o, now):
                return
            age = now.timestamp() - o["at"]
            if o["kind"] == "buy":
                if age > cfg.LIVE_ENTRY_WAIT_SEC or t["status"] == "CLOSED":
                    self._cancel(v, o, now)
            elif o["kind"] == "sell":
                if age > cfg.LIVE_EXIT_WAIT_SEC:
                    self._cancel(v, o, now)
            elif self.target(t) < v["held"]:
                self._cancel(v, o, now)
            elif self._stop_price(t, v) > o["trigger"]:
                trigger = self._stop_price(t, v)
                try:
                    self.dhan.modify_stop(o["id"], o["qty"], self._sl_limit(v, trigger), trigger)
                except DhanError as exc:
                    if exc.uncertain:
                        raise
                    self._cancel(v, o, now)         # cannot move it: replace it
                    v["note"] = f"Stop could not move ({exc}), replacing it"
                    return
                o["trigger"] = trigger
                v["note"] = f"Stop moved to {trigger}"
            else:
                v["fails"] = 0
            return
        if v["held"] <= 0:
            v["done"] = True
            if v["bought"]:
                v["note"] = f"Finished, Rs {v['cash']:+,.0f} before charges"
            return
        if now.isoformat() < v["retry_at"]:
            return
        extra = v["held"] - self.target(t)
        if extra > 0:
            self._send(t, "sell", extra, t["ltp"], now)
        else:
            self._send(t, "stop", v["held"], t["ltp"], now)

    def _read(self, t, v, o, now):
        """Update the working order from Dhan. True while it is still working."""
        if not o["id"]:
            try:
                found = self.dhan.order(ref=o["ref"])
            except DhanError as exc:
                if exc.uncertain:
                    raise
                found = {}
            if not found.get("orderId"):
                if now.timestamp() - o["at"] > 20:      # Dhan never received it
                    self._failed(v, o, "Dhan has no record of the order", now)
                return False
            o["id"] = str(found["orderId"])
        else:
            found = self.dhan.order(oid=o["id"])
        status = str(found.get("orderStatus") or "").upper()
        filled = int(found.get("filledQty") or 0)
        avg = float(found.get("averageTradedPrice") or 0)
        if status == "TRADED" and not filled:
            filled = o["qty"]
        if filled > o["filled"] and avg <= 0:
            avg = o["price"]
        # Book what is new since the last look.
        value = filled * avg
        new = filled - o["filled"]
        if new > 0:
            paid = value - o["value"]
            sign = 1 if o["kind"] == "buy" else -1
            v["held"] += sign * new
            v["cash"] = round(v["cash"] - sign * paid, 2)
            v["bought" if sign == 1 else "sold"] += new
            o["filled"], o["value"] = filled, value
        if status not in FINAL:
            return True
        v["order"] = None
        if status == "REJECTED":
            self._failed(v, o, str(found.get("omsErrorDescription") or "rejected by Dhan"), now)
        elif o["kind"] == "buy":
            v["note"] = (f"Bought {v['bought']} at {value / filled:.2f}" if filled
                         else "Not filled in time - not traded")
        elif o["kind"] == "sell":
            v["fails"] = 0 if filled >= o["qty"] else v["fails"] + 1
            v["note"] = f"Sold {v['sold']} of {v['bought']}"
        elif filled:
            v["note"] = f"Stop-loss filled, {filled} sold"
        return False

    def _failed(self, v, o, why, now):
        v["order"] = None
        v["fails"] += 1
        v["retry_at"] = type(now).fromtimestamp(now.timestamp() + min(60, 5 * v["fails"])).isoformat()
        what = {"buy": "Buy", "sell": "SELL", "stop": "STOP-LOSS"}[o["kind"]]
        v["note"] = f"{what} REJECTED: {why}"
        if o["kind"] != "buy":
            v["note"] = f"UNPROTECTED - {v['note']}. Retrying."
        log.error("%s", v["note"])

    def _cancel(self, v, o, now):
        """Ask Dhan to cancel; the next look settles whatever had filled by then."""
        if now.timestamp() - o.get("cancel_at", 0) < 5:
            return
        o["cancel_at"] = now.timestamp()
        self.dhan.cancel(o["id"])

    @staticmethod
    def _stop_price(t, v):
        return snap(t["stop"], tick_for(t["stop"], v["tick"]), up=False)

    @staticmethod
    def _sl_limit(v, trigger):
        p = trigger * (1 - cfg.LIVE_SL_BUFFER_PCT / 100)
        return snap(p, tick_for(p, v["tick"]), up=False)

    def _send(self, t, kind, qty, ltp, now):
        v = t["live"]
        trigger = 0.0
        if kind == "buy":
            p = ltp * (1 + cfg.LIVE_ENTRY_BUFFER_PCT / 100)
            price = snap(p, tick_for(p, v["tick"]), up=True)
        elif kind == "sell":
            steps = cfg.LIVE_EXIT_BUFFERS_PCT
            p = ltp * (1 - steps[min(v["fails"], len(steps) - 1)] / 100)
            price = snap(p, tick_for(p, v["tick"]), up=False)
        else:
            trigger = self._stop_price(t, v)
            price = self._sl_limit(v, trigger)
        v["n"] += 1
        o = v["order"] = {"kind": kind, "id": "", "ref": f"sqz{t['id']}-{now:%H%M%S}-{v['n']}", "qty": qty,
                          "price": price, "trigger": trigger, "at": now.timestamp(), "filled": 0, "value": 0.0}
        self.store.save(t)                      # the reference is on disk before the order leaves
        try:
            o["id"] = self.dhan.place(v["sid"], "BUY" if kind == "buy" else "SELL", qty,
                                      "STOP_LOSS" if kind == "stop" else "LIMIT", price, trigger, o["ref"])
            if kind == "stop":
                v["note"] = f"Holding {v['held']}, stop-loss at {trigger}"
        except DhanError as exc:
            if exc.uncertain:
                v["note"] = f"CHECK DHAN: no answer to the {kind} order, looking it up"
            else:
                self._failed(v, o, str(exc), now)
        self.store.save(t)
