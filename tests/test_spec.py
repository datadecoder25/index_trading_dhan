"""The nine tests required by vwap-strategy-spec.md section 9."""
import pandas as pd
import pytest

from conftest import make_day, feed
from vwap_helper import (VwapEngine, plan_trade, build_zones, is_trigger, compute_bias,
                         add_vwap, DayState)


def _signal(direction, swing, zone_low, zone_high, confirmations=2):
    return {"picture": 2, "dir": direction, "swing": swing,
            "zone": {"low": zone_low, "high": zone_high, "confirmations": confirmations, "is_vwap": True}}


def _spot(close):
    return pd.DataFrame([{"timestamp": pd.Timestamp("2026-12-03 11:25"), "open": close, "high": close,
                          "low": close, "close": close, "volume": 0}])


# 1. 2 to 1 boundary, sell
def test_two_to_one_boundary_sell(cfg):
    # stop = max(swing, zone.high) + 10 = 25675 -> swing 25665
    sig = _signal(-1, swing=25665.0, zone_low=25660.0, zone_high=25665.0)
    ok = plan_trade(sig, [25570.0], {}, _spot(25640.0), cfg)
    assert ok["valid"] and ok["risk"] == 35.0 and ok["reward"] == 70.0
    bad = plan_trade(sig, [25570.0], {}, _spot(25639.0), cfg)
    assert not bad["valid"] and bad["reject_reason"] == "below 2 to 1"


# 2. Stop too wide
def test_stop_too_wide(cfg):
    sig = _signal(-1, swing=25645.0, zone_low=25640.0, zone_high=25645.0)   # stop 25655
    out = plan_trade(sig, [25400.0], {}, _spot(25600.0), cfg)
    assert not out["valid"] and out["reject_reason"] == "stop too wide"


# 3. Sizing
def test_sizing_full_vs_half(cfg):
    sig_full = _signal(-1, swing=25665.0, zone_low=25660.0, zone_high=25665.0, confirmations=2)
    sig_half = _signal(-1, swing=25665.0, zone_low=25660.0, zone_high=25665.0, confirmations=1)
    assert 35 * 0.5 * 65 == 1137.5
    assert plan_trade(sig_full, [25570.0], {}, _spot(25640.0), cfg)["lots"] == 1
    half = plan_trade(sig_half, [25570.0], {}, _spot(25640.0), cfg)
    assert not half["valid"] and half["reject_reason"] == "size below one lot"


# 4. Zone merge
def test_zone_merge(cfg):
    zones = build_zones({"vwap_spot": 25664.0}, [25661.45], 20.0)
    assert len(zones) == 1 and zones[0]["confirmations"] == 2
    assert zones[0]["low"] == 25661.45 and zones[0]["high"] == 25664.0
    zones = build_zones({"vwap_spot": 25700.0}, [25661.45], 20.0)
    assert len(zones) == 2 and all(z["confirmations"] == 1 for z in zones)


# 5. Trigger, sell
def test_trigger_sell(cfg):
    zone = {"low": 25661.45, "high": 25661.45, "confirmations": 1}
    c = {"high": 25655.0, "open": 25652.0, "close": 25640.0, "low": 25638.0}
    assert is_trigger(c, zone, -1, 10.0)
    c2 = dict(c, close=25650.0)
    assert not is_trigger(c2, zone, -1, 10.0)


# 6. Bias
def test_bias_sell_and_flat(cfg):
    fut = pd.DataFrame({"close": [100.0] * 6, "vwap": [110.0] * 6})
    assert compute_bias(fut, {"slope": -8.0, "crosses": 0}) == "SELL"
    assert compute_bias(fut, {"slope": -3.0, "crosses": 3}) == "FLAT"
    assert compute_bias(fut, {"slope": -3.0, "crosses": 1}) == "NONE"


# 7. No lookahead
def test_no_lookahead(cfg):
    spot, fut = make_day(step=-7.0)
    # Add a pullback so some signals appear: reverse the drift for a few bars.
    for i in range(20, 24):
        for row in (spot, fut):
            row[i]["close"] = row[i]["open"] + 15.0
            row[i]["high"] = row[i]["close"] + 5
    full = VwapEngine(cfg)
    full.start_day(pd.Timestamp("2026-12-03").date(), [25900.0, 25500.0])
    feed(full, spot, fut)
    for n in (25, 40, 60):
        part = VwapEngine(cfg)
        part.start_day(pd.Timestamp("2026-12-03").date(), [25900.0, 25500.0])
        feed(part, spot, fut, upto=n)
        cutoff = spot[n - 1]["timestamp"]
        assert part.signals == [s for s in full.signals if s["timestamp"] <= cutoff]


# 8. Daily limits
def test_daily_limits_after_two_losses(cfg):
    eng = VwapEngine(cfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    eng.day.losses = 2
    spot, fut = make_day(step=-7.0)
    feed(eng, spot, fut)
    assert eng.signals == [] and eng.trades == []


# 9. Stop priority
def test_hard_stop_beats_target(cfg):
    from conftest import open_position
    eng = VwapEngine(cfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    eng.day.spot = [{"timestamp": pd.Timestamp("2026-12-03 10:30"), "open": 25700.0, "high": 25705.0,
                     "low": 25695.0, "close": 25700.0, "volume": 0}]
    eng.day.fut = [dict(eng.day.spot[0], volume=1000)]
    p = open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, bar_index=0)
    # Wide candle covering both hard stop (25750) and target 1 (25600).
    c = {"timestamp": pd.Timestamp("2026-12-03 10:35"), "open": 25700.0, "high": 25760.0,
         "low": 25590.0, "close": 25700.0, "volume": 0}
    eng.on_candle(c, dict(c, volume=1000))
    assert eng.trades[-1]["exit_reason"] == "hard stop"
    assert eng.trades[-1]["exit_fill"] == pytest.approx(25750.0)
