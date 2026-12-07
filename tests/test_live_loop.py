"""Drive run_live with a fake Dhan client and a fake IST clock: no network, no sleeping."""
import datetime
import json
import sys
import types

import pandas as pd
import pytest

from conftest import make_day, open_position
import vwap_helper as vh
import vwap_main as vm

# A fixed weekday: the loop refuses to trade on weekends, and the real date may be one.
TODAY = datetime.date(2026, 12, 3)          # Thursday
PUBLISH_DELAY = 20          # seconds after a candle closes before the fake broker publishes it (default)


class FakeClock:
    def __init__(self, start):
        self.now = start

    def sleep(self, secs):
        self.now += datetime.timedelta(seconds=secs)


class FakeTradehull:
    """Publishes 5-minute candles PUBLISH_DELAY seconds after they close, up to `last_published`."""
    instances = []

    def __init__(self, client, token):
        self.clock = FakeTradehull.clock
        self.spot, self.fut = FakeTradehull.data
        self.instrument_df = pd.DataFrame([{
            "SEM_EXM_EXCH_ID": "NSE", "SEM_INSTRUMENT_NAME": "FUTIDX",
            "SEM_CUSTOM_SYMBOL": "NIFTY XYZ FUT", "SEM_TRADING_SYMBOL": "NIFTY-X-FUT",
            "SEM_EXPIRY_DATE": str(TODAY + datetime.timedelta(days=20)), "SEM_LOT_UNITS": 65}, {
            "SEM_EXM_EXCH_ID": "NSE", "SEM_INSTRUMENT_NAME": "FUTIDX",
            "SEM_CUSTOM_SYMBOL": "BANKNIFTY XYZ FUT", "SEM_TRADING_SYMBOL": "BANKNIFTY-X-FUT",
            "SEM_EXPIRY_DATE": str(TODAY + datetime.timedelta(days=26)), "SEM_LOT_UNITS": 30}])
        self.requested = []
        self.ltp_times = []
        # Option legs: a 25650 ATM pair and the 2-strike OTM pair, with fixed LTPs. Instrument rows
        # are needed for the security-id lookup the margin call makes.
        self.option_prices = {"NIFTY 09 DEC 25650 CALL": 150.0, "NIFTY 09 DEC 25650 PUT": 142.5,
                              "NIFTY 09 DEC 25750 CALL": 60.0, "NIFTY 09 DEC 25550 PUT": 55.0}
        opt_rows = [{"SEM_EXM_EXCH_ID": "NSE", "SEM_INSTRUMENT_NAME": "OPTIDX", "SEM_CUSTOM_SYMBOL": s,
                     "SEM_TRADING_SYMBOL": s.replace(" ", "-"), "SEM_SMST_SECURITY_ID": 100 + i,
                     "SEM_EXPIRY_DATE": str(TODAY + datetime.timedelta(days=4)), "SEM_LOT_UNITS": 65}
                    for i, s in enumerate(self.option_prices)]
        self.instrument_df = pd.concat([self.instrument_df, pd.DataFrame(opt_rows)], ignore_index=True)
        self.Dhan = types.SimpleNamespace(margin_calculator_multi=lambda scrips, **k: {
            "status": "success", "data": {"totalMargin": 48500.0}})
        FakeTradehull.instances.append(self)

    def ATM_Strike_Selection(self, Underlying, Expiry):
        return "NIFTY 09 DEC 25650 CALL", "NIFTY 09 DEC 25650 PUT", 25650.0

    def OTM_Strike_Selection(self, Underlying, Expiry, OTM_count=1):
        return "NIFTY 09 DEC 25750 CALL", "NIFTY 09 DEC 25550 PUT", 25750.0, 25550.0

    def spot_ltp(self):
        """Spot LTP now: an injected path if the test set one, else the close of the latest candle."""
        if FakeTradehull.spot_path is not None:
            return FakeTradehull.spot_path(self.clock.now)
        past = [r for r in self.spot if r["timestamp"] <= self.clock.now]
        return float(past[-1]["close"]) if past else float(self.spot[0]["open"])

    def get_ltp_data(self, names, debug="NO"):
        names = names if isinstance(names, list) else [names]
        self.ltp_times.append(self.clock.now)
        return {n: (self.spot_ltp() if n in ("NIFTY", "BANKNIFTY") else self.option_prices[n]) for n in names}

    def get_lot_size(self, tradingsymbol):
        return 65

    def margin_calculator(self, **kw):
        return {"totalMargin": 60000.0}

    def get_historical_data(self, tradingsymbol, exchange, timeframe):
        self.requested.append(tradingsymbol)
        if timeframe == "DAY":
            return pd.DataFrame([{"timestamp": pd.Timestamp(TODAY - datetime.timedelta(days=1)),
                                  "open": 25800, "high": 25900, "low": 25700, "close": 25750}])
        rows = self.spot if exchange == "INDEX" else self.fut
        now = self.clock.now
        cutoff = now - datetime.timedelta(minutes=5, seconds=FakeTradehull.publish_delay)
        # Like Dhan: closed candles once published, plus the bar currently forming (its close is the
        # running price). The loop must never feed the forming bar to the engine.
        rows = [r for r in rows if r["timestamp"] <= FakeTradehull.last_published
                and (r["timestamp"] <= cutoff or r["timestamp"] <= now < r["timestamp"] + datetime.timedelta(minutes=5))]
        return pd.DataFrame(rows)


def _run(monkeypatch, tmp_path, start, data, last_published=None, paper=False, publish_delay=PUBLISH_DELAY,
         poll_seconds=10, spot_path=None, exit_mode="tick", **extra):
    spot, fut = data
    FakeTradehull.spot_path = spot_path
    FakeTradehull.publish_delay = publish_delay
    FakeTradehull.clock = FakeClock(datetime.datetime.combine(TODAY, start))
    FakeTradehull.data = data
    FakeTradehull.last_published = last_published or pd.Timestamp.max
    FakeTradehull.instances = []
    monkeypatch.setitem(sys.modules, "Dhan_Tradehull", types.SimpleNamespace(Tradehull=FakeTradehull))
    monkeypatch.setattr(vh, "now_ist", lambda: FakeTradehull.clock.now)
    monkeypatch.setattr(vm, "now_ist", lambda: FakeTradehull.clock.now)
    monkeypatch.setattr(vm.time, "sleep", FakeTradehull.clock.sleep)
    cfg = dict(vh.DEFAULT_CONFIG, output_dir=str(tmp_path), levels_mode="auto", poll_seconds=poll_seconds,
               exit_mode=exit_mode, dashboard=False,          # no HTTP server in tests; see the dashboard test below
               exit_strategy="fixed", **extra)                 # these tests assert target exits
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
    engine_holder = {}
    orig_init = vh.VwapEngine.__init__

    _run.engines = []

    def capture_init(self, *a, **k):
        orig_init(self, *a, **k)
        engine_holder["engine"] = self
        _run.engines.append(self)
    monkeypatch.setattr(vh.VwapEngine, "__init__", capture_init)
    vm.run_live(cfg, paper=paper, dashboard=_run.dashboard, keep_alive=False)
    return engine_holder["engine"], printed, FakeTradehull.instances[0]


_run.dashboard = None


def test_live_loop_processes_every_closed_candle_once_and_exits_at_close(monkeypatch, tmp_path):
    data = make_day(date=str(TODAY), n=75, step=-3.0)
    engine, printed, tsl = _run(monkeypatch, tmp_path, datetime.time(9, 10), data)
    processed = [p for p in printed if "Processed candle" in p]
    assert len(processed) == 75
    assert len(set(processed)) == 75                      # no candle processed twice
    assert any("Futures contract" in p and "NIFTY XYZ FUT" in p for p in printed)
    assert "NIFTY XYZ FUT" in tsl.requested               # contract resolved from the instrument master
    assert engine.day.position is None
    assert any("Market over" in p for p in printed)


def test_live_loop_picks_up_late_published_candle_within_the_same_period(monkeypatch, tmp_path):
    """The 10:00 candle is published at 10:05:20; it must be processed before 10:10, not at the next boundary."""
    data = make_day(date=str(TODAY), n=75, step=-3.0)
    times = []
    orig = vh.VwapEngine.on_candle

    def spy(self, s, f):
        times.append((s["timestamp"], FakeTradehull.clock.now))
        return orig(self, s, f)
    monkeypatch.setattr(vh.VwapEngine, "on_candle", spy)
    _run(monkeypatch, tmp_path, datetime.time(9, 10), data)
    ten = [now for ts, now in times if ts == pd.Timestamp(f"{TODAY} 10:00")]
    assert ten and ten[0] < datetime.datetime.combine(TODAY, datetime.time(10, 6))


def test_live_loop_acts_within_two_seconds_of_candle_close_when_broker_is_prompt(monkeypatch, tmp_path):
    """Polling is continuous; the first poll after the boundary already holds the closed candle."""
    data = make_day(date=str(TODAY), n=75, step=-3.0)
    times = []
    orig = vh.VwapEngine.on_candle

    def spy(self, s, f):
        times.append((s["timestamp"], FakeTradehull.clock.now))
        return orig(self, s, f)
    monkeypatch.setattr(vh.VwapEngine, "on_candle", spy)
    _run(monkeypatch, tmp_path, datetime.time(9, 10), data, publish_delay=0)
    for hhmm in ("10:00", "12:35", "14:40"):
        ts = pd.Timestamp(f"{TODAY} {hhmm}")
        when = [now for t, now in times if t == ts][0]
        close = (ts + pd.Timedelta(minutes=5)).to_pydatetime()
        # boundary_offset_seconds (1) after the close, never before it and never a poll interval later
        assert close + datetime.timedelta(seconds=1) <= when < close + datetime.timedelta(seconds=2), \
            f"{hhmm} processed at {when}"


def test_live_loop_marks_historical_alerts_as_replay_on_midday_start(monkeypatch, tmp_path):
    # step -5: the 10:30 trade's 100-point target trades by 12:15, so the 13:00 entry is possible
    # (tick mode has no time stop to free the position earlier).
    data = make_day(date=str(TODAY), n=75, step=-5.0)
    seen = []
    monkeypatch.setattr(vm, "send_alert", lambda tsl, cfg, msg: seen.append(msg))
    orig = vh.VwapEngine.on_candle

    def force_entries(self, s, f):
        # Enter a trade on the 10:30 (historical) and 13:00 (live) candles.
        r = orig(self, s, f)
        if s["timestamp"].time() in (datetime.time(10, 30), datetime.time(13, 0)) and self.day.position is None:
            open_position(self, direction=-1, entry=s["close"], stop=s["close"] + 30, target1=s["close"] - 100,
                          ts=s["timestamp"], bar_index=len(self.day.spot) - 1)
        return r
    monkeypatch.setattr(vh.VwapEngine, "on_candle", force_entries)
    _run(monkeypatch, tmp_path, datetime.time(12, 0), data)      # start mid-day
    alerts = [m for m in seen if "picture" in m]
    assert len(alerts) == 2
    assert alerts[0].startswith("[REPLAY] 10:30 SELL")
    assert alerts[1].startswith("13:00 SELL")


def test_live_loop_force_closes_when_square_off_candle_never_arrives(monkeypatch, tmp_path):
    data = make_day(date=str(TODAY), n=75, step=0.0)
    orig = vh.VwapEngine.on_candle

    def enter_late(self, s, f):
        r = orig(self, s, f)
        if s["timestamp"].time() == datetime.time(14, 50) and self.day.position is None:
            open_position(self, direction=-1, entry=s["close"], stop=s["close"] + 30, target1=s["close"] - 100,
                          ts=s["timestamp"], bar_index=len(self.day.spot) - 1)
        return r
    monkeypatch.setattr(vh.VwapEngine, "on_candle", enter_late)
    # Broker stops publishing after the 14:55 candle (feed outage).
    engine, printed, _ = _run(monkeypatch, tmp_path, datetime.time(14, 0), data,
                              last_published=pd.Timestamp(f"{TODAY} 14:55"))
    assert engine.day.position is None
    assert engine.trades[-1]["exit_reason"] == "session end"
    assert engine.trades[-1]["exit_time"] <= datetime.time(15, 17)
    assert (tmp_path / "trades.csv").exists()


def test_live_paper_mode_prints_exits_and_day_summary(monkeypatch, tmp_path):
    data = make_day(date=str(TODAY), n=75, step=0.0)
    orig = vh.VwapEngine.on_candle

    def enter_once(self, s, f):
        r = orig(self, s, f)
        if s["timestamp"].time() == datetime.time(15, 0) and self.day.position is None:
            open_position(self, direction=-1, entry=s["close"], stop=s["close"] + 30, target1=s["close"] - 100,
                          ts=s["timestamp"], bar_index=len(self.day.spot) - 1)
        return r
    monkeypatch.setattr(vh.VwapEngine, "on_candle", enter_once)
    engine, printed, _ = _run(monkeypatch, tmp_path, datetime.time(14, 55), data, paper=True)
    # 15:05 candle: time stop not yet (needs 4 bars) -> 15:10 candle closes at 15:15 -> square off.
    assert engine.trades[-1]["exit_reason"] == "square off"
    assert engine.trades[-1]["exit_time"] == datetime.time(15, 10)
    # Entry alert carries the option legs and the amount needed; the exit carries the leg prices and
    # a P&L computed from Dhan LTPs (flat prices here, so only the per-lot cost is lost).
    entry = [p for p in printed if "15:00 SELL First pullback (picture 2)" in p][0]
    # Default option slippage 0.5: bought at 143.00 against a 142.50 quote, sold at 142.00.
    assert "naked put buy: BUY NIFTY 09 DEC 25650 PUT @143.00 (ltp 142.50)" in entry
    assert f"amount {143.0 * 65:.2f} (premium)" in entry
    exit_line = [p for p in printed if p.startswith("15:10 EXIT SELL square off")][0]
    assert "NIFTY 09 DEC 25650 PUT 143.00 -> 142.00" in exit_line
    import vwap_options as vo
    charges = vo.round_trip_charges([("BUY", 143.0, 65)], [("SELL", 142.0, 65)], vo.DHAN_CHARGES)["total"]
    expected = (142.0 - 143.0) * 65 - charges
    assert f"charges {charges:.2f}" in exit_line and f"{expected:.0f} rupees" in exit_line
    assert engine.trades[-1]["rupee_model"] == "option"
    assert engine.trades[-1]["amount"] == 143.0 * 65
    assert any("Paper day summary" in p and "1 trade(s)" in p for p in printed)


def test_live_loop_exits_on_tick_the_moment_the_target_trades(monkeypatch, tmp_path):
    """Sell entered on the 10:30 candle (processed 10:35:01). Spot sits flat, then at 10:37:00 trades
    through the target. The exit must be booked within tick_poll_seconds of 10:37:00, at that LTP,
    without waiting for the 10:35 candle to close at 10:40."""
    data = make_day(date=str(TODAY), n=75, step=0.0)
    spot, _ = data
    entry_close = [r for r in spot if r["timestamp"].time() == datetime.time(10, 30)][0]["close"]
    target = entry_close - 100
    drop_at = datetime.datetime.combine(TODAY, datetime.time(10, 37, 0))

    def path(now):
        return entry_close - 120.0 if now >= drop_at else entry_close

    orig = vh.VwapEngine.on_candle

    def enter_once(self, s, f):
        r = orig(self, s, f)
        if s["timestamp"].time() == datetime.time(10, 30) and self.day.position is None and not self.trades:
            open_position(self, direction=-1, entry=s["close"], stop=s["close"] + 30, target1=target,
                          ts=s["timestamp"], bar_index=len(self.day.spot) - 1)
        return r
    monkeypatch.setattr(vh.VwapEngine, "on_candle", enter_once)
    engine, printed, tsl = _run(monkeypatch, tmp_path, datetime.time(10, 20), data, paper=True,
                                publish_delay=0, spot_path=path)
    t = engine.trades[0]
    assert t["exit_reason"] == "target 1"
    assert t["exit_fill"] == entry_close - 120.0                     # the LTP that triggered it
    exit_dt = datetime.datetime.combine(TODAY, t["exit_time"])
    assert drop_at <= exit_dt <= drop_at + datetime.timedelta(seconds=2.5), t["exit_time"]
    # Spot was polled at least every 2 s while in position (10:35:01 -> 10:37:xx)
    in_pos = [x for x in tsl.ltp_times if datetime.time(10, 35, 1) <= x.time() <= t["exit_time"]]
    gaps = [(b - a).total_seconds() for a, b in zip(in_pos, in_pos[1:])]
    assert gaps and max(gaps) <= 2.0 + 1e-6
    # and not polled once flat again
    assert not [x for x in tsl.ltp_times if x.time() > t["exit_time"] and x.time() < datetime.time(10, 40)]
    line = [p for p in printed if "EXIT SELL target 1" in p][0]
    assert line.startswith("10:37 EXIT SELL target 1") and "NIFTY 09 DEC 25650 PUT 143.00 -> 142.00" in line
    assert (tmp_path / "trades.csv").exists()


def test_live_loop_publishes_to_the_dashboard(monkeypatch, tmp_path):
    """With a dashboard state injected, the loop publishes after candles and ticks; the final
    snapshot carries the day's candles, the trade and the end-of-day status."""
    import vwap_dashboard as vd
    data = make_day(date=str(TODAY), n=75, step=0.0)
    sw = vd.TradeModeSwitch()
    cfg = dict(vh.DEFAULT_CONFIG, output_dir=str(tmp_path), levels_mode="auto", exit_mode="tick")
    state = vd.DashboardState(cfg, sw)
    orig = vh.VwapEngine.on_candle

    def enter_once(self, s, f):
        r = orig(self, s, f)
        if s["timestamp"].time() == datetime.time(15, 0) and self.day.position is None:
            open_position(self, direction=-1, entry=s["close"], stop=s["close"] + 30, target1=s["close"] - 100,
                          ts=s["timestamp"], bar_index=len(self.day.spot) - 1)
        return r
    monkeypatch.setattr(vh.VwapEngine, "on_candle", enter_once)
    _run.dashboard = state
    try:
        engine, printed, _ = _run(monkeypatch, tmp_path, datetime.time(14, 55), data, paper=True, publish_delay=0)
    finally:
        _run.dashboard = None
    snap = state.snapshot()
    assert len(snap["candles"]) == 75
    assert snap["status"] == "exited" and snap["mode"] == "paper"
    assert "live_candle" in snap                                   # forming bar published between closes
    assert len(snap["trades"]) == 1 and snap["trades"][0]["exit_reason"] == "square off"
    assert snap["day_pnl"] == pytest.approx(engine.day.pnl)
    assert snap["range"]["complete"] and snap["levels"]


class _StopClock(FakeClock):
    """Fake clock that raises KeyboardInterrupt once the loop sleeps past `stop_at` (keeps keep_alive
    loops finite in tests)."""
    def __init__(self, start, stop_at):
        super().__init__(start)
        self.stop_at = stop_at
        self.sleeps_after_stop = 0

    def sleep(self, secs):
        super().sleep(secs)
        if self.now >= self.stop_at:
            self.sleeps_after_stop += 1
            if self.sleeps_after_stop >= 2:
                raise KeyboardInterrupt


def test_keep_alive_stays_up_after_close_and_announces_next_session(monkeypatch, tmp_path):
    import vwap_dashboard as vd
    data = make_day(date=str(TODAY), n=75, step=0.0)
    FakeTradehull.spot_path = None
    FakeTradehull.publish_delay = 0
    stop_at = datetime.datetime.combine(TODAY, datetime.time(15, 31)) + datetime.timedelta(minutes=20)
    FakeTradehull.clock = _StopClock(datetime.datetime.combine(TODAY, datetime.time(15, 0)), stop_at)
    FakeTradehull.data = data
    FakeTradehull.last_published = pd.Timestamp.max
    FakeTradehull.instances = []
    monkeypatch.setitem(sys.modules, "Dhan_Tradehull", types.SimpleNamespace(Tradehull=FakeTradehull))
    monkeypatch.setattr(vh, "now_ist", lambda: FakeTradehull.clock.now)
    monkeypatch.setattr(vm, "now_ist", lambda: FakeTradehull.clock.now)
    monkeypatch.setattr(vm.time, "sleep", FakeTradehull.clock.sleep)
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
    cfg = dict(vh.DEFAULT_CONFIG, output_dir=str(tmp_path), levels_mode="auto", exit_mode="tick")
    state = vd.DashboardState(cfg, vd.TradeModeSwitch())
    with pytest.raises(KeyboardInterrupt):
        vm.run_live(cfg, paper=True, dashboard=state, keep_alive=True)
    assert any("Dashboard stays up" in p for p in printed)
    assert not any("Bye" in p for p in printed)
    assert "Market closed" in state.snapshot()["notice"] and "09:15" in state.snapshot()["notice"]
    assert sum(1 for p in printed if "Paper day summary" in p) == 1          # end of session ran once


def test_login_failure_keeps_dashboard_up_and_retries(monkeypatch, tmp_path):
    import vwap_dashboard as vd

    class Broken:
        attempts = 0

        def __init__(self, client, token):
            Broken.attempts += 1
            raise RuntimeError("Invalid token")

    sleeps = []

    def fake_sleep(secs):
        sleeps.append(secs)
        if len(sleeps) >= 3:
            raise KeyboardInterrupt
    monkeypatch.setitem(sys.modules, "Dhan_Tradehull", types.SimpleNamespace(Tradehull=Broken))
    monkeypatch.setattr(vm.time, "sleep", fake_sleep)
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
    cfg = dict(vh.DEFAULT_CONFIG, output_dir=str(tmp_path), login_retry_seconds=60)
    # a journal from an earlier day must remain readable
    j = vd.TradeJournal(str(tmp_path / "journal.json"))
    j.set_day_notes("2026-12-01", "earlier day")
    state = vd.DashboardState(cfg, vd.TradeModeSwitch(), journal=vd.TradeJournal(str(tmp_path / "journal.json")))
    with pytest.raises(KeyboardInterrupt):
        vm.run_live(cfg, paper=True, dashboard=state, keep_alive=True)
    assert Broken.attempts == 3 and sleeps == [60, 60, 60]
    snap = state.snapshot()
    assert "Dhan login failed" in snap["notice"] and "view-only" in snap["notice"]
    assert snap["journal"][0]["date"] == "2026-12-01"


def test_next_open_skips_weekends():
    fri_evening = datetime.datetime(2026, 12, 4, 16, 0)        # Friday
    assert vm._next_open(fri_evening) == datetime.datetime(2026, 12, 7, 9, 15)
    sat = datetime.datetime(2026, 12, 5, 10, 0)
    assert vm._next_open(sat) == datetime.datetime(2026, 12, 7, 9, 15)
    mon_early = datetime.datetime(2026, 12, 7, 8, 0)
    assert vm._next_open(mon_early) == datetime.datetime(2026, 12, 7, 9, 15)


def test_dotenv_loader_sets_missing_keys_only(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text('# creds\nDHAN_CLIENT_CODE=123\nexport DHAN_TOKEN_ID="abc.def.ghi"\nEMPTY=\nBAD LINE\n')
    monkeypatch.delenv("DHAN_CLIENT_CODE", raising=False)
    monkeypatch.setenv("DHAN_TOKEN_ID", "already-set")
    added = vm.load_dotenv(str(p))
    assert added == ["DHAN_CLIENT_CODE", "EMPTY"]
    import os
    assert os.environ["DHAN_CLIENT_CODE"] == "123" and os.environ["DHAN_TOKEN_ID"] == "already-set"
    assert vm.load_dotenv(str(tmp_path / "missing.env")) == []


def test_relaxed_tls_contexts_keep_verification_but_drop_strict_flag():
    import ssl
    import urllib3.util.ssl_ as u3ssl
    assert vm.relax_tls_strictness() is True                       # idempotent, already applied at import
    ctx = u3ssl.create_urllib3_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED                     # verification still on
    assert not (ctx.verify_flags & ssl.VERIFY_X509_STRICT)          # only the strict flag is cleared
    std = ssl._create_default_https_context()                       # urllib / pandas path too
    assert std.verify_mode == ssl.CERT_REQUIRED and not (std.verify_flags & ssl.VERIFY_X509_STRICT)


def test_dashboard_refreshes_between_candle_closes_while_flat(monkeypatch, tmp_path):
    """Flat and waiting for the next close, the loop still publishes every poll with the forming candle."""
    import vwap_dashboard as vd
    data = make_day(date=str(TODAY), n=75, step=0.0)
    sw = vd.TradeModeSwitch()
    cfg = dict(vh.DEFAULT_CONFIG, output_dir=str(tmp_path), levels_mode="auto", exit_mode="tick", poll_seconds=3)
    state = vd.DashboardState(cfg, sw)
    updates = []
    orig = state.publish

    def spy(*a, **k):
        lc = k.get("live_candle")
        lc = lc.get("NIFTY") if isinstance(lc, dict) else lc          # keyed by instrument
        updates.append((FakeTradehull.clock.now, lc))
        return orig(*a, **k)
    state.publish = spy
    _run.dashboard = state
    try:
        _run(monkeypatch, tmp_path, datetime.time(10, 20), data, publish_delay=0, poll_seconds=3)
    finally:
        _run.dashboard = None
    # between the 10:20 close (10:25:01) and the 10:25 close (10:30:01) there must be many publishes,
    # and they must carry the 10:25 bar as the forming candle
    window = [(ts, lc) for ts, lc in updates if datetime.time(10, 25, 2) <= ts.time() < datetime.time(10, 30)]
    assert len(window) >= 20
    assert all(lc is not None and lc["t"] == pd.Timestamp(f"{TODAY} 10:25") for _, lc in window)


def test_restart_seeds_day_pnl_and_losses_from_journal_and_writes_activity(monkeypatch, tmp_path):
    import vwap_dashboard as vd
    from test_journal import _trade
    # an earlier session today recorded two trades: one win, one loss
    j = vd.TradeJournal(str(tmp_path / "journal.json"))
    j.record(_trade(date=str(TODAY), rupees=900.0, exit_time="10:10:00"))
    j.record(_trade(date=str(TODAY), rupees=-400.0, reason="stop", exit_time="11:20:00"))
    data = make_day(date=str(TODAY), n=75, step=0.0)
    engine, printed, _ = _run(monkeypatch, tmp_path, datetime.time(14, 55), data, paper=True, publish_delay=0)
    assert engine.day.pnl == pytest.approx(500.0) and engine.day.losses == 1
    assert any("Restored from journal: 2 trade(s) today, 500 rupees, 1 loss(es)" in p for p in printed)
    act = tmp_path / "activity" / f"{TODAY}.json"
    assert act.exists()
    events = json.load(open(act))["events"]
    assert any(e["type"] == "session" for e in events) and any(e["type"] == "log" for e in events)


# ---------------------------------------------------------------------------
# several instruments
# ---------------------------------------------------------------------------

def test_two_instruments_share_one_position_and_the_weaker_yields(monkeypatch, tmp_path):
    """NIFTY and BANKNIFTY on the same (identical) data: both engines run, the same setup fires
    on both at 10:30, exactly one position opens, the other is logged as yielded, and the
    second instrument carries scaled thresholds and its own lot size from the instrument master."""
    data = make_day(date=str(TODAY), n=75, step=0.0)
    orig = vh.VwapEngine.on_candle
    entered = []

    def fire_once(self, s, f):
        r = orig(self, s, f)
        if s["timestamp"].time() == datetime.time(10, 30) and self.governor is not None and self.pending is None \
                and self.governor.holder() is None and not any(x["valid"] for x in self.signals):
            # Hand the governor a valid plan as the detectors would: BANKNIFTY's is the stronger one.
            rr = 3.0 if self.symbol == "BANKNIFTY" else 2.5
            risk = 30.0
            plan = {"valid": True, "reject_reason": "", "picture": 2, "dir": -1, "entry": s["close"],
                    "stop": s["close"] + risk, "hard_stop": s["close"] + risk + 15, "target1": s["close"] - rr * risk,
                    "target2": None, "lots": 1, "risk": risk, "reward": rr * risk, "symbol": self.symbol,
                    "zone": {"low": s["close"], "high": s["close"], "confirmations": 2, "is_vwap": True}}
            self.pending = {"plan": plan, "ts": s["timestamp"], "bar": len(self.day.spot) - 1, "bias": "SELL"}
        return r
    monkeypatch.setattr(vh.VwapEngine, "on_candle", fire_once)
    engine, printed, tsl = _run(monkeypatch, tmp_path, datetime.time(10, 20), data, paper=True, publish_delay=0,
                                instruments={"NIFTY": {}, "BANKNIFTY": {"point_scale": 2.5}})
    by = {e.symbol: e for e in _run.engines}
    assert set(by) == {"NIFTY", "BANKNIFTY"}
    assert float(by["BANKNIFTY"].cfg["max_stop"]) == 125.0 and float(by["NIFTY"].cfg["max_stop"]) == 50.0
    assert int(by["BANKNIFTY"].cfg["lot_size"]) == 30                 # from the fake instrument master
    assert any("Futures contract for BANKNIFTY" in p and "BANKNIFTY XYZ FUT" in p for p in printed)
    # exactly one entry, on the stronger setup
    taken = [x for e in by.values() for x in e.signals if x["valid"]]
    assert len(taken) == 1 and taken[0]["symbol"] == "BANKNIFTY"
    yielded = [x for x in by["NIFTY"].signals if "yielded to BANKNIFTY" in x["reject_reason"]]
    assert len(yielded) == 1
    assert any("2 setups on this candle; taking BANKNIFTY" in p for p in printed)
    assert sum(len(e.trades) for e in by.values()) == 1
    # both symbols' candles were requested from the broker, and the CSVs carry the symbol column
    assert "BANKNIFTY" in tsl.requested and "BANKNIFTY XYZ FUT" in tsl.requested
    sig = pd.read_csv(tmp_path / "signals.csv")
    assert set(sig["symbol"]) == {"NIFTY", "BANKNIFTY"}
    tr = pd.read_csv(tmp_path / "trades.csv")
    assert list(tr["symbol"]) == ["BANKNIFTY"]
    alert = [p for p in printed if "ALERT" in p and "BANKNIFTY SELL" in p]
    assert alert, [p for p in printed if "ALERT" in p]
