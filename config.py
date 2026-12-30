"""
Settings. Every value can be overridden by an environment variable (or .env
line) of the same name. Names match the F&O scanner, so filters.py and
indicators.py are used here unchanged.

Values are the live One Hour track's, from the strategy document of
27 Dec 2026; anything the document does not state is the F&O scanner's default.
"""
import json
import os
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")

DEFAULTS = dict(
    # --- squeeze: judged on completed 1-hour bars -------------------------
    SQUEEZE_TIMEFRAME="60m", SQUEEZE_DETECTOR="ttm", BREAKOUT_MODE="first_break",
    BB_LENGTH=20, BB_MULT=2.0, KC_LENGTH=20, KC_MULT=1.5,
    MIN_SQUEEZE_BARS=6, SQUEEZE_RANGE_MAX_BARS=20, MAX_BARS_SINCE_FIRE=3,
    COIL_MEMORY_BARS=7,             # 1-hour bars a coil is remembered after it ends
    BREAKOUT_VALID_BARS=6,          # 5-minute bars a breakout stays actionable
    FIRST_BREAK_FULL_MEMORY=True, ONE_BREAK_PER_COIL=False,
    REQUIRE_INTRADAY_SQUEEZE=False,
    # --- entry checks on the 5-minute bar ---------------------------------
    TIMEFRAME="5m", HISTORY_BARS=1050, CHECK_BARS=450,
    HARD_FAIL_FACTORS=["direction", "squeeze", "volume", "adx"],
    FACTOR_WEIGHTS={"direction": 0.18, "squeeze": 0.17, "volume": 0.15, "adx": 0.10,
                    "rsi": 0.10, "structure": 0.10, "sweep": 0.08, "oi": 0.07, "htf": 0.05},
    MIN_COMPOSITE=0.75,
    VOLUME_MULT=2.0, VOLUME_MA_LEN=20,
    OPEN_VOLUME_BASELINE=True,      # early bars: compare with the same slot on past days
    OPEN_BASELINE_UNTIL="09:45", OPEN_BASELINE_DAYS=10, OPEN_BASELINE_MIN_DAYS=5,
    USE_ADX_FILTER=True, ADX_LENGTH=14, ADX_THRESHOLD=18.0, ADX_LOW_TAG=20.0,
    USE_RSI_FILTER=True, RSI_LENGTH=14, RSI_LONG_MIN=60.0, RSI_SHORT_MAX=40.0,
    RSI_EXHAUSTION_FILTER=False, RSI_LONG_MAX=75.0, RSI_SHORT_MIN=25.0,
    SWEEP_LOOKBACK=10, SWEEP_MAX_BARS=3, SWING_N=3,
    # Open interest is never fetched. It scores a constant 0.5, as the F&O
    # scanner has done since 14 Dec, so the 0.75 cutoff keeps its meaning.
    USE_OI_FILTER=True, OI_SCORE_NEUTRAL=True, MIN_OI_CHANGE_PCT=0.25,
    HTF_ALIGNMENT=True, HTF_TIMEFRAME="15m", HTF_EMA_LEN=20,
    USE_SECOND_CANDLE_FILTER=False,
    # --- extra gates ------------------------------------------------------
    GAP_FILTER=True, GAP_MAX_ATR=0.5, MAX_ENTRY_SLIP_ATR=1.0,
    SECTOR_GATE=True, VIX_GATE=True, VIX_PCT_MIN=25.0,
    # --- stop, targets, exits ---------------------------------------------
    ATR_LENGTH=14, SL_ATR60_MULT=1.5, ATR_SL_MULT=2.5, SL_RANGE_FRACTION=0.5,
    SL_HTF_ATR_MULT=1.0, MIN_SL_PCT=0.6, MAX_SL_DISTANCE_PCT=3.0,
    TARGET_R_MULTS=[1.5, 2.5, 4.0], SCALE_OUT=[0.5, 0.3, 0.2],
    ST_PERIOD=10, ST_MULT=3.0, TRAIL_TIMEFRAME="15m",
    EXIT_TIME="15:20", MAX_HOLD_DAYS=2,
    MAX_SIGNALS_PER_DAY=0,          # 0 = no limit
    # --- real orders (the dashboard switch starts on Shadow) --------------
    ORDER_BROKER="dhan",            # where new real trades go: dhan or icici (breeze.py)
    CAPITAL_PER_TRADE=0.0,          # rupees per real trade until an amount is confirmed on the dashboard
    LIVE_MAX_CAPITAL=1000000.0,     # the dashboard refuses a larger amount per trade (a typing mistake)
    LIVE_MAX_OPEN=5, LIVE_DAILY_LOSS_LIMIT=5000.0,
    LIVE_ENTRY_BUFFER_PCT=0.5, LIVE_ENTRY_WAIT_SEC=45,
    LIVE_SL_BUFFER_PCT=1.0,         # stop-loss order: limit this far below its trigger
    LIVE_EXIT_BUFFERS_PCT=[0.5, 1.0, 3.0, 6.0, 10.0], LIVE_EXIT_WAIT_SEC=10,
    # --- universe ---------------------------------------------------------
    MIN_STOCK_PRICE=80.0,           # by the previous session's close; outside this range: no new buys
    MAX_STOCK_PRICE=8000.0,         # 0 = no upper limit
    MIN_TURNOVER_CR=0.0,            # average traded value per day, Rs crore
    NIFTY500_URLS=["https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
                   "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv"],
    # --- running ----------------------------------------------------------
    SCAN_DELAY_SEC=3, PRICE_POLL_SEC=10, HISTORY_DAYS=30,
    DATA_CALLS_PER_SEC=3.5,         # Dhan allows 5
    SCAN_THREADS=4,                 # candle requests in flight during a scan, inside that same rate
    CANDLE_WAITS=[2, 3, 4, 5, 6],   # seconds before each new request for a candle Dhan does not have yet
    READY_CHECKS=60,                # nearest breakouts whose checks are refreshed after each scan
    FIRST_SCAN="09:20", LAST_SCAN="15:15", PREMARKET="08:45",
    DATA_DIR=str(BASE / "data"),
    HOST="0.0.0.0" if os.getenv("RAILWAY_ENVIRONMENT") else "127.0.0.1", PORT=8000,
)


class Config:
    def __init__(self, **overrides):
        for key, default in DEFAULTS.items():
            setattr(self, key, overrides.get(key, self._env(key, default)))
        self.ORDER_BROKER = self.ORDER_BROKER.lower()
        if self.ORDER_BROKER not in ("dhan", "icici"):
            raise SystemExit(f"Setting ORDER_BROKER={self.ORDER_BROKER!r} must be dhan or icici")

    @staticmethod
    def _env(key, default):
        raw = os.getenv(key, "").strip()
        if not raw:
            return default
        try:
            if isinstance(default, bool):
                return raw.lower() in ("1", "true", "yes", "y", "on")
            if isinstance(default, int):
                return int(raw)
            if isinstance(default, float):
                return float(raw)
            if isinstance(default, dict) or (isinstance(default, list) and raw.startswith("[")):
                return json.loads(raw)
            if isinstance(default, list):
                parts = [p.strip() for p in raw.split(",") if p.strip()]
                return [float(p) for p in parts] if isinstance(default[0], float) else parts
        except ValueError as exc:
            raise SystemExit(f"Setting {key}={raw!r} is not valid: {exc}")
        return raw

    # The interface filters.py expects. Every symbol here is a stock.
    def is_index(self, symbol):
        return False

    def volume_mult(self, symbol):
        return self.VOLUME_MULT

    def adx_threshold(self, symbol):
        return self.ADX_THRESHOLD

    def min_composite(self, symbol):
        return self.MIN_COMPOSITE


cfg = Config()
