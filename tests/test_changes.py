"""Behaviour changes requested after review: intraday force-close, IST clock,
futures contract resolution, paper mode, poll timing, replay-aware alerts."""
import datetime

import pandas as pd
import pytest

from conftest import make_day, feed, open_position
import vwap_helper as vh
from vwap_helper import VwapEngine


def _bar(ts, px, vol=0):
    return {"timestamp": pd.Timestamp(ts), "open": px, "high": px + 3, "low": px - 3, "close": px, "volume": vol}


def _engine_with_position(cfg, **kw):
    eng = VwapEngine(cfg, **kw)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    eng.day.spot = [_bar("2026-12-03 10:30", 25700.0)]
    eng.day.fut = [_bar("2026-12-03 10:30", 25820.0, 1000)]
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25500.0, bar_index=0)
    return eng


# ---- 2. every position closed by 15:15 IST ---------------------------------

def test_square_off_fires_on_candle_that_closes_at_square_off_time(cfg):
    """square_off_at 15:15 must act on the 15:10 candle (closes 15:15), not the 15:15 candle (closes 15:20)."""
    eng = _engine_with_position(cfg)
    eng.on_candle(_bar("2026-12-03 15:05", 25700.0), _bar("2026-12-03 15:05", 25820.0, 1000))
    assert eng.day.position is not None
    eng.on_candle(_bar("2026-12-03 15:10", 25700.0), _bar("2026-12-03 15:10", 25820.0, 1000))
    assert eng.day.position is None
    assert eng.trades[-1]["exit_reason"] == "square off"


def test_force_close_closes_open_position_at_last_close(cfg):
    eng = _engine_with_position(cfg)
    reason = eng.force_close(pd.Timestamp("2026-12-03 15:16"), "session end")
    assert reason == "session end"
    assert eng.day.position is None
    assert eng.trades[-1]["exit_reason"] == "session end"
    assert eng.trades[-1]["exit_fill"] == pytest.approx(25700.0)         # last spot close, no spot slippage


def test_force_close_is_noop_when_flat(cfg):
    eng = VwapEngine(cfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    assert eng.force_close(pd.Timestamp("2026-12-03 15:16"), "session end") is None
    assert eng.trades == []


def test_new_day_force_closes_position_left_open(cfg):
    """If the square-off candle never arrived, the position must not silently vanish at day change."""
    eng = _engine_with_position(cfg)
    eng.start_day(pd.Timestamp("2026-12-04").date(), [])
    assert len(eng.trades) == 1
    assert eng.trades[0]["exit_reason"] == "session end"
    assert eng.trades[0]["date"] == pd.Timestamp("2026-12-03").date()


# ---- 7. IST clock -----------------------------------------------------------

def test_now_ist_is_naive_and_offset_from_utc_by_530():
    now = vh.now_ist()
    assert now.tzinfo is None
    utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    assert abs((now - utc) - datetime.timedelta(hours=5, minutes=30)) < datetime.timedelta(seconds=5)


# ---- 8. poll until the just-closed candle arrives ---------------------------

def test_last_closed_candle_start():
    f = vh.last_closed_candle_start
    assert f(pd.Timestamp("2026-12-03 10:05:03"), 5) == pd.Timestamp("2026-12-03 10:00")
    assert f(pd.Timestamp("2026-12-03 10:04:59"), 5) == pd.Timestamp("2026-12-03 09:55")
    assert f(pd.Timestamp("2026-12-03 10:10:00"), 5) == pd.Timestamp("2026-12-03 10:05")


# ---- 6. futures contract: nearest unexpired, not calendar month --------------

def _instrument_master():
    return pd.DataFrame([
        {"SEM_EXM_EXCH_ID": "NSE", "SEM_INSTRUMENT_NAME": "FUTIDX", "SEM_CUSTOM_SYMBOL": "NIFTY DEC FUT",
         "SEM_TRADING_SYMBOL": "NIFTY-Dec2026-FUT", "SEM_EXPIRY_DATE": "2026-12-29"},
        {"SEM_EXM_EXCH_ID": "NSE", "SEM_INSTRUMENT_NAME": "FUTIDX", "SEM_CUSTOM_SYMBOL": "NIFTY JAN FUT",
         "SEM_TRADING_SYMBOL": "NIFTY-Jan2027-FUT", "SEM_EXPIRY_DATE": "2027-01-27"},
        {"SEM_EXM_EXCH_ID": "NSE", "SEM_INSTRUMENT_NAME": "FUTIDX", "SEM_CUSTOM_SYMBOL": "NIFTY FEB FUT",
         "SEM_TRADING_SYMBOL": "NIFTY-Feb2027-FUT", "SEM_EXPIRY_DATE": "2027-02-24"},
        {"SEM_EXM_EXCH_ID": "NSE", "SEM_INSTRUMENT_NAME": "FUTIDX", "SEM_CUSTOM_SYMBOL": "BANKNIFTY DEC FUT",
         "SEM_TRADING_SYMBOL": "BANKNIFTY-Dec2026-FUT", "SEM_EXPIRY_DATE": "2026-12-29"},
        {"SEM_EXM_EXCH_ID": "NSE", "SEM_INSTRUMENT_NAME": "OPTIDX", "SEM_CUSTOM_SYMBOL": "NIFTY 30 DEC 26000 CALL",
         "SEM_TRADING_SYMBOL": "NIFTY-Dec2026-26000-CE", "SEM_EXPIRY_DATE": "2026-12-30"},
    ])


def test_current_fut_symbol_before_expiry_is_this_month():
    assert vh.current_month_fut_symbol("NIFTY", _instrument_master(),
                                       datetime.date(2026, 12, 10)) == "NIFTY DEC FUT"


def test_current_fut_symbol_on_expiry_day_still_this_month():
    assert vh.current_month_fut_symbol("NIFTY", _instrument_master(),
                                       datetime.date(2026, 12, 29)) == "NIFTY DEC FUT"


def test_current_fut_symbol_after_expiry_rolls_to_next_month():
    assert vh.current_month_fut_symbol("NIFTY", _instrument_master(),
                                       datetime.date(2026, 12, 30)) == "NIFTY JAN FUT"


def test_current_fut_symbol_raises_when_no_contract():
    with pytest.raises(ValueError):
        vh.current_month_fut_symbol("NIFTY", _instrument_master(), datetime.date(2027, 3, 1))


# ---- 5. paper trade mode: exits are reported, not just entries --------------

def test_on_exit_callback_receives_each_exit(cfg):
    exits = []
    eng = _engine_with_position(cfg, on_exit=lambda row, ts: exits.append(row))
    eng.force_close(pd.Timestamp("2026-12-03 15:16"), "session end")
    assert len(exits) == 1
    assert exits[0]["reason"] == "session end" and exits[0]["lots"] == 1
    # flat exit, picture 2 (one option leg): per-lot cost plus 0.5 option slippage in and out
    assert exits[0]["rupees"] == pytest.approx(0.0 * 0.5 * 65 - 2 * 1 * 0.5 * 65 - 100)


def test_format_exit_line():
    row = {"lots": 1, "exit_fill": 25702.0, "points": -4.0, "rupees": -230.0, "reason": "session end"}
    line = vh.format_exit(row, pd.Timestamp("2026-12-03 15:16"), day_pnl=-230.0, direction=-1)
    assert line == "15:16 EXIT SELL session end | 1 lot at 25702.00 | -4.00 pts | -230 rupees | day -230"


# ---- restart mid-day must not re-alert old plans as fresh -------------------

def test_replay_flag_passed_to_alert_callback(cfg):
    seen = []
    eng = VwapEngine(cfg, on_alert=lambda plan, ts, replay: seen.append(replay))
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    eng.day.spot = [_bar("2026-12-03 10:30", 25700.0)]
    eng.day.fut = [_bar("2026-12-03 10:30", 25820.0, 1000)]
    eng.replay = True
    open_position(eng, bar_index=0)
    eng.force_close(pd.Timestamp("2026-12-03 10:35"), "test")
    eng.replay = False
    open_position(eng, bar_index=0)
    assert seen == [True, False]


def test_format_alert_marks_replay():
    plan = {"dir": -1, "picture": 2, "entry": 25640.0, "stop": 25675.0, "target1": 25570.0, "risk": 35.0, "lots": 1}
    assert vh.format_alert(plan, pd.Timestamp("2026-12-03 11:25")).startswith("11:25 SELL First pullback (picture 2)")
    assert vh.format_alert(plan, pd.Timestamp("2026-12-03 11:25"), replay=True).startswith("[REPLAY] 11:25 SELL")


# ---- 4. telegram disabled for now --------------------------------------------

def test_send_alert_does_not_call_telegram(cfg, capsys):
    class FakeTsl:
        called = False
        def send_telegram_alert(self, **kw):
            FakeTsl.called = True
    cfg = dict(cfg, telegram_bot_token="t", telegram_chat_id="c")
    vh.send_alert(FakeTsl(), cfg, "hello")
    assert "hello" in capsys.readouterr().out
    assert FakeTsl.called is False


# ---- minor: pullback pivot must use positions, not index labels -------------

def _pullback_day():
    rows, p, t = [], 25900.0, pd.Timestamp("2026-12-03 09:15")
    for _ in range(12):                                  # impulse down
        o, c = p, p - 15
        rows.append(dict(timestamp=t, open=o, high=o + 3, low=c - 2, close=c, volume=0))
        p, t = c, t + pd.Timedelta(minutes=5)
    for _ in range(3):                                   # slow pullback up
        o, c = p, p + 8
        rows.append(dict(timestamp=t, open=o, high=c + 1, low=o - 1, close=c, volume=0))
        p, t = c, t + pd.Timedelta(minutes=5)
    zone = p + 4
    o = p + 2                                            # trigger: touches zone, closes red below mid
    rows.append(dict(timestamp=t, open=o, high=zone - 3, low=o - 12, close=o - 10, volume=0))
    return pd.DataFrame(rows), [{"low": zone, "high": zone, "confirmations": 1, "is_vwap": False}]


def test_detect_pullback_finds_signal_on_range_index(cfg):
    df, zones = _pullback_day()
    sig = vh.detect_pullback("SELL", zones, df, cfg)
    assert sig is not None and sig["picture"] == 2 and sig["dir"] == -1


def test_detect_pullback_uses_positions_not_index_labels(cfg):
    df, zones = _pullback_day()
    shifted = df.copy()
    shifted.index = shifted.index + 1000                 # labels no longer equal positions
    assert vh.detect_pullback("SELL", zones, shifted, cfg) == vh.detect_pullback("SELL", zones, df, cfg)


# ---- live poll scheduling: one poll lands boundary_offset after every candle close ---------

def test_sleep_until_next_poll_lands_one_second_after_close():
    import vwap_main as vm
    f = vm._sleep_until_next_poll
    t = lambda hh, mm, ss, us=0: datetime.datetime(2026, 12, 3, hh, mm, ss, us)
    assert f(t(10, 4, 55), 3, 5, 1.0) == pytest.approx(3.0)          # regular poll, well clear of the close
    assert f(t(10, 4, 58), 3, 5, 1.0) == pytest.approx(3.0)          # 10:05:01 is exactly the offset poll
    assert f(t(10, 4, 59), 3, 5, 1.0) == pytest.approx(2.0)          # would land at 10:05:02: pulled to 10:05:01
    assert f(t(10, 4, 57), 3, 5, 1.0) == pytest.approx(4.0)          # would land at 10:05:00: pushed to 10:05:01
    assert f(t(10, 5, 0, 200000), 3, 5, 1.0) == pytest.approx(0.8)   # inside the window: wait for 10:05:01
    assert f(t(10, 5, 1), 3, 5, 1.0) == pytest.approx(3.0)
