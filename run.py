"""
python run.py                      the scanner and its dashboard
python run.py check                test the Dhan login, the stock list and the data
python run.py replay 2026-12-24    signals the rules would have given on a past day
"""
import csv
import logging
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

import rules
import universe
from candles import closed_by, hhmm
from config import cfg
from dhan import Dhan, DhanError, norm
from store import Store
from worker import Worker


def start_download():
    """The candle download from ICICI and Dhan and the backtest on it, in their own process."""
    if os.getenv("RAILWAY_ENVIRONMENT") and os.getenv("BREEZE_API_KEY"):
        subprocess.Popen([sys.executable, str(Path(__file__).with_name("icici_candles.py"))],
                         env={**os.environ, "DATA_CALLS_PER_SEC": "1.2"})    # with the scanner's 3.5: under Dhan's 5
        subprocess.Popen([sys.executable, str(Path(__file__).with_name("icici_live.py"))],   # a one-day test
                         env={**os.environ, "DATA_CALLS_PER_SEC": "0.8"})


def live():
    from feed import Feed
    from web import serve
    worker = Worker(Dhan(), Store(str(Path(cfg.DATA_DIR) / "scanner.db")))
    threading.Thread(target=worker.run, daemon=True).start()
    threading.Thread(target=Feed(worker).run, daemon=True).start()
    threading.Thread(target=worker.icici.watch, daemon=True).start()
    start_download()
    serve(worker)


def check():
    d = Dhan()
    d.login()
    p = getattr(d, "profile", {})
    print("Login works. Data plan:", p.get("dataPlan", "?"), "| token valid until:", p.get("tokenValidity", "?"))
    members = universe.nifty500()
    stocks, indices = d.instruments()
    missing = sorted(set(members) - set(stocks))
    print(f"Nifty 500 list: {len(members)} stocks, {len(missing)} not found at Dhan {missing or ''}")
    gaps = sorted({ind for s, ind in members.items() if not universe.sector_index(s, ind, indices)[1]})
    print("Industries without a sector index (the sector gate passes them):", ", ".join(gaps) or "none")
    print("India VIX:", "found" if norm("INDIA VIX") in indices else "NOT FOUND - the VIX gate will pass")
    now = datetime.now()
    f = d.candles(stocks["RELIANCE"][0], now - timedelta(days=7), now)
    print(f"RELIANCE candles, last 7 days: {len(f)}, latest {f['timestamp'].iloc[-1] if len(f) else 'none'}")
    got = d.prices([stocks[s][0] for s in members if s in stocks])
    print(f"Live prices: {len(got)} of {len(members) - len(missing)} stocks in one request")


def replay(day, dhan=None, members=None, out=print):
    """
    The day's signals with the live rules, then each trade followed on
    5-minute candles. Inside one candle the low is assumed to come first.
    """
    d = dhan or Dhan()
    d.login()
    members = members or universe.nifty500()
    ids, indices = d.instruments()
    start = datetime.combine(day, hhmm("09:15"))
    end = min(datetime.now(), start + timedelta(days=8))
    begin = start - timedelta(days=cfg.HISTORY_DAYS)
    nifty = d.candles(indices[norm("NIFTY")], begin, end, index=True)
    sessions = sorted(set(nifty["timestamp"].dt.date))
    if day not in sessions:
        out(f"{day} was not a trading day")
        return []
    vix = rules.vix_percentile([c for x, c in d.daily_closes(
        indices[norm("INDIA VIX")], day - timedelta(days=260), day) if x < day]) if norm("INDIA VIX") in indices else None
    if cfg.VIX_GATE and vix is not None and vix < cfg.VIX_PCT_MIN:
        out(f"India VIX was at the {vix:.0f}th percentile, so the VIX gate blocks every signal on this day.")
        return []
    marks = pd.date_range(f"{day} {cfg.FIRST_SCAN}", f"{day} {cfg.LAST_SCAN}", freq="5min")
    found, frames = [], {}
    todo = [s for s in members if s in ids]
    for i, sym in enumerate(todo):
        if i % 50 == 0:
            out(f"Checking stock {i + 1} of {len(todo)}")
        try:
            df = frames[sym] = d.candles(ids[sym][0], begin, end)
        except DhanError as exc:
            if exc.is_auth:
                raise
            out(f"{sym}: {exc}")
            continue
        if rules.tradable_price(df, day) is False:
            continue
        boxes, busy = {}, None
        for mark in marks:
            upto = closed_by(df, mark)
            if upto.empty or upto["timestamp"].iloc[-1] != mark - pd.Timedelta(minutes=5):
                continue
            hour = (mark - pd.Timedelta(minutes=20)).floor("h")
            if hour not in boxes:
                boxes[hour] = rules.coil_boxes(upto, mark - pd.Timedelta(minutes=5))
            if not boxes[hour] or upto["close"].iloc[-1] <= min(b["hi"] for b in boxes[hour]):
                continue
            if busy and mark <= busy:
                continue
            setup, _why, _m = rules.check(sym, upto)
            later = df[df["timestamp"] >= mark]
            if not setup or later.empty:
                continue
            levels, _why = rules.price(setup, float(later["open"].iloc[0]))
            if levels:
                t = follow(rules.new_trade(setup, levels, mark.to_pydatetime()), df, later, sessions)
                found.append((mark, setup, t))
                busy = pd.Timestamp(t["closed"]) if t["closed"] else marks[-1]
    biases, kept, per_day = {}, [], 0
    for mark, s, t in sorted(found, key=lambda x: (x[0], -x[1]["score"])):
        name, sid = universe.sector_index(s["symbol"], members[s["symbol"]], indices)
        if sid and sid not in biases:
            biases[sid] = d.candles(sid, begin, end, index=True)
        bias = rules.sector_bias(closed_by(biases[sid], mark)) if sid else None
        if cfg.SECTOR_GATE and bias == -1:
            continue
        if cfg.MAX_SIGNALS_PER_DAY and per_day >= cfg.MAX_SIGNALS_PER_DAY:
            break
        per_day += 1
        t["sector"] = name
        kept.append(t)
    out(f"\n{len(kept)} buy signal(s) on {day}")
    for t in kept:
        out(f"{t['opened'][11:16]}  {t['symbol']:<12} entry {t['entry']:>9}  stop {t['sl']:>9}  T1 {t['tp1']:>9}  "
            f"score {t['score']}  {t['exit_reason'] or 'still open':<34} {t['r']:+.2f}R")
    if kept:
        path = Path(cfg.DATA_DIR) / f"replay-{day}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        cols = ["opened", "symbol", "entry", "sl", "tp1", "tp2", "tp3", "score", "sector", "closed", "exit",
                "exit_reason", "r"]
        with open(path, "w", newline="") as fh:
            w = csv.DictWriter(fh, cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(kept)
        out(f"Saved to {path}")
    return kept


def follow(t, df, later, sessions, trail=rules.trail):
    for b in later.itertuples():
        end = b.timestamp + pd.Timedelta(minutes=5)
        held = sum(1 for d in sessions if d.isoformat() > t["opened"][:10] and d <= end.date())
        trend = None
        if (end - end.normalize() - pd.Timedelta(hours=9, minutes=15)) % pd.Timedelta(minutes=15) == pd.Timedelta(0):
            trend = trail(closed_by(df, end).tail(cfg.CHECK_BARS).reset_index(drop=True))
        if b.open <= t["stop"]:
            rules.close(t, b.open, "Gap through the stop", end)
        elif b.low <= t["stop"]:
            rules.manage(t, b.low, b.timestamp.to_pydatetime())
        elif b.high >= t["tp1"]:
            rules.manage(t, b.high, b.timestamp.to_pydatetime())
        if t["status"] != "CLOSED":
            rules.manage(t, b.close, end.to_pydatetime(), trend, held)
        t["ltp"] = b.close
        if t["status"] == "CLOSED":
            break
    return t


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "live"
    try:
        if cmd == "live":
            live()
        elif cmd == "check":
            check()
        elif cmd == "replay" and len(sys.argv) == 3:
            replay(datetime.strptime(sys.argv[2], "%Y-%m-%d").date())
        else:
            print(__doc__)
    except KeyboardInterrupt:
        pass
    except (DhanError, RuntimeError) as exc:
        raise SystemExit(f"Stopped: {exc}")
