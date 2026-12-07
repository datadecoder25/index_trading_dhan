"""Per-day activity JSON and restart restoration."""
import datetime
import json
import os
import sys
import types
import urllib.request

import pandas as pd
import pytest

import vwap_helper as vh
import vwap_dashboard as vd
import vwap_main as vm
from vwap_helper import VwapEngine
from conftest import make_day, open_position
from test_journal import _trade


def test_activity_records_and_reloads(tmp_path):
    a = vd.ActivityLog(str(tmp_path / "activity"))
    a.record("log", "09:40:01  Day start", when="2026-12-03 09:40:01")
    a.record("signal", "SELL picture 2 rejected: below 2 to 1", {"picture": 2}, when="2026-12-03 10:35:01")
    a.record("log", "next day", when="2026-12-04 09:16:00")
    assert sorted(os.listdir(tmp_path / "activity")) == ["2026-12-03.json", "2026-12-04.json"]
    b = vd.ActivityLog(str(tmp_path / "activity"))
    ev = b.events("2026-12-03")
    assert [e["type"] for e in ev] == ["log", "signal"] and ev[1]["data"] == {"picture": 2}
    assert b.events("2026-12-03", types=("log",))[0]["text"].endswith("Day start")
    assert b.days() == ["2026-12-03", "2026-12-04"]
    data = json.load(open(tmp_path / "activity" / "2026-12-03.json"))
    assert data["date"] == "2026-12-03" and len(data["events"]) == 2


def test_restore_log_prefills_dashboard_with_earlier_session(tmp_path):
    a = vd.ActivityLog(str(tmp_path / "activity"))
    for i in range(3):
        a.record("log", f"09:4{i}:01  line {i}", when=f"2026-12-03 09:4{i}:01")
    st = vd.DashboardState(dict(vh.DEFAULT_CONFIG), vd.TradeModeSwitch(), activity=a)
    assert st.restore_log("2026-12-03") == 3
    lines = list(st.log_lines)
    assert lines[:3] == ["09:40:01  line 0", "09:41:01  line 1", "09:42:01  line 2"]
    assert "restarted: 3 earlier log lines restored" in lines[3]
    assert st.restore_log("2026-12-02") == 0


def test_journal_skips_replayed_reconstructions(tmp_path):
    j = vd.TradeJournal(str(tmp_path / "journal.json"))
    assert j.record(_trade()) is True
    assert j.record(dict(_trade(exit_time="12:00:00"), replay=True)) is False
    assert j.days()[0]["trades"] == 1


def test_engine_marks_replayed_trades_and_signals():
    cfg = dict(vh.DEFAULT_CONFIG, levels_mode="manual", exit_mode="tick", exit_strategy="fixed")
    eng = VwapEngine(cfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    eng.replay = True
    open_position(eng, lots=1)
    c = pd.Timestamp("2026-12-03 10:35")
    eng.on_candle({"timestamp": c, "open": 25700, "high": 25740, "low": 25690, "close": 25710, "volume": 0},
                  {"timestamp": c, "open": 25820, "high": 25860, "low": 25810, "close": 25830, "volume": 100})
    eng.replay = False
    assert eng.trades[-1]["replay"] is True
    open_position(eng, lots=1, ts=pd.Timestamp("2026-12-03 11:00"))
    eng.on_tick(25736.0, pd.Timestamp("2026-12-03 11:01"))
    assert eng.trades[-1]["replay"] is False


def test_snapshot_trades_and_pnl_come_from_journal_across_restart(tmp_path):
    cfg = dict(vh.DEFAULT_CONFIG, levels_mode="manual", exit_mode="tick", exit_strategy="fixed")
    j = vd.TradeJournal(str(tmp_path / "journal.json"))
    j.record(_trade(date="2026-12-03", rupees=1500.0))                 # recorded by the earlier session
    eng = VwapEngine(cfg, on_trade=j.record)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    eng.replay = True                                                   # the restart replays the day
    open_position(eng, lots=1)
    c = pd.Timestamp("2026-12-03 10:35")
    eng.on_candle({"timestamp": c, "open": 25700, "high": 25740, "low": 25690, "close": 25710, "volume": 0},
                  {"timestamp": c, "open": 25820, "high": 25860, "low": 25810, "close": 25830, "volume": 100})
    eng.replay = False
    st = vd.DashboardState(cfg, vd.TradeModeSwitch(), journal=j)
    st.publish(eng, pd.Timestamp("2026-12-03 10:40"))
    s = st.snapshot()
    assert len(s["trades"]) == 1 and s["trades"][0]["rupees"] == 1500.0   # the priced one, not the replay


def test_activity_endpoint(tmp_path):
    cfg = dict(vh.DEFAULT_CONFIG, output_dir=str(tmp_path))
    a = vd.ActivityLog(str(tmp_path / "activity"))
    a.record("log", "hello", when="2026-12-03 09:40:01")
    sw = vd.TradeModeSwitch()
    st = vd.DashboardState(cfg, sw, activity=a)
    srv = vd.DashboardServer(st, sw, port=0, cfg=cfg).start()
    try:
        with urllib.request.urlopen(srv.url + "api/activity", timeout=5) as r:
            assert json.loads(r.read())["days"] == ["2026-12-03"]
        with urllib.request.urlopen(srv.url + "api/activity?date=2026-12-03", timeout=5) as r:
            d = json.loads(r.read())
        assert d["events"][0]["text"] == "hello"
    finally:
        srv.stop()
