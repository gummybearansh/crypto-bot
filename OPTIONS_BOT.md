# Options Paper Bot

A **paper-only** Binance European options bot implementing the framework from
[@MikeTheTrader's "How to Trade Options to Make Consistent Income"](https://x.com/MikeTheTrader/status/2132823002459074909):
sell defined-risk option premium when implied volatility is rich versus realized
volatility, size by max loss, take profit around 50% of credit, cut losses at a
fixed multiple, and close before the final week.

It uses **only public Binance market data** (no API keys, **no orders placed**).
Fills are simulated conservatively from live bid/ask quotes: short legs sell at
bid, long legs buy at ask (and the reverse to close), plus taker fees.

## Universe and balance

- **Watchlist:** `BTCUSDT, ETHUSDT, BNBUSDT, SOLUSDT, XRPUSDT, DOGEUSDT` — every
  top-10 coin that currently has options listed on Binance (Binance does not
  list options on the other top-10 coins; XAU/XAG exist but are commodities).
- **Starting balance:** `paper_starting_balance: 10000.0` with
  `paper_starting_currency: "INR"`. At startup the bot fetches a live USD/INR
  rate (open.er-api.com, then frankfurter.app, fallback `usd_inr_fallback`) and
  converts to USD (e.g. ₹10,000 ≈ $108.37 at 92.27). The converted USD balance
  is stored in the paper state with the rate/source shown on the dashboard.
  Set `paper_starting_currency` to `"USD"` to use the number as USD directly.
- **Expiry window:** BTC/ETH have 30–45 DTE monthlies. BNB/SOL/XRP/DOGE only
  list weeklies, so when `allow_short_dated_fallback` is true and no 30–45 DTE
  expiry exists, the bot uses the longest expiry ≥ 8 DTE (still outside the
  final-week exit). The dashboard marks these as `short-dated fallback`.
  DOGE currently only lists a 2.6 DTE expiry, so it waits until a longer expiry
  is listed.
- **Contract units:** Binance quotes XRP (unit 100) and DOGE (unit 1000)
  per contract while strikes are per coin. The adapter normalizes all quotes to
  per-underlying-unit so credit, width, max loss, fees, sizing and settlement
  use one consistent convention.

## Quick start

```bash
# minimal local web dashboard: same paper loop + browser page (Ctrl-C to stop)
./venv/bin/python options_bot.py ui

# start the live-updating CLI dashboard (paper mode, Ctrl-C to stop)
./venv/bin/python options_bot.py

# one dashboard snapshot
./venv/bin/python options_bot.py run --once

# read-only look at current candidates, gates and preview sizing
./venv/bin/python options_bot.py scan

# account + open positions with live marks
./venv/bin/python options_bot.py status

# performance report: win rate, EV, Kelly, 95% CI, drawdown
./venv/bin/python options_bot.py report

# reset the paper account (keeps IV history)
./venv/bin/python options_bot.py reset --yes

# tests (no network)
./venv/bin/python -m unittest -v test_options_bot
```

Loop options: the dashboard refreshes every **10 seconds** by default
(`loop_seconds` in config); `--interval 30` overrides it, `--plain` disables
screen clearing when you want scrolling history.

## Minimal web UI (`ui` command)

`options_bot.py ui` runs the same paper loop and serves a single self-contained
page at **http://127.0.0.1:8787/** (opens in your browser automatically;
`--no-open` skips that). It uses only the Python standard library and no external
assets — no extra installs, no build step.

- The page shows equity, total P/L and the ₹10,000 → USD conversion, cash, open
  risk, drawdown, win rate / EV, open positions with TP/SL levels, the 6-coin
  market watch (IV vs RV30, VRP, IV rank, gate, candidate structure), recent
  closed trades, and cycle entry/exit events.
- Each bot cycle (every 10s) writes `paper_data/dashboard.json`; the page polls
  `/api/state` every `ui_refresh_seconds` (default 3s), so prices and P/L refresh
  smoothly without re-running the strategy. The header shows the cycle number
  and snapshot age.
- Terminal output in `ui` mode is one compact summary line per cycle, plus any
  entry/exit/warning lines, so it does not fight the browser page.
- Options: `--port 9000`, `--host 127.0.0.1`, or `ui_port` / `ui_host` /
  `ui_refresh_seconds` in `options_config.json`. The board is read-only and binds
  to localhost by default; do not expose it publicly.
- **Stop the old CLI loop (Ctrl-C) before starting `ui`** so two loops are not
  writing the same paper state at once. Paper state/IV history are reused, so
  switching does not reset the account.

## What the dashboards show

- **ACCOUNT** – equity, cash, starting balance, INR→USD conversion line, total
  P/L, realized/unrealized P/L, open risk vs caps, peak equity, max drawdown and
  recovery needed, trades taken / open / closed, win rate with 95% CI, EV/trade,
  profit factor, plan.
- **OPEN POSITIONS** – structure and strikes, quantity, DTE left, entry credit,
  current debit to close, unrealized P/L, TP/SL/time-exit thresholds (in dollars
  for the position), max loss, entry IV/VRP/IV-rank and breakevens.
- **MARKET WATCH** – spot, expiry, DTE, ATM IV, RV30, VRP, IV rank/percentile,
  expected move, edge gate pass/fail, candidate structure and status for each
  underlying (watching / skipped reason / in position / entered).
- **RECENT CLOSED TRADES** – last 5 closed trades with P/L, % of risk and exit
  reason.
- **THIS CYCLE** – entries/exits/warnings from the latest cycle.

Every cycle is also appended to `paper_data/options_bot.log`. State lives in
`paper_data/paper_state.json`; daily ATM IV snapshots live in
`paper_data/iv_history.json` (needed for IV rank over time).

## How the guide maps to the bot

| Guide section | Bot implementation |
|---|---|
| 03 VRP edge | `min_vrp`: ATM IV − 30d realized vol (from Binance spot daily klines) must be ≥ 2 pts |
| 04 Delta ≈ probability | Short strike chosen nearest `target_short_delta` (0.25; must be ≤ `max_short_delta`) |
| 05 Expected value | Reported per closed trade; break-even win rate, profit factor |
| 06 Theta / 30–45 DTE | Prefer expiries with 30 ≤ DTE ≤ 45; for weeklies-only coins fall back to the longest expiry ≥ 8 DTE (configurable/disable-able); exit at DTE ≤ 7 |
| 07 IV rank/percentile | Daily ATM IV snapshots persisted for 365 days; after 20 days, IV rank ≥ 25 required |
| 08 Expected move | `spot * ATM_IV * sqrt(DTE/365)`; short strikes logged as multiples / inside-outside EM |
| 09–10 CSP / wheel | Not possible on Binance (European, cash-settled, no assignment) — documented, not implemented |
| 11 Credit spreads | Single put/call credit spread playbooks (`put_spread`, `call_spread`) |
| 12 Iron condor | Default `auto` prefers an iron condor when both put and call spreads qualify |
| 13 Position sizing | Risk 2% of equity to max loss (configurable 1–5%); portfolio cap 6%; correlated crypto bucket cap 4% |
| 14 Kelly | Full/half/quarter Kelly reported from realized trades (not used to size) |
| 15 Losing streaks | Correlated underlyings share one risk bucket; cooldown after exits |
| 16 Take profit | Close when debit ≤ 50% of entry credit (`take_profit_pct`) |
| 17 Cut losses / roll | Close when loss ≥ 2× credit, i.e. debit ≥ 3× credit (`stop_loss_credit_multiple`); no auto-roll |
| 18 Earnings/assignment | N/A for European cash-settled crypto options (macro gap risk captured via VRP and risk caps) |
| 19 Tail risk | Defined-risk spreads/condors only; max loss fixed and budgeted |
| 20 Trusting win rate | 95% CI via standard error reported in dashboard/report |
| 21 Process | Strike, credit, breakeven, max loss, IV rank, expected move, EV/size and exits all recorded per trade |

## Good to know

- **Current market may show zero trades** — that is the strategy working as
  designed. On first run all watched coins had ATM IV below 30d realized vol
  (BTC ~65% vs ~84%, ETH ~67% vs ~74%, SOL ~71% vs ~84%, XRP ~65% vs ~72%,
  BNB ~56% vs ~83%), so the VRP gate fails and the bot watches instead of
  selling premium. The dashboard and `scan` show the exact reason and the
  candidate that would be considered. You can tune thresholds in
  `options_config.json`.
- **Small INR balance means small lots.** ~$108 equity at 2% risk is ~$2.17 per
  trade. ETH/SOL/XRP micro-lots fit; BTC's minimum 0.01 contract risks ~$20, so
  BTC is skipped as "risk budget too small for min lot" until the balance grows
  (or risk settings change). BNB currently has very wide option quotes and XRP's
  clean-quote credit/width is just under the 15% filter, so both may show no
  qualifying structure without relaxing filters.
- **Rate limits handled.** Binance options allows 400 weight/min; bulk
  `/eapi/v1/mark` (weight 5) and `/eapi/v1/ticker` (weight 40) are fetched once
  per cycle and shared across all underlyings, daily spot klines are cached in
  memory for 30 minutes, and HTTP 429/5xx responses are retried with backoff.
- **IV rank needs history.** Binance has no historical IV endpoint, so the bot
  records one daily ATM IV snapshot per underlying. Until 20 days exist the
  IV-rank gate is inactive and VRP is the only edge gate; after that both apply
  (disable with `"require_iv_rank": false`).
- **Conservative fills** mean a newly opened position immediately shows a small
  unrealized loss equal to the bid/ask crossing plus entry fees. This is
  intentional and realistic.
- **Fees** are modelled per leg as
  `min(0.0003 × spot, 0.10 × premium_per_unit) × unit × qty` (i.e. `min(0.03% ×
  index notional, 10% × premium)` per contract).
- **Paper only.** No live-order code exists in this module. When a live adapter
  is added later, treat it as a separate, explicitly gated mode.
