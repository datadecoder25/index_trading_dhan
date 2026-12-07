"""Hybrid exit strategy: 1 lot -> fixed (exit all at target 1, no trailing). 2+ lots -> half at target 1,
stop to the fill, the rest trails with no target 2. No trailing before target 1."""
import pandas as pd
import pytest

import vwap_helper as vh
import vwap_dashboard as vd
import vwap_main as vm
from vwap_helper import VwapEngine
from conftest import make_day, feed, open_position
from test_options import FakeTsl, PRICES
from test_safety_net import SuperTsl, PLAN_SELL

T = lambda s: pd.Timestamp(f"2026-12-03 {s}")  # noqa: E731


@pytest.fixture
def hcfg():
    return dict(vh.DEFAULT_CONFIG, levels_mode="manual", exit_mode="tick", option_slippage_points=0.0,
                exit_strategy="hybrid", trail_start_points=20.0, trail_distance_points=20.0, trail_step_points=5.0)


def _eng(hcfg):
    eng = VwapEngine(hcfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    spot, fut = make_day(n=10, step=0.0)
    feed(eng, spot, fut)
    return eng


def test_hybrid_is_the_default():
    assert vh.DEFAULT_CONFIG["exit_strategy"] == "hybrid"


def test_one_lot_exits_all_at_target_one_without_trailing(hcfg):
    eng = _eng(hcfg)
    pos = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25760.0, target2=25800.0, lots=1,
                        ts=T("10:00"))
    assert pos["exit_strategy"] == "hybrid"
    eng.on_tick(25745.0, T("10:01"))
    assert pos["stop"] == 25665.0                          # 45 in profit, still no trailing
    assert eng.on_tick(25760.0, T("10:02")) == "target 1"
    t = eng.trades[-1]
    assert t["lots"] == 1 and t["exit_reason"] == "target 1" and t["exit_strategy"] == "hybrid"


def test_two_lots_half_at_t1_stop_to_fill_then_trail(hcfg):
    eng = _eng(hcfg)
    pos = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25760.0, target2=25800.0, lots=2,
                        ts=T("10:00"))
    eng.on_tick(25745.0, T("10:01"))
    assert pos["stop"] == 25665.0 and not pos["trailing"]  # no trailing before target 1
    assert eng.on_tick(25761.0, T("10:02")) is None
    assert pos["half_booked"] and pos["lots_open"] == 1 and pos["stop"] == pos["fill"] == 25700.0
    assert eng.on_tick(25801.0, T("10:03")) is None       # target 2 does NOT exit: the rest trails
    assert pos["lots_open"] == 1 and pos["stop"] == 25781.0 and pos["trailing"]
    assert eng.on_tick(25790.0, T("10:04")) is None       # pullback inside the trail
    assert eng.on_tick(25780.0, T("10:05")) == "trailing stop"
    t = eng.trades[-1]
    assert t["lots"] == 2 and t["exit_reason"] == "target 1 (half) / trailing stop"


def test_two_lots_half_books_even_without_target_two(hcfg):
    eng = _eng(hcfg)
    pos = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25760.0, target2=None, lots=2,
                        ts=T("10:00"))
    eng.on_tick(25761.0, T("10:01"))
    assert pos["half_booked"] and pos["lots_open"] == 1 and pos["stop"] == pos["fill"]


def test_stop_at_fill_protects_the_rest_before_trailing_starts(hcfg):
    eng = _eng(hcfg)
    pos = open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25640.0, lots=2, ts=T("10:00"))
    eng.on_tick(25639.0, T("10:01"))                       # half booked; hwm reset to 25639
    assert pos["stop"] == pos["fill"]
    eng.on_tick(25630.0, T("10:02"))                       # 70 from fill, 9 below hwm: trail 25650 is tighter than fill
    assert pos["stop"] == 25650.0
    assert eng.on_tick(25651.0, T("10:03")) == "trailing stop"


def test_three_lots_half_is_one_then_two_trail(hcfg):
    eng = _eng(hcfg)
    pos = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25760.0, lots=3, ts=T("10:00"))
    eng.on_tick(25761.0, T("10:01"))
    assert pos["lots_open"] == 2 and pos["half_booked"]


def test_candle_mode_hybrid(hcfg):
    hcfg["exit_mode"] = "candle"
    eng = _eng(hcfg)
    pos = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25760.0, target2=25900.0, lots=2,
                        ts=eng.day.spot[-1]["timestamp"], bar_index=len(eng.day.spot) - 1)
    c = eng.day.spot[-1]["timestamp"] + pd.Timedelta(minutes=5)
    fut = lambda o, h, l, cl: {"timestamp": c, "open": o, "high": h, "low": l, "close": cl, "volume": 100}  # noqa: E731
    eng.on_candle({"timestamp": c, "open": 25700, "high": 25765, "low": 25698, "close": 25750, "volume": 0},
                  fut(25930, 25995, 25928, 25980))
    # half-booked at 25760 inside this candle; with no exit on the candle the remainder then trails off
    # the candle's 25765 high (after the checks), so the stop is already 25745 rather than the fill
    assert pos["half_booked"] and pos["lots_open"] == 1 and pos["stop"] == 25745.0
    c += pd.Timedelta(minutes=5)
    eng.on_candle({"timestamp": c, "open": 25750, "high": 25905, "low": 25748, "close": 25890, "volume": 0},
                  fut(25980, 26135, 25978, 26120))
    assert pos["lots_open"] == 1                           # target 2 ignored
    assert pos["stop"] == 25885.0                          # trailed off the 25905 high after the checks
    c += pd.Timedelta(minutes=5)
    # low stays above the hard stop (trailed stop 25885 - 15 = 25870); the close under 25885 is the trailing stop
    eng.on_candle({"timestamp": c, "open": 25890, "high": 25892, "low": 25876, "close": 25880, "volume": 0},
                  fut(26120, 26122, 26106, 26110))
    assert eng.trades[-1]["exit_reason"] == "target 1 (half) / trailing stop"


def test_selector_accepts_hybrid():
    cfg = {"exit_strategy": "trail"}
    ok, _ = vd.set_exit_strategy(cfg, "hybrid")
    assert ok and cfg["exit_strategy"] == "hybrid"


# ---------------------------------------------------------------------------
# Broker legs: fixed until the half-book, then trailing for the rest
# ---------------------------------------------------------------------------

def test_broker_legs_start_fixed_then_rearm_as_trailing_after_half_book(hcfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES, executed={(FakeTsl.ATM_PE, "BUY"): 142.5})
    pricer = vm.TradePricer(tsl, hcfg, sw)
    plan = dict(PLAN_SELL, lots=2, target2=None)
    opt = pricer.price_entry(plan, T("11:25"))
    (oid, s), = tsl.supers.items()
    assert s["target"] == 182.5 and s["stop_loss"] == 120.0 and s["trailing_jump"] == 0   # fixed shape, qty 130
    assert s["qty"] == 130
    pricer.price_exit(opt, 1, T("11:45"))                  # half out by the program
    pricer.on_half_book(opt, lots_open=1, stop=25640.0, target=None, entry=25640.0)
    mods = {m["leg"]: m for m in tsl.modified}
    assert mods["STOP_LOSS_LEG"]["qty"] == 65 and mods["STOP_LOSS_LEG"]["stop_loss"] == 137.5   # fill level - 5
    assert mods["STOP_LOSS_LEG"]["trailing_jump"] == 2.5                                        # trailing now on
    assert mods["TARGET_LEG"]["target"] == 142.5 * 5                                            # parked far away


def test_one_lot_hybrid_broker_legs_stay_fixed(hcfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES)
    vm.TradePricer(tsl, hcfg, sw).price_entry(dict(PLAN_SELL), T("11:25"))
    (s,) = tsl.supers.values()
    assert s["target"] == 182.5 and s["trailing_jump"] == 0
