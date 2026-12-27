"""
One year of the live rules on every Nifty 500 stock, run beside the scanner.

run.py starts it once on Railway. It reuses the scanner's saved Dhan token and
never makes a new login, works only outside market hours, and pauses from 08:15 to
15:45 on weekdays. Each stock is one line in data/backtest.jsonl (served at
/api/backtest), so a restart continues where it stopped.

A line holds every bar on which a stock passed its own checks, with the outcome
of a trade opened there. The rules that compare stocks (sector, VIX, 5 signals a
day, one trade per stock) are applied afterwards, from the values recorded here.
"""
import json
import logging
import os
import sys
import time
import warnings
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

import rules
import universe
from candles import completed, hhmm, merge, now_ist
from config import DEFAULTS, cfg
from dhan import Dhan, DhanError, norm
from indicators import breakout_states, compression_setups
from run import follow

log = logging.getLogger("backtest")
OUT = Path(cfg.DATA_DIR) / "backtest.jsonl"
YEAR, WARMUP, CHUNK = 365, 45, 85           # days; Dhan serves up to 90 per request
IDLE = {"Weekend", "Market closed", "No trading today", "Waiting for the pre-market load"}
PRIVATE = ("CAPITAL", "LIVE_", "DATA_DIR", "HOST", "PORT", "URLS")


def quiet(now):
    """Is it safe to use Dhan's rate limit now?"""
    return now.weekday() >= 5 or not hhmm("08:15") <= now.time() < hhmm("15:45")


def scanner_idle():
    try:
        state = httpx.get(f"http://127.0.0.1:{cfg.PORT}/api/state", timeout=30).json()
        return state["status"]["state"] in IDLE
    except (httpx.HTTPError, ValueError, KeyError):
        return False


def history(d, sid, begin, end, index=False):
    out, at = None, begin
    while at < end:
        upto = min(at + timedelta(days=CHUNK), end)
        out = merge(out, d.candles(sid, at, upto, index=index))
        at = upto
    return out


def candidates(df):
    """
    Positions of the 5-minute bars that could pass rules.check(): an actionable
    upside breakout with enough volume. check() still decides.
    """
    bars = completed(df, "60m")
    if len(bars) < max(cfg.BB_LENGTH, cfg.KC_LENGTH):
        return np.array([], dtype=int)
    up = np.zeros(len(df), dtype=bool)
    for _n, on, dur, _f in compression_setups(bars, cfg):
        st = breakout_states(bars, df, on, dur, cfg.MIN_SQUEEZE_BARS, cfg.COIL_MEMORY_BARS,
                             cfg.BREAKOUT_VALID_BARS, cfg.SQUEEZE_RANGE_MAX_BARS)
        up |= ((st["state"] == "breakout") & (st["side"] > 0)).to_numpy()
    usual = df["volume"].rolling(cfg.VOLUME_MA_LEN).mean().shift(1)
    early = df["timestamp"].dt.time < hhmm(cfg.OPEN_BASELINE_UNTIL)     # judged by the same slot instead
    loud = (df["volume"] >= cfg.VOLUME_MULT * usual) | ~(usual > 0) | early
    mark = (df["timestamp"] + pd.Timedelta(minutes=5)).dt.time
    scanned = (mark >= hhmm(cfg.FIRST_SCAN)) & (mark <= hhmm(cfg.LAST_SCAN))
    return np.flatnonzero(up & loud.to_numpy() & scanned.to_numpy())


def test_stock(sym, df, first_day, sessions, bias=lambda mark: None):
    """Every bar from `first_day` on which `sym` gave a buy setup, with its outcome."""
    df = df.reset_index(drop=True)
    ts, trails, found = df["timestamp"], {}, []

    def trail(d5):
        key = d5["timestamp"].iloc[-1]
        if key not in trails:
            trails[key] = rules.trail(d5)
        return trails[key]
    for i in candidates(df):
        mark = ts[i] + pd.Timedelta(minutes=5)
        # The scanner enters at the live price just after the bar: the next bar's open.
        if mark.date() < first_day or i + 1 >= len(df) or ts[i + 1].date() != mark.date():
            continue
        setup, _why, meta = rules.check(sym, df.iloc[max(0, i + 1 - cfg.HISTORY_BARS):i + 1])
        if not setup:
            continue
        levels, _why = rules.price(setup, float(df["open"][i + 1]))
        if not levels:
            continue
        near = df.iloc[max(0, i + 1 - cfg.CHECK_BARS):i + 1 + 75 * (cfg.MAX_HOLD_DAYS + 4)]
        t = follow(rules.new_trade(setup, levels, mark.to_pydatetime()), near, near[near["timestamp"] >= mark],
                   sessions, trail)
        found.append({k: t[k] for k in ("opened", "entry", "sl", "tp1", "sl_pct", "sl_basis", "score", "status",
                                        "closed", "exit", "exit_reason", "r", "tp1_hit", "tp2_hit", "adx", "rsi",
                                        "vol_ratio", "coil_bars", "box_hi", "box_lo")}
                     | {"adx_low": meta.get("adx_low"), "bias": bias(mark)})
    return found


def quality(df, first_day):
    """What the reader needs to judge a stock's data: gaps, price jumps and size."""
    day = df["timestamp"].dt.normalize()
    daily = df.groupby(day).agg(o=("open", "first"), c=("close", "last"), n=("close", "size"))
    daily["turnover"] = (df["close"] * df["volume"]).groupby(day).sum() / 1e7
    jump = daily["o"] / daily["c"].shift() - 1
    year = daily[daily.index >= pd.Timestamp(first_day)]
    return {"days": len(year), "thin_days": int((year["n"] < 60).sum()), "first": str(daily.index[0].date()),
            "turnover_cr": round(float(year["turnover"].median()), 2) if len(year) else None,
            "year_change": round(float(year["c"].iloc[-1] / year["o"].iloc[0] - 1) * 100, 1) if len(year) else None,
            "jumps": {str(k.date()): round(v * 100, 1) for k, v in jump[jump.abs() > 0.18].items()}}


def write(row):
    with open(OUT, "a") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def written():
    rows = []
    if OUT.exists():
        for line in OUT.read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:              # a line cut off by a restart: that stock runs again
                pass
    return rows


def wait_for_quiet(d):
    """Returns once the scanner is idle and its saved token works."""
    while True:
        if quiet(now_ist()) and scanner_idle():
            token = d._saved()
            if token and d._works(token):
                return
            if os.getenv("TOKEN_SHARE_URL", "").strip():        # borrowing never cancels a token
                try:
                    return d.login()
                except DhanError as exc:
                    log.warning("%s", exc)
        time.sleep(60)


def run(d):
    rows = written()
    if any(r.get("done") for r in rows):
        return
    if OUT.exists() and not OUT.read_text().endswith("\n"):
        with open(OUT, "a") as fh:
            fh.write("\n")
    wait_for_quiet(d)
    ids, indices = d.instruments()
    head = next((r for r in rows if "start" in r), None)
    if not head:
        members = universe.nifty500()
        end = now_ist().date() - timedelta(days=1)
        head = {"start": str(end - timedelta(days=YEAR)), "end": str(end), "members": members,
                "settings": {k: getattr(cfg, k) for k in DEFAULTS if not any(p in k for p in PRIVATE)}}
    first_day = datetime.fromisoformat(head["start"]).date()
    begin = datetime.combine(first_day, hhmm("09:15")) - timedelta(days=WARMUP)
    end = datetime.combine(datetime.fromisoformat(head["end"]).date(), hhmm("15:30"))
    nifty = history(d, indices[norm("NIFTY")], begin, end, index=True)
    sessions = sorted(set(nifty["timestamp"].dt.date))
    if not any("start" in r for r in rows):
        vix_id = indices.get(norm("INDIA VIX"))
        vix = d.daily_closes(vix_id, first_day - timedelta(days=260), end.date()) if vix_id else []
        head["vix"] = {str(s): rules.vix_percentile([c for x, c in vix if x < s])
                       for s in sessions if s >= first_day}
        head["nifty"] = {str(k): float(v) for k, v in nifty.groupby(nifty["timestamp"].dt.date)["close"].last().items()}
        head["sectors"] = {s: universe.sector_index(s, ind, indices)[0] for s, ind in head["members"].items()}
        write(head)
    index_candles, biases = {}, {}

    def bias_of(sid, mark):
        if (sid, mark) not in biases:
            f = index_candles[sid]
            biases[sid, mark] = rules.sector_bias(
                f[(f["timestamp"] < mark) & (f["timestamp"] >= mark - pd.Timedelta(days=12))])
        return biases[sid, mark]
    todo = [s for s in head["members"] if s not in {r.get("symbol") for r in rows if not r.get("error")}]
    log.info("Backtest %s to %s: %d stocks to do", head["start"], head["end"], len(todo))
    tries = {}
    while todo:
        sym = todo.pop(0)
        if not quiet(now_ist()):
            log.info("Backtest paused for market hours")
            wait_for_quiet(d)
        if sym not in ids:
            write({"symbol": sym, "missing": "not in Dhan's list"})
            continue
        try:
            sid = universe.sector_index(sym, head["members"][sym], indices)[1]
            if sid and sid not in index_candles:
                index_candles[sid] = history(d, sid, begin, end, index=True)
            df = history(d, ids[sym][0], begin, end)
        except DhanError as exc:
            log.warning("Backtest, %s: %s", sym, exc)
            tries[sym] = tries.get(sym, 0) + 1
            if tries[sym] < 3:
                todo.append(sym)
                time.sleep(20)
                wait_for_quiet(d)
            else:
                write({"symbol": sym, "error": str(exc)})
            continue
        if df is None or df.empty:
            write({"symbol": sym, "missing": "no candles"})
            continue
        found = test_stock(sym, df, first_day, sessions, (lambda m, s=sid: bias_of(s, m)) if sid else lambda m: None)
        write({"symbol": sym, "data": quality(df, first_day), "setups": found})
        if len(todo) % 25 == 0:
            log.info("Backtest: %d stocks left", len(todo))
    write({"done": now_ist().isoformat(timespec="seconds")})
    log.info("Backtest finished")


if __name__ == "__main__":
    warnings.filterwarnings("ignore", category=DeprecationWarning)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    if hasattr(os, "nice"):
        os.nice(19)                         # the scanner always goes first
    run(Dhan())
