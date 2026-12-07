# VWAP intraday strategy for NIFTY: build spec

This file is a brief for a coding agent. It describes a rule-based intraday strategy for the NIFTY 50 index and asks you to implement it as a backtester first, with an alert mode second. Read the whole file before writing code.

## 1. Goal and scope

The owner trades NIFTY intraday by hand using a written rulebook. He wants the rulebook turned into a program so he can find out whether the rules make money on past data, and later get live alerts.

Build, in this order:

1. **Backtester.** Runs the rules over historical 5-minute candles and reports every signal and trade.
2. **Alert mode.** The same decision engine, fed one candle at a time, printing a message when a valid trade plan appears.

Out of scope. Do not build these:

- Any broker connection, order placement, or handling of logins, API keys, or tokens.
- Any optimisation that searches parameters automatically. Parameters live in one config and are changed by hand.

The same engine code must serve both modes. The backtester should simply feed stored candles into the engine one at a time, so there is no way for it to see the future.

## 2. Background the code depends on

- **Two instruments.** NIFTY 50 spot (an index, no real traded volume) and the current-month NIFTY futures contract. VWAP is computed on futures because it has real volume. Support and resistance levels, entries, stops, and targets are all in spot prices.
- **Basis.** Futures trade above or below spot by a varying amount. Futures VWAP is converted to spot terms by subtracting the basis.
- **Session.** 09:15 to 15:30 India time. All timestamps are IST. A 5-minute candle is labelled by its start time (the 09:15 candle covers 09:15:00 to 09:19:59).
- **Direction variable.** `dir = -1` means a bearish trade (sell), `dir = +1` means a bullish trade (buy). Every rule is written once and mirrored.
- **Zone.** A price band where a trade may be taken: a support or resistance level, the VWAP in spot terms, or both merged when close together.
- **Trade expression.** The live trader uses options, but the backtest scores trades in spot points and converts to rupees with a fixed delta. Do not model option prices.

## 3. Inputs

### 3.1 Candle data

Two CSV files, one for spot and one for futures, with identical timestamps:

```text
timestamp,open,high,low,close,volume
2026-12-03 09:15:00,25745.10,25812.40,25738.00,25790.25,0
```

- Spot volume may be zero or meaningless. Never use it.
- Drop any timestamp that is missing from either file, and log how many were dropped.
- Multiple days in one file. Reset all session state at each new date.

### 3.2 Levels

Support two modes, chosen in config:

- **manual:** a CSV of `date,price` rows supplied by the user. Use only that date's rows.
- **auto:** previous trading day's spot high, low, and close, plus today's opening-range high and low once the opening range is complete.

## 4. Configuration

Put these in one config object or file. Values are starting defaults, not tuned.

```text
candle_minutes        = 5
no_trade_before       = 09:45
no_new_trade_after    = 14:45
square_off_at         = 15:15
opening_range_start   = 09:15
opening_range_end     = 09:30      # exclusive: candles 09:15, 09:20, 09:25
slope_lookback        = 6          # candles
slope_min             = 5.0        # points
flat_min_crosses      = 3
zone_merge            = 20.0       # points
touch_tolerance       = 10.0       # points
stop_buffer           = 10.0       # points
hard_stop_extra       = 15.0       # points
max_stop              = 50.0       # points
min_reward_risk       = 2.0
impulse_min           = 60.0       # points
impulse_max_bars      = 6
pullback_min_bars     = 3
reclaim_body_factor   = 0.8        # cross candle body >= factor * avg_range
reclaim_retest_bars   = 6
time_stop_bars        = 4
time_stop_progress    = 0.5        # fraction of risk that must be gained
avg_range_lookback    = 10         # candles
basis_lookback        = 5          # candles
risk_per_trade        = 2000       # rupees
max_daily_loss        = 4000       # rupees
max_losses_per_day    = 2
max_trades_per_day    = 3
lot_size              = 65
delta                 = 0.5
slippage_points       = 2.0        # applied against the trade on entry and exit
cost_per_trade        = 100        # rupees, round trip, per lot
levels_mode           = "auto"     # or "manual"
```

## 5. Decision engine pseudocode

```text
ON DAY START
  levels      = load levels for this date (see 3.2)
  day         = { losses: 0, trades: 0, pnl: 0, position: none, cross: none }
  spot, fut   = empty candle lists

ON EVERY 5-MIN CANDLE CLOSE (spot_candle, fut_candle)
  append candles
  ind = UPDATE_INDICATORS()

  if day.position exists:
      MANAGE_POSITION(ind)
      return                                  # no new entry on an exit candle

  if candle start time < no_trade_before: return
  if candle start time > no_new_trade_after: return
  if day.losses >= max_losses_per_day: return
  if day.trades >= max_trades_per_day: return
  if day.pnl <= -max_daily_loss: return

  bias  = COMPUTE_BIAS(ind)                   # SELL, BUY, FLAT, or NONE
  zones = BUILD_ZONES(ind, levels)

  signal = first non-empty of, in this order:
      DETECT_PULLBACK(bias, zones, ind)           # picture 2
      DETECT_FAILED_BREAKOUT(zones, ind)          # picture 4
      DETECT_RECLAIM(zones, ind)                  # picture 3
      DETECT_RANGE_EDGE(bias, ind)                # picture 5

  if signal is empty: return
  plan = PLAN_TRADE(signal, levels, ind)
  LOG_SIGNAL(signal, plan)                    # log rejected plans with the reason
  if plan.valid: ENTER(plan)

UPDATE_INDICATORS
  typical    = (fut.high + fut.low + fut.close) / 3
  fut_vwap   = cumulative sum(typical * fut.volume) / cumulative sum(fut.volume)
               since 09:15 today
  basis      = median(fut.close - spot.close) over last basis_lookback candles
  vwap_spot  = fut_vwap - basis
  slope      = fut_vwap now - fut_vwap slope_lookback candles ago
               (undefined, treated as 0, until enough candles exist)
  crosses    = number of times sign(fut.close - fut_vwap) changed
               between consecutive candles since no_trade_before
  avg_range  = mean(spot.high - spot.low) over last avg_range_lookback candles
  or_high, or_low = max high and min low of spot candles in the opening range
  return all of the above

COMPUTE_BIAS
  if crosses >= flat_min_crosses and |slope| < slope_min:              return FLAT
  if slope <= -slope_min and last slope_lookback fut closes < fut_vwap: return SELL
  if slope >=  slope_min and last slope_lookback fut closes > fut_vwap: return BUY
  return NONE

BUILD_ZONES
  zones = one zone per level: { low: level, high: level, confirmations: 1 }
  v     = { low: vwap_spot, high: vwap_spot, confirmations: 1, is_vwap: true }
  nearest = level zone closest to vwap_spot
  if |nearest.level - vwap_spot| <= zone_merge:
      replace nearest with { low: min(level, vwap_spot),
                             high: max(level, vwap_spot),
                             confirmations: 2, is_vwap: true }
  else:
      add v
  return zones

IS_TRIGGER(candle, zone, dir)
  mid = (candle.high + candle.low) / 2
  if dir == -1:
      touched  = candle.high >= zone.low - touch_tolerance
      rejected = candle.close < candle.open
                 and candle.close < mid
                 and candle.close < zone.low
  if dir == +1:
      touched  = candle.low <= zone.high + touch_tolerance
      rejected = candle.close > candle.open
                 and candle.close > mid
                 and candle.close > zone.high
  return touched and rejected

DETECT_PULLBACK(bias, zones, ind)             # picture 2: first pullback
  if bias not in (SELL, BUY): return empty
  dir = -1 if bias == SELL else +1
  # Find the pullback: the run of most recent candles, ending at the previous
  # candle, during which price moved against dir. Its start is the most extreme
  # close in direction dir within the last 12 candles.
  pivot    = index of lowest close (dir -1) or highest close (dir +1)
             in the last 12 spot candles, excluding the current candle
  pullback = candles after pivot up to and including the current candle
  if count(pullback) < pullback_min_bars: return empty
  # The impulse is the move that ended at the pivot.
  impulse  = the impulse_max_bars candles ending at pivot
  move     = |close at pivot - open of first impulse candle|, in direction dir
  if move < impulse_min: return empty
  if mean range(pullback) >= mean range(impulse): return empty      # too fast
  zone = nearest zone lying on the pullback side of the pivot close
         (above it for dir -1, below it for dir +1)
  if zone is empty: return empty
  if IS_TRIGGER(current spot candle, zone, dir):
      swing = max high of pullback (dir -1) or min low of pullback (dir +1)
      return { picture: 2, dir, zone, swing }
  return empty

DETECT_FAILED_BREAKOUT(zones, ind)            # picture 4
  if opening range not complete: return empty
  vz = the zone with is_vwap true
  # sell version
  broke_up  = any spot candle after the opening range had high > or_high
  back_in   = a later spot candle closed < or_high
  crossed   = current fut close < fut_vwap and previous fut close >= fut_vwap
  if broke_up and back_in and crossed:
      swing = max high of the last 3 spot candles
      return { picture: 4, dir: -1, zone: vz, swing }
  # buy version: mirror with or_low, close > or_low, cross up, min low of last 3
  return empty
  # Fire at most once per direction per day.

DETECT_RECLAIM(zones, ind)                    # picture 3
  vz = the zone with is_vwap true
  # Step 1: remember a strong close across VWAP.
  body = |fut.close - fut.open| of current candle
  if previous fut close <= fut_vwap and current fut close > fut_vwap
     and body >= reclaim_body_factor * avg_range
     and last confirmed swing low > the swing low before it:
        day.cross = { dir: +1, bar: current index }
        return empty                           # never enter on the cross candle
  mirror for a cross down with lower swing highs -> dir -1
  # Step 2: the retest.
  if day.cross exists:
      if bars since day.cross.bar > reclaim_retest_bars: day.cross = none
      else if IS_TRIGGER(current spot candle, vz, day.cross.dir):
          swing = min low (dir +1) or max high (dir -1) of candles since the cross
          signal = { picture: 3, dir: day.cross.dir, zone: vz, swing }
          day.cross = none
          return signal
  return empty

DETECT_RANGE_EDGE(bias, ind)                  # picture 5: flat VWAP day
  if bias != FLAT: return empty
  range_high, range_low = max high and min low of spot candles since
                          no_trade_before, excluding the current candle
  c = current spot candle
  if c.high >= range_high - touch_tolerance and c.close < c.open:
      return { picture: 5, dir: -1,
               zone: { low: range_high, high: range_high, confirmations: 1 },
               swing: max(range_high, c.high),
               target_override: vwap_spot, half_size: true }
  if c.low <= range_low + touch_tolerance and c.close > c.open:
      mirror -> dir +1
  return empty

PLAN_TRADE(signal, levels, ind)
  dir   = signal.dir
  entry = current spot close
  if dir == -1: stop = max(signal.swing, signal.zone.high) + stop_buffer
  if dir == +1: stop = min(signal.swing, signal.zone.low)  - stop_buffer
  risk  = |entry - stop|
  if risk <= 0:            return invalid("entry beyond stop")
  if risk > max_stop:      return invalid("stop too wide")

  if signal.target_override exists:
      target1 = signal.target_override
  else:
      target1 = nearest level strictly beyond entry in direction dir
                (below entry for dir -1, above for dir +1)
  if target1 is empty:     return invalid("no target")
  reward = |target1 - entry|
  if reward < min_reward_risk * risk: return invalid("below 2 to 1")
  # Equivalent check: for dir -1, entry >= (2*stop + target1) / 3;
  #                   for dir +1, entry <= (2*stop + target1) / 3.

  target2 = next level beyond target1 in direction dir, or none
  size_factor = 0.5 if signal.half_size or signal.zone.confirmations == 1 else 1.0
  rupee_risk_per_lot = risk * delta * lot_size
  lots = floor(risk_per_trade * size_factor / rupee_risk_per_lot)
  if lots < 1:             return invalid("size below one lot")

  hard_stop = stop + hard_stop_extra (dir -1) or stop - hard_stop_extra (dir +1)
  return { valid: true, picture: signal.picture, dir, entry, stop, hard_stop,
           target1, target2, lots, risk }

ENTER(plan)
  fill = plan.entry adjusted against the trade by slippage_points
  day.position = plan + { fill, entry_bar: current index,
                          half_booked: false, lots_open: plan.lots }
  day.trades += 1
  in alert mode: print the plan

MANAGE_POSITION(ind)                          # all checks use spot prices
  p = day.position;  c = current spot candle
  Check in this exact order and act on the first that is true:
  1. Hard stop:  c.high >= p.hard_stop (dir -1) or c.low <= p.hard_stop (dir +1)
                 -> EXIT all at p.hard_stop, reason "hard stop"
  2. Stop:       c.close > p.stop (dir -1) or c.close < p.stop (dir +1)
                 -> EXIT all at c.close, reason "stop"
  3. Bias stop:  fut closed across fut_vwap against p.dir on this candle
                 -> EXIT all at c.close, reason "bias stop"
  4. Target 1:   not p.half_booked and c.low <= p.target1 (dir -1)
                 or c.high >= p.target1 (dir +1)
                 -> if p.lots_open >= 2 and p.target2 exists:
                        close floor(lots/2) lots at p.target1,
                        p.stop = p.fill, p.hard_stop moves by the same amount,
                        p.half_booked = true
                    else: EXIT all at p.target1, reason "target 1"
  5. Target 2:   p.half_booked and price reached p.target2
                 -> EXIT rest at p.target2, reason "target 2"
  6. Time stop:  bars since entry >= time_stop_bars
                 and favourable move from p.fill to c.close
                     < time_stop_progress * p.risk
                 and not p.half_booked
                 -> EXIT all at c.close, reason "time stop"
  7. Square off: candle start time >= square_off_at
                 -> EXIT all at c.close, reason "square off"

EXIT(lots, price, reason)
  exit_fill   = price adjusted against the trade by slippage_points
  points      = (exit_fill - p.fill) * p.dir
  rupees      = points * delta * lot_size * lots - cost_per_trade * lots
  day.pnl    += rupees
  when the whole position is closed:
      if total rupees for the trade < 0: day.losses += 1
      LOG_TRADE(...); day.position = none
```

## 6. Definitions and edge cases

- **Confirmed swing high.** A candle whose high is greater than the highs of the two candles before it and the two after it. It is only known two candles later; use the latest one that is already confirmed. Swing low is the mirror.
- **Same-candle conflicts.** If a candle could hit both the stop and a target, the ordering in `MANAGE_POSITION` decides, and the stop wins. This is deliberately pessimistic.
- **Entry candle.** Never manage a position on the same candle it was entered. Management starts on the next candle.
- **Insufficient history.** Any indicator that lacks enough candles returns "undefined", and any rule that needs it evaluates to false.
- **One position at a time.** No pyramiding, no reversing on the same candle.
- **Rounding.** Keep prices as floats. Round only when printing, to two decimals.

## 7. Outputs

Write these to an output folder:

- **signals.csv:** one row per signal, valid or not. Columns: timestamp, picture, dir, bias, entry, stop, target1, target2, risk, reward, lots, valid, reject_reason, zone_low, zone_high, confirmations.
- **trades.csv:** one row per completed trade. Columns: date, entry_time, exit_time, picture, dir, fill, exit_fill, stop, target1, lots, points, rupees, exit_reason.
- **summary.txt:** number of trades, win rate, average win and average loss in rupees, total rupees, maximum drawdown, results per picture, results per exit reason, count of rejected signals by reason.

In alert mode, print one line per valid plan, for example:

```text
11:25 SELL picture 2 | entry 25640 | stop 25675 | target 25570 | risk 35 | lots 1
```

## 8. Deliverables

- Python 3.11, using pandas and the standard library only.
- Suggested layout: `config.py`, `indicators.py`, `zones.py`, `detectors.py`, `planner.py`, `engine.py`, `backtest.py`, `alerts.py`, `tests/`.
- A command line entry point: `python backtest.py --spot spot.csv --fut fut.csv --levels levels.csv --out results/`.
- A short README covering how to run it and what each output column means.

## 9. Tests that must pass

Write unit tests for at least these cases:

1. **2 to 1 boundary, sell.** stop 25675, target 25570: entry 25640 is valid (risk 35, reward 70); entry 25639 is rejected with "below 2 to 1".
2. **Stop too wide.** entry 25600, stop 25655: rejected with "stop too wide".
3. **Sizing.** risk 35 points, delta 0.5, lot size 65 gives 1137.50 rupees per lot. With risk_per_trade 2000: 1 lot at full size, rejected at half size.
4. **Zone merge.** level 25661.45 and vwap_spot 25664 merge into one zone with confirmations 2. With vwap_spot 25700 they stay separate.
5. **Trigger, sell.** A candle with high 25655, open 25652, close 25640, low 25638 against a zone at 25661.45 is a trigger. The same candle with close 25650 is not.
6. **Bias.** Six futures closes below a VWAP that fell 8 points over six candles gives SELL. Three or more crosses with slope under 5 gives FLAT.
7. **No lookahead.** Running the engine on the first N candles of a day gives the same signals for those candles as running it on the full day.
8. **Daily limits.** After two losing trades, no further signals are acted on that day.
9. **Stop priority.** A candle whose range includes both the hard stop and target 1 exits at the hard stop.

## 10. Notes for the implementer

- Keep every threshold in the config. Do not hard-code numbers in the detectors.
- Prefer clear, readable code over clever vectorisation. The engine processes one candle at a time by design.
- If a rule in this spec is ambiguous, pick the stricter reading (fewer trades), note the choice in the README, and carry on.
- This is a research tool for testing a hypothesis. Do not add claims about profitability to the README or output.
