"""
The One Hour squeeze strategy for one stock. Pure functions: candles in,
decision out, so the live scanner, the replay and the tests share one path.
Ported from the F&O scanner (scanner._scan_symbol, signal_engine).
"""
import numpy as np
import pandas as pd

from candles import completed, hhmm, resample
from config import cfg
from filters import FilterEngine
from indicators import (atr, bar_done_times, bars_since, breakout_states, compression_setups,
                        ema, supertrend)


def worth_checking(bars) -> bool:
    """Is a qualifying coil on, or recent enough to still be in memory?"""
    if bars is None or len(bars) < max(cfg.BB_LENGTH, cfg.KC_LENGTH):
        return False
    for _n, on, dur, fired in compression_setups(bars, cfg):
        if bool(on.iloc[-1]) and int(dur.iloc[-1]) >= cfg.MIN_SQUEEZE_BARS:
            return True
        if bars_since(fired) <= cfg.MAX_BARS_SINCE_FIRE:
            return True
        if (dur.iloc[-(cfg.COIL_MEMORY_BARS + 1):] >= cfg.MIN_SQUEEZE_BARS).any():
            return True
    return False


def tradable_price(d5, day):
    """Is the last close before `day` inside the price range? None when there is no earlier candle."""
    before = d5["close"][d5["timestamp"] < pd.Timestamp(day)]
    if before.empty:
        return None
    close = float(before.iloc[-1])
    return close >= cfg.MIN_STOCK_PRICE and (not cfg.MAX_STOCK_PRICE or close <= cfg.MAX_STOCK_PRICE)


def coil_boxes(d5, next_open):
    """
    The boxes a 5-minute bar opening at `next_open` could be breaking: the
    current one first, then the one an hour bar earlier, because a box is frozen
    at the first close outside it and a breakout stays valid for 30 minutes.
    """
    bars = completed(d5, "60m")
    if not worth_checking(bars):
        return []
    done = bar_done_times(bars)
    out = []
    for _n, on, dur, _f in compression_setups(bars, cfg):
        opens = [pd.Timestamp(next_open)]
        prior = done[done <= np.datetime64(opens[0])]
        if len(prior) > 1:
            opens.append(pd.Timestamp(prior[-2]))
        for when in opens:
            probe = pd.DataFrame({"timestamp": [when], "close": [float(d5["close"].iloc[-1])]})
            st = breakout_states(bars, probe, on, dur, cfg.MIN_SQUEEZE_BARS, cfg.COIL_MEMORY_BARS,
                                 cfg.BREAKOUT_VALID_BARS, cfg.SQUEEZE_RANGE_MAX_BARS).iloc[0]
            if st["coil_start"] >= 0:
                out.append({"hi": float(st["hi"]), "lo": float(st["lo"]), "bars": int(st["coil_bars"]),
                            "start": bars["timestamp"].iloc[int(st["coil_start"])],
                            "current": when == opens[0]})
    return out


def opening_baseline(d5):
    """Average volume of this 5-minute slot on earlier days, for bars before OPEN_BASELINE_UNTIL."""
    ts = d5["timestamp"].iloc[-1]
    if not cfg.OPEN_VOLUME_BASELINE or ts.time() >= hhmm(cfg.OPEN_BASELINE_UNTIL):
        return None
    t = d5["timestamp"]
    same = d5[(t.dt.hour == ts.hour) & (t.dt.minute == ts.minute) & (t < ts.normalize())]
    vols = same["volume"][same["volume"] > 0].tail(cfg.OPEN_BASELINE_DAYS)
    return float(vols.mean()) if len(vols) >= cfg.OPEN_BASELINE_MIN_DAYS else None


def stop_distance(entry, atr5, hi, lo, atr15, atr60):
    """The widest of the F&O scanner's stop candidates; normally 1.5 x the 1-hour ATR."""
    c = {"5m ATR": atr5 * cfg.ATR_SL_MULT, "half box": (hi - lo) * cfg.SL_RANGE_FRACTION,
         "minimum %": entry * cfg.MIN_SL_PCT / 100}
    if atr15:
        c["15m ATR"] = atr15 * cfg.SL_HTF_ATR_MULT
    if atr60:
        c["1h ATR"] = atr60 * cfg.SL_ATR60_MULT
    basis = max(c, key=c.get)
    return c[basis], basis


def check(symbol, d5):
    """
    Every check that needs only the stock's own CLOSED 5-minute candles.
    Returns (setup or None, reason, meta). `setup` still has to pass the sector
    and VIX gates and price(), which needs the live price.
    """
    d5 = d5.tail(cfg.HISTORY_BARS).reset_index(drop=True)
    bars = completed(d5, "60m")
    if not worth_checking(bars):
        return None, "No squeeze in memory", {}
    df = d5.tail(cfg.CHECK_BARS).reset_index(drop=True)
    htf = resample(df, cfg.HTF_TIMEFRAME)
    res = FilterEngine(cfg).apply_all(df, htf=htf, oi=None, symbol=symbol, sqz_df=bars,
                                      vol_baseline=opening_baseline(d5))
    meta = {**res.meta, "scores": res.scores, "direction": res.direction}
    if not res.passed:
        return None, res.reason, meta
    if res.direction != "LONG":
        return None, "Downside breakout - buy signals only", meta

    def last_atr(frame):
        return float(atr(frame, cfg.ATR_LENGTH).iloc[-1]) if len(frame) >= cfg.ATR_LENGTH + 2 else None
    atr5 = last_atr(df)
    if not atr5 or atr5 <= 0:
        return None, "No price movement", meta
    return {"symbol": symbol, "direction": res.direction, "score": res.scores["composite"],
            "bar_time": df["timestamp"].iloc[-1], "bar_close": float(df["close"].iloc[-1]),
            "hi": res.meta["squeeze_high"], "lo": res.meta["squeeze_low"],
            "atr5": round(atr5, 2), "atr15": last_atr(htf), "atr60": last_atr(resample(df, "60m")),
            "meta": meta}, "PASSED", meta


def price(setup, ltp):
    """Late-entry checks, stop and targets at the live price. Returns (levels or None, reason)."""
    slip = abs(ltp - setup["bar_close"])
    if slip > cfg.MAX_ENTRY_SLIP_ATR * setup["atr5"]:
        return None, f"Already ran {slip:.2f} ({slip / setup['atr5']:.1f} ATR) past the closed bar"
    if ltp <= setup["hi"]:
        return None, f"Live price {ltp:.2f} is back inside the box"
    dist, basis = stop_distance(ltp, setup["atr5"], setup["hi"], setup["lo"], setup["atr15"],
                                setup["atr60"])
    pct = dist / ltp * 100
    if pct > cfg.MAX_SL_DISTANCE_PCT:
        return None, f"Stop {pct:.2f}% away, the limit is {cfg.MAX_SL_DISTANCE_PCT:g}%"
    r1, r2, r3 = cfg.TARGET_R_MULTS
    return {"entry": round(ltp, 2), "sl": round(ltp - dist, 2),
            "tp1": round(ltp + r1 * dist, 2), "tp2": round(ltp + r2 * dist, 2),
            "tp3": round(ltp + r3 * dist, 2), "sl_pct": round(pct, 2), "sl_basis": basis}, "OK"


def sector_bias(d5):
    """+1 / -1 when the index is above / below both its 15m EMA20 and today's open, else 0."""
    bars = resample(d5, "15m").tail(80)
    if len(bars) < 25:
        return None
    close = float(bars["close"].iloc[-1])
    line = float(ema(bars["close"], 20).iloc[-1])
    day = bars["timestamp"].dt.normalize()
    day_open = float(bars[day == day.iloc[-1]]["open"].iloc[0])
    return 1 if close > line and close > day_open else -1 if close < line and close < day_open else 0


def day_change(d5):
    """Percent change of an index's last close from the previous session's close."""
    day = d5["timestamp"].dt.normalize()
    before = d5[day < day.iloc[-1]] if len(d5) else d5
    if before.empty:
        return None
    return round((float(d5["close"].iloc[-1]) / float(before["close"].iloc[-1]) - 1) * 100, 2)


def readiness(d5, hi):
    """
    For the dashboard: how a stock still inside its box would do if it broke up
    now. Volume and ADX are the last closed 5-minute bar's, measured as check() does.
    """
    df = d5.tail(cfg.CHECK_BARS).reset_index(drop=True)
    # lo=0 makes readiness() judge the upside, the only side traded here.
    r = FilterEngine(cfg).readiness(df, htf=resample(df, cfg.HTF_TIMEFRAME), hi=hi, lo=0.0)
    if not r:
        return None
    base, volume = opening_baseline(d5), r["vol_ratio"]
    if base:
        volume = round(float(df["volume"].iloc[-1]) / base, 2)
    return {"volume": volume, "volume_ok": volume is not None and volume >= cfg.VOLUME_MULT,
            "adx": r["adx"], "adx_ok": bool(r["adx_ok"]), "score": r["score"], "score_ok": bool(r["score_ok"]),
            "at": (df["timestamp"].iloc[-1] + pd.Timedelta(minutes=5)).isoformat()}


def vix_percentile(closes):
    """Last completed session's close ranked against the 119 before it."""
    w = np.asarray(closes, dtype=float)[-120:]
    return float((w[:-1] < w[-1]).mean() * 100) if len(w) >= 40 else None


def trail(d5):
    """(Supertrend line, direction, completion time) on completed trail-timeframe bars."""
    bars = completed(d5, cfg.TRAIL_TIMEFRAME)
    if len(bars) < cfg.ST_PERIOD + 2:
        return None
    line, side = supertrend(bars, cfg.ST_PERIOD, cfg.ST_MULT)
    return float(line.iloc[-1]), int(side.iloc[-1]), pd.Timestamp(bar_done_times(bars)[-1])


def manage(t, ltp, now, trend=None, sessions_held=0):
    """
    Move one trade forward at price `ltp`. Mutates `t`; returns True when it
    changed. Results are in R: 1R is the distance from entry to the first stop.
    """
    risk = t["entry"] - t["sl"]
    f1, f2, _ = cfg.SCALE_OUT

    def book(level, part):
        t["realized_r"] += part * (level - t["entry"]) / risk
        t["open_part"] = round(t["open_part"] - part, 6)
    before = (t["status"], t["stop"], t["open_part"])
    if not t["tp1_hit"] and ltp >= t["tp1"]:
        book(t["tp1"], f1)
        t.update(tp1_hit=True, status="RUNNING", stop=max(t["stop"], t["entry"]))
    if t["tp1_hit"] and not t["tp2_hit"] and ltp >= t["tp2"]:
        book(t["tp2"], f2)
        t.update(tp2_hit=True, stop=max(t["stop"], t["tp1"]))
    flip = False
    # The trail acts only once one of its candles has completed after the entry.
    if trend and trend[2] > pd.Timestamp(t["opened"]):
        if trend[1] == 1:
            t["stop"] = round(max(t["stop"], trend[0]), 2)
        else:
            flip = True

    exit_at = reason = None
    bell = now.time() >= hhmm(cfg.EXIT_TIME)
    if ltp >= t["tp3"]:
        exit_at, reason = t["tp3"], "T3"
    elif ltp <= t["stop"]:
        exit_at = t["stop"]
        reason = "Stop after T1" if t["tp1_hit"] else "Trailing stop" if t["stop"] != t["sl"] else "Stop-loss"
    elif flip:
        exit_at, reason = ltp, "Supertrend flip"
    elif (bell or sessions_held > 0) and not t["tp1_hit"]:
        exit_at, reason = ltp, "T1 not reached on the signal day"
    elif sessions_held > cfg.MAX_HOLD_DAYS or (sessions_held == cfg.MAX_HOLD_DAYS and bell):
        exit_at, reason = ltp, "Maximum hold"
    if exit_at is not None:
        close(t, exit_at, reason, now)
    t["r"] = round(t["realized_r"] + t["open_part"] * (ltp - t["entry"]) / risk, 3)
    return before != (t["status"], t["stop"], t["open_part"])


def close(t, exit_at, reason, now):
    t["realized_r"] += t["open_part"] * (exit_at - t["entry"]) / (t["entry"] - t["sl"])
    t.update(open_part=0.0, status="CLOSED", exit=round(exit_at, 2), exit_reason=reason,
             closed=now.isoformat(timespec="seconds"), r=round(t["realized_r"], 3))


def new_trade(setup, levels, now):
    return {"symbol": setup["symbol"], "opened": now.isoformat(timespec="seconds"),
            "bar_time": str(setup["bar_time"]), "score": setup["score"],
            "box_hi": setup["hi"], "box_lo": setup["lo"], **levels, "stop": levels["sl"],
            "status": "OPEN", "tp1_hit": False, "tp2_hit": False, "open_part": 1.0,
            "realized_r": 0.0, "r": 0.0, "exit": None, "exit_reason": None, "closed": None,
            "ltp": levels["entry"], "factors": setup["meta"]["scores"],
            "adx": setup["meta"].get("adx_value"), "rsi": setup["meta"].get("rsi_value"),
            "vol_ratio": setup["meta"].get("vol_ratio"), "coil_bars": setup["meta"].get("squeeze_bars"),
            "sector": setup.get("sector"), "live": None}
