"""Per-day trade journal: persisted to the output folder, reloaded on start, shown on the dashboard
with day summaries, per-day notes and per-trade notes."""
import datetime
import json
import urllib.request

import pandas as pd
import pytest

import vwap_helper as vh
import vwap_dashboard as vd
from vwap_dashboard import TradeJournal
from vwap_helper import VwapEngine
from conftest import open_position


def _trade(date="2026-12-03", rupees=500.0, reason="target 1", strategy="hybrid", exit_time="11:03:12"):
    return {"date": datetime.date.fromisoformat(date), "entry_time": datetime.time(10, 55),
            "exit_time": datetime.time.fromisoformat(exit_time), "picture": 2, "dir": -1, "fill": 25700.0,
            "exit_fill": 25640.0, "stop": 25735.0, "target1": 25640.0, "lots": 1, "points": 60.0,
            "rupees": rupees, "exit_reason": reason, "structure": "long_put",
            "legs": "BUY NIFTY 09 DEC 25650 PUT 142.50 -> 180.50", "amount": 9262.5, "charges": 73.9,
            "rupee_model": "option", "exit_strategy": strategy, "execution": "paper"}


def test_record_persist_and_reload(tmp_path):
    j = TradeJournal(str(tmp_path / "journal.json"))
    j.record(_trade())
    j.record(_trade(rupees=-300.0, reason="stop", exit_time="12:30:00"))
    j.record(_trade(date="2026-12-04", rupees=800.0, strategy="trail", reason="trailing stop"))
    assert (tmp_path / "journal.json").exists()
    j2 = TradeJournal(str(tmp_path / "journal.json"))          # fresh load from disk
    days = j2.days()
    assert [d["date"] for d in days] == ["2026-12-04", "2026-12-03"]   # newest first
    d3 = [d for d in days if d["date"] == "2026-12-03"][0]
    assert d3["trades"] == 2 and d3["wins"] == 1 and d3["rupees"] == pytest.approx(200.0)
    assert d3["by_strategy"] == {"hybrid": {"trades": 2, "rupees": 200.0}}
    detail = j2.day("2026-12-03")
    assert len(detail["trades"]) == 2 and detail["trades"][0]["exit_time"] == "11:03:12"
    assert detail["trades"][0]["rupees"] == 500.0 and detail["notes"] == ""


def test_duplicate_trade_is_not_recorded_twice(tmp_path):
    j = TradeJournal(str(tmp_path / "journal.json"))
    j.record(_trade())
    j.record(_trade())
    assert j.days()[0]["trades"] == 1


def test_notes_for_day_and_trade(tmp_path):
    j = TradeJournal(str(tmp_path / "journal.json"))
    j.record(_trade())
    ok, _ = j.set_day_notes("2026-12-03", "Choppy open, VWAP flat till 11.")
    assert ok
    ok, _ = j.set_trade_note("2026-12-03", 0, "Entered a candle late.")
    assert ok
    ok, msg = j.set_trade_note("2026-12-03", 5, "x")
    assert not ok and "no trade" in msg
    ok, msg = j.set_day_notes("2030-01-01", "x")
    assert ok                                                   # notes allowed on a day with no trades yet
    j2 = TradeJournal(str(tmp_path / "journal.json"))
    d = j2.day("2026-12-03")
    assert d["notes"].startswith("Choppy") and d["trades"][0]["note"] == "Entered a candle late."


def test_unpriced_trades_are_kept_but_excluded_from_rupees(tmp_path):
    j = TradeJournal(str(tmp_path / "journal.json"))
    j.record(_trade(rupees=None, reason="stop"))
    j.record(_trade(rupees=100.0, exit_time="12:00:00"))
    d = j.days()[0]
    assert d["trades"] == 2 and d["unpriced"] == 1 and d["rupees"] == 100.0 and d["wins"] == 1


def test_engine_on_trade_feeds_the_journal(tmp_path):
    cfg = dict(vh.DEFAULT_CONFIG, levels_mode="manual", exit_mode="tick", exit_strategy="fixed")
    j = TradeJournal(str(tmp_path / "journal.json"))
    eng = VwapEngine(cfg, on_trade=j.record)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=1)
    eng.on_tick(25599.0, pd.Timestamp("2026-12-03 11:00"))
    d = j.day("2026-12-03")
    assert len(d["trades"]) == 1 and d["trades"][0]["exit_reason"] == "target 1"
    assert d["trades"][0]["execution"] == "backtest" and d["trades"][0]["exit_strategy"] == "fixed"   # no pricer


def test_snapshot_and_endpoints(tmp_path):
    cfg = dict(vh.DEFAULT_CONFIG, levels_mode="manual", output_dir=str(tmp_path))
    sw = vd.TradeModeSwitch()
    j = TradeJournal(str(tmp_path / "journal.json"))
    j.record(_trade())
    st = vd.DashboardState(cfg, sw, journal=j)
    snap = st.snapshot()
    assert snap["journal"][0]["date"] == "2026-12-03" and snap["journal"][0]["rupees"] == 500.0
    srv = vd.DashboardServer(st, sw, port=0, cfg=cfg, journal=j).start()
    try:
        with urllib.request.urlopen(srv.url + "api/journal?date=2026-12-03", timeout=5) as r:
            d = json.loads(r.read())
        assert d["date"] == "2026-12-03" and len(d["trades"]) == 1
        req = urllib.request.Request(srv.url + "api/journal/notes",
                                     data=json.dumps({"date": "2026-12-03", "notes": "good day"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            assert json.loads(r.read())["ok"]
        req = urllib.request.Request(srv.url + "api/journal/notes",
                                     data=json.dumps({"date": "2026-12-03", "index": 0, "note": "late entry"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            assert json.loads(r.read())["ok"]
        assert j.day("2026-12-03")["notes"] == "good day" and j.day("2026-12-03")["trades"][0]["note"] == "late entry"
        with urllib.request.urlopen(srv.url, timeout=5) as r:
            html = r.read().decode()
        assert "Trade journal" in html and "journal" in html
    finally:
        srv.stop()


def test_trade_row_carries_execution():
    cfg = dict(vh.DEFAULT_CONFIG, levels_mode="manual", exit_mode="tick", exit_strategy="fixed")
    eng = VwapEngine(cfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    open_position(eng, lots=1)
    eng.on_tick(25736.0, pd.Timestamp("2026-12-03 11:00"))
    assert eng.trades[-1]["execution"] == "backtest"             # no pricer: delta-estimate backtest
    assert "execution" in vh.TRADE_COLUMNS
    # with a pricer the label follows the position: paper here
    from test_options import FakeTsl, PRICES
    import vwap_dashboard as vd, vwap_main as vm
    cfg2 = dict(cfg, option_slippage_points=0.0)
    eng2 = VwapEngine(cfg2, pricer=vm.TradePricer(FakeTsl(PRICES), cfg2, vd.TradeModeSwitch()))
    eng2.start_day(pd.Timestamp("2026-12-03").date(), [])
    open_position(eng2, lots=1)
    eng2.on_tick(25736.0, pd.Timestamp("2026-12-03 11:00"))
    assert eng2.trades[-1]["execution"] == "paper"
