"""Dashboard state, paper/live switch with confirmation, HTTP endpoints, and the executing pricer."""
import datetime
import json
import threading
import urllib.request

import pandas as pd
import pytest

import vwap_helper as vh
import vwap_dashboard as vd
import vwap_main as vm
from vwap_helper import VwapEngine
from conftest import make_day, feed, open_position
from test_options import FakeTsl, PRICES


# ---------------------------------------------------------------------------
# Switch
# ---------------------------------------------------------------------------

def test_switch_starts_in_paper_and_needs_confirmation_for_live():
    sw = vd.TradeModeSwitch()
    assert sw.mode == "paper"
    ok, msg = sw.request("live")
    assert not ok and sw.mode == "paper" and "LIVE" in msg
    ok, _ = sw.request("live", "live")                  # wrong case is not a confirmation
    assert not ok and sw.mode == "paper"
    ok, _ = sw.request("live", "LIVE")
    assert ok and sw.mode == "live"
    ok, _ = sw.request("paper")                         # back to paper needs nothing
    assert ok and sw.mode == "paper"


def test_switch_rejects_unknown_mode():
    sw = vd.TradeModeSwitch()
    ok, _ = sw.request("yolo", "LIVE")
    assert not ok and sw.mode == "paper"


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

@pytest.fixture
def dcfg():
    # fixed strategy: these tests drive target exits; the trail strategy has tests/test_trailing.py
    return dict(vh.DEFAULT_CONFIG, levels_mode="manual", exit_mode="tick", option_slippage_points=0.0,
                exit_strategy="fixed")


def _eng(dcfg, n):
    eng = VwapEngine(dcfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [25900.0])
    spot, fut = make_day(n=n, step=0.0)
    feed(eng, spot, fut)
    return eng, spot


def test_status_waiting_range_ready_buy_sell_stopped_exited(dcfg):
    eng = VwapEngine(dcfg)
    assert vd.status_of(eng, pd.Timestamp("2026-12-03 09:16"), dcfg) == "waiting"
    eng, spot = _eng(dcfg, 2)                                           # 09:15, 09:20: range not complete
    assert vd.status_of(eng, pd.Timestamp("2026-12-03 09:25"), dcfg) == "waiting"
    eng, spot = _eng(dcfg, 4)                                           # through 09:30: range complete, before 09:45
    assert vd.status_of(eng, pd.Timestamp("2026-12-03 09:35"), dcfg) == "waiting"
    eng, spot = _eng(dcfg, 8)                                           # 09:50
    assert vd.status_of(eng, pd.Timestamp("2026-12-03 09:55"), dcfg) == "range ready"
    open_position(eng, direction=1, entry=25800.0, stop=25770.0, target1=25900.0, ts=pd.Timestamp("2026-12-03 09:50"))
    assert vd.status_of(eng, pd.Timestamp("2026-12-03 09:56"), dcfg) == "buy"
    eng.on_tick(25769.0, pd.Timestamp("2026-12-03 09:57"))
    assert vd.status_of(eng, pd.Timestamp("2026-12-03 09:58"), dcfg) == "stopped out"
    open_position(eng, direction=-1, entry=25800.0, stop=25830.0, target1=25700.0, ts=pd.Timestamp("2026-12-03 10:00"))
    assert vd.status_of(eng, pd.Timestamp("2026-12-03 10:01"), dcfg) == "sell"
    eng.on_tick(25699.0, pd.Timestamp("2026-12-03 10:02"))
    assert vd.status_of(eng, pd.Timestamp("2026-12-03 10:03"), dcfg) == "exited"


# ---------------------------------------------------------------------------
# State snapshot
# ---------------------------------------------------------------------------

def test_snapshot_has_chart_position_option_and_trades(dcfg):
    sw = vd.TradeModeSwitch()
    tsl = FakeTsl(PRICES)
    eng = VwapEngine(dcfg, pricer=vm.TradePricer(tsl, dcfg, sw))
    eng.start_day(pd.Timestamp("2026-12-03").date(), [25900.0, 25500.0])
    spot, fut = make_day(n=10, step=0.0)
    feed(eng, spot, fut)
    open_position(eng, direction=-1, entry=25800.0, stop=25830.0, target1=25700.0, target2=25500.0, lots=2,
                  ts=spot[-1]["timestamp"])
    st = vd.DashboardState(dcfg, sw)
    st.add_log("hello")
    st.publish(eng, pd.Timestamp("2026-12-03 10:01"), spot_ltp=25790.0,
               option_live={FakeTsl.ATM_PE: 150.0}, fut_symbol="NIFTY DEC FUT")
    s = st.snapshot()
    json.dumps(s)                                                       # fully serialisable
    assert s["status"] == "sell" and s["mode"] == "paper"
    assert len(s["candles"]) == 10 and len(s["vwap"]) == 10
    assert s["range"]["complete"] and s["range"]["high"] is not None
    assert 25900.0 in s["levels"] and 25500.0 in s["levels"]
    assert s["position"]["stop"] == 25830.0 and s["position"]["target2"] == 25500.0
    assert s["position"]["execution"] == "paper"
    assert s["option"]["structure"] == "naked put buy"
    assert s["option"]["legs"][0]["ltp"] == 150.0
    assert s["option"]["unrealised"] == pytest.approx((150.0 - 142.5) * 65 * 2)
    assert s["spot_ltp"] == 25790.0 and s["fut_symbol"] == "NIFTY DEC FUT"
    assert s["log"] == ["hello"]
    # exit and the trade list fills in
    tsl.prices[FakeTsl.ATM_PE] = 160.0
    eng.on_tick(25699.0, pd.Timestamp("2026-12-03 10:05"))              # half book at target 1
    eng.on_tick(25499.0, pd.Timestamp("2026-12-03 10:06"))              # target 2
    st.publish(eng, pd.Timestamp("2026-12-03 10:06"))
    s = st.snapshot()
    assert s["status"] == "exited" and s["position"] is None
    assert len(s["trades"]) == 1 and s["trades"][0]["exit_reason"] == "target 1 (half) / target 2"
    assert s["day_pnl"] == pytest.approx(s["trades"][0]["rupees"])


def test_snapshot_mode_is_live_without_a_publish(dcfg):
    sw = vd.TradeModeSwitch()
    st = vd.DashboardState(dcfg, sw)
    assert st.snapshot()["mode"] == "paper"
    sw.request("live", "LIVE")
    assert st.snapshot()["mode"] == "live"                               # no publish in between


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

def _get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.status, r.read().decode()


def _post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def test_server_serves_page_state_and_mode_switch(dcfg):
    sw = vd.TradeModeSwitch()
    st = vd.DashboardState(dcfg, sw)
    changes = []
    srv = vd.DashboardServer(st, sw, port=0, on_mode_change=changes.append).start()
    try:
        code, html = _get(srv.url)
        assert code == 200 and "<canvas" in html and "Type LIVE to confirm" in html
        code, body = _get(srv.url + "api/state")
        assert code == 200 and json.loads(body)["mode"] == "paper"
        code, j = _post(srv.url + "api/mode", {"mode": "live"})
        assert code == 409 and not j["ok"] and sw.mode == "paper"
        code, j = _post(srv.url + "api/mode", {"mode": "live", "confirm": "LIVE"})
        assert code == 200 and j["ok"] and j["mode"] == "live" and sw.mode == "live"
        assert changes == ["live"]
        code, j = _post(srv.url + "api/mode", {"mode": "paper"})
        assert code == 200 and sw.mode == "paper"
    finally:
        srv.stop()


def test_server_404_for_unknown_path(dcfg):
    sw = vd.TradeModeSwitch()
    srv = vd.DashboardServer(vd.DashboardState(dcfg, sw), sw, port=0).start()
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            _get(srv.url + "nope")
        assert e.value.code == 404
    finally:
        srv.stop()


def test_dashboard_module_holds_no_order_code():
    import inspect
    src = inspect.getsource(vd)
    assert "order_placement(" not in src and "place_option_orders(" not in src
    assert not hasattr(vd, "place_option_orders") and not hasattr(vd, "DhanExecutor")


def test_snapshot_lists_todays_setups_taken_and_rejected(dcfg):
    """Every formation the detectors fire shows up: taken ones and rejected ones with the reason."""
    sw = vd.TradeModeSwitch()
    eng = VwapEngine(dcfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    zone = {"low": 25661.45, "high": 25661.45, "confirmations": 1, "is_vwap": True}
    eng.log_signal(pd.Timestamp("2026-12-03 10:35"), "SELL",
                   {"valid": False, "reject_reason": "below 2 to 1", "picture": 2, "dir": -1, "entry": 25639.0,
                    "stop": 25675.0, "target1": 25570.0, "target2": None, "risk": 36.0, "reward": 69.0, "lots": None,
                    "zone": zone})
    eng.log_signal(pd.Timestamp("2026-12-03 11:25"), "SELL",
                   {"valid": True, "reject_reason": "", "picture": 2, "dir": -1, "entry": 25640.0, "stop": 25675.0,
                    "target1": 25570.0, "target2": None, "risk": 35.0, "reward": 70.0, "lots": 1, "zone": zone})
    st = vd.DashboardState(dcfg, sw)
    st.publish(eng, pd.Timestamp("2026-12-03 11:26"))
    sg = st.snapshot()["signals"]
    assert [x["valid"] for x in sg] == [False, True]
    assert sg[0]["reject_reason"] == "below 2 to 1" and sg[0]["picture"] == "First pullback (picture 2)"
    assert sg[1]["entry"] == 25640.0 and sg[1]["lots"] == 1 and sg[1]["side"] == "SELL"
    assert "Setups today" in vd.page_html()


def test_taken_and_rejected_signals_both_reach_the_log(dcfg):
    seen = []
    vh.LOG_SINKS.append(seen.append)
    try:
        eng = VwapEngine(dcfg)
        eng.start_day(pd.Timestamp("2026-12-03").date(), [])
        zone = {"low": 25661.45, "high": 25661.45, "confirmations": 1, "is_vwap": True}
        eng.log_signal(pd.Timestamp("2026-12-03 10:35"), "SELL",
                       {"valid": False, "reject_reason": "stop too wide", "picture": 4, "dir": -1, "entry": 25639.0,
                        "stop": 25700.0, "target1": None, "target2": None, "risk": 61.0, "reward": None, "lots": None,
                        "zone": zone})
        eng.log_signal(pd.Timestamp("2026-12-03 11:25"), "BUY",
                       {"valid": True, "reject_reason": "", "picture": 3, "dir": 1, "entry": 25640.0, "stop": 25605.0,
                        "target1": 25710.0, "target2": None, "risk": 35.0, "reward": 70.0, "lots": 1, "zone": zone})
    finally:
        vh.LOG_SINKS.remove(seen.append)
    assert any("Failed breakout (picture 4) rejected: stop too wide" in l for l in seen)
    assert any("BUY VWAP reclaim (picture 3) TAKEN: entry 25640.00 stop 25605.00 target 25710.00 lots 1" in l for l in seen)


def test_snapshot_carries_the_forming_candle(dcfg):
    sw = vd.TradeModeSwitch()
    eng = VwapEngine(dcfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    st = vd.DashboardState(dcfg, sw)
    lc = {"t": pd.Timestamp("2026-12-03 10:05"), "o": 25700.0, "h": 25712.0, "l": 25694.0, "c": 25708.5}
    st.publish(eng, pd.Timestamp("2026-12-03 10:07:31"), spot_ltp=25708.5, live_candle=lc)
    s = st.snapshot()
    assert s["live_candle"]["t"] == "2026-12-03 10:05:00" and s["live_candle"]["c"] == 25708.5
    assert "forming" in vd.page_html()
