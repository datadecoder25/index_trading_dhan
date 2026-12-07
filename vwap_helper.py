"""
Helpers for the NIFTY VWAP intraday strategy.

Layout (top to bottom):
  config            load_config, to_time
  indicators        add_vwap, update_indicators, compute_bias, is_vwap_* helpers
  zones / trigger   build_zones, is_trigger
  swings            confirmed_swing_highs / lows
  detectors         detect_pullback (pic 2), detect_failed_breakout (pic 4),
                    detect_reclaim (pic 3), detect_range_edge (pic 5)
  planner           nearest_level_beyond, plan_trade
  engine            DayState, VwapEngine  (fed one closed candle at a time;
                    the same engine serves backtest and live alert mode)
  outputs           write_signals_csv, write_trades_csv, write_summary
  Dhan data         get_today_data, get_spot_data, get_fut_data,
                    get_prev_day_levels, option helpers (ATM/OTM symbols, LTPs)

Option expression and real-quote pricing live in vwap_options.py.

Direction convention: dir = -1 is a bearish (sell) trade, dir = +1 bullish (buy).
"""
import csv
import datetime
from collections import ChainMap
import math
import os

import pandas as pd
import yaml

from vwap_options import STRUCTURES, structure_for, picture_label


IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def now_ist():
    """Current wall-clock time in IST as a naive datetime (the engine and all candle data are naive IST)."""
    return datetime.datetime.now(IST).replace(tzinfo=None)


def last_closed_candle_start(now, candle_minutes):
    """Start time of the most recent candle that has fully closed at `now`.
    At 10:05:03 with 5-minute candles that is 10:00 (it closed at 10:04:59)."""
    now = pd.Timestamp(now)
    floored = now.floor(f"{int(candle_minutes)}min")
    return floored - pd.Timedelta(minutes=int(candle_minutes))


LOG_SINKS = []      # callables that also receive every log line (the dashboard registers one)


def log(msg):
    line = f"{now_ist().strftime('%H:%M:%S')}  {msg}"
    print(line)
    for sink in list(LOG_SINKS):
        try:
            sink(line)
        except Exception:
            pass


# =============================================================================
# Config
# =============================================================================

DEFAULT_CONFIG = {
    "symbol": "NIFTY",
    "instruments": {},              # {SYMBOL: {overrides}} to run several indices at once; empty = just `symbol`.
                                    # An override may be any key below, or point_scale: multiply every
                                    # point-based threshold (POINT_KEYS) by this factor. Day limits are shared.
    "timeframe": "5",
    "candle_minutes": 5,
    "poll_seconds": 3,              # live: poll Dhan this often; decisions are taken only on closed candles
    "boundary_offset_seconds": 1,   # live: one poll is always placed this long after each candle close
    "no_trade_before": "09:45",
    "no_new_trade_after": "14:45",
    "square_off_at": "15:15",
    "opening_range_start": "09:15",
    "opening_range_end": "09:30",
    "slope_lookback": 6,
    "slope_min": 5.0,
    "flat_min_crosses": 3,
    "avg_range_lookback": 10,
    "basis_lookback": 5,
    "zone_merge": 20.0,
    "touch_tolerance": 10.0,
    "stop_buffer": 10.0,
    "hard_stop_extra": 15.0,
    "max_stop": 50.0,
    "min_reward_risk": 2.0,
    "impulse_min": 60.0,
    "impulse_max_bars": 6,
    "pullback_min_bars": 3,
    "pullback_lookback": 12,
    "reclaim_body_factor": 0.8,
    "reclaim_retest_bars": 6,
    "time_stop_bars": 4,
    "time_stop_progress": 0.5,
    "risk_per_trade": 2000.0,
    "max_daily_loss": 4000.0,
    "max_losses_per_day": 2,
    "max_trades_per_day": 3,
    "lot_size": 65,
    "delta": 0.5,
    "cost_per_trade": 100.0,        # backtest only: live/paper use Dhan's real charge schedule
    "levels_mode": "auto",
    "levels_file": "levels.csv",
    "manual_supports": [],          # extra support prices, always merged into the level pool (any levels_mode)
    "manual_resistances": [],       # extra resistance prices, same treatment
    "output_dir": "results",
    "trade_mode": "paper",          # paper (default): simulated fills on real quotes; alert: plans only; live: real orders
    "dashboard": True,              # serve the local dashboard in live modes
    "login_retry_seconds": 300,     # live: retry a failed Dhan login this often; dashboard stays up meanwhile
    "dashboard_port": 8787,
    "force_close_grace_minutes": 1, # live: force-close an open position this long after square_off_at if the candle never arrived
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    # ---- option expression (live alert / paper; priced with real Dhan quotes) ----
    "option_expiry_index": 0,       # 0 = nearest expiry in Dhan's list
    "spread_width_strikes": 2,      # OTM strikes between the two legs of a spread
    "option_structures": {},        # per-picture overrides, see vwap_options.DEFAULT_STRUCTURES
    "option_slippage_points": 0.5,  # per option unit, against the trade on every entry and exit fill
    "charges": {},                  # overrides for vwap_options.DHAN_CHARGES (live/paper charge schedule)
    "safety_net": True,             # live: each real leg is a Dhan super order with broker-side target + stop-loss
    "safety_buffer_points": 5.0,    # premium points beyond the delta-estimated levels, so the program exits first
    # ---- exit strategy ----
    "exit_strategy": "hybrid",      # hybrid: 1 lot -> exit all at target 1; 2+ lots -> half at target 1, stop to
                                    #         the fill, the rest trails (no target 2). No trailing before target 1.
                                    # trail: ride the trend, trailing stop is the only exit (no targets)
                                    # fixed: spec rules, fixed stop + target 1 / half-book / target 2, no trailing
                                    # Stamped on each position at entry; the dashboard toggle changes it for new trades.
    "trail_start_points": 20.0,     # trail: start trailing once the trade is this far in profit
    "trail_distance_points": 20.0,  # stop follows the best price at this distance
    "trail_step_points": 5.0,       # move the stop only when it would improve by at least this much
    # ---- exits ----
    "exit_mode": "tick",            # tick: live polls spot LTP every tick_poll_seconds while in a position and exits
                                    #       the moment stop/target trades (no candle-close exits except square off)
                                    # candle: spec's close-based checks (backtests always use this)
    "tick_poll_seconds": 2,
}


def _coerce(value, default):
    """Cast a YAML value to the type of its default (ints/floats may arrive as strings)."""
    if default is None:
        return value
    if isinstance(default, dict):
        return dict(value) if isinstance(value, dict) else {}
    if isinstance(default, list):
        if value is None or value == "":
            return []
        if not isinstance(value, (list, tuple)):
            value = [value]
        return [float(v) for v in value if v is not None and str(v).strip() != ""]
    if value is None:
        return value
    if isinstance(default, bool):
        return bool(value)
    if isinstance(default, int):
        return int(float(value))
    if isinstance(default, float):
        return float(value)
    return str(value)


def load_config(path="vwap_config.yaml"):
    cfg = dict(DEFAULT_CONFIG)
    if path and os.path.exists(path):
        with open(path, "r") as f:
            raw = yaml.safe_load(f) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{path} did not parse as a mapping; check 'key: value' spacing")
        for k, v in raw.items():
            cfg[k] = _coerce(v, DEFAULT_CONFIG.get(k))
    return cfg


# Thresholds expressed in index points. They are tuned for NIFTY; another index gets them scaled by
# its instruments.<SYMBOL>.point_scale unless it overrides the key itself.
POINT_KEYS = ("slope_min", "zone_merge", "touch_tolerance", "stop_buffer", "hard_stop_extra", "max_stop",
              "impulse_min", "trail_start_points", "trail_distance_points", "trail_step_points")


def instrument_configs(cfg):
    """{symbol: config} for every index the strategy runs on.

    With no `instruments` block this is just {cfg['symbol']: cfg}. Otherwise each entry is a
    ChainMap over the base config: its own symbol, its overrides, and every POINT_KEYS value
    multiplied by point_scale (unless overridden). Reads of anything else fall through to the base
    config live, so a dashboard change to exit_strategy reaches every instrument at once."""
    spec = cfg.get("instruments") or {}
    if not spec:
        return {str(cfg["symbol"]): cfg}
    out = {}
    for sym, over in spec.items():
        over = dict(over or {})
        scale = float(over.pop("point_scale", 1.0) or 1.0)
        top = {"symbol": str(sym).upper()}
        for k in POINT_KEYS:
            if k in over:
                top[k] = _coerce(over.pop(k), DEFAULT_CONFIG.get(k))
            elif scale != 1.0:
                top[k] = round(float(cfg[k]) * scale, 4)
        for k, v in over.items():
            top[k] = _coerce(v, DEFAULT_CONFIG.get(k))
        # Hand-entered levels are prices of one index: the base `symbol` keeps the top-level lists,
        # any other index gets only what is written under its own entry.
        if top["symbol"] != str(cfg.get("symbol", "")).upper():
            for k in ("manual_supports", "manual_resistances"):
                top.setdefault(k, [])
        out[top["symbol"]] = ChainMap(top, cfg)
    return out


def index_lot_size(symbol, instrument_df, today=None):
    """Lot size of the index's current future from Dhan's instrument master, or None if unknown."""
    try:
        fut = current_month_fut_symbol(symbol, instrument_df, today)
        row = instrument_df[instrument_df["SEM_CUSTOM_SYMBOL"] == fut].iloc[0]
        n = int(float(row["SEM_LOT_UNITS"]))
        return n if n > 0 else None
    except Exception:
        return None


def to_time(value):
    """'HH:MM' or 'HH:MM:SS' or datetime.time -> datetime.time."""
    if isinstance(value, datetime.time):
        return value
    s = str(value).strip()
    fmt = "%H:%M:%S" if s.count(":") == 2 else "%H:%M"
    return datetime.datetime.strptime(s, fmt).time()


# =============================================================================
# Indicators
# =============================================================================

def add_vwap(df):
    """Per-day cumulative VWAP on typical price. Adds 'date' and 'vwap' columns in place."""
    df['date'] = pd.to_datetime(df['timestamp']).dt.date
    tp = (df['high'] + df['low'] + df['close']) / 3.0
    df['vwap'] = (tp * df['volume']).groupby(df['date']).cumsum() / \
                 df['volume'].groupby(df['date']).cumsum()

    return df


def update_indicators(spot, fut, basis_lookback=5, slope_lookback=6,
                      avg_range_lookback=10, no_trade_before="09:45",
                      opening_range_start="09:15", opening_range_end="09:30"):
    """
    UPDATE_INDICATORS from the spec. `spot` and `fut` are today's candles so far
    (DataFrames with timestamp, open, high, low, close, volume). Returns a dict.
    """
    fut = add_vwap(fut)
    fut_ts = pd.to_datetime(fut["timestamp"])
    spot_ts = pd.to_datetime(spot["timestamp"])

    typical = float((fut["high"].iloc[-1] + fut["low"].iloc[-1] + fut["close"].iloc[-1]) / 3.0)
    fut_vwap = float(fut["vwap"].iloc[-1])

    # Align fut and spot on timestamp (not row index) before computing basis.
    merged = pd.merge(
        pd.DataFrame({"timestamp": fut_ts, "fut_close": fut["close"].values}),
        pd.DataFrame({"timestamp": spot_ts, "spot_close": spot["close"].values}),
        on="timestamp", how="inner",
    )
    dropped = max(len(fut), len(spot)) - len(merged)
    if dropped:
        log(f"update_indicators: {dropped} candle(s) missing from spot or fut, dropped for basis")
    basis = float((merged["fut_close"] - merged["spot_close"]).tail(basis_lookback).median())
    vwap_spot = fut_vwap - basis

    if slope_lookback < len(fut):
        slope = float(fut["vwap"].iloc[-1] - fut["vwap"].iloc[-slope_lookback - 1])
    else:
        slope = 0.0

    ntb = to_time(no_trade_before)
    after = fut_ts.dt.time >= ntb
    diff = (fut["close"] - fut["vwap"]).where(after).dropna()
    # close == vwap is not a cross: carry the previous sign forward.
    sign = diff.map(lambda x: 1 if x > 0 else (-1 if x < 0 else None)).ffill().dropna()
    crosses = int((sign.values[1:] != sign.values[:-1]).sum()) if len(sign) > 1 else 0

    avg_range = float((spot["high"] - spot["low"]).tail(avg_range_lookback).mean())

    ors = to_time(opening_range_start)
    ore = to_time(opening_range_end)
    or_mask = (spot_ts.dt.time >= ors) & (spot_ts.dt.time < ore)
    or_bars = spot.loc[or_mask]
    or_high = float(or_bars["high"].max()) if not or_bars.empty else None
    or_low = float(or_bars["low"].min()) if not or_bars.empty else None
    or_complete = (not or_bars.empty) and (spot_ts.iloc[-1].time() >= ore)

    return {
        "typical": typical,
        "fut_vwap": fut_vwap,
        "basis": basis,
        "vwap_spot": vwap_spot,
        "slope": slope,
        "crosses": crosses,
        "avg_range": avg_range,
        "or_high": or_high,
        "or_low": or_low,
        "or_complete": bool(or_complete),
    }


def compute_bias(fut, ind, slope_lookback=6, slope_min=5.0, flat_min_crosses=3):
    """COMPUTE_BIAS: FLAT, SELL, BUY or NONE."""
    if "vwap" not in fut.columns:
        fut = add_vwap(fut)
    slope, crosses = ind["slope"], ind["crosses"]
    if crosses >= flat_min_crosses and abs(slope) < slope_min:
        return "FLAT"
    recent = fut.tail(slope_lookback)
    if len(recent) < slope_lookback:
        return "NONE"
    if slope <= -slope_min and (recent["close"] < recent["vwap"]).all():
        return "SELL"
    if slope >= slope_min and (recent["close"] > recent["vwap"]).all():
        return "BUY"
    return "NONE"


def is_vwap_falling(df, lookback=6, slope_min=5.0):
    if not 0 < lookback < len(df):
        return False
    slope = df['vwap'].iloc[-1] - df['vwap'].iloc[-lookback - 1]
    return pd.notna(slope) and bool(slope <= -slope_min)


def is_vwap_growing(df, lookback=6, slope_min=5.0):
    if not 0 < lookback < len(df):
        return False
    slope = df['vwap'].iloc[-1] - df['vwap'].iloc[-lookback - 1]
    return pd.notna(slope) and bool(slope >= slope_min)


def is_vwap_flat(df, lookback=6, slope_min=5.0):
    if not 0 < lookback < len(df):
        return False
    slope = df['vwap'].iloc[-1] - df['vwap'].iloc[-lookback - 1]
    return pd.notna(slope) and bool(abs(slope) < slope_min)


def is_price_below_vwap(df, lookback=6):
    if not 0 < lookback <= len(df):
        return False
    recent = df.tail(lookback)
    return bool((recent['close'] < recent['vwap']).fillna(False).all())


def is_price_above_vwap(df, lookback=6):
    if not 0 < lookback <= len(df):
        return False
    recent = df.tail(lookback)
    return bool((recent['close'] > recent['vwap']).fillna(False).all())


# =============================================================================
# Zones and trigger
# =============================================================================

def build_zones(ind, levels, zone_merge=20.0):
    """BUILD_ZONES: one zone per level plus the VWAP zone, merged if within zone_merge."""
    vs = ind["vwap_spot"]
    zones = [{"low": float(l), "high": float(l), "confirmations": 1, "is_vwap": False}
             for l in levels]
    vz = {"low": vs, "high": vs, "confirmations": 1, "is_vwap": True}
    if zones:
        nearest_i = min(range(len(zones)), key=lambda i: abs(zones[i]["low"] - vs))
        level = zones[nearest_i]["low"]
        if abs(level - vs) <= zone_merge:
            zones[nearest_i] = {"low": min(level, vs), "high": max(level, vs),
                                "confirmations": 2, "is_vwap": True}
            return zones
    zones.append(vz)
    return zones


def vwap_zone(zones):
    for z in zones:
        if z.get("is_vwap"):
            return z
    return None


def is_trigger(candle, zone, direction, touch_tolerance=10.0):
    """IS_TRIGGER: candle touched the zone and closed rejecting it in `direction`."""
    mid = (candle["high"] + candle["low"]) / 2.0
    if direction == -1:
        touched = candle["high"] >= zone["low"] - touch_tolerance
        rejected = (candle["close"] < candle["open"]
                    and candle["close"] < mid
                    and candle["close"] < zone["low"])
    else:
        touched = candle["low"] <= zone["high"] + touch_tolerance
        rejected = (candle["close"] > candle["open"]
                    and candle["close"] > mid
                    and candle["close"] > zone["high"])
    return bool(touched and rejected)


# =============================================================================
# Swings
# =============================================================================

def confirmed_swing_highs(df):
    """Highs greater than the two candles before and two after. Known two candles later."""
    h = df["high"].values
    out = []
    for i in range(2, len(h) - 2):
        if h[i] > h[i - 1] and h[i] > h[i - 2] and h[i] > h[i + 1] and h[i] > h[i + 2]:
            out.append(float(h[i]))
    return out


def confirmed_swing_lows(df):
    lo = df["low"].values
    out = []
    for i in range(2, len(lo) - 2):
        if lo[i] < lo[i - 1] and lo[i] < lo[i - 2] and lo[i] < lo[i + 1] and lo[i] < lo[i + 2]:
            out.append(float(lo[i]))
    return out


# =============================================================================
# Detectors
# =============================================================================

def detect_pullback(bias, zones, spot, cfg):
    """DETECT_PULLBACK (picture 2: first pullback)."""
    if bias not in ("SELL", "BUY"):
        return None
    direction = -1 if bias == "SELL" else 1
    n = len(spot)
    cur_idx = n - 1
    lookback = int(cfg["pullback_lookback"])
    start = max(0, cur_idx - lookback)
    window = spot.iloc[start:cur_idx]               # last `lookback` candles, excluding current
    if window.empty:
        return None
    closes = window["close"].values
    # Positional, not label-based: the frame may not carry a RangeIndex.
    pivot = start + int(closes.argmin() if direction == -1 else closes.argmax())

    pullback = spot.iloc[pivot + 1:cur_idx + 1]
    if len(pullback) < int(cfg["pullback_min_bars"]):
        return None

    imp_bars = int(cfg["impulse_max_bars"])
    imp_start = pivot - imp_bars + 1
    if imp_start < 0:                                # insufficient history -> false
        return None
    impulse = spot.iloc[imp_start:pivot + 1]
    pivot_close = float(spot["close"].iloc[pivot])
    first_open = float(impulse["open"].iloc[0])
    move = (first_open - pivot_close) if direction == -1 else (pivot_close - first_open)
    if move < float(cfg["impulse_min"]):
        return None
    if (pullback["high"] - pullback["low"]).mean() >= (impulse["high"] - impulse["low"]).mean():
        return None                                  # pullback too fast

    if direction == -1:
        cands = [z for z in zones if z["low"] > pivot_close]
        zone = min(cands, key=lambda z: z["low"] - pivot_close) if cands else None
    else:
        cands = [z for z in zones if z["high"] < pivot_close]
        zone = min(cands, key=lambda z: pivot_close - z["high"]) if cands else None
    if zone is None:
        return None

    cur = spot.iloc[cur_idx]
    if is_trigger(cur, zone, direction, float(cfg["touch_tolerance"])):
        swing = float(pullback["high"].max() if direction == -1 else pullback["low"].min())
        return {"picture": 2, "dir": direction, "zone": zone, "swing": swing}
    return None


def detect_failed_breakout(zones, spot, fut, ind, day, cfg):
    """DETECT_FAILED_BREAKOUT (picture 4). Fires at most once per direction per day."""
    if not ind.get("or_complete") or ind["or_high"] is None:
        return None
    vz = vwap_zone(zones)
    if vz is None or len(fut) < 2:
        return None
    ore = to_time(cfg["opening_range_end"])
    ts = pd.to_datetime(spot["timestamp"])
    after_or = spot.loc[ts.dt.time >= ore]
    if after_or.empty:
        return None
    fc, fv = fut["close"].values, fut["vwap"].values
    last3 = spot.tail(3)

    def _check(direction):
        if day.fb_fired.get(direction):
            return None
        if direction == -1:
            level = ind["or_high"]
            brk = after_or.index[after_or["high"] > level]
            if len(brk) == 0:
                return None
            back = after_or.loc[after_or.index > brk[0], "close"] < level
            crossed = fc[-1] < fv[-1] and fc[-2] >= fv[-2]
            swing = float(last3["high"].max())
        else:
            level = ind["or_low"]
            brk = after_or.index[after_or["low"] < level]
            if len(brk) == 0:
                return None
            back = after_or.loc[after_or.index > brk[0], "close"] > level
            crossed = fc[-1] > fv[-1] and fc[-2] <= fv[-2]
            swing = float(last3["low"].min())
        if bool(back.any()) and bool(crossed):
            day.fb_fired[direction] = True
            return {"picture": 4, "dir": direction, "zone": vz, "swing": swing}
        return None

    return _check(-1) or _check(1)


def detect_reclaim(zones, spot, fut, ind, day, cfg):
    """DETECT_RECLAIM (picture 3): strong close across VWAP, then a retest trigger."""
    vz = vwap_zone(zones)
    if vz is None or len(fut) < 2:
        return None
    cur_idx = len(spot) - 1
    fc, fv, fo = fut["close"].values, fut["vwap"].values, fut["open"].values
    body = abs(fc[-1] - fo[-1])
    strong = pd.notna(ind["avg_range"]) and body >= float(cfg["reclaim_body_factor"]) * ind["avg_range"]

    # Step 1: remember a strong close across VWAP with supporting structure.
    if strong:
        if fc[-2] <= fv[-2] and fc[-1] > fv[-1]:
            lows = confirmed_swing_lows(spot)
            if len(lows) >= 2 and lows[-1] > lows[-2]:
                day.cross = {"dir": 1, "bar": cur_idx}
                return None
        if fc[-2] >= fv[-2] and fc[-1] < fv[-1]:
            highs = confirmed_swing_highs(spot)
            if len(highs) >= 2 and highs[-1] < highs[-2]:
                day.cross = {"dir": -1, "bar": cur_idx}
                return None

    # Step 2: the retest.
    if day.cross is not None:
        if cur_idx - day.cross["bar"] > int(cfg["reclaim_retest_bars"]):
            day.cross = None
            return None
        direction = day.cross["dir"]
        cur = spot.iloc[cur_idx]
        if is_trigger(cur, vz, direction, float(cfg["touch_tolerance"])):
            since = spot.iloc[day.cross["bar"]:cur_idx + 1]
            swing = float(since["low"].min() if direction == 1 else since["high"].max())
            day.cross = None
            return {"picture": 3, "dir": direction, "zone": vz, "swing": swing}
    return None


def detect_range_edge(bias, spot, ind, cfg):
    """DETECT_RANGE_EDGE (picture 5: flat VWAP day)."""
    if bias != "FLAT":
        return None
    ntb = to_time(cfg["no_trade_before"])
    ts = pd.to_datetime(spot["timestamp"])
    prior = spot.iloc[:-1]
    prior = prior.loc[ts.iloc[:-1].dt.time >= ntb]
    if prior.empty:
        return None
    range_high = float(prior["high"].max())
    range_low = float(prior["low"].min())
    c = spot.iloc[-1]
    tol = float(cfg["touch_tolerance"])
    if c["high"] >= range_high - tol and c["close"] < c["open"]:
        return {"picture": 5, "dir": -1,
                "zone": {"low": range_high, "high": range_high, "confirmations": 1, "is_vwap": False},
                "swing": float(max(range_high, c["high"])),
                "target_override": ind["vwap_spot"], "half_size": True}
    if c["low"] <= range_low + tol and c["close"] > c["open"]:
        return {"picture": 5, "dir": 1,
                "zone": {"low": range_low, "high": range_low, "confirmations": 1, "is_vwap": False},
                "swing": float(min(range_low, c["low"])),
                "target_override": ind["vwap_spot"], "half_size": True}
    return None


# =============================================================================
# Planner
# =============================================================================

def nearest_level_beyond(levels, price, direction):
    """Nearest level strictly beyond `price` in `direction` (below for -1, above for +1)."""
    if direction == -1:
        cands = [l for l in levels if l < price]
        return max(cands) if cands else None
    cands = [l for l in levels if l > price]
    return min(cands) if cands else None


def plan_trade(signal, levels, ind, spot, cfg):
    """PLAN_TRADE. Returns a dict with valid=True/False and reject_reason."""
    direction = signal["dir"]
    zone = signal["zone"]
    entry = float(spot["close"].iloc[-1])

    def invalid(reason, **extra):
        out = {"valid": False, "reject_reason": reason, "picture": signal["picture"],
               "dir": direction, "entry": entry, "zone": zone, "stop": None, "target1": None,
               "target2": None, "risk": None, "reward": None, "lots": None}
        out.update(extra)
        return out

    if direction == -1:
        stop = max(signal["swing"], zone["high"]) + float(cfg["stop_buffer"])
    else:
        stop = min(signal["swing"], zone["low"]) - float(cfg["stop_buffer"])
    risk = (stop - entry) if direction == -1 else (entry - stop)
    if risk <= 0:
        return invalid("entry beyond stop", stop=stop, risk=risk)
    if risk > float(cfg["max_stop"]):
        return invalid("stop too wide", stop=stop, risk=risk)

    if signal.get("target_override") is not None:
        target1 = float(signal["target_override"])
        # The override must still lie beyond the entry in the trade direction.
        if (direction == -1 and target1 >= entry) or (direction == 1 and target1 <= entry):
            return invalid("no target", stop=stop, risk=risk)
    else:
        target1 = nearest_level_beyond(levels, entry, direction)
    if target1 is None:
        return invalid("no target", stop=stop, risk=risk)
    reward = abs(target1 - entry)
    if reward < float(cfg["min_reward_risk"]) * risk:
        return invalid("below 2 to 1", stop=stop, risk=risk, target1=target1, reward=reward)

    target2 = nearest_level_beyond(levels, target1, direction)
    size_factor = 0.5 if (signal.get("half_size") or zone["confirmations"] == 1) else 1.0
    rupee_risk_per_lot = risk * float(cfg["delta"]) * int(cfg["lot_size"])
    lots = int(math.floor(float(cfg["risk_per_trade"]) * size_factor / rupee_risk_per_lot))
    if lots < 1:
        return invalid("size below one lot", stop=stop, risk=risk, target1=target1,
                       target2=target2, reward=reward, lots=lots)

    hard_stop = stop + float(cfg["hard_stop_extra"]) * (1 if direction == -1 else -1)
    return {"valid": True, "reject_reason": "", "picture": signal["picture"], "dir": direction,
            "entry": entry, "stop": stop, "hard_stop": hard_stop, "target1": target1,
            "target2": target2, "lots": lots, "risk": risk, "reward": reward, "zone": zone}


# =============================================================================
# Engine
# =============================================================================

class DayState:
    def __init__(self, date, levels):
        self.date = date
        self.levels = list(levels)      # user/previous-day levels; OR levels are added when complete
        self.losses = 0
        self.trades = 0
        self.pnl = 0.0
        self.position = None
        self.cross = None
        self.vwap_spot = []             # VWAP in spot terms per candle (dashboard chart)
        self.exit_candle = None         # start time of the candle during which a tick exit happened
        self.fb_fired = {-1: False, 1: False}
        self.spot = []                  # list of candle dicts
        self.fut = []


class VwapEngine:
    """
    Decision engine. Feed it one closed (spot, fut) candle pair at a time via
    on_candle(); it never sees the future. Call start_day() at each new date.

    Callbacks (all optional):
      on_alert(plan, timestamp, replay)  -> called when a valid plan is entered; replay is True
                                            when the candle is historical (mid-day restart)
      on_exit(exit row dict, timestamp)  -> every exit, full or partial (paper mode reporting)
      on_signal(row dict)                -> every signal, valid or not
      on_trade(row dict)                 -> every completed trade

    pricer (optional): an object with price_entry(plan, ts) and price_exit(option, lots, ts), see
    vwap_options.DhanOptionPricer. With a pricer, every rupee figure comes from real option
    quotes; replay (historical) entries cannot be quoted and are recorded as unpriced. Without a
    pricer (backtests) rupees are estimated as points * delta * lot_size.

    Set `engine.replay = True` while feeding historical candles so alerts are marked.
    """

    def __init__(self, cfg, on_alert=None, on_signal=None, on_trade=None, on_exit=None, pricer=None):
        self.cfg = cfg
        self.symbol = str(cfg.get("symbol", "NIFTY"))
        self.governor = None            # DayGovernor when several indices share the day's limits
        self.pending = None             # a valid plan held back for the governor to rank this candle
        self.pricer = pricer            # None: rupees from the fixed-delta model (backtest only)
        self.on_alert = on_alert
        self.on_signal = on_signal
        self.on_trade = on_trade
        self.on_exit = on_exit
        self.replay = False
        self.day = None
        self.last_ind = None
        self.signals = []
        self.trades = []

    # ---- day lifecycle -----------------------------------------------------

    def start_day(self, date, levels):
        if self.day is not None and self.day.position is not None:
            last_ts = self.day.spot[-1]["timestamp"] if self.day.spot else pd.Timestamp(self.day.date)
            log(f"WARNING: position still open at end of {self.day.date}; force-closing at last close")
            self.force_close(last_ts, "session end")
        self.day = DayState(date, levels)
        sup = [round(float(l), 2) for l in (self.cfg.get("manual_supports") or [])]
        res = [round(float(l), 2) for l in (self.cfg.get("manual_resistances") or [])]
        extra = f"; manual supports {sup}; manual resistances {res}" if (sup or res) else ""
        log(f"Day start {date}: levels {[round(l, 2) for l in self.day.levels]}{extra}")

    def force_close(self, ts, reason="session end"):
        """Close any open position at the last known spot close. Returns the reason, or None if flat."""
        if self.day is None or self.day.position is None:
            return None
        if not self.day.spot:
            raise RuntimeError("force_close: position open but no spot candle to price it")
        price = float(self.day.spot[-1]["close"])
        return self.exit(self.day.position["lots_open"], price, reason, pd.Timestamp(ts))

    def square_off_due(self, ts):
        """True when the candle starting at `ts` closes at or after square_off_at (so the exit
        happens by square_off_at wall-clock, not five minutes after it)."""
        end = pd.Timestamp(ts) + pd.Timedelta(minutes=int(self.cfg["candle_minutes"]))
        return end.time() >= to_time(self.cfg["square_off_at"])

    def exit_mode(self):
        return str(self.cfg.get("exit_mode", "tick")).strip().lower()

    def exit_strategy(self):
        """'trail' or 'fixed', read from the config at entry time (the dashboard toggle edits the config)."""
        v = str(self.cfg.get("exit_strategy", "hybrid")).strip().lower()
        if v not in ("hybrid", "trail", "fixed"):
            raise ValueError(f"exit_strategy must be hybrid, trail or fixed, not '{v}'")
        return v

    @staticmethod
    def _trails(p):
        """Is the trailing stop active for this position right now?"""
        s = p.get("exit_strategy")
        if s == "trail":
            return True
        if s == "hybrid":
            return bool(p.get("half_booked"))          # only the remainder after target 1 trails
        return False

    @staticmethod
    def _takes_targets(p):
        """Do target 1 / target 2 exits apply right now?"""
        s = p.get("exit_strategy")
        if s == "trail":
            return False
        if s == "hybrid":
            return not p.get("half_booked")             # target 1 yes; after the half-book the rest trails
        return True

    @staticmethod
    def _half_books(p):
        """At target 1 with 2+ lots: fixed needs a target 2 to half-book (spec); hybrid always does."""
        if p["lots_open"] < 2:
            return False
        return p.get("exit_strategy") == "hybrid" or p["target2"] is not None

    def current_levels(self, ind):
        """Levels for today: previous-day or file levels, the opening range once complete (auto
        mode), and the manual support / resistance lists from the config. The pool is undirected:
        a support below price is a buy zone and a sell target, and the reverse once price is under it."""
        levels = list(self.day.levels)
        if self.cfg["levels_mode"] == "auto" and ind.get("or_complete"):
            levels += [ind["or_high"], ind["or_low"]]
        levels += list(self.cfg.get("manual_supports") or [])
        levels += list(self.cfg.get("manual_resistances") or [])
        return sorted(set(float(l) for l in levels if l is not None and pd.notna(l)))

    # ---- per-candle --------------------------------------------------------

    def on_candle(self, spot_candle, fut_candle):
        """spot_candle / fut_candle: dict-like with timestamp, open, high, low, close, volume."""
        cfg = self.cfg
        ts = pd.Timestamp(spot_candle["timestamp"])
        if self.day is None or self.day.date != ts.date():
            self.start_day(ts.date(), [])

        day = self.day
        day.spot.append(_candle_dict(spot_candle))
        day.fut.append(_candle_dict(fut_candle))
        spot = pd.DataFrame(day.spot)
        fut = pd.DataFrame(day.fut)

        ind = update_indicators(
            spot, fut,
            basis_lookback=int(cfg["basis_lookback"]),
            slope_lookback=int(cfg["slope_lookback"]),
            avg_range_lookback=int(cfg["avg_range_lookback"]),
            no_trade_before=cfg["no_trade_before"],
            opening_range_start=cfg["opening_range_start"],
            opening_range_end=cfg["opening_range_end"],
        )
        self.last_ind = ind
        v = ind.get("vwap_spot")
        day.vwap_spot.append(float(v) if v is not None and pd.notna(v) else None)

        if day.position is not None:
            self.manage_position(spot, fut, ind, ts)
            return None                                   # no new entry on an exit candle
        if day.exit_candle is not None and ts == day.exit_candle:
            return None                                   # a tick exit happened during this candle

        t = ts.time()
        if t < to_time(cfg["no_trade_before"]):
            return None
        if t > to_time(cfg["no_new_trade_after"]):
            return None
        if self.governor is not None:
            if self.governor.entry_block() is not None:
                return None
        else:
            if day.losses >= int(cfg["max_losses_per_day"]):
                return None
            if day.trades >= int(cfg["max_trades_per_day"]):
                return None
            if day.pnl <= -float(cfg["max_daily_loss"]):
                return None

        bias = compute_bias(fut, ind, slope_lookback=int(cfg["slope_lookback"]),
                            slope_min=float(cfg["slope_min"]),
                            flat_min_crosses=int(cfg["flat_min_crosses"]))
        levels = self.current_levels(ind)
        zones = build_zones(ind, levels, float(cfg["zone_merge"]))

        signal = (detect_pullback(bias, zones, spot, cfg)
                  or detect_failed_breakout(zones, spot, fut, ind, day, cfg)
                  or detect_reclaim(zones, spot, fut, ind, day, cfg)
                  or detect_range_edge(bias, spot, ind, cfg))
        if signal is None:
            return None

        plan = plan_trade(signal, levels, ind, spot, cfg)
        plan["symbol"] = self.symbol
        if plan["valid"] and self.governor is not None:
            # Several indices may fire on the same candle: the governor ranks them and enters one.
            self.pending = {"plan": plan, "ts": ts, "bar": len(spot) - 1, "bias": bias}
            return plan
        self.log_signal(ts, bias, plan)
        if plan["valid"]:
            self.enter(plan, ts, len(spot) - 1)
        return plan

    # ---- entry / management / exit -----------------------------------------

    def enter(self, plan, ts, bar_index):
        cfg = self.cfg
        direction = plan["dir"]
        fill = float(plan["entry"])                                        # spot close; no spot slippage
        pos = dict(plan)
        pos.update({"fill": fill, "entry_bar": bar_index, "entry_time": ts,
                    "half_booked": False, "lots_open": plan["lots"],
                    "realized": 0.0, "exits": [], "option": None, "unpriced_reason": None,
                    "hwm": fill, "trailing": False, "exit_strategy": self.exit_strategy(),
                    "replay_entry": bool(self.replay)})
        if self.pricer is not None:
            if self.replay:
                pos["unpriced_reason"] = "replay"
            else:
                try:
                    pos["option"] = self.pricer.price_entry(plan, ts)
                except Exception as e:                       # never let a quote failure stop the loop
                    pos["unpriced_reason"] = f"{type(e).__name__}: {e}"
                    log(f"WARNING: could not price option legs: {pos['unpriced_reason']}")
        plan["option"] = pos["option"]
        self.day.position = pos
        self.day.trades += 1
        if self.on_alert:
            self.on_alert(plan, ts, self.replay)

    # ---- trailing stop -------------------------------------------------------

    def update_trailing(self, p, price):
        """Move the stop toward `price` (the best price seen so far) once the trade is
        trail_start_points in profit, keeping trail_distance_points behind, in trail_step_points
        jumps. Never loosens the stop. Returns True if the stop moved."""
        cfg = self.cfg
        if not self._trails(p):
            return False
        d = p["dir"]
        price = float(price)
        if (price - p["hwm"]) * d > 0:
            p["hwm"] = price
        if (p["hwm"] - p["fill"]) * d < float(cfg["trail_start_points"]):
            return False
        candidate = p["hwm"] - d * float(cfg["trail_distance_points"])
        if (candidate - p["stop"]) * d < float(cfg["trail_step_points"]):
            return False
        p["hard_stop"] = p["hard_stop"] + (candidate - p["stop"])
        p["stop"] = candidate
        p["trailing"] = True
        log(f"TRAILING STOP -> {candidate:.2f} (best {p['hwm']:.2f})")
        self._notify_stop_moved(p)
        return True

    def _stop_reason(self, p):
        return "trailing stop" if p.get("trailing") else "stop"

    def _notify_stop_moved(self, p):
        opt = p.get("option")
        if opt and self.pricer is not None and hasattr(self.pricer, "on_stop_moved"):
            try:
                self.pricer.on_stop_moved(opt, lots_open=p["lots_open"], stop=p["stop"], entry=p["entry"])
            except Exception as e:
                log(f"WARNING: could not re-point broker stop after trailing move: {e}")

    # ---- tick exit path (exit_mode tick) ------------------------------------

    def on_tick(self, ltp, ts):
        """Spot LTP update while a position is open. Exits at `ltp` the moment the stop or a target
        trades; the live loop calls this every tick_poll_seconds. Returns the exit reason or None.
        Ignored in candle mode."""
        p = self.day.position if self.day is not None else None
        if p is None or self.exit_mode() != "tick":
            return None
        ltp = float(ltp)
        ts = pd.Timestamp(ts)
        d = p["dir"]
        self.update_trailing(p, ltp)

        def done(reason):
            self.day.exit_candle = ts.floor(f"{int(self.cfg['candle_minutes'])}min")
            return self.exit(p["lots_open"], ltp, reason, ts)

        if (d == -1 and ltp >= p["stop"]) or (d == 1 and ltp <= p["stop"]):
            return done(self._stop_reason(p))
        if not self._takes_targets(p):
            return None                                   # trail: ride it; the trailing stop is the exit
        hit_t1 = (d == -1 and ltp <= p["target1"]) or (d == 1 and ltp >= p["target1"])
        if not p["half_booked"] and hit_t1:
            if self._half_books(p):
                half = p["lots_open"] // 2
                self.exit(half, ltp, "target 1 (half)", ts)
                self._after_half_book(p, ltp)
                return None
            return done("target 1")
        if p["half_booked"] and p["target2"] is not None:
            if (d == -1 and ltp <= p["target2"]) or (d == 1 and ltp >= p["target2"]):
                return done("target 2")
        return None

    def _manage_tick_mode_candle(self, spot, ts):
        """Candle close in tick mode. Live: only the square off (every other exit is a tick).
        Replay (no past ticks): approximate with the candle's range, exiting at the level."""
        p = self.day.position
        c = spot.iloc[-1]
        d = p["dir"]
        if self.replay:
            if (d == -1 and c["high"] >= p["stop"]) or (d == 1 and c["low"] <= p["stop"]):
                return self.exit(p["lots_open"], p["stop"], self._stop_reason(p), ts)
            hit_t1 = (d == -1 and c["low"] <= p["target1"]) or (d == 1 and c["high"] >= p["target1"])
            if self._takes_targets(p) and not p["half_booked"] and hit_t1:
                if self._half_books(p):
                    self.exit(p["lots_open"] // 2, p["target1"], "target 1 (half)", ts)
                    self._after_half_book(p, p["target1"])
                    return None
                return self.exit(p["lots_open"], p["target1"], "target 1", ts)
            if self._takes_targets(p) and p["half_booked"] and p["target2"] is not None:
                if (d == -1 and c["low"] <= p["target2"]) or (d == 1 and c["high"] >= p["target2"]):
                    return self.exit(p["lots_open"], p["target2"], "target 2", ts)
        if self.square_off_due(ts):
            return self.exit(p["lots_open"], float(c["close"]), "square off", ts)
        # No exit on this candle: trail off its favourable extreme for the candles that follow. Done
        # after the checks because within one candle we cannot know whether the extreme or the
        # adverse move came first (spec: the stop wins same-candle conflicts).
        self.update_trailing(p, c["high"] if d == 1 else c["low"])
        return None

    def manage_position(self, spot, fut, ind, ts):
        """MANAGE_POSITION: checks in spec order, acts on the first that is true (candle mode).
        The trailing stop is updated only after a candle produced no exit (see above)."""
        if self.exit_mode() == "tick":
            return self._manage_tick_mode_candle(spot, ts)
        p = self.day.position
        reason = self._manage_candle_checks(spot, fut, ind, ts)
        if reason is None and self.day.position is not None:
            c = spot.iloc[-1]
            self.update_trailing(p, c["high"] if p["dir"] == 1 else c["low"])
        return reason

    def _manage_candle_checks(self, spot, fut, ind, ts):
        cfg = self.cfg
        p = self.day.position
        c = spot.iloc[-1]
        d = p["dir"]
        bars_since = (len(spot) - 1) - p["entry_bar"]

        # 1. Hard stop
        if (d == -1 and c["high"] >= p["hard_stop"]) or (d == 1 and c["low"] <= p["hard_stop"]):
            return self.exit(p["lots_open"], p["hard_stop"], "hard stop", ts)
        # 2. Stop (on close)
        if (d == -1 and c["close"] > p["stop"]) or (d == 1 and c["close"] < p["stop"]):
            return self.exit(p["lots_open"], float(c["close"]), self._stop_reason(p), ts)
        # 3. Bias stop: fut closed across VWAP against the trade on this candle
        if len(fut) >= 2:
            fc, fv = fut["close"].values, fut["vwap"].values
            crossed_against = ((d == -1 and fc[-1] > fv[-1] and fc[-2] <= fv[-2]) or
                               (d == 1 and fc[-1] < fv[-1] and fc[-2] >= fv[-2]))
            if crossed_against:
                return self.exit(p["lots_open"], float(c["close"]), "bias stop", ts)
        # 4. Target 1 (fixed strategy only)
        hit_t1 = (d == -1 and c["low"] <= p["target1"]) or (d == 1 and c["high"] >= p["target1"])
        if self._takes_targets(p) and not p["half_booked"] and hit_t1:
            if self._half_books(p):
                half = p["lots_open"] // 2
                self.exit(half, p["target1"], "target 1 (half)", ts)
                self._after_half_book(p, p["target1"])
                return None
            return self.exit(p["lots_open"], p["target1"], "target 1", ts)
        # 5. Target 2 (fixed strategy only)
        if self._takes_targets(p) and p["half_booked"] and p["target2"] is not None:
            hit_t2 = (d == -1 and c["low"] <= p["target2"]) or (d == 1 and c["high"] >= p["target2"])
            if hit_t2:
                return self.exit(p["lots_open"], p["target2"], "target 2", ts)
        # 6. Time stop (fixed strategy only; trail lets the trailing stop decide)
        favourable = (float(c["close"]) - p["fill"]) * d
        if (self._takes_targets(p) and bars_since >= int(cfg["time_stop_bars"])
                and favourable < float(cfg["time_stop_progress"]) * p["risk"]
                and not p["half_booked"]):
            return self.exit(p["lots_open"], float(c["close"]), "time stop", ts)
        # 7. Square off: on the candle that closes at/after square_off_at (intraday only, nothing carried)
        if self.square_off_due(ts):
            return self.exit(p["lots_open"], float(c["close"]), "square off", ts)
        return None

    def _after_half_book(self, p, price):
        """Spec: stop to the fill (never loosening). Hybrid: the remainder now trails, measured from
        the target-1 price, so reset the best-price mark there."""
        d = p["dir"]
        new_stop = p["fill"] if (p["fill"] - p["stop"]) * d > 0 else p["stop"]
        p["hard_stop"] = p["hard_stop"] + (new_stop - p["stop"])
        p["stop"] = new_stop
        p["half_booked"] = True
        if p.get("exit_strategy") == "hybrid":
            p["hwm"] = float(price)
        self._notify_half_book(p)

    def _notify_half_book(self, p):
        """After a half-book the remaining lots carry the new stop and target 2; a pricer that
        manages broker-side safety legs re-arms them."""
        opt = p.get("option")
        if opt and self.pricer is not None and hasattr(self.pricer, "on_half_book"):
            try:
                self.pricer.on_half_book(opt, lots_open=p["lots_open"], stop=p["stop"],
                                         target=p["target2"], entry=p["entry"])
            except Exception as e:
                log(f"WARNING: could not re-arm safety legs after half-book: {e}")

    def exit(self, lots, price, reason, ts):
        """Book `price` exactly: the level, the close, or the LTP that triggered a tick exit.
        Spot carries no slippage; option fills (live) carry option_slippage_points per leg."""
        cfg = self.cfg
        day = self.day
        p = day.position
        d = p["dir"]
        exit_fill = float(price)
        points = (exit_fill - p["fill"]) * d
        costs = float(cfg["cost_per_trade"]) * lots
        legs = []
        if self.pricer is None:                                            # backtest: delta estimate
            # Spot points at a fixed delta, less the option-leg slippage a real round trip would pay:
            # option_slippage_points on entry and again on exit, for every leg of the picture's structure.
            lot_size = int(cfg["lot_size"])
            n_legs = len(STRUCTURES[structure_for(p["picture"], d, cfg)])
            slip = 2 * n_legs * float(cfg.get("option_slippage_points", 0.0)) * lot_size * lots
            rupees = points * float(cfg["delta"]) * lot_size * lots - slip - costs
        elif p.get("option") is not None:                                  # live: real option quotes
            try:                                                           # net of Dhan's charge schedule
                rupees, legs, charges = self.pricer.price_exit(p["option"], lots, ts)
                costs = charges["total"]
            except Exception as e:
                p["unpriced_reason"] = f"exit quote failed: {type(e).__name__}: {e}"
                log(f"WARNING: could not price option exit: {p['unpriced_reason']}")
                rupees = None
        else:
            rupees = None                                                  # unpriced (replay / quote failure)
        if rupees is not None:
            day.pnl += rupees
            p["realized"] += rupees
        else:
            p["unpriced"] = True
        p["lots_open"] -= lots
        row = {"symbol": self.symbol, "lots": lots, "exit_fill": exit_fill, "points": points,
               "rupees": rupees, "reason": reason, "time": ts, "legs": legs, "charges": costs}
        p["exits"].append(row)
        rtxt = f"{rupees:.0f} rupees" if rupees is not None else "unpriced"
        log(f"EXIT {reason}: {lots} lot(s) at {exit_fill:.2f} -> {rtxt} (day pnl {day.pnl:.0f})")
        if self.on_exit:
            self.on_exit(row, ts)
        if p["lots_open"] <= 0:
            if not p.get("unpriced") and p["realized"] < 0:
                day.losses += 1
            self.log_trade(p, ts)
            day.position = None
        return reason

    # ---- logging -----------------------------------------------------------

    def log_signal(self, ts, bias, plan):
        z = plan["zone"]
        row = {
            "symbol": self.symbol,
            "timestamp": ts, "picture": plan["picture"], "dir": plan["dir"], "bias": bias,
            "entry": plan["entry"], "stop": plan.get("stop"), "target1": plan.get("target1"),
            "target2": plan.get("target2"), "risk": plan.get("risk"), "reward": plan.get("reward"),
            "lots": plan.get("lots"), "valid": plan["valid"], "reject_reason": plan.get("reject_reason", ""),
            "zone_low": z["low"], "zone_high": z["high"], "confirmations": z["confirmations"],
            "replay": bool(self.replay),
        }
        self.signals.append(row)
        side = "SELL" if plan["dir"] == -1 else "BUY"
        if not plan["valid"]:
            log(f"Signal {side} {picture_label(plan['picture'])} rejected: {plan['reject_reason']}")
        else:
            log(f"Signal {side} {picture_label(plan['picture'])} TAKEN: entry {plan['entry']:.2f} "
                f"stop {plan['stop']:.2f} target {plan['target1']:.2f} lots {plan['lots']}")
        if self.on_signal:
            self.on_signal(row)

    def log_trade(self, p, ts):
        total_lots = sum(e["lots"] for e in p["exits"])
        avg_points = sum(e["points"] * e["lots"] for e in p["exits"]) / total_lots if total_lots else 0.0
        opt = p.get("option")
        if self.pricer is None:
            model = "delta estimate"
        elif p.get("unpriced") or opt is None:
            model = f"unpriced ({p.get('unpriced_reason') or 'no quotes'})"
        else:
            model = "option"
        leg_txt = ""
        if opt:
            parts = []
            for l in opt["legs"]:
                xs = [e["exit"] for ex in p["exits"] for e in ex.get("legs", []) if e["symbol"] == l["symbol"]]
                xs_txt = " / ".join(f"{x:.2f}" for x in xs) if xs else "n/a"
                parts.append(f"{l['side']} {l['symbol']} {l['entry']:.2f} -> {xs_txt}")
            leg_txt = "; ".join(parts)
        row = {
            "symbol": self.symbol,
            "date": p["entry_time"].date(), "entry_time": p["entry_time"].time(),
            "exit_time": pd.Timestamp(ts).time(),
            "picture": p["picture"], "dir": p["dir"], "fill": p["fill"],
            "exit_fill": p["exits"][-1]["exit_fill"], "stop": p["stop"], "target1": p["target1"],
            "lots": total_lots, "points": avg_points,
            "rupees": None if p.get("unpriced") else p["realized"],
            "exit_reason": " / ".join(e["reason"] for e in p["exits"]),
            "structure": opt["structure"] if opt else "", "legs": leg_txt,
            "amount": opt.get("amount") if opt else None, "rupee_model": model,
            "charges": sum(e.get("charges") or 0.0 for e in p["exits"]),
            "exit_strategy": p.get("exit_strategy", ""),
            "execution": (opt.get("execution", "paper") if opt else "paper") if self.pricer is not None else "backtest",
            "replay": bool(p.get("replay_entry")),
        }
        self.trades.append(row)
        if self.on_trade:
            self.on_trade(row)


def _candle_dict(c):
    return {
        "timestamp": pd.Timestamp(c["timestamp"]),
        "open": float(c["open"]), "high": float(c["high"]),
        "low": float(c["low"]), "close": float(c["close"]),
        "volume": float(c["volume"]) if "volume" in c and pd.notna(c["volume"]) else 0.0,
    }


class DayGovernor:
    """One set of day limits and one open position across several engines (one per index).

    Each engine checks entry_block() before looking for a setup, so max_trades_per_day,
    max_losses_per_day and max_daily_loss count every index together and no second position
    opens while one is on. Valid plans found on the same candle are parked on the engines
    (engine.pending); resolve() ranks them by reward-to-risk, then zone confirmations, then the
    smaller stop, enters the strongest and logs the others as rejected ("yielded to ...")."""

    def __init__(self, cfg, engines):
        self.cfg = cfg
        self.engines = dict(engines)
        for e in self.engines.values():
            e.governor = self

    def days(self):
        return [e.day for e in self.engines.values() if e.day is not None]

    def totals(self):
        days = self.days()
        return {"trades": sum(d.trades for d in days), "losses": sum(d.losses for d in days),
                "pnl": float(sum(d.pnl for d in days))}

    def holder(self):
        """The engine with the open position, or None."""
        for e in self.engines.values():
            if e.day is not None and e.day.position is not None:
                return e
        return None

    def entry_block(self):
        """Why no new entry may open now, or None."""
        h = self.holder()
        if h is not None:
            return f"position open on {h.symbol}"
        t = self.totals()
        cfg = self.cfg
        if t["losses"] >= int(cfg["max_losses_per_day"]):
            return "max losses for the day"
        if t["trades"] >= int(cfg["max_trades_per_day"]):
            return "max trades for the day"
        if t["pnl"] <= -float(cfg["max_daily_loss"]):
            return "max daily loss"
        return None

    @staticmethod
    def strength(plan):
        rr = float(plan["reward"]) / float(plan["risk"]) if plan.get("risk") else 0.0
        return (round(rr, 4), int(plan["zone"].get("confirmations", 1)), -float(plan["risk"] or 0.0))

    def resolve(self):
        """Enter the strongest pending plan (if any) and reject the rest. Returns the engine entered."""
        pend = [(e, e.pending) for e in self.engines.values() if e.pending is not None]
        for e in self.engines.values():
            e.pending = None
        if not pend:
            return None
        pend.sort(key=lambda ep: self.strength(ep[1]["plan"]), reverse=True)
        best_e, best = pend[0]
        best_rr = self.strength(best["plan"])[0]
        for e, p in pend[1:]:
            rr = self.strength(p["plan"])[0]
            p["plan"]["valid"] = False
            p["plan"]["reject_reason"] = f"yielded to {best_e.symbol} (R:R {rr:.2f} vs {best_rr:.2f})"
            e.log_signal(p["ts"], p["bias"], p["plan"])
        if len(pend) > 1:
            log(f"{len(pend)} setups on this candle; taking {best_e.symbol} (R:R {best_rr:.2f})")
        best_e.log_signal(best["ts"], best["bias"], best["plan"])
        best_e.enter(best["plan"], best["ts"], best["bar"])
        return best_e


def format_alert(plan, ts, replay=False):
    side = "SELL" if plan["dir"] == -1 else "BUY"
    prefix = "[REPLAY] " if replay else ""
    sym = f"{plan['symbol']} " if plan.get("symbol") else ""
    line = (f"{prefix}{pd.Timestamp(ts).strftime('%H:%M')} {sym}{side} {picture_label(plan['picture'])} | "
            f"entry {plan['entry']:.2f} | stop {plan['stop']:.2f} | target {plan['target1']:.2f} | "
            f"risk {plan['risk']:.2f} | lots {plan['lots']}")
    if "option" in plan and not replay:
        from vwap_options import describe_option
        line += " | " + describe_option(plan.get("option"))
    return line


def format_exit(row, ts, day_pnl, direction):
    """One line per exit for paper mode, e.g.
    15:16 EXIT SELL session end | 1 lot at 25702.00 | -4.00 pts | -230 rupees | day -230"""
    side = "SELL" if direction == -1 else "BUY"
    lots = int(row["lots"])
    legs = ""
    if row.get("legs"):
        from vwap_options import describe_exits
        legs = describe_exits(row["legs"]) + " | "
    rupees = f"{row['rupees']:.0f} rupees" if row.get("rupees") is not None else "unpriced"
    charges = f"charges {row['charges']:.2f} | " if row.get("legs") and row.get("charges") is not None else ""
    return (f"{pd.Timestamp(ts).strftime('%H:%M')} EXIT {side} {row['reason']} | "
            f"{lots} lot{'s' if lots != 1 else ''} at {row['exit_fill']:.2f} | {row['points']:.2f} pts | "
            f"{legs}{charges}{rupees} | day {day_pnl:.0f}")


# =============================================================================
# Outputs
# =============================================================================

SIGNAL_COLUMNS = ["symbol", "timestamp", "picture", "dir", "bias", "entry", "stop", "target1", "target2",
                  "risk", "reward", "lots", "valid", "reject_reason", "zone_low", "zone_high",
                  "confirmations"]
TRADE_COLUMNS = ["symbol", "date", "entry_time", "exit_time", "picture", "dir", "fill", "exit_fill", "stop",
                 "target1", "lots", "points", "rupees", "exit_reason", "structure", "legs", "amount",
                 "charges", "rupee_model", "exit_strategy", "execution"]


def _write_csv(path, rows, columns):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        for r in rows:
            w.writerow({k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items() if k in columns})


def write_signals_csv(path, signals):
    _write_csv(path, signals, SIGNAL_COLUMNS)


def write_trades_csv(path, trades):
    _write_csv(path, trades, TRADE_COLUMNS)


def write_summary(path, signals, trades):
    lines = []
    n = len(trades)
    priced = [t for t in trades if t.get("rupees") is not None]
    unpriced = n - len(priced)
    wins = [t["rupees"] for t in priced if t["rupees"] > 0]
    losses = [t["rupees"] for t in priced if t["rupees"] <= 0]
    total = sum(t["rupees"] for t in priced)
    models = sorted({t.get("rupee_model", "delta estimate") for t in trades})
    lines.append(f"trades: {n}")
    if unpriced:
        lines.append(f"unpriced trades: {unpriced} (excluded from rupee figures)")
    if models:
        lines.append(f"rupee model: {', '.join(models)}")
    lines.append(f"win rate: {len(wins) / n * 100:.1f}%" if n else "win rate: n/a")
    lines.append(f"average win: {sum(wins) / len(wins):.2f}" if wins else "average win: n/a")
    lines.append(f"average loss: {sum(losses) / len(losses):.2f}" if losses else "average loss: n/a")
    lines.append(f"total rupees: {total:.2f}")
    peak, dd, equity = 0.0, 0.0, 0.0
    for t in priced:
        equity += t["rupees"]
        peak = max(peak, equity)
        dd = min(dd, equity - peak)
    lines.append(f"max drawdown: {dd:.2f}")

    def _group(rows, key, value="rupees"):
        out = {}
        for r in rows:
            k = r[key]
            out.setdefault(k, [0, 0.0])
            out[k][0] += 1
            out[k][1] += r.get(value) or 0.0
        return out

    lines.append("\nper picture:")
    for k, (cnt, rs) in sorted(_group(trades, "picture").items()):
        lines.append(f"  {picture_label(k)}: {cnt} trades, {rs:.2f} rupees")
    if any(t.get("exit_strategy") for t in trades):
        lines.append("\nper exit strategy:")
        for k, (cnt, rs) in sorted(_group([t for t in trades if t.get("exit_strategy")], "exit_strategy").items()):
            wins_k = sum(1 for t in priced if t.get("exit_strategy") == k and t["rupees"] > 0)
            n_k = sum(1 for t in priced if t.get("exit_strategy") == k)
            wr = f"{wins_k / n_k * 100:.1f}%" if n_k else "n/a"
            lines.append(f"  {k}: {cnt} trades, {rs:.2f} rupees, win rate {wr}")
    lines.append("\nper exit reason:")
    for k, (cnt, rs) in sorted(_group(trades, "exit_reason").items()):
        lines.append(f"  {k}: {cnt} trades, {rs:.2f} rupees")
    lines.append("\nrejected signals by reason:")
    rej = {}
    for s in signals:
        if not s["valid"]:
            rej[s["reject_reason"]] = rej.get(s["reject_reason"], 0) + 1
    for k, cnt in sorted(rej.items()):
        lines.append(f"  {k}: {cnt}")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return "\n".join(lines)


def load_manual_levels(path):
    """CSV of date,price rows -> {date: [prices]}."""
    out = {}
    if not path or not os.path.exists(path):
        return out
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    for d, g in df.groupby("date"):
        out[d] = [float(x) for x in g["price"]]
    return out


def align_spot_fut(spot_df, fut_df):
    """Inner-join two candle frames on timestamp; returns (merged, dropped_count)."""
    s = spot_df.copy()
    f = fut_df.copy()
    s["timestamp"] = pd.to_datetime(s["timestamp"])
    f["timestamp"] = pd.to_datetime(f["timestamp"])
    merged = pd.merge(s, f, on="timestamp", suffixes=("_spot", "_fut"), how="inner")
    merged = merged.sort_values("timestamp").reset_index(drop=True)
    dropped = (len(s) - len(merged)) + (len(f) - len(merged))
    return merged, dropped


def split_merged_row(row):
    spot_c = {"timestamp": row["timestamp"], "open": row["open_spot"], "high": row["high_spot"],
              "low": row["low_spot"], "close": row["close_spot"], "volume": row.get("volume_spot", 0)}
    fut_c = {"timestamp": row["timestamp"], "open": row["open_fut"], "high": row["high_fut"],
             "low": row["low_fut"], "close": row["close_fut"], "volume": row.get("volume_fut", 0)}
    return spot_c, fut_c


# =============================================================================
# Dhan data helpers
# =============================================================================

def get_today_data(tsl, symbol, exchange, timeframe):
    df = tsl.get_historical_data(
        tradingsymbol=symbol,
        exchange=exchange,
        timeframe=str(timeframe)
    )
    if df is None or df.empty:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    today = now_ist().date()
    df["timestamp"] = to_naive_ist(df["timestamp"])
    df = df[df["timestamp"].dt.date == today]
    return df.reset_index(drop=True)


def to_naive_ist(series):
    """Dhan returns tz-aware IST timestamps; the engine and the live loop use naive IST."""
    ts = pd.to_datetime(series)
    if getattr(ts.dt, "tz", None) is not None:
        ts = ts.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    return ts


def get_spot_data(tsl, symbol, timeframe):
    return get_today_data(tsl, symbol, "INDEX", timeframe)


# ---- real order placement (used only by vwap_main's real-trade branch) ----

class OrderError(RuntimeError):
    """An order was rejected or its fill could not be read."""


def place_market_order(tsl, symbol, side, qty):
    """One MARKET intraday (MIS) order on NFO through Dhan_Tradehull. Returns
    {"order_id", "symbol", "side", "qty", "price"} with the executed price. Raises OrderError."""
    order_id = tsl.order_placement(tradingsymbol=symbol, exchange="NFO", quantity=int(qty),
                                   price=0, trigger_price=0, order_type="MARKET",
                                   transaction_type=side, trade_type="MIS")
    if not order_id:
        raise OrderError(f"order rejected: {side} {qty} {symbol}")
    try:
        price = float(tsl.get_executed_price(order_id))
    except (TypeError, ValueError):
        raise OrderError(f"no executed price for order {order_id} ({side} {qty} {symbol})")
    if price <= 0:
        raise OrderError(f"executed price {price} for order {order_id} ({side} {qty} {symbol})")
    log(f"ORDER {side} {qty} {symbol} -> id {order_id} filled {price:.2f}")
    return {"order_id": str(order_id), "symbol": symbol, "side": side, "qty": int(qty), "price": price}


def place_option_orders(tsl, legs, qty):
    """Place every leg [{side, symbol}] as a MARKET order, BUY legs first (hedge before the sold leg
    on entry; buy-back before the sell on exit). Returns {symbol: executed price}. Stops at the
    first failure and raises OrderError; legs already filled are reported in the message."""
    ordered = sorted(legs, key=lambda l: 0 if l["side"] == "BUY" else 1)
    fills = {}
    for l in ordered:
        try:
            fills[l["symbol"]] = place_market_order(tsl, l["symbol"], l["side"], qty)["price"]
        except OrderError as e:
            done = ", ".join(f"{k} @{v:.2f}" for k, v in fills.items()) or "none"
            raise OrderError(f"{e}; legs already filled: {done}") from e
    return fills


def place_super_order_leg(tsl, symbol, side, qty, target, stop_loss, trailing_jump=0.0):
    """MARKET entry with broker-managed target and stop-loss legs (Dhan super order); the stop-loss
    leg trails by `trailing_jump` premium points if given. Returns {"order_id", "price"} with the
    entry leg's executed price. Raises OrderError if rejected."""
    order_id = tsl.place_super_order(tradingsymbol=symbol, exchange="NFO", transaction_type=side,
                                     quantity=int(qty), order_type="MARKET", trade_type="MIS", price=0,
                                     target_price=float(target), stop_loss_price=float(stop_loss),
                                     trailing_jump=float(trailing_jump or 0.0))
    if not order_id:
        raise OrderError(f"super order rejected: {side} {qty} {symbol} target {target} stop {stop_loss}")
    try:
        price = float(tsl.get_executed_price(order_id))
    except (TypeError, ValueError):
        raise OrderError(f"no executed price for super order {order_id} ({side} {qty} {symbol})")
    if price <= 0:
        raise OrderError(f"executed price {price} for super order {order_id} ({side} {qty} {symbol})")
    log(f"SUPER ORDER {side} {qty} {symbol} -> id {order_id} filled {price:.2f} | "
        f"broker target {target:.2f} stop {stop_loss:.2f}" + (f" trailing {trailing_jump:.2f}" if trailing_jump else ""))
    return {"order_id": str(order_id), "price": price}


def modify_safety_legs(tsl, order_id, qty, target, stop_loss, trailing_jump=0.0):
    """Re-arm a super order's pending legs after a partial exit: new quantity, levels and trailing."""
    ok_t = tsl.modify_super_order(order_id=order_id, leg_name="TARGET_LEG", quantity=int(qty),
                                  order_type="LIMIT", target_price=float(target))
    ok_s = tsl.modify_super_order(order_id=order_id, leg_name="STOP_LOSS_LEG", quantity=int(qty),
                                  order_type="STOPMARKET", stop_loss_price=float(stop_loss),
                                  trailing_jump=float(trailing_jump or 0.0))
    if not (ok_t and ok_s):
        raise OrderError(f"could not modify safety legs of {order_id}")
    log(f"SAFETY LEGS {order_id}: qty {qty} target {target:.2f} stop {stop_loss:.2f}"
        + (f" trailing {trailing_jump:.2f}" if trailing_jump else ""))


def modify_safety_stop(tsl, order_id, qty, stop_loss, trailing_jump=0.0):
    """Re-point only the stop-loss leg (program trailing stop moved)."""
    ok = tsl.modify_super_order(order_id=order_id, leg_name="STOP_LOSS_LEG", quantity=int(qty),
                                order_type="STOPMARKET", stop_loss_price=float(stop_loss),
                                trailing_jump=float(trailing_jump or 0.0))
    if not ok:
        raise OrderError(f"could not modify stop-loss leg of {order_id}")
    log(f"SAFETY STOP {order_id}: qty {qty} stop {stop_loss:.2f}")


def cancel_safety_legs(tsl, order_id):
    """Cancel both pending legs; a leg that is already gone is not an error."""
    for leg in ("TARGET_LEG", "STOP_LOSS_LEG"):
        try:
            tsl.cancel_super_order(order_id=order_id, leg_name=leg)
        except Exception as e:
            log(f"cancel {leg} of {order_id}: {e}")


def safety_leg_fired(tsl, order_id):
    """(leg name, traded price) if the broker already filled the target or stop-loss leg of this
    super order, else None. Raises if the order list cannot be read."""
    for order in tsl.get_super_orders() or []:
        if str(order.get("orderId")) != str(order_id):
            continue
        for leg in order.get("legDetails") or []:
            if leg.get("legName") in ("TARGET_LEG", "STOP_LOSS_LEG") and str(leg.get("orderStatus", "")).upper() == "TRADED":
                price = leg.get("averageTradedPrice") or leg.get("price")
                return leg["legName"], float(price)
        return None
    return None


def get_spot_ltp(tsl, symbol="NIFTY"):
    """Current spot index LTP (tick exit path)."""
    data = tsl.get_ltp_data(names=[symbol])
    if symbol not in data or data[symbol] is None:
        raise RuntimeError(f"no LTP for {symbol}")
    return float(data[symbol])


def current_month_fut_symbol(symbol, instrument_df, today=None):
    """
    Dhan custom symbol (e.g. 'NIFTY DEC FUT') of the nearest index future that has not yet
    expired, taken from Dhan's instrument master. The calendar month is NOT used: after the
    monthly expiry (last Tuesday) and until month end, the current contract is next month's.
    Rolls to the next contract the day after expiry.
    """
    today = today or now_ist().date()
    df = instrument_df
    mask = ((df["SEM_EXM_EXCH_ID"] == "NSE")
            & (df["SEM_INSTRUMENT_NAME"] == "FUTIDX")
            & df["SEM_CUSTOM_SYMBOL"].astype(str).str.startswith(f"{symbol} ")
            & df["SEM_CUSTOM_SYMBOL"].astype(str).str.endswith(" FUT"))
    futs = df.loc[mask, ["SEM_CUSTOM_SYMBOL", "SEM_EXPIRY_DATE"]].copy()
    futs["expiry"] = pd.to_datetime(futs["SEM_EXPIRY_DATE"], errors="coerce").dt.date
    futs = futs.dropna(subset=["expiry"])
    live = futs[futs["expiry"] >= today].sort_values("expiry")
    if live.empty:
        raise ValueError(f"No unexpired {symbol} index future in the instrument master for {today}")
    return str(live.iloc[0]["SEM_CUSTOM_SYMBOL"])


def get_fut_data(tsl, symbol, timeframe, fut_symbol=None):
    fut_symbol = fut_symbol or current_month_fut_symbol(symbol, tsl.instrument_df)
    nifty_fut_df = get_today_data(tsl, fut_symbol, "NFO", timeframe)
    if nifty_fut_df.empty:
        return nifty_fut_df
    return add_vwap(nifty_fut_df)


def get_prev_day_levels(tsl, symbol="NIFTY"):
    """Previous trading day's spot high, low, close (auto levels mode)."""
    day = tsl.get_historical_data(tradingsymbol=symbol, exchange="INDEX", timeframe="DAY")
    if day is None or len(day) < 1:
        return []
    day['_date'] = pd.to_datetime(day['timestamp']).dt.date
    today = now_ist().date()
    prev_days = day[day['_date'] < today]
    if prev_days.empty:
        return []
    prev = prev_days.iloc[-1]
    return [float(prev['high']), float(prev['low']), float(prev['close'])]


def prev_day_gap(tsl, df, symbol="NIFTY"):
    """Kept for compatibility: (abs_gap, prev_open, prev_high, prev_low, prev_close)."""
    day = tsl.get_historical_data(tradingsymbol=symbol, exchange="INDEX", timeframe="DAY")
    if day is not None and len(day) >= 1 and df is not None and len(df):
        day['_date'] = pd.to_datetime(day['timestamp']).dt.date
        today = now_ist().date()
        prev_days = day[day['_date'] < today]
        if not prev_days.empty:
            prev = prev_days.iloc[-1]
            today_open = df.iloc[0]['open']
            abs_gap = abs(today_open - prev['close'])
            return abs_gap, prev['open'], prev['high'], prev['low'], prev['close']
    return None, None, None, None, None


def get_atm_data(tsl, symbol):
    atm_ce, atm_pe, atm_strike = tsl.ATM_Strike_Selection(Underlying=symbol, Expiry=0)
    return atm_ce, atm_pe, atm_strike


def get_otm_data(tsl, symbol, otm_count):
    otm_ce, otm_pe, ce_strike, pe_strike = tsl.OTM_Strike_Selection(
        Underlying=symbol, Expiry=0, OTM_count=otm_count
    )
    return otm_ce, otm_pe, ce_strike, pe_strike


def get_options_ltp(tsl, symbol, otm_count):
    otm_ce, otm_pe, _, _ = get_otm_data(tsl, symbol, otm_count)
    atm_ce, atm_pe, _ = get_atm_data(tsl, symbol)
    ltp_data = tsl.get_ltp_data(names=[atm_ce, atm_pe, otm_ce, otm_pe])
    return ltp_data[atm_ce], ltp_data[atm_pe], ltp_data[otm_ce], ltp_data[otm_pe]


def send_alert(tsl, cfg, message):
    """Print the alert. Telegram delivery is disabled for now; uncomment the block below to enable it."""
    print(message)
    # token, chat = cfg.get("telegram_bot_token"), cfg.get("telegram_chat_id")
    # if tsl is not None and token and chat:
    #     try:
    #         tsl.send_telegram_alert(message=message, receiver_chat_id=str(chat), bot_token=str(token))
    #     except Exception as e:
    #         log(f"telegram alert failed: {e}")
