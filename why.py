"""Why a stock gave no signal: the live rules on every 5-minute bar of its last session. Read only."""
import threading

import pandas as pd

import rules
from candles import closed_by, completed, hhmm
from config import cfg
from indicators import compression_setups

_one = threading.Lock()         # one at a time: it takes a second or two of the processor
_last = {}                      # symbol: (last candle, answer)


def squeeze_hours(df):
    """Each completed 1-hour bar of the last session: hours in the squeeze so far (0 = none on)."""
    bars = completed(df, "60m")
    if len(bars) < max(cfg.BB_LENGTH, cfg.KC_LENGTH):
        return []
    _n, on, dur, _f = compression_setups(bars, cfg)[0]
    day = df["timestamp"].iloc[-1].normalize()
    return [{"hour": f"{t:%d-%m %H:%M}", "squeeze": int(d) if o else 0, "high": float(h), "low": float(lo)}
            for t, o, d, h, lo in zip(bars["timestamp"], on, dur, bars["high"], bars["low"])
            if t >= day - pd.Timedelta(days=5)][-21:]


def bars_checked(sym, df):
    day, out = df["timestamp"].iloc[-1].normalize(), []
    first, last = hhmm(cfg.FIRST_SCAN), hhmm(cfg.LAST_SCAN)
    for ts in df["timestamp"][df["timestamp"] >= day]:
        mark = ts + pd.Timedelta(minutes=5)
        if not first <= mark.time() <= last:
            continue
        d = closed_by(df, mark)
        setup, reason, m = rules.check(sym, d)
        if setup:                                   # the live price is not known: the bar's close stands in
            levels, why = rules.price(setup, setup["bar_close"])
            reason = "PASSED the stock's own checks" if levels else why
        s = m.get("scores", {})
        out.append({"at": f"{mark:%H:%M}", "close": float(d["close"].iloc[-1]), "reason": reason,
                    "passed": bool(setup), "box": [m.get("squeeze_low"), m.get("squeeze_high")],
                    "bars": m.get("squeeze_bars"), "volume": m.get("vol_ratio"), "adx": m.get("adx_value"),
                    "score": s.get("composite")})
    return out


def explain(worker, sym):
    """(HTTP status, answer) for one stock."""
    now = worker.clock()
    with worker.lock:
        info, df = dict(worker.stocks.get(sym) or {}), worker.frames.get(sym)
    if not info:
        return 404, {"error": f"{sym[:20]} is not in the scanner's list"}
    if now.weekday() < 5 and hhmm("09:00") <= now.time() < hhmm("15:35"):
        return 409, {"error": "Available after 15:35, so that it cannot slow the live scan"}
    if df is None or df.empty:
        return 404, {"error": f"No candles for {sym}"}
    last = df["timestamp"].iloc[-1]
    with _one:
        if _last.get(sym, (None,))[0] != last:
            if len(_last) > 50:
                _last.clear()
            _last[sym] = (last, {"hours": squeeze_hours(df), "checks": bars_checked(sym, df)})
        got = _last[sym][1]
    day = f"{last:%Y-%m-%d}"
    return 200, {"symbol": sym, "day": day, "skipped_on_price": bool(info.get("skip")),
                 "vix_percentile": worker.vix, "vix_needed": cfg.VIX_PCT_MIN if cfg.VIX_GATE else None,
                 "recorded": [d for d in worker.store.decisions(day, limit=100000)
                              if d["symbol"] == sym and d["at"][:10] == day], **got}
