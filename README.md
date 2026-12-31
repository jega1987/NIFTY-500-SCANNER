[README.md](https://github.com/user-attachments/files/36894583/README.md)
# NIFTY-500-SCANNER
NIFTY 500 SCANNER
# Nifty 500 squeeze scanner

The One Hour momentum squeeze strategy from the F&O scanner, on every Nifty 500
stock, with Dhan for login, data and orders. Buy signals only.

## Start it

You need Python 3.11 or newer, and Dhan's Data API subscription.

1. Copy `.env.example` to `.env` and fill in `DHAN_CLIENT_ID`, `DHAN_PIN` and `DHAN_TOTP_SECRET`.
   The TOTP secret is the setup key Dhan shows when you turn on TOTP, not the 6-digit code.
2. `pip install -r requirements.txt`
3. `python run.py check` tests the login, the stock list and the data.
4. `python run.py replay 2026-12-24` shows the signals of a past day.
5. `python run.py` starts the scanner. Open http://127.0.0.1:8000

Leave it running. It loads data at 08:45 and scans from 09:20 to 15:15 IST on trading days.

## Railway

The service builds from the `Dockerfile` on every push to `main`. In its Variables tab set:

| Variable | Value |
|---|---|
| `DHAN_CLIENT_ID`, `DHAN_PIN`, `DHAN_TOTP_SECRET` | your Dhan login |
| `TOKEN_SHARE_URL`, `TOKEN_SHARE_SECRET` | instead of the PIN and TOTP secret, when another bot shares its login |
| `ADMIN_PIN` | a long PIN for the kill switch and the Shadow / Real switch |
| `CAPITAL_PER_TRADE`, `ORDER_PROXY` | only for real orders, see below |
| `ORDER_BROKER`, `BREEZE_API_KEY`, `BREEZE_SECRET_KEY` | only for real orders at ICICI Direct, see below |
| `HOST`, `PORT` | `0.0.0.0` and `8000` |

A new Dhan login cancels the previous one, so bots on one Dhan account must share a login. With
both set, the scanner takes its token from the bot at that address and never logs in itself.

`/api/why/TIMKEN` (any stock on the list) shows after 15:35 what each rule said on every 5-minute bar of
the last session, and what the live scan recorded.

The dashboard has no login: anyone with the link can see it. The buttons need `ADMIN_PIN`.

Nifty and Bank Nifty come tick by tick from Dhan's live feed (`feed.py`), and from the 10-second price
poll when the feed is down. They are for display only. The checks shown for the 60 stocks nearest to a
breakout (`READY_CHECKS`) and the sector status refresh after each scan, only while nothing else waits.
On the P&L tab, shadow rupees assume the amount you type there, and charges are not deducted.

A volume at `/app/data` keeps the trade history. Do not push or change variables between 09:15 and
15:30: each deploy restarts the scanner, and it needs a few minutes to load its candles again.

A scan checks the stocks above their box in order of volume surge, up to `SCAN_THREADS` candle requests
at a time, and decides on each stock as soon as its candle is in. The log shows how long each scan and its
first decision took. There is no daily limit on signals; `MAX_SIGNALS_PER_DAY` sets one.

## What differs from the F&O scanner

| | F&O scanner | Here |
|---|---|---|
| Stocks | up to 200 F&O stocks above Rs 200, and 3 indices | Nifty 500 stocks whose previous close is Rs 80 to Rs 8,000 (`MIN_STOCK_PRICE`, `MAX_STOCK_PRICE`) |
| Direction | CALL and PUT | buy only |
| Traded | 1 lot of an option | shares, `CAPITAL_PER_TRADE` rupees each |
| Open interest | scored 0.5 | scored 0.5, never fetched |
| Data | Kite | Dhan |

The squeeze, breakout, score, gap, late-entry, sector and VIX rules are the same. `filters.py` and
`indicators.py` are unchanged copies. All settings are in `config.py`, and an `.env` line with the
same name overrides one.

The strategy document and the F&O code disagree on two exits. This scanner follows the document:
the Supertrend trail uses 15-minute candles (`TRAIL_TIMEFRAME=60m` gives the code's version) and
trades are held for at most 2 trading days (the code sets no limit on One Hour trades).

## Shadow and Real

It starts on Shadow: signals are tracked at live prices and nothing is sent to Dhan.
Before you switch to Real:

- Set `ADMIN_PIN`, then confirm the rupees per trade on the dashboard (P&L tab, Real). That amount is
  kept across restarts and replaces `CAPITAL_PER_TRADE`. Confirming it does not switch Real on.
- Register a static IP with the broker. If this machine has none, set `ORDER_PROXY` to a proxy that does.
- Activate DDPI at Dhan. Without it, selling shares held overnight can need a T-PIN by hand.
- Start with a small amount per trade. The order code is tested against a simulated
  exchange only, never against a broker.

A real trade is a delivery (CNC) limit buy, then a stop-loss order at Dhan that moves up with the
trade; T1 and T2 sell 50% and 30%. Limits: 5 open positions, no new buys after a Rs 5,000 loss in a
day. Do not trade the same stock by hand in this account while a real trade is open.
Watch the Orders column: `UNPROTECTED`, `CHECK DHAN` or `CHECK ICICI` needs you to look at the broker at once.

### Orders at ICICI Direct

`ORDER_BROKER=icici` sends new real trades to ICICI Direct (`breeze.py`). Dhan still supplies all candles and
prices: ICICI's 5,000 calls a day cannot cover 500 stocks. Open trades stay with the broker that bought them.

1. On ICICI's Breeze page, register an app. Redirect URL: the scanner's address followed by `/icici/return` (or the shorter `/icici/ret`: ICICI cut a
   longer address at 60 characters). Primary IP: the address of the
   proxy in `ORDER_PROXY`. ICICI lets you change the IP once a week.
2. Set `BREEZE_API_KEY`, `BREEZE_SECRET_KEY`, `ORDER_PROXY` and `ORDER_BROKER=icici`.
3. Allocate money to Equity at ICICI. Unallocated money cannot buy shares.
4. Every trading day, before 09:15: press "Log in to ICICI" on the dashboard, enter `ADMIN_PIN` and sign in with
   the OTP. ICICI brings you back and the dashboard shows Connected (`icici_return.py`). ICICI's sessions end at
   midnight and it allows no automatic login. If it does not bring you back, paste the address you landed on.

Without that day's login no real order is sent, and shares held overnight have **no stop-loss order**: yesterday's
expired at the close. The page shows a red line until you log in. Shares sold the day after the buy go as BTST.
The ICICI code is tested against a stand-in built from ICICI's documentation, never against ICICI.

### Checking that orders work

The page `/orders` (linked at the foot of the dashboard) needs `ADMIN_PIN` for each button. It works on Shadow, and
without `CAPITAL_PER_TRADE` or `ORDER_BROKER`.

- **Check** sends no order. It shows whether the proxy works and which address orders leave from, today's login,
  funds, the order list, and ICICI's answer to cancelling an order that does not exist.
- **Test with 1 share** uses real money. It shows the stock, quantity and highest price, and sends nothing until you
  confirm with the PIN within 90 seconds. Then it buys 1 share, places the stop-loss order, moves it, cancels it and sells the
  share, with the same code as a signal's orders. It runs from 09:20 to 15:10 on trading days. If the sell is
  refused it keeps trying and the page says so; you can also sell the share by hand at ICICI.

### Orders by hand

The dashboard's **Orders** tab (`manual.py`) buys and sells Nifty 500 stocks at ICICI Direct, whether the scanner is on
Shadow or Real. It opens with `ADMIN_PIN`, and each order is shown with its price and total and needs the PIN again.

- Market orders go as a limit 0.5% beyond the last price. Limit and stop-loss orders are valid for the day.
- A buy can carry a stop-loss: that order goes to ICICI after the buy is filled. Nothing replaces it the next day.
- The scanner does not manage these orders: no targets, no trail, no kill switch, not in the P&L tab or the daily limits.
- A stock in which the scanner has a real trade is refused. One buy can be at most `LIVE_MAX_CAPITAL`.
- An order without a clear answer is looked up, never sent again.

Switching back to Shadow stops new real orders; open real positions are still managed. The kill
switch closes every open trade and stops new signals.

## Test of ICICI's live candles, 31 Dec 2026

`icici_live.py` runs beside the scanner for that one day. After the day's ICICI login it receives ICICI's ready-made
5-minute candles, joining the stocks in steps, and after the close it compares them with Dhan's. It only receives: the
scan and the orders do not use it. Results: `/api/icici/live`. On other days it ends at once.

## One-year backtest

On Railway, with BREEZE_API_KEY set, the scanner starts `icici_candles.py` in its own low-priority process. It
downloads a year of 5-minute candles into `data/candles.db`, 240 stocks from ICICI Direct and the rest from Dhan,
and runs the same rules on each stock (`backtest.py`) as soon as its year is complete. It has no order code.

ICICI needs an OTP login each day: open `/icici`, enter ADMIN_PIN and log in. Dhan is used with the scanner's saved token. Progress and the list of stocks per source are at `/api/icici`,
results at `/api/icici/backtest`, one line per stock. Trading days, India VIX and sectors are taken from
`data/backtest.jsonl`, the file of the first, Dhan-only backtest.

The three years before that are tested the same way, all from Dhan (`data/candles-earlier.db`, `-older1`, `-older2`),
with results at `/api/earlier/backtest`, `/api/older1/backtest` and `/api/older2/backtest`.

`python backtest.py` does it all with Dhan's candles; its results are at `/api/backtest`.

## Tests

`pip install pytest`, then `python -m pytest tests`
