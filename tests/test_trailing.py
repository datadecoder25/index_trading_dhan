"""Trailing stop. Program side: once the trade is `trail_start_points` in profit the stop follows the
best price at `trail_distance_points`, moving only in `trail_step_points` jumps. Broker side: the
super order's stop-loss leg trails by delta * trail_step_points, and is re-pointed whenever the
program moves its stop."""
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
def tcfg():
    return dict(vh.DEFAULT_CONFIG, levels_mode="manual", exit_mode="tick", option_slippage_points=0.0,
                exit_strategy="trail", trail_start_points=20.0, trail_distance_points=20.0, trail_step_points=5.0)


def _eng(tcfg):
    eng = VwapEngine(tcfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    spot, fut = make_day(n=10, step=0.0)
    feed(eng, spot, fut)
    return eng


def test_defaults():
    c = vh.DEFAULT_CONFIG
    assert c["exit_strategy"] == "hybrid"          # trail and fixed are the alternatives
    assert (c["trail_start_points"], c["trail_distance_points"], c["trail_step_points"]) == (20.0, 20.0, 5.0)


def test_buy_trailing_moves_in_steps_and_exits_as_trailing_stop(tcfg):
    eng = _eng(tcfg)
    pos = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25900.0, lots=1, ts=T("10:00"))
    assert eng.on_tick(25719.0, T("10:01")) is None and pos["stop"] == 25665.0     # 19 in profit: not yet
    assert eng.on_tick(25720.0, T("10:02")) is None and pos["stop"] == 25700.0     # 20: stop to hwm - 20
    assert eng.on_tick(25723.0, T("10:03")) is None and pos["stop"] == 25700.0     # +3 < step 5: hold
    assert eng.on_tick(25726.0, T("10:04")) is None and pos["stop"] == 25706.0     # +6 >= 5: move
    assert eng.on_tick(25710.0, T("10:05")) is None and pos["stop"] == 25706.0     # pullback: never lowers
    assert eng.on_tick(25705.5, T("10:06")) == "trailing stop"
    t = eng.trades[-1]
    assert t["exit_reason"] == "trailing stop" and t["exit_fill"] == 25705.5
    assert eng.day.losses == 0                                                     # a profitable exit


def test_sell_trailing_mirrors(tcfg):
    eng = _eng(tcfg)
    pos = open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25500.0, lots=1, ts=T("10:00"))
    eng.on_tick(25680.0, T("10:01"))
    assert pos["stop"] == 25700.0
    eng.on_tick(25660.0, T("10:02"))
    assert pos["stop"] == 25680.0
    assert eng.on_tick(25680.0, T("10:03")) == "trailing stop"


def test_original_stop_before_trailing_starts_is_a_plain_stop(tcfg):
    eng = _eng(tcfg)
    open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25900.0, lots=1, ts=T("10:00"))
    eng.on_tick(25710.0, T("10:01"))
    assert eng.on_tick(25664.0, T("10:02")) == "stop"


def test_trail_strategy_rides_through_the_targets(tcfg):
    """Ride the trend: target 1 and target 2 do not exit; only the trailing stop does."""
    eng = _eng(tcfg)
    pos = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25760.0, target2=25800.0, lots=2,
                        ts=T("10:00"))
    assert pos["exit_strategy"] == "trail"
    assert eng.on_tick(25761.0, T("10:01")) is None and not pos["half_booked"] and pos["lots_open"] == 2
    assert eng.on_tick(25801.0, T("10:02")) is None and pos["lots_open"] == 2
    assert eng.on_tick(25900.0, T("10:03")) is None and pos["stop"] == 25880.0
    assert eng.on_tick(25879.0, T("10:04")) == "trailing stop"
    t = eng.trades[-1]
    assert t["lots"] == 2 and t["exit_fill"] == 25879.0 and t["exit_strategy"] == "trail"


def test_fixed_strategy_takes_targets_and_never_trails(tcfg):
    tcfg["exit_strategy"] = "fixed"
    eng = _eng(tcfg)
    pos = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25760.0, target2=25800.0, lots=2,
                        ts=T("10:00"))
    assert pos["exit_strategy"] == "fixed"
    eng.on_tick(25740.0, T("10:01"))
    assert pos["stop"] == 25665.0                          # no trailing
    eng.on_tick(25761.0, T("10:02"))
    assert pos["half_booked"] and pos["stop"] == pos["fill"]
    assert eng.on_tick(25801.0, T("10:03")) == "target 2"
    assert eng.trades[-1]["exit_strategy"] == "fixed"


def test_strategy_is_stamped_at_entry_and_toggle_affects_new_trades_only(tcfg):
    eng = _eng(tcfg)
    pos = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25760.0, lots=1, ts=T("10:00"))
    ok, _ = vd.set_exit_strategy(tcfg, "fixed")            # the dashboard toggle edits the shared config
    assert ok and eng.cfg["exit_strategy"] == "fixed"
    assert eng.on_tick(25761.0, T("10:01")) is None        # open trail position still rides
    assert pos["stop"] == 25741.0
    eng.on_tick(25740.0, T("10:02"))
    pos2 = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25760.0, lots=1, ts=T("10:05"))
    assert pos2["exit_strategy"] == "fixed"
    assert eng.on_tick(25761.0, T("10:06")) == "target 1"


def test_set_exit_strategy_rejects_unknown():
    cfg = {"exit_strategy": "trail"}
    ok, msg = vd.set_exit_strategy(cfg, "yolo")
    assert not ok and cfg["exit_strategy"] == "trail"


def test_summary_groups_by_exit_strategy(tmp_path):
    trades = [{"picture": 2, "rupees": 500.0, "exit_reason": "trailing stop", "exit_strategy": "trail"},
              {"picture": 2, "rupees": -200.0, "exit_reason": "stop", "exit_strategy": "fixed"},
              {"picture": 3, "rupees": 300.0, "exit_reason": "target 1", "exit_strategy": "fixed"}]
    text = vh.write_summary(str(tmp_path / "s.txt"), [], trades)
    assert "per exit strategy:" in text
    assert "trail: 1 trades, 500.00 rupees, win rate 100.0%" in text
    assert "fixed: 2 trades, 100.00 rupees, win rate 50.0%" in text


def test_candle_mode_trails_on_candle_extremes(tcfg):
    tcfg["exit_mode"] = "candle"
    eng = _eng(tcfg)
    pos = open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25900.0, lots=1,
                        ts=eng.day.spot[-1]["timestamp"], bar_index=len(eng.day.spot) - 1)
    # futures stay above their VWAP (~25920 on this flat day) so the spec's bias stop does not fire
    c = eng.day.spot[-1]["timestamp"] + pd.Timedelta(minutes=5)
    eng.on_candle({"timestamp": c, "open": 25700, "high": 25740, "low": 25698, "close": 25730, "volume": 0},
                  {"timestamp": c, "open": 25930, "high": 25975, "low": 25928, "close": 25965, "volume": 100})
    assert pos["stop"] == 25720.0                          # high 25740 - 20, applied after the checks
    c += pd.Timedelta(minutes=5)
    eng.on_candle({"timestamp": c, "open": 25730, "high": 25735, "low": 25712, "close": 25715, "volume": 0},
                  {"timestamp": c, "open": 25965, "high": 25970, "low": 25945, "close": 25950, "volume": 100})
    assert eng.trades[-1]["exit_reason"] == "trailing stop"   # close 25715 < 25720


def test_dashboard_position_shows_trailing_flag(tcfg):
    eng = _eng(tcfg)
    sw = vd.TradeModeSwitch()
    open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25900.0, lots=1, ts=T("10:00"))
    eng.on_tick(25730.0, T("10:01"))
    st = vd.DashboardState(tcfg, sw)
    st.publish(eng, T("10:01"))
    p = st.snapshot()["position"]
    assert p["stop"] == 25710.0 and p["trailing"] is True


# ---------------------------------------------------------------------------
# Broker side
# ---------------------------------------------------------------------------

def test_super_order_carries_trailing_jump(tcfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES)
    vm.TradePricer(tsl, tcfg, sw).price_entry(dict(PLAN_SELL), T("11:25"))
    (s,) = tsl.supers.values()
    assert s["trailing_jump"] == 2.5                       # delta 0.5 * trail_step 5


def test_trailing_jump_zero_for_fixed_strategy(tcfg):
    tcfg["exit_strategy"] = "fixed"
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES)
    vm.TradePricer(tsl, tcfg, sw).price_entry(dict(PLAN_SELL), T("11:25"))
    (s,) = tsl.supers.values()
    assert s["trailing_jump"] == 0


def test_program_stop_move_repoints_broker_stop_leg(tcfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES, executed={(FakeTsl.ATM_PE, "BUY"): 142.5})
    pricer = vm.TradePricer(tsl, tcfg, sw)
    eng = VwapEngine(tcfg, pricer=pricer)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    open_position(eng, direction=-1, entry=25640.0, stop=25675.0, target1=25500.0, lots=1, ts=T("11:25"))
    eng.on_tick(25620.0, T("11:30"))                       # 20 in profit: stop -> 25640 (the entry)
    (m,) = tsl.modified
    assert m["leg"] == "STOP_LOSS_LEG" and m["qty"] == 65
    # put bought at 142.5; stop now at the entry => estimated 142.5, buffered 5 below => 137.5
    assert m["stop_loss"] == 137.5
    assert eng.day.position["option"]["safety"][FakeTsl.ATM_PE]["stop_loss"] == 137.5


def test_trail_strategy_parks_broker_target_far_away(tcfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES)
    vm.TradePricer(tsl, tcfg, sw).price_entry(dict(PLAN_SELL), T("11:25"))
    (s,) = tsl.supers.values()
    assert s["target"] == 142.5 * 5                        # bought put: target leg 5x the premium
    assert s["stop_loss"] == 120.0 and s["trailing_jump"] == 2.5


def test_fixed_strategy_keeps_estimated_broker_target(tcfg):
    tcfg["exit_strategy"] = "fixed"
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES)
    vm.TradePricer(tsl, tcfg, sw).price_entry(dict(PLAN_SELL), T("11:25"))
    (s,) = tsl.supers.values()
    assert s["target"] == 182.5 and s["trailing_jump"] == 0


def test_dashboard_toggle_endpoint_switches_strategy(tcfg):
    import json, urllib.request
    sw = vd.TradeModeSwitch()
    st = vd.DashboardState(tcfg, sw)
    srv = vd.DashboardServer(st, sw, port=0, cfg=tcfg).start()
    try:
        req = urllib.request.Request(srv.url + "api/exit_strategy", data=json.dumps({"exit_strategy": "fixed"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            assert json.loads(r.read())["exit_strategy"] == "fixed"
        assert tcfg["exit_strategy"] == "fixed"
        with urllib.request.urlopen(srv.url + "api/state", timeout=5) as r:
            assert json.loads(r.read())["exit_strategy"] == "fixed"
        with urllib.request.urlopen(srv.url, timeout=5) as r:
            assert "stratswitch" in r.read().decode()
    finally:
        srv.stop()
