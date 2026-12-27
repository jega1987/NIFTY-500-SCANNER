"""Candle helpers. Frames: timestamp (naive IST bar start), open, high, low, close, volume."""
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from indicators import bar_done_times

COLS = ["timestamp", "open", "high", "low", "close", "volume"]
MINUTES = {"5m": 5, "15m": 15, "60m": 60}


def now_ist() -> datetime:
    return datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)


def hhmm(text):
    return datetime.strptime(text, "%H:%M").time()


def session_only(df):
    if df is None or df.empty:
        return df
    ts = pd.to_datetime(df["timestamp"])
    m = ts.dt.hour * 60 + ts.dt.minute
    return df[(m >= 555) & (m < 930)].reset_index(drop=True)


def closed_by(df, when):
    """5-minute bars that have closed by `when`."""
    if df is None or df.empty:
        return df
    return df[df["timestamp"] <= pd.Timestamp(when) - pd.Timedelta(minutes=5)].reset_index(drop=True)


def merge(old, new):
    if old is None or old.empty:
        return new
    if new is None or new.empty:
        return old
    out = pd.concat([old, new], ignore_index=True)
    return out.drop_duplicates("timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)


def resample(df, tf):
    """Bars anchored to 09:15; a leading partial bucket is dropped, the forming one is kept."""
    if df is None or df.empty:
        return pd.DataFrame(columns=COLS)
    work = df.set_index("timestamp").sort_index()
    origin = work.index[0].normalize() + pd.Timedelta(hours=9, minutes=15)
    agg = work.resample(f"{MINUTES[tf]}min", origin=origin, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    agg = agg.dropna(subset=["open", "high", "low", "close"])
    if len(agg) and agg.index[0] < work.index[0]:
        agg = agg.iloc[1:]
    return agg.reset_index()[COLS]


def completed(df, tf):
    """Resampled bars, complete ones only, judged by the last closed 5-minute bar."""
    bars = resample(df, tf)
    if bars.empty:
        return bars
    last_close = df["timestamp"].iloc[-1] + pd.Timedelta(minutes=5)
    return bars[bar_done_times(bars) <= np.datetime64(last_close)].reset_index(drop=True)
