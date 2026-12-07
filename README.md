# NIFTY VWAP intraday strategy

A rule-based intraday strategy for the NIFTY 50 index, implemented from
`vwap-strategy-spec.md`. One decision engine (`vwap_helper.py`, class
`VwapEngine`) is fed one closed 5-minute candle at a time and serves three
modes:

| Mode | Command | What it does |
|---|---|---|
| Backtest | `python vwap_main.py --backtest --spot spot.csv --fut fut.csv [--levels levels.csv] [--out results/]` | Replays stored candles through the engine and writes `signals.csv`, `trades.csv`, `summary.txt`. |
| Live paper trade (default) | `python vwap_main.py` | Polls Dhan, prints every plan with the option legs, their live prices and the amount needed, simulates fills on real quotes with slippage and Dhan's charges, serves the dashboard. No orders. |
| Live trade | dashboard switch, or `trade_mode: live` | Same, but every new entry and its exits are placed as real MARKET orders on Dhan and booked at the executed prices. |
| Live alert | `trade_mode: alert` | Plans only, no exit reporting. |

Paper mode is the default and places no orders. Live mode places real
orders and is only reachable through an explicit confirmation. This is a
research tool; nothing here is a claim about profitability.

## Dashboard

Live modes serve a local page at `http://127.0.0.1:8787/` (port in
`dashboard_port`, off with `--no-dashboard`). The page is
`vwap_dashboard.html`, plain HTML and canvas with no external dependencies,
drawn at device pixel ratio so it is crisp on HiDPI screens; edits to the
file show on reload. It polls the running process every 2 seconds and shows:

- **Stat tiles:** day P&L with wins and losses, trades today with win rate
  and charges, spot distance from VWAP, the open position, unrealised P&L.

- **Two controls:** the exit strategy for new trades (Fixed, Hybrid or
  Trail, no confirmation) and the Paper/Live switch (confirmation required).
- **Status badge:** `waiting` (before the opening range is complete or
  before 09:45), `range ready` (flat and scanning), `buy` / `sell` (in a
  position), `stopped out` / `exited` (after the last trade of the day, by
  how it ended).
- **Chart:** 5-minute spot candles, the VWAP line in spot terms, the
  opening-range box, your levels as hairlines (the buy and sell lines: where
  triggers happen), price tags for the last close and VWAP, and while in a
  position the entry, stop and target lines from the entry candle onward.
  Hover any candle for its open, high, low, close, change and VWAP.
- **Option:** structure, each leg with side, symbol (strike, call or put,
  expiry), entry fill and live price, lots and lot size, the amount needed,
  and the unrealised P&L before charges.
- **Setups today:** every formation the detectors fired, newest first, with
  time, side, picture, the zone that triggered it, bias, planned entry, stop
  and target, reward-to-risk, lots, and the outcome: TAKEN, or REJECTED with
  the reason (`below 2 to 1`, `stop too wide`, `no target`, `size below one
  lot`, `entry beyond stop`). Both outcomes also appear in the log.
- **Today's trades:** every closed trade with option, lots, points, charges
  and net P&L, plus the day total.
- **Log:** the last lines the loop printed.
- **Activity file:** everything that happens is appended to
  `activity/<date>.json` in the output folder: every log line, setup
  (taken or rejected), alert, exit, completed trade, control change and
  session start, each with time, type and data. `GET /api/activity?date=`
  returns a day. On a restart the dashboard log is rebuilt from it and the
  journal supplies the day's real, priced trades, P&L and loss count, which
  are also seeded into the engine so the daily loss gates still apply.
  Replayed reconstructions of earlier trades are never recorded twice.
- **Trade journal:** every completed trade of every day, kept in
  `journal.json` in the output folder and reloaded on start. The panel lists
  days newest first with trade count, wins and losses and net P&L (a pencil
  marks a day with notes, an L a day with live trades). Click a day for its
  trades with legs, points, charges, P&L, exit reason and strategy, a
  per-day notes box and a note field per trade; notes save to the file.

**Paper / live switch.** The header toggle starts on paper. Switching to
live opens a prompt that must be answered with the word `LIVE`; anything
else leaves paper mode on. Switching back to paper is immediate. Each
position remembers the mode it was opened in: a paper position is always
closed on paper even if you flip to live mid-trade, and a live position is
always closed with real orders even if you flip back. The decision is one
`if paper_trade / else` in `TradePricer` in `vwap_main.py`: paper simulates
the fill, else `place_option_orders` in `vwap_helper.py` sends MARKET
intraday (MIS) orders on NFO, hedge legs first, and the executed prices are
booked with Dhan's real charges; no slippage model applies. The dashboard
switch only flips `paper_trade`. A rejected order aborts the entry, marks the trade unpriced
and shows a red banner on the dashboard.

**Broker-side safety net (real trades).** With `safety_net: true` (default)
each real leg is sent as a Dhan super order: a MARKET entry with a target
leg and a stop-loss leg held at the broker as a pair, so if one fills the
other is cancelled. The levels are in option premium: the leg's price at the
strategy's spot stop and spot target is estimated with the config `delta`
(calls move with spot, puts against it, hedge legs get their adverse side
worked out from the leg itself), then each is pushed `safety_buffer_points`
(5) further away. An estimated stop 35 below the buy price is placed 40
below. Because the program's own tick exit sits inside the buffer it fires
first in normal operation and cancels the broker legs before sending its
market exit. If the broker leg has already filled, say on a gap or while
this machine was down, the program books that fill and sends nothing, so it
can never open a reverse position. After a half-book the remaining legs are
modified to the remaining quantity, the stop moved to the fill and the
target to target 2. If a super order is rejected the leg falls back to a
plain MARKET order and the dashboard shows a "SAFETY NET MISSING" banner.
The option panel lists each leg's broker stop and target.

Live order placement, super orders included, has been exercised only
against a fake broker in the tests. The super-order modify call passes leg
order types that Dhan's API has not confirmed here. Run the first live
session on one lot, watch the Dhan order book, and check the target and
stop-loss legs appear with the expected prices and that a normal program
exit cancels them.

## Option expression (live modes)

The cheat sheet names an option structure for every picture. The engine's
plan stays in spot points (entry, stop, targets decide *when* to enter and
exit); `vwap_options.py` turns it into legs and prices them with real Dhan
quotes. Nothing is estimated in live or paper mode.

| Picture | SELL signal | BUY signal | Sheet's alternative |
|---|---|---|---|
| 2 first pullback | `long_put` (buy ATM put) | `long_call` (buy ATM call) | `bear_put_spread` / `bull_call_spread` |
| 3 VWAP reclaim | `bear_call_spread` (sell ATM call, buy OTM call) | `bull_put_spread` (sell ATM put, buy OTM put) | `short_call` / `short_put` |
| 4 failed breakout | `long_put` | `long_call` | `bear_put_spread` / `bull_call_spread` |
| 5 flat VWAP | `bear_call_spread` | `bull_put_spread` | `short_call` / `short_put` |

Change any cell under `option_structures` in the config. Strikes come from
Dhan's ATM selection at the moment of the signal; the OTM leg of a spread is
`spread_width_strikes` strikes away; expiry is `option_expiry_index` in
Dhan's expiry list (0 = nearest).

- **Alert line.** Each valid plan prints its legs, their LTPs, and the
  amount needed: the net premium for debit structures, or Dhan's margin
  (combined margin with hedge benefit; falls back to short-leg margin plus
  long-leg premium if the combined call fails).
- **Slippage.** `option_slippage_points` (0.5) is applied to every leg fill
  against you: a bought leg fills at LTP + 0.5 and is later sold at LTP - 0.5;
  a sold leg fills at LTP - 0.5 and is bought back at LTP + 0.5. The alert
  shows both the assumed fill and the quote, e.g. `@143.00 (ltp 142.50)`,
  and the amount needed uses the fill. Spot prices carry no slippage anywhere:
  the index is not traded, so fills, levels and tick exits are booked at the
  raw spot price and all slippage lives on the option legs.
- **Paper P&L.** Every exit, full or partial, re-quotes the legs and books
  `sum over legs of side * (exit fill - entry fill) * lot_size * lots`, net
  of Dhan's real charges (below). `cost_per_trade` is not used in live mode.
- **Charges.** Dhan's published schedule for NSE options, applied to every
  executed order, one per leg per side: Rs 20 brokerage; STT 0.15% of
  premium on sells (from 1 Apr 2026); NSE transaction charge Rs 3,553 per
  crore of premium each side (circular NSE/FA/73061, from 1 Mar 2026,
  includes the Re 0.01 IPFT); SEBI Rs 10 per crore; stamp duty 0.003% on
  buys; GST 18% on brokerage, exchange and SEBI. Entry orders are charged
  on the first exit, each exit order on its own exit, so a half-book pays
  two exit brokerages. The exit line and `trades.csv` show the total. Rates
  live under `charges:` in the config for when they change. Not modelled:
  the Rs 20 Dhan charges on an option that expires or is exercised, since
  every position is closed intraday. The lot size is read from Dhan's instrument
  master. Exit prices are the LTPs at the moment the engine detects the exit,
  about one second after the candle closes, not the price at the instant spot
  touched the level.
- **Unpriced trades.** Entries replayed on a mid-day restart cannot be
  quoted in the past, and a quote failure never stops the loop. Such trades
  are written with blank `rupees` and `rupee_model` `unpriced (...)`, do not
  move the day P&L, and do not count as a loss for the daily gate.
- **Sizing** still follows the spec: `lots` comes from `risk_per_trade` and
  the spot-point risk. `delta` is no longer used for any live rupee figure.
- **Backtests** have no option data, so they keep the fixed-delta estimate
  and say so in the summary (`rupee model: delta estimate`). The estimate
  still charges option slippage: `option_slippage_points` on entry and again
  on exit, for each leg of the structure the picture would deploy (one leg
  for pictures 2 and 4, two for the spreads of pictures 3 and 5), per unit,
  per lot exited.

Alert and exit lines look like:

```text
11:25 SELL First pullback (picture 2) | entry 25640.00 | stop 25675.00 | target 25570.00 | risk 35.00 | lots 1 | naked put buy: BUY NIFTY 09 DEC 25650 PUT @143.00 (ltp 142.50) | amount 9295.00 (premium)
11:25 SELL VWAP reclaim (picture 3) | ... | bear call spread: SELL NIFTY 09 DEC 25650 CALL @149.50 (ltp 150.00), BUY NIFTY 09 DEC 25750 CALL @60.50 (ltp 60.00) | net credit 89.00/unit | amount 48500.00 (margin)
12:05 EXIT SELL target 1 | 1 lot at 25570.00 | 68.00 pts | NIFTY 09 DEC 25650 PUT 143.00 -> 180.50 | charges 73.92 | 2364 rupees | day 2364
```

## Setup

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt pytest
```

Dhan credentials are read from `DHAN_CLIENT_CODE` and `DHAN_TOKEN_ID`, from
the environment or from a `.env` file next to `vwap_main.py` (environment
wins). There is no fallback in the code; a missing or rejected token puts
the dashboard in view-only mode. Behind the corporate proxy, Python 3.13+'s
extra-strict certificate flag rejects the proxy's root certificate; the
program clears that one flag on the HTTPS contexts the Dhan SDK uses, with
certificate verification otherwise unchanged. A `combined_ca_bundle.pem`
next to `vwap_main.py` is used as the CA bundle if present. Only live modes need them. The token
expires daily; regenerate it in Dhan and restart. Telegram delivery is currently commented out in `send_alert`
(`vwap_helper.py`); alerts print to the console.

## Running the tests

```bash
.venv/bin/python -m pytest tests -q
```

- `tests/test_spec.py`: the nine tests required by spec section 9.
- `tests/test_changes.py`: intraday force-close, IST clock, futures contract
  resolution, paper-mode exit reporting, replay-marked alerts, Telegram off,
  pullback pivot indexing.
- `tests/test_manual_sr.py`: manual support / resistance lists.
- `tests/test_options.py`: structure per picture, Dhan-priced entries and
  exits, amount needed, unpriced replay trades, backtest delta model.
- `tests/test_tick_exits.py`: tick exits at the LTP for stop, target 1,
  half-book and target 2; no candle-close exits in tick mode; square off
  kept; no re-entry on the exit candle; replay fallback; candle mode intact.
- `tests/test_dashboard.py`: paper/live switch and confirmation, status
  mapping, snapshot contents, HTTP endpoints, no order code in the module.
- `tests/test_real_orders.py`: the paper-or-real branch, order helpers
  against a fake broker, positions keeping their mode, rejected orders, every
  exit path placing a closing order.
- `tests/test_trailing.py`: trailing start, distance and step, mirror for
  sells, target priority, half-book interplay, candle-mode ordering, broker
  trailing jump and stop-leg re-pointing.
- `tests/test_activity.py`: per-day activity JSON, log restoration, replay
  de-duplication, journal-backed trades across a restart, endpoint.
- `tests/test_journal.py`: journal persistence and reload, day summaries,
  duplicate protection, day and trade notes, endpoints, engine wiring.
- `tests/test_hybrid.py`: one lot exits at target 1 without trailing; 2+
  lots half-book, stop to fill, remainder trails with target 2 ignored;
  candle mode; broker legs re-armed as trailing after the half-book.
- `tests/test_safety_net.py`: buffered level estimation for long, short and
  hedge legs, super order per leg, fallback to plain orders, cancel-then-exit,
  booking a broker-fired leg without sending an exit, re-arming after a
  half-book.
- `tests/test_live_loop.py`: drives the live loop against a fake Dhan client
  and a fake clock (late-published candles, mid-day restart, feed outage
  before square-off, paper mode).

## Several indices (NIFTY and BANKNIFTY)

`instruments:` in the config lists the indices to run. Each one gets its own
`VwapEngine` fed its own spot and futures candles, its own option pricer
(ATM/OTM strikes of that index), its own futures contract and its own lot size,
read from Dhan's instrument master at the start of every day. Everything that is
shared sits in one `DayGovernor`:

- **One position at a time.** While any index is in a trade, the other engines
  do not even plan; their detectors are skipped until the position closes.
- **Shared day limits.** `max_trades_per_day`, `max_losses_per_day` and
  `max_daily_loss` count every index together. Two trades a day means two in
  total, whichever indices they are on.
- **Strongest entry wins.** Valid plans are not entered inside the engine any
  more; they are parked and, once every index's candle for that time has been
  processed, the governor ranks them by reward-to-risk, then zone
  confirmations (level plus VWAP beats a lone level), then the tighter stop. The
  winner is entered and the others are logged as rejected with
  `yielded to BANKNIFTY (R:R 2.20 vs 3.00)`. If one index's candle has not been
  published yet, the others' are held for up to `candle_sync_wait_seconds` so
  the comparison still happens.

**Point thresholds scale.** `slope_min`, `zone_merge`, `touch_tolerance`,
`stop_buffer`, `hard_stop_extra`, `max_stop`, `impulse_min` and the three
`trail_*_points` are NIFTY-sized. For another index set `point_scale` (BANKNIFTY
at about 64,000 against NIFTY's 25,800 is 2.5) and every one of them is
multiplied, unless you override the key itself under that instrument. Rupee
settings (`risk_per_trade`, the loss caps) and premium settings
(`option_slippage_points`) are not scaled. The top-level `manual_supports` and
`manual_resistances` are prices of `symbol` (NIFTY) and apply to it only; give
another index its own lists under its `instruments` entry. The per-instrument config is a live
view over the base config, so the dashboard's exit-strategy toggle applies to all
indices at once.

Every row in `signals.csv`, `trades.csv`, the journal and the activity file now
carries a `symbol` column. Alert lines name the index. The dashboard grows a tab
strip when more than one index runs: the chart, setups, position and option
panels show the selected index (it follows the one in a trade unless you pick
another), while Today's trades and the day P&L cover all of them.

BANKNIFTY notes: NSE lists only monthly expiries, so `option_expiry_index: 0`
picks the current month; the lot size (30 at the time of writing) is taken from
the instrument master each morning, the config value is only a fallback.
SENSEX is not wired yet: it trades on BSE (futures `BSE`, options `BFO`) and
needs the exchange carried through the data, order and charge code.

## Configuration

Every threshold lives in `vwap_config.yaml` (defaults in `DEFAULT_CONFIG`
in `vwap_helper.py`). Nothing is hard-coded in the detectors. Keys beyond
the spec:

| Key | Meaning |
|---|---|
| `pullback_lookback` | Candles searched for the picture 2 pivot (spec says 12). |
| `trade_mode` | `paper` (default), `live` or `alert`. The dashboard switch changes paper/live at runtime. |
| `dashboard`, `dashboard_port` | Serve the local dashboard (default on, port 8787). |
| `login_retry_seconds` | Retry interval for a failed Dhan login while the dashboard stays up (300). |
| `option_structures`, `option_expiry_index`, `spread_width_strikes`, `option_slippage_points` | Option legs per picture, expiry choice, spread width and per-leg fill slippage. See "Option expression". |
| `charges` | Live/paper charge schedule (brokerage per order, STT, exchange, SEBI, stamp, GST). Defaults are Dhan's published rates. |
| `safety_net`, `safety_buffer_points` | Real trades: super order per leg with broker-side target and stop-loss at delta-estimated premiums pushed out by the buffer. See "Dashboard". |
| `exit_strategy`, `trail_start_points`, `trail_distance_points`, `trail_step_points` | `hybrid` (1 lot: target 1; 2+ lots: half at target 1 then trail), `trail` (trailing stop only) or `fixed` (spec stop and targets); trailing parameters in spot points. See "Exits". |
| `exit_mode`, `tick_poll_seconds` | `tick` (live default: exit on spot LTP the moment stop/target trades, polled every 2 s) or `candle` (spec's close-based checks; backtests). See "Exits". |
| `force_close_grace_minutes` | Live: minutes after `square_off_at` at which an open position is force-closed if the square-off candle has not arrived. |
| `poll_seconds` | Live: continuous polling interval (default 3 s). |
| `boundary_offset_seconds` | Live: a poll is always placed this long after each candle close, and never inside that window (default 1 s). |
| `manual_supports`, `manual_resistances` | Extra support and resistance prices you supply by hand, as two YAML lists. Merged into the level pool in every `levels_mode`, so they act as zones, stop anchors and targets exactly like the previous-day and opening-range levels. The pool is undirected: a support that price has fallen through is used as resistance, and vice versa. Applied to every day of a backtest. |
| `instruments` | `{SYMBOL: {overrides}}` to run several indices at once (default `NIFTY` and `BANKNIFTY`). Each gets its own engine; an override may be any key or `point_scale`. See "Several indices". |
| `candle_sync_wait_seconds` | Several indices: how long (10 s) to hold one index's newly closed candle when another index's candle for the same time has not been published yet, so same-candle setups are ranked together. |
| `levels_file`, `output_dir`, `symbol`, `timeframe` | Paths and instrument (`symbol` is used when `instruments` is empty). |

## Input files (backtest)

Two CSVs with identical timestamps, naive IST, candle labelled by start time:

```text
timestamp,open,high,low,close,volume
2026-12-03 09:15:00,25745.10,25812.40,25738.00,25790.25,0
```

Spot volume is never used. Timestamps missing from either file are dropped
and the count is logged. Multiple days per file are fine; state resets per
date.

Levels: `levels_mode: auto` uses the previous day's spot high, low and close
plus today's opening-range high and low once the range is complete. The
first day of a backtest file has no previous day, so it only has the
opening-range levels. `levels_mode: manual` (or `--levels`) reads
`date,price` rows and uses only that date's rows. In both modes the
`manual_supports` and `manual_resistances` lists from the config are added
on top.

## Exits: tick mode (live) and candle mode (backtest)

`exit_mode: tick` is the live default. Entries are still decided on closed
candles, but once a position is open the loop reads the NIFTY spot LTP every
`tick_poll_seconds` (2) and exits the instant a level trades:

- **Stop:** LTP at or beyond the plan's stop. Exit all at that LTP.
- **Target 1:** LTP at or beyond target 1. With 2+ lots and a target 2, half
  exits and the stop moves to the fill; otherwise all exits.
- **Target 2:** LTP at or beyond target 2 after a half-book. Exit the rest.

The exit is booked at the triggering LTP with no slippage adjustment, and the
option legs are quoted at that same moment, so paper P&L reflects the real
quote when the level traded. There is no stop-on-close, bias stop, time stop
or hard stop in tick mode; the only non-tick exits are the 15:15 square off
and the force close (every trade is intraday). A candle during which a tick
exit happened never starts a new trade.

**Three exit strategies** (`exit_strategy`, selector on the dashboard,
stamped on each position at entry so an open trade keeps the strategy it
started with):

- **`hybrid`** (default): 1 lot exits in full at target 1 with no trailing.
  With 2 or more lots, half exits at target 1, the stop moves to the fill,
  and the rest trails from the target-1 price with the parameters below and
  no target 2. Nothing trails before target 1. On real trades the broker
  legs start in the fixed shape and after the half-book are re-armed for the
  remaining quantity: stop at the fill level, target parked far away, Dhan's
  trailing jump on.
- **`trail`**: ride the trend. There are no target exits. Once the
  trade is `trail_start_points` (20) in profit the stop follows the best
  price seen at `trail_distance_points` (20) behind it, moving only when it
  would improve by `trail_step_points` (5) and never loosening. Exits are
  `trailing stop`, or `stop` before trailing began, or the square off. In
  tick mode the stop is updated on every spot tick before the exit check. In
  candle mode and on replay it is updated only after a candle produced no
  exit, from that candle's favourable extreme, because within one candle the
  order of the extreme and the adverse move is unknown and the spec says the
  stop wins. For real trades the broker's stop-loss leg is re-pointed on
  every program move and carries Dhan's trailing jump of
  `delta * trail_step_points` premium points; the broker target leg is
  parked far away so it cannot cap the move.
- **`fixed`**: the spec's rules. Fixed stop, target 1, half-book with the
  stop to the fill, target 2, and in candle mode the time stop. No
  trailing. The broker legs carry the estimated target and stop.

The 2 to 1 reward check at entry applies to both; it decides whether to take
the trade, not how to leave it. Every trade records its `exit_strategy` in
`trades.csv` and the summary reports results per strategy. To forward test
both on the same day, run two paper instances with separate configs,
`output_dir` and `dashboard_port`, or flip the dashboard toggle between
trades. The dashboard marks a trailing stop with the best price seen.

`exit_mode: candle` is the spec's close-based management (section 5). CSV
backtests always use it because stored candles carry no ticks. A mid-day
restart replays today's candles without ticks, so replayed positions are
managed from each candle's high and low at the level, until the loop is live.

## Session timing and the intraday guarantee

- No new entries before `no_trade_before` (09:45) or after
  `no_new_trade_after` (14:45), by candle start time.
- **Square off:** the position is exited on the candle that *closes* at or
  after `square_off_at`. With 15:15 and 5-minute candles that is the 15:10
  candle, so the exit happens at 15:15 wall-clock. (The spec's wording,
  "candle start time >= square_off_at", would exit on the 15:15 candle,
  which closes at 15:20. The stricter reading was chosen.)
- **Force close:** if a day ends with a position still open (missing
  candles, feed outage, early close), the engine closes it at the last
  known spot close with exit reason `session end`. In live mode this
  happens `force_close_grace_minutes` after `square_off_at`, and again at
  market close as a last resort. In backtests it happens when the next day
  starts. Nothing is ever carried overnight.
- All live clock reads are IST (`now_ist`), regardless of the machine's
  timezone, matching the naive-IST candle data.

## Live loop details

- **Futures contract.** The symbol is resolved daily from Dhan's instrument
  master as the nearest unexpired NIFTY index future, not from the calendar
  month. After the monthly expiry (last Tuesday) the next month's contract is
  used. The chosen symbol is logged at day start.
- **Candle pick-up.** The loop polls Dhan continuously every `poll_seconds`
  (default 3) and acts only on candles that have closed. One poll is always
  placed `boundary_offset_seconds` (default 1) after each candle close and no
  poll is allowed inside the window between the close and that offset, so a
  decision is normally taken about one second after the close, on a bar Dhan
  has finalised. If Dhan publishes late, the next regular poll picks it up.
- **Restart mid-day.** All of today's closed candles are replayed so engine
  state (position, counters, cross memory) is rebuilt. Alerts generated from
  historical candles are prefixed `[REPLAY]` so they are not mistaken for
  fresh plans.
- **Always on.** The process does not exit by itself. After the 15:30 close
  it runs the end-of-session once, then keeps the dashboard and journal
  available and waits for the next weekday 09:15; the header shows the next
  session. If the Dhan login fails (expired token, network) the dashboard
  still comes up in view-only mode with the journal, the header says so, and
  the login is retried every `login_retry_seconds` (300). Ctrl-C stops it.

## Output columns

### signals.csv (one row per signal, valid or not)

| Column | Meaning |
|---|---|
| `timestamp` | Start time of the candle that produced the signal. |
| `picture` | 2 pullback, 3 reclaim, 4 failed breakout, 5 range edge. |
| `dir` | -1 sell, +1 buy. |
| `bias` | SELL, BUY, FLAT or NONE at that candle. |
| `entry` | Spot close used as the planned entry. |
| `stop`, `target1`, `target2` | Planned levels in spot points (blank if rejected before they were computed). |
| `risk`, `reward` | Points from entry to stop and to target 1. |
| `lots` | Planned lots. |
| `valid` | True if the plan passed all checks and was entered. |
| `reject_reason` | `entry beyond stop`, `stop too wide`, `no target`, `below 2 to 1`, `size below one lot`, or blank. |
| `zone_low`, `zone_high`, `confirmations` | The zone that triggered; 2 means level and VWAP merged. |

### trades.csv (one row per completed trade)

Both CSVs start with a `symbol` column (the index the row belongs to).

| Column | Meaning |
|---|---|
| `date`, `entry_time`, `exit_time` | Trade date, candle start time of entry, and time of the final exit (to the second for tick exits). |
| `picture`, `dir` | As above. |
| `fill` | Spot close of the entry candle. |
| `exit_fill` | Spot price of the final exit: the triggering LTP for tick exits, else the level or the close. |
| `stop` | Stop at the time of the final exit (moved to the fill after a half-book). |
| `target1` | Planned first target. |
| `lots` | Total lots traded. |
| `points` | Lot-weighted average points per lot, positive is profit. |
| `rupees` | Live/paper: option-leg P&L from Dhan quotes net of the Dhan charge schedule; blank if unpriced. Backtest: `points * delta * lot_size * lots - 2 * legs * option_slippage_points * lot_size * lots - cost_per_trade * lots`. |
| `charges` | Total charges booked on the trade: Dhan schedule in live/paper, `cost_per_trade * lots` in backtests. |
| `exit_reason` | `hard stop`, `stop`, `trailing stop`, `bias stop`, `target 1`, `target 1 (half) / target 2`, `time stop`, `square off`, `session end`. Partial exits are joined with ` / `. |
| `structure` | Option structure deployed (`long_put`, `bear_call_spread`, ...); blank in backtests. |
| `legs` | Per leg: side, symbol, entry LTP and exit LTP(s), e.g. `BUY NIFTY 09 DEC 25650 PUT 142.50 -> 181.00`. |
| `amount` | Amount needed at entry: premium paid or Dhan margin. |
| `rupee_model` | `option`, `delta estimate` (backtest) or `unpriced (reason)`. |
| `execution` | `paper`, `live` or `backtest`. |

### summary.txt

Trade count, win rate, average win and loss, total rupees, maximum
drawdown of the cumulative equity curve, results per picture, results per
exit reason, and rejected signals by reason. Unpriced trades are counted and
excluded from the rupee figures; the rupee model in use is named.

### Alert lines (live)

See "Option expression" above. The exit form appears only in paper mode.

## Ambiguity choices (spec section 10: stricter reading, fewer trades)

- **Bias** compares each of the last `slope_lookback` futures closes with
  the VWAP *as of that candle*, not the current VWAP.
- **Equal close and VWAP** is not counted as a cross; the previous sign is
  carried forward.
- **Picture 2 zone selection** requires the whole zone to lie on the
  pullback side of the pivot close. A merged zone straddling the pivot is
  skipped.
- **Picture 4 "back in"** looks at candles strictly after the break candle.
  It fires at most once per direction per day even if the plan is rejected.
- **Picture 5 target override** is rejected with `no target` if VWAP is not
  beyond the entry in the trade direction, instead of producing a positive
  "reward" from a target behind the entry.
- **Insufficient history** makes a detector return no signal. Slope is 0
  until `slope_lookback + 1` candles exist, as the pseudocode says, which
  can produce an early FLAT bias when crosses are already 3 or more.
- **Daily loss gate** uses realised P&L only, as the spec defines `day.pnl`.
- **Hard stop** fills at the hard-stop level even if the candle gapped
  through it, as the spec states.
- **Square off** uses candle close time, see above.

## Layout

The spec suggested one file per module. The code is kept in four files:
`vwap_helper.py` (config, indicators, zones, detectors, planner, engine,
outputs, Dhan helpers including real order placement, in that order),
`vwap_options.py` (option structures, real-quote pricing, charges, booking of
real fills), `vwap_dashboard.py` (dashboard page, state and the paper/live
switch; no order code) and `vwap_main.py` (CLI, the paper-or-real branch in
`TradePricer`, live loop, backtest). Dependencies beyond pandas and the standard library:
PyYAML for the config, and Dhan_Tradehull for live data only.

## Not built, by design

Automatic parameter optimisation, option price
modelling, spot slippage, limit or stop orders (live mode uses MARKET only). Live modes use real option quotes with per-leg
option slippage; backtests score trades in raw spot points and convert to
rupees with a fixed delta (the spec's `slippage_points` was dropped, since the
index is not traded and option slippage now models the real cost).
