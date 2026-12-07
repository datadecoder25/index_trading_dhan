import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from vwap_helper import DEFAULT_CONFIG, VwapEngine  # noqa: E402


@pytest.fixture
def cfg():
    c = dict(DEFAULT_CONFIG)
    c["levels_mode"] = "manual"
    c["exit_mode"] = "candle"       # spec section 5/9 tests are written against candle-close management
    c["exit_strategy"] = "fixed"    # the spec's rules; the trail strategy is covered in tests/test_trailing.py
    return c


def make_day(date="2026-12-03", n=75, start=25800.0, step=0.0, basis=120.0, volume=50000):
    """Synthetic flat/trending day: returns (spot_rows, fut_rows) as lists of candle dicts."""
    ts = pd.date_range(f"{date} 09:15", periods=n, freq="5min")
    spot, fut = [], []
    p = start
    for t in ts:
        o, c = p, p + step
        h, l = max(o, c) + 5, min(o, c) - 5
        spot.append({"timestamp": t, "open": o, "high": h, "low": l, "close": c, "volume": 0})
        fut.append({"timestamp": t, "open": o + basis, "high": h + basis, "low": l + basis,
                    "close": c + basis, "volume": volume})
        p = c
    return spot, fut


def feed(engine, spot, fut, upto=None):
    for i, (s, f) in enumerate(zip(spot, fut)):
        if upto is not None and i >= upto:
            break
        engine.on_candle(s, f)


def open_position(engine, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0,
                  target2=None, lots=1, ts=pd.Timestamp("2026-12-03 10:30"), bar_index=15):
    plan = {"valid": True, "reject_reason": "", "picture": 2, "dir": direction, "entry": entry,
            "stop": stop, "hard_stop": stop + direction * -1 * 0 + (15.0 if direction == -1 else -15.0),
            "target1": target1, "target2": target2, "lots": lots,
            "risk": abs(entry - stop), "reward": abs(target1 - entry),
            "zone": {"low": entry, "high": entry, "confirmations": 2, "is_vwap": True}}
    engine.enter(plan, ts, bar_index)
    return engine.day.position
