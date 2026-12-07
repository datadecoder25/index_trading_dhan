"""Manual support / resistance lists are merged into the level pool in every levels mode."""
import pandas as pd
import pytest

import vwap_helper as vh
from vwap_helper import VwapEngine, load_config, plan_trade


def _ind(or_complete=False, vwap_spot=25700.0):
    return {"vwap_spot": vwap_spot, "or_complete": or_complete, "or_high": 25850.0, "or_low": 25750.0}


def test_load_config_parses_lists_to_floats(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("manual_supports: [25500, '25450.5']\nmanual_resistances:\n  - 25900\n")
    cfg = load_config(str(p))
    assert cfg["manual_supports"] == [25500.0, 25450.5]
    assert cfg["manual_resistances"] == [25900.0]


def test_load_config_blank_lists_default_empty(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("manual_supports:\nmanual_resistances: []\n")
    cfg = load_config(str(p))
    assert cfg["manual_supports"] == []
    assert cfg["manual_resistances"] == []


@pytest.mark.parametrize("mode", ["auto", "manual"])
def test_current_levels_includes_manual_sr(mode):
    cfg = dict(vh.DEFAULT_CONFIG, levels_mode=mode,
               manual_supports=[25500.0, 25450.0], manual_resistances=[25900.0])
    eng = VwapEngine(cfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [25800.0])   # previous-day / file level
    levels = eng.current_levels(_ind(or_complete=True))
    assert {25500.0, 25450.0, 25900.0, 25800.0} <= set(levels)
    if mode == "auto":
        assert {25850.0, 25750.0} <= set(levels)       # opening range still present
    else:
        assert 25850.0 not in levels
    assert levels == sorted(set(levels))


def test_manual_support_becomes_target(cfg):
    """A sell plan with no auto level below entry picks the manual support as target 1."""
    cfg = dict(cfg, manual_supports=[25570.0, 25500.0], manual_resistances=[])
    eng = VwapEngine(cfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    levels = eng.current_levels(_ind())
    spot = pd.DataFrame([{"open": 25652.0, "high": 25655.0, "low": 25638.0, "close": 25640.0}])
    signal = {"picture": 2, "dir": -1, "swing": 25660.0,
              "zone": {"low": 25661.45, "high": 25661.45, "confirmations": 2}}   # full size
    plan = plan_trade(signal, levels, _ind(), spot, cfg)
    assert plan["valid"], plan["reject_reason"]
    assert plan["target1"] == 25570.0
    assert plan["target2"] == 25500.0
