"""Several indices in one process: per-instrument config views, the shared day governor, the
dashboard's per-instrument snapshot."""
import pandas as pd
import pytest

from conftest import make_day, feed
import vwap_helper as vh
from vwap_helper import VwapEngine, DayGovernor, instrument_configs, DEFAULT_CONFIG


def base():
    c = dict(DEFAULT_CONFIG)
    c.update(levels_mode="manual", exit_mode="candle", exit_strategy="fixed", max_trades_per_day=2)
    return c


# ---- instrument_configs ----------------------------------------------------

def test_no_instruments_block_means_the_single_symbol_config():
    c = base()
    out = instrument_configs(c)
    assert list(out) == ["NIFTY"] and out["NIFTY"] is c


def test_point_scale_multiplies_only_point_keys_and_overrides_win():
    c = base()
    c["instruments"] = {"NIFTY": None, "BANKNIFTY": {"point_scale": 2.5, "stop_buffer": 30, "lot_size": 30}}
    out = instrument_configs(c)
    assert list(out) == ["NIFTY", "BANKNIFTY"]
    b = out["BANKNIFTY"]
    assert b["symbol"] == "BANKNIFTY"
    assert b["max_stop"] == 125.0 and b["slope_min"] == 12.5 and b["touch_tolerance"] == 25.0
    assert b["trail_start_points"] == 50.0 and b["impulse_min"] == 150.0
    assert b["stop_buffer"] == 30.0          # explicit override, not 25
    assert b["lot_size"] == 30
    assert b["option_slippage_points"] == c["option_slippage_points"]      # premium points: not scaled
    assert b["risk_per_trade"] == c["risk_per_trade"]
    n = out["NIFTY"]
    assert n["symbol"] == "NIFTY" and n["max_stop"] == 50.0 and n["lot_size"] == 65


def test_manual_levels_belong_to_the_base_symbol_unless_an_instrument_lists_its_own():
    c = base()
    c["manual_supports"] = [25661.0]
    c["manual_resistances"] = [25798.0]
    c["instruments"] = {"NIFTY": {}, "BANKNIFTY": {"point_scale": 2.5}, "FINNIFTY": {"manual_supports": [27000]}}
    out = instrument_configs(c)
    assert out["NIFTY"]["manual_supports"] == [25661.0] and out["NIFTY"]["manual_resistances"] == [25798.0]
    assert out["BANKNIFTY"]["manual_supports"] == [] and out["BANKNIFTY"]["manual_resistances"] == []
    assert out["FINNIFTY"]["manual_supports"] == [27000.0] and out["FINNIFTY"]["manual_resistances"] == []


def test_instrument_views_see_live_changes_to_the_base_config():
    """The dashboard's exit-strategy toggle edits the base config; every instrument must see it."""
    c = base()
    c["instruments"] = {"NIFTY": {}, "BANKNIFTY": {"point_scale": 2.5}}
    out = instrument_configs(c)
    c["exit_strategy"] = "trail"
    assert out["BANKNIFTY"]["exit_strategy"] == "trail" and out["NIFTY"]["exit_strategy"] == "trail"
    out["BANKNIFTY"]["lot_size"] = 35        # a per-instrument write stays per-instrument
    assert c["lot_size"] == 65 and out["NIFTY"]["lot_size"] == 65


# ---- DayGovernor ------------------------------------------------------------

def plan(sym, close, rr, risk=30.0, confirmations=2):
    return {"valid": True, "reject_reason": "", "picture": 2, "dir": -1, "entry": close, "stop": close + risk,
            "hard_stop": close + risk + 15, "target1": close - rr * risk, "target2": None, "lots": 1,
            "risk": risk, "reward": rr * risk, "symbol": sym,
            "zone": {"low": close, "high": close, "confirmations": confirmations, "is_vwap": True}}


def two_engines():
    c = base()
    c["instruments"] = {"NIFTY": {}, "BANKNIFTY": {"point_scale": 2.5}}
    views = instrument_configs(c)
    engines = {s: VwapEngine(v) for s, v in views.items()}
    gov = DayGovernor(c, engines)
    for e in engines.values():
        e.start_day(pd.Timestamp("2026-12-03").date(), [])
    return c, engines, gov


def test_governor_enters_the_strongest_pending_plan_and_logs_the_rest_as_yielded():
    c, eng, gov = two_engines()
    ts = pd.Timestamp("2026-12-03 10:30")
    eng["NIFTY"].pending = {"plan": plan("NIFTY", 25700, rr=2.2), "ts": ts, "bar": 15, "bias": "SELL"}
    eng["BANKNIFTY"].pending = {"plan": plan("BANKNIFTY", 64000, rr=3.0), "ts": ts, "bar": 15, "bias": "SELL"}
    chosen = gov.resolve()
    assert chosen is eng["BANKNIFTY"]
    assert eng["BANKNIFTY"].day.position is not None and eng["NIFTY"].day.position is None
    assert eng["NIFTY"].pending is None and eng["BANKNIFTY"].pending is None
    n = eng["NIFTY"].signals[-1]
    assert n["valid"] is False and n["reject_reason"] == "yielded to BANKNIFTY (R:R 2.20 vs 3.00)"
    assert n["symbol"] == "NIFTY"
    b = eng["BANKNIFTY"].signals[-1]
    assert b["valid"] is True and b["symbol"] == "BANKNIFTY"
    assert gov.entry_block() == "position open on BANKNIFTY"


def test_governor_tie_break_prefers_more_confirmations_then_the_tighter_stop():
    c, eng, gov = two_engines()
    ts = pd.Timestamp("2026-12-03 10:30")
    eng["NIFTY"].pending = {"plan": plan("NIFTY", 25700, rr=2.5, confirmations=1), "ts": ts, "bar": 15, "bias": "SELL"}
    eng["BANKNIFTY"].pending = {"plan": plan("BANKNIFTY", 64000, rr=2.5, confirmations=2), "ts": ts, "bar": 15, "bias": "SELL"}
    assert gov.resolve() is eng["BANKNIFTY"]
    c, eng, gov = two_engines()
    eng["NIFTY"].pending = {"plan": plan("NIFTY", 25700, rr=2.5, risk=20.0), "ts": ts, "bar": 15, "bias": "SELL"}
    eng["BANKNIFTY"].pending = {"plan": plan("BANKNIFTY", 64000, rr=2.5, risk=60.0), "ts": ts, "bar": 15, "bias": "SELL"}
    assert gov.resolve() is eng["NIFTY"]


def test_day_limits_are_shared_across_instruments():
    c, eng, gov = two_engines()
    assert gov.entry_block() is None
    eng["NIFTY"].day.trades = 1
    eng["BANKNIFTY"].day.trades = 1
    assert gov.entry_block() == "max trades for the day"          # 2 across both, not per index
    eng["NIFTY"].day.trades = 0
    eng["BANKNIFTY"].day.trades = 0
    eng["NIFTY"].day.losses = 1
    eng["BANKNIFTY"].day.losses = 1
    assert gov.entry_block() == "max losses for the day"
    eng["NIFTY"].day.losses = 0
    eng["BANKNIFTY"].day.losses = 0
    eng["NIFTY"].day.pnl = -2500.0
    eng["BANKNIFTY"].day.pnl = -1500.0
    assert gov.entry_block() == "max daily loss"
    assert gov.totals() == {"trades": 0, "losses": 0, "pnl": -4000.0}


def test_engine_with_a_governor_skips_detection_while_the_other_index_is_in_a_trade():
    c, eng, gov = two_engines()
    spot, fut = make_day(n=30, step=-6.0)
    feed(eng["BANKNIFTY"], spot, fut, upto=16)
    from conftest import open_position
    open_position(eng["BANKNIFTY"], ts=pd.Timestamp("2026-12-03 10:30"))
    # NIFTY's engine, fed a trending day, must not even plan while BANKNIFTY holds the position
    feed(eng["NIFTY"], spot, fut, upto=30)
    assert eng["NIFTY"].signals == [] and eng["NIFTY"].pending is None


def test_engine_without_a_governor_behaves_as_before():
    c = base()
    e = VwapEngine(c)
    assert e.governor is None and e.symbol == "NIFTY"
    spot, fut = make_day(n=75, step=-3.0)
    e.start_day(pd.Timestamp("2026-12-03").date(), [25900.0, 25700.0, 25750.0])
    feed(e, spot, fut)
    for x in e.signals:
        assert x["symbol"] == "NIFTY"
    for t in e.trades:
        assert t["symbol"] == "NIFTY"


def test_format_alert_names_the_index_only_when_the_plan_carries_one():
    p = plan("BANKNIFTY", 64000, rr=3.0)
    line = vh.format_alert(p, pd.Timestamp("2026-12-03 10:30"))
    assert line.startswith("10:30 BANKNIFTY SELL First pullback")
    p.pop("symbol")
    assert vh.format_alert(p, pd.Timestamp("2026-12-03 10:30")).startswith("10:30 SELL First pullback")


# ---- dashboard --------------------------------------------------------------

def test_dashboard_publishes_one_snapshot_per_instrument_and_combined_trades():
    import vwap_dashboard as vd
    c, eng, gov = two_engines()
    spot, fut = make_day(n=20, step=0.0)
    feed(eng["NIFTY"], spot, fut)
    bspot = [dict(r, open=r["open"] * 2.5, high=r["high"] * 2.5, low=r["low"] * 2.5, close=r["close"] * 2.5) for r in spot]
    bfut = [dict(r, open=r["open"] * 2.5, high=r["high"] * 2.5, low=r["low"] * 2.5, close=r["close"] * 2.5) for r in fut]
    feed(eng["BANKNIFTY"], bspot, bfut)
    from conftest import open_position
    open_position(eng["BANKNIFTY"], entry=64500.0, stop=64575.0, target1=64250.0, ts=pd.Timestamp("2026-12-03 10:50"))
    eng["BANKNIFTY"].exit(1, 64250.0, "target 1", pd.Timestamp("2026-12-03 10:55"))
    open_position(eng["NIFTY"], ts=pd.Timestamp("2026-12-03 11:00"))
    st = vd.DashboardState(c, vd.TradeModeSwitch())
    st.publish(eng, pd.Timestamp("2026-12-03 11:01"), spot_ltp={"NIFTY": 25690.0},
               fut_symbol={"NIFTY": "NIFTY DEC FUT", "BANKNIFTY": "BANKNIFTY DEC FUT"},
               live_candle={"NIFTY": None, "BANKNIFTY": None})
    s = st.snapshot()
    assert s["symbols"] == ["NIFTY", "BANKNIFTY"]
    assert s["selected"] == "NIFTY"                              # the one holding the position
    assert s["symbol"] == "NIFTY" and s["position"]["side"] == "SELL" and s["spot_ltp"] == 25690.0
    inst = s["instruments"]
    assert inst["BANKNIFTY"]["fut_symbol"] == "BANKNIFTY DEC FUT" and inst["BANKNIFTY"]["position"] is None
    assert inst["BANKNIFTY"]["candles"][-1]["c"] == pytest.approx(25800.0 * 2.5)
    assert inst["BANKNIFTY"]["status"] == "exited" and inst["NIFTY"]["status"] == "sell"
    assert inst["BANKNIFTY"]["max_stop"] == 125.0 and inst["NIFTY"]["max_stop"] == 50.0
    assert [t["symbol"] for t in s["trades"]] == ["BANKNIFTY"]
    assert s["day_pnl"] == pytest.approx(eng["BANKNIFTY"].day.pnl + eng["NIFTY"].day.pnl)


def test_dashboard_publish_still_accepts_a_single_engine():
    import vwap_dashboard as vd
    c = base()
    e = VwapEngine(c)
    spot, fut = make_day(n=10)
    e.start_day(pd.Timestamp("2026-12-03").date(), [])
    feed(e, spot, fut)
    st = vd.DashboardState(c, vd.TradeModeSwitch())
    st.publish(e, pd.Timestamp("2026-12-03 10:01"), spot_ltp=25801.0, fut_symbol="NIFTY DEC FUT")
    s = st.snapshot()
    assert s["symbols"] == ["NIFTY"] and s["spot_ltp"] == 25801.0 and s["fut_symbol"] == "NIFTY DEC FUT"
    assert len(s["candles"]) == 10 and s["instruments"]["NIFTY"]["fut_symbol"] == "NIFTY DEC FUT"
