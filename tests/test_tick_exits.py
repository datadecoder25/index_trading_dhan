"""Intra-candle exit path: while a position is open the live loop polls spot LTP every
tick_poll_seconds and exits the moment the stop or a target is hit, at that LTP."""
import datetime

import pandas as pd
import pytest

import vwap_helper as vh
import vwap_main as vm
from vwap_helper import VwapEngine
from conftest import make_day, feed, open_position

T = lambda s: pd.Timestamp(f"2026-12-03 {s}")  # noqa: E731


@pytest.fixture
def tcfg():
    # trailing off: these tests pin the spec's stop/target/half-book rules; trailing has its own suite
    return dict(vh.DEFAULT_CONFIG, levels_mode="manual", exit_mode="tick", exit_strategy="fixed")


def _engine(tcfg, n_candles=20):
    eng = VwapEngine(tcfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    spot, fut = make_day(n=n_candles, step=0.0)
    feed(eng, spot, fut)
    return eng


def test_default_exit_mode_is_tick():
    assert vh.DEFAULT_CONFIG["exit_mode"] == "tick"
    assert vh.DEFAULT_CONFIG["tick_poll_seconds"] == 2


def test_tick_stop_sell_exits_all_at_the_ltp(tcfg):
    eng = _engine(tcfg)
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=1, ts=T("10:50"))
    assert eng.on_tick(25734.9, T("10:52:03")) is None
    assert eng.on_tick(25735.0, T("10:52:05")) == "stop"
    t = eng.trades[-1]
    assert eng.day.position is None
    assert t["exit_fill"] == 25735.0                      # the LTP that triggered it
    assert t["exit_time"] == datetime.time(10, 52, 5)
    assert t["exit_reason"] == "stop"
    assert eng.day.losses == 1


def test_tick_target_buy_exits_all_at_the_ltp(tcfg):
    eng = _engine(tcfg)
    open_position(eng, direction=1, entry=25700.0, stop=25665.0, target1=25800.0, lots=1, ts=T("10:50"))
    assert eng.on_tick(25799.0, T("10:51:00")) is None
    assert eng.on_tick(25801.5, T("10:51:02")) == "target 1"
    t = eng.trades[-1]
    assert t["exit_fill"] == 25801.5 and t["exit_reason"] == "target 1"
    assert eng.day.losses == 0


def test_tick_half_book_then_target_two(tcfg):
    eng = _engine(tcfg)
    pos = open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, target2=25500.0,
                        lots=2, ts=T("10:50"))
    assert eng.on_tick(25599.0, T("10:53:00")) is None    # half booked, position stays open
    assert pos["lots_open"] == 1 and pos["half_booked"] and pos["stop"] == pos["fill"]
    assert eng.on_tick(25650.0, T("10:53:02")) is None    # between fill and target 2: nothing
    assert eng.on_tick(25499.0, T("10:54:00")) == "target 2"
    t = eng.trades[-1]
    assert t["lots"] == 2 and t["exit_reason"] == "target 1 (half) / target 2"


def test_tick_stop_at_fill_after_half_book(tcfg):
    eng = _engine(tcfg)
    pos = open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, target2=25500.0,
                        lots=2, ts=T("10:50"))
    eng.on_tick(25600.0, T("10:53:00"))
    assert eng.on_tick(pos["fill"], T("10:53:02")) == "stop"
    assert eng.trades[-1]["exit_reason"] == "target 1 (half) / stop"


def test_tick_mode_candle_close_never_exits_on_stop_bias_or_time(tcfg):
    """A candle closing far beyond the stop does not exit in tick mode; only ticks do."""
    eng = _engine(tcfg)
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=1, ts=T("10:50"),
                  bar_index=len(eng.day.spot) - 1)
    ts = eng.day.spot[-1]["timestamp"] + pd.Timedelta(minutes=5)
    for i in range(6):                                    # six candles, all closing 50 above the stop
        c = ts + pd.Timedelta(minutes=5 * i)
        spot_c = {"timestamp": c, "open": 25780.0, "high": 25790.0, "low": 25775.0, "close": 25785.0, "volume": 0}
        fut_c = {"timestamp": c, "open": 25900.0, "high": 25910.0, "low": 25895.0, "close": 25905.0, "volume": 1000}
        eng.on_candle(spot_c, fut_c)
    assert eng.day.position is not None
    assert eng.trades == []


def test_tick_mode_still_squares_off_at_session_end(tcfg):
    eng = VwapEngine(tcfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    spot, fut = make_day(n=75, step=0.0)
    feed(eng, spot, fut, upto=70)                         # up to the 15:00 candle
    open_position(eng, direction=-1, entry=spot[69]["close"], stop=spot[69]["close"] + 30,
                  target1=spot[69]["close"] - 100, ts=spot[69]["timestamp"], bar_index=69)
    feed(eng, spot[70:], fut[70:])
    assert eng.day.position is None
    assert eng.trades[-1]["exit_reason"] == "square off"
    assert eng.trades[-1]["exit_time"] == datetime.time(15, 10)


def test_no_new_entry_on_the_candle_of_a_tick_exit(tcfg):
    eng = _engine(tcfg)
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=1, ts=T("10:50"))
    eng.on_tick(25736.0, T("10:57:30"))                   # exits during the 10:55 candle
    assert eng.day.exit_candle == T("10:55")
    calls = []
    orig = vh.detect_pullback
    try:
        vh.detect_pullback = lambda *a, **k: calls.append(1) or None
        c = T("10:55")
        eng.on_candle({"timestamp": c, "open": 25700, "high": 25710, "low": 25690, "close": 25700, "volume": 0},
                      {"timestamp": c, "open": 25820, "high": 25830, "low": 25810, "close": 25820, "volume": 100})
        assert calls == []                                # detectors not even consulted on that candle
        c = T("11:00")
        eng.on_candle({"timestamp": c, "open": 25700, "high": 25710, "low": 25690, "close": 25700, "volume": 0},
                      {"timestamp": c, "open": 25820, "high": 25830, "low": 25810, "close": 25820, "volume": 100})
        assert calls == [1]                               # next candle is eligible again
    finally:
        vh.detect_pullback = orig


def test_replay_in_tick_mode_uses_candle_range(tcfg):
    """No past ticks on a mid-day restart: historical candles exit at the level if their range hit it."""
    eng = _engine(tcfg)
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=1, ts=T("10:50"),
                  bar_index=len(eng.day.spot) - 1)
    eng.replay = True
    c = eng.day.spot[-1]["timestamp"] + pd.Timedelta(minutes=5)
    eng.on_candle({"timestamp": c, "open": 25700, "high": 25740, "low": 25690, "close": 25710, "volume": 0},
                  {"timestamp": c, "open": 25820, "high": 25860, "low": 25810, "close": 25830, "volume": 100})
    eng.replay = False
    assert eng.trades[-1]["exit_reason"] == "stop" and eng.trades[-1]["exit_fill"] == 25735.0


def test_candle_mode_is_unchanged(tcfg):
    tcfg["exit_mode"] = "candle"
    eng = _engine(tcfg)
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=1, ts=T("10:50"),
                  bar_index=len(eng.day.spot) - 1)
    assert eng.on_tick(25800.0, T("10:51:00")) is None   # ticks are ignored in candle mode
    c = eng.day.spot[-1]["timestamp"] + pd.Timedelta(minutes=5)
    eng.on_candle({"timestamp": c, "open": 25700, "high": 25745, "low": 25690, "close": 25740, "volume": 0},
                  {"timestamp": c, "open": 25820, "high": 25860, "low": 25810, "close": 25830, "volume": 100})
    assert eng.trades[-1]["exit_reason"] == "stop"


def test_sleep_is_capped_at_tick_interval_while_in_position():
    now = datetime.datetime(2026, 12, 3, 10, 51, 10)
    assert vm._sleep_until_next_poll(now, 10, 5, 1) == 10
    assert vm._sleep_until_next_poll(now, 10, 5, 1, cap=2) == 2
    near_close = datetime.datetime(2026, 12, 3, 10, 54, 59, 500000)
    assert vm._sleep_until_next_poll(near_close, 10, 5, 1, cap=2) == pytest.approx(1.5)  # boundary wins
