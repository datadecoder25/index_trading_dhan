"""
NIFTY VWAP intraday strategy: entry point.

Live alert mode (default):
    python vwap_main.py
  Polls Dhan for 5-minute spot and current-month futures candles, feeds each
  newly closed candle into the decision engine, and prints a line for every
  valid trade plan together with the option legs, their current prices and
  the amount (premium or margin) needed to place the order. No orders are placed.

Paper trade mode:
    python vwap_main.py --paper        (or trade_mode: paper in the config)
  Same as alert mode, plus every simulated exit is printed with its P&L,
  trades.csv is written after each exit, and a day summary is printed at
  close. Entry and exit prices are the real Dhan LTPs of the option legs the
  cheat sheet prescribes for the picture (see vwap_options.py); no estimates. All positions are intraday: squared off on the candle closing at
  square_off_at (15:15 IST) and force-closed if that candle never arrives.

Backtest mode:
    python vwap_main.py --backtest --spot spot.csv --fut fut.csv [--levels levels.csv] [--out results/]
  Feeds stored candles into the same engine one at a time and writes
  signals.csv, trades.csv and summary.txt to the output folder.
"""
import argparse
import datetime
import itertools
import os
import time
import traceback

import pandas as pd

from vwap_helper import (
    VwapEngine, DayGovernor, instrument_configs, index_lot_size, load_config, log, to_time, now_ist, get_spot_ltp, place_option_orders, OrderError,
    place_market_order, place_super_order_leg, modify_safety_legs, modify_safety_stop, cancel_safety_legs,
    safety_leg_fired,
    format_alert, format_exit, send_alert,
    get_spot_data, get_fut_data, get_prev_day_levels, current_month_fut_symbol,
    load_manual_levels, align_spot_fut, split_merged_row,
    write_signals_csv, write_trades_csv, write_summary,
)
from vwap_options import DhanOptionPricer, book_real_entry, book_real_exit, closing_legs, safety_levels, far_target
from vwap_dashboard import TradeModeSwitch, DashboardState, DashboardServer, TradeJournal, ActivityLog
import vwap_helper as _vh

# TLS behind the corporate (Zscaler) proxy.
# 1. If a combined CA bundle sits next to this file, point Python and requests at it.
_CA_BUNDLE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "combined_ca_bundle.pem")
if os.path.exists(_CA_BUNDLE):
    os.environ.setdefault("SSL_CERT_FILE", _CA_BUNDLE)
    os.environ.setdefault("REQUESTS_CA_BUNDLE", _CA_BUNDLE)


# 2. Python 3.13+ turns on VERIFY_X509_STRICT, which rejects the proxy's root certificate
#    ("Basic Constraints of CA cert not marked critical"). Drop that one flag on the contexts
#    urllib3 (requests, used by the Dhan SDK for API calls) and the standard library's urllib
#    (pandas/urlopen, used by the SDK to download the instrument master) build. Certificate
#    verification stays on.
def relax_tls_strictness():
    import ssl
    strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if not strict:
        return False
    if getattr(ssl, "_vwap_relaxed", False):
        return True
    # standard library: http.client / urllib / pandas.read_csv(url)
    original_https = ssl._create_default_https_context

    def relaxed_https(*a, **k):
        ctx = original_https(*a, **k)
        ctx.verify_flags &= ~strict
        return ctx
    ssl._create_default_https_context = relaxed_https
    # urllib3 / requests
    try:
        import urllib3.util.ssl_ as u3ssl
        import urllib3.connection as u3conn
        original = u3ssl.create_urllib3_context

        def relaxed(*a, **k):
            ctx = original(*a, **k)
            ctx.verify_flags &= ~strict
            return ctx
        u3ssl.create_urllib3_context = relaxed
        u3conn.create_urllib3_context = relaxed
    except ImportError:
        pass
    ssl._vwap_relaxed = True
    return True


relax_tls_strictness()

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vwap_config.yaml")

# ----- Dhan credentials: from the environment or a .env file next to this script -----
def load_dotenv(path):
    """Minimal .env loader: KEY=value lines, optional quotes, '#' comments, 'export ' prefix.
    Existing environment variables win. Returns the keys it set."""
    added = []
    if not os.path.exists(path):
        return added
    with open(path) as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:]
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            if k and k not in os.environ:
                os.environ[k] = v
                added.append(k)
    return added


load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
CLIENT_CODE = os.environ.get("DHAN_CLIENT_CODE", "")
TOKEN_ID = os.environ.get("DHAN_TOKEN_ID", "")

MARKET_OPEN = datetime.time(9, 15)
MARKET_CLOSE = datetime.time(15, 30)
LOOP_END = datetime.time(15, 31)        # one minute past close so the 15:25 candle is still collected


# =============================================================================
# Paper trade or real trade: the one place that decides
# =============================================================================

class TradePricer(DhanOptionPricer):
    """Fills for every entry and exit the engine makes in the live loop.

    if paper_trade:  simulated fills (LTP +/- option_slippage_points), Dhan charges, no orders.
    else:            real orders. With safety_net (default) each leg is a Dhan super order: MARKET
                     entry plus broker-side target and stop-loss legs at delta-estimated premiums
                     pushed out by safety_buffer_points, so the program's own tick exit fires first
                     and the broker legs only matter if this machine dies. Without safety_net, plain
                     MARKET orders through vwap_helper.place_option_orders.

    `paper_trade` is read from the TradeModeSwitch at the moment of ENTRY and stamped on the
    position, so an open paper position is always closed on paper and an open real position is
    always closed with real orders, whatever the dashboard switch says later.
    """

    def __init__(self, tsl, cfg, switch):
        super().__init__(tsl, cfg)
        self.switch = switch
        self.last_error = None

    def _trailing_jump(self, option=None):
        """Broker-side trailing step in premium (delta * trail_step_points) when the position trails:
        always for trail, after the half-book for hybrid, never for fixed."""
        strategy = (option or {}).get("exit_strategy") or str(self.cfg.get("exit_strategy", "hybrid")).lower()
        trailing = strategy == "trail" or (strategy == "hybrid" and (option or {}).get("half_booked"))
        if not trailing:
            return 0.0
        from vwap_options import _tick
        return _tick(float(self.cfg["delta"]) * float(self.cfg["trail_step_points"]))

    def _safety_stop_for(self, leg, stop, entry):
        """Buffered broker stop for a leg given the program's current spot stop."""
        sign = 1.0 if leg["type"] == "CE" else -1.0
        est = leg["entry"] + sign * float(self.cfg["delta"]) * (stop - entry)
        from vwap_options import _tick
        buf = float(self.cfg["safety_buffer_points"])
        return _tick(est - buf) if leg["side"] == "BUY" else _tick(est + buf)

    def on_stop_moved(self, option, lots_open, stop, entry):
        """The program's trailing stop moved; re-point the broker stop-loss legs to match."""
        if option.get("execution") != "live" or not option.get("safety"):
            return
        qty = option["lot_size"] * int(lots_open)
        for l in option["legs"]:
            sf = option["safety"].get(l["symbol"])
            if not sf:
                continue
            new_stop = self._safety_stop_for(l, stop, entry)
            if new_stop == sf["stop_loss"]:
                continue
            modify_safety_stop(self.tsl, sf["order_id"], qty, new_stop, self._trailing_jump(option))
            sf.update({"qty": qty, "stop_loss": new_stop})

    def price_entry(self, plan, ts):
        opt = super().price_entry(plan, ts)                  # symbols, quotes, amount needed
        if self.switch.paper_trade:
            # ---------------- paper trade: simulate only ----------------
            opt["execution"] = "paper"
            return opt
        # ---------------- real trade: place the orders ----------------
        qty = opt["lot_size"] * opt["lots"]
        opt["safety"] = {}
        opt["lots_at_broker"] = opt["lots"]
        if not bool(self.cfg.get("safety_net", True)):
            try:
                fills = place_option_orders(self.tsl, [{"side": l["side"], "symbol": l["symbol"]} for l in opt["legs"]], qty)
            except OrderError as e:
                self.last_error = f"ENTRY ORDER FAILED: {e}"
                log(self.last_error)
                raise
            return book_real_entry(opt, fills, self.rates)
        # safety net: one super order per leg, hedge (BUY) legs first
        opt["exit_strategy"] = str(self.cfg.get("exit_strategy", "hybrid")).lower()
        opt["half_booked"] = False
        fills = {}
        missing = []
        for l in sorted(opt["legs"], key=lambda l: 0 if l["side"] == "BUY" else 1):
            lv = safety_levels(l["side"], l["type"], l["ltp"], plan["entry"], plan["stop"], plan["target1"],
                               float(self.cfg["delta"]), float(self.cfg["safety_buffer_points"]))
            if opt["exit_strategy"] == "trail":
                # Ride the trend: the broker target leg is parked far away so it never caps the move; the
                # trailing stop-loss leg (Dhan trailing jump) is the broker-side exit.
                lv["target"] = far_target(l["side"], l["ltp"])
            try:
                rec = place_super_order_leg(self.tsl, l["symbol"], l["side"], qty, lv["target"], lv["stop_loss"],
                                            trailing_jump=self._trailing_jump(opt))
                fills[l["symbol"]] = rec["price"]
                opt["safety"][l["symbol"]] = {"order_id": rec["order_id"], "stop_loss": lv["stop_loss"],
                                              "target": lv["target"], "qty": qty}
            except OrderError as e:
                log(f"super order failed ({e}); placing a plain MARKET order for {l['symbol']}")
                try:
                    fills[l["symbol"]] = place_market_order(self.tsl, l["symbol"], l["side"], qty)["price"]
                    missing.append(l["symbol"])
                except OrderError as e2:
                    self.last_error = f"ENTRY ORDER FAILED: {e2}"
                    log(self.last_error)
                    raise
        if missing:
            self.last_error = (f"SAFETY NET MISSING: no broker-side stop/target for {', '.join(missing)}; "
                               f"the program is the only exit for this position")
            log(self.last_error)
        return book_real_entry(opt, fills, self.rates)

    def on_half_book(self, option, lots_open, stop, target, entry):
        """Half the position left the program's way; re-arm the broker legs for what remains."""
        if option.get("execution") != "live" or not option.get("safety"):
            return
        qty = option["lot_size"] * int(lots_open)
        option["lots_at_broker"] = int(lots_open)
        option["half_booked"] = True
        rides = option.get("exit_strategy") in ("hybrid", "trail")    # remainder trails: no broker target
        jump = self._trailing_jump(option)
        for l in option["legs"]:
            sf = option["safety"].get(l["symbol"])
            if not sf:
                continue
            tgt = target if target is not None else entry + (entry - stop) * 2   # fixed without target 2: 2:1 shape
            lv = safety_levels(l["side"], l["type"], l["entry"], entry, stop, tgt,
                               float(self.cfg["delta"]), float(self.cfg["safety_buffer_points"]))
            if rides:
                lv["target"] = far_target(l["side"], l["entry"])
            modify_safety_legs(self.tsl, sf["order_id"], qty, lv["target"], lv["stop_loss"], trailing_jump=jump)
            sf.update({"qty": qty, "stop_loss": lv["stop_loss"], "target": lv["target"]})

    def price_exit(self, option, lots, ts):
        if option.get("execution") != "live":
            # ---------------- paper trade: simulate only ----------------
            return super().price_exit(option, lots, ts)
        # ---------------- real trade: place the closing orders ----------------
        qty = option["lot_size"] * int(lots)
        remaining_after = int(option.get("lots_at_broker", option["lots"])) - int(lots)
        full_close = remaining_after <= 0
        fills = {}
        fired_notes = []
        for cl in sorted(closing_legs(option), key=lambda l: 0 if l["side"] == "BUY" else 1):
            sf = option.get("safety", {}).get(cl["symbol"])
            if sf and full_close:
                # Did the broker already take us out while we were away? Then book that fill, send nothing.
                try:
                    fired = safety_leg_fired(self.tsl, sf["order_id"])
                except Exception as e:
                    log(f"could not read super order {sf['order_id']} status ({e}); cancelling legs and exiting")
                    fired = None
                if fired:
                    leg_name, price = fired
                    fills[cl["symbol"]] = price
                    which = "broker stop-loss leg" if leg_name == "STOP_LOSS_LEG" else "broker target leg"
                    fired_notes.append(f"{cl['symbol']} closed by {which} at {price:.2f}")
                    continue
                cancel_safety_legs(self.tsl, sf["order_id"])
            try:
                fills[cl["symbol"]] = place_market_order(self.tsl, cl["symbol"], cl["side"], qty)["price"]
            except OrderError as e:
                self.last_error = f"EXIT ORDER FAILED: {e}"
                log(self.last_error)
                raise
        if full_close:
            option["safety"] = {}
        option["lots_at_broker"] = max(0, remaining_after)
        if fired_notes:
            self.last_error = "BROKER SAFETY NET FIRED: " + "; ".join(fired_notes)
            log(self.last_error)
        return book_real_exit(option, fills, lots, self.rates)


# =============================================================================
# Live loop
# =============================================================================

def day_levels_live(tsl, cfg, today):
    """Levels for today per levels_mode. Opening-range levels are added by the engine later."""
    if cfg["levels_mode"] == "manual":
        levels = load_manual_levels(cfg["levels_file"]).get(today, [])
        if not levels:
            log(f"No manual levels for {today} in {cfg['levels_file']}")
        return levels
    return get_prev_day_levels(tsl, cfg["symbol"])


def _sleep_until_next_poll(now, poll_seconds, candle_minutes, boundary_offset, cap=None):
    """Seconds to sleep before the next poll. Polls run every poll_seconds, except that no poll
    may land inside [candle close, candle close + boundary_offset): such a poll is moved to
    exactly close + boundary_offset, so the closed candle is read once Dhan has finalised it
    and never a full poll interval later. `cap` (tick mode, in a position) bounds the sleep so
    spot is re-read at least that often; the boundary rule still applies."""
    if cap is not None:
        poll_seconds = min(poll_seconds, cap)
    period = candle_minutes * 60
    secs_into = (now.minute % candle_minutes) * 60 + now.second + now.microsecond / 1e6
    to_close = period - secs_into                   # seconds until the next candle close (0 < x <= period)
    if secs_into < boundary_offset:                 # inside this close's offset window
        return max(0.05, boundary_offset - secs_into)
    nxt = poll_seconds
    if to_close <= nxt < to_close + boundary_offset:
        nxt = to_close + boundary_offset
    return max(0.05, min(nxt, to_close + boundary_offset))


def _next_open(now):
    """Next 09:15 IST on a weekday strictly after `now` (or today if the open is still ahead)."""
    candidate = datetime.datetime.combine(now.date(), MARKET_OPEN)
    if candidate <= now:
        candidate += datetime.timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += datetime.timedelta(days=1)
    return candidate


def _connect_dhan(notify, retry_seconds=300):
    """Log in to Dhan, retrying forever. The dashboard keeps serving (view-only, journal readable)
    while this waits. Returns the Tradehull client."""
    from Dhan_Tradehull import Tradehull
    attempt = 0
    while True:
        attempt += 1
        try:
            if not CLIENT_CODE or not TOKEN_ID:
                raise RuntimeError("DHAN_CLIENT_CODE / DHAN_TOKEN_ID not set (environment or .env)")
            tsl = Tradehull(CLIENT_CODE, TOKEN_ID)
            if getattr(tsl, "instrument_df", None) is None:
                raise RuntimeError("Dhan SDK did not finish login (token rejected, or network/TLS error; see console)")
            notify("")
            return tsl
        except Exception as e:
            msg = (f"Dhan login failed (attempt {attempt}): {type(e).__name__}: {e}. "
                   f"Dashboard is view-only; regenerate the token, restart, or wait {retry_seconds}s for a retry")
            log(msg)
            notify(msg)
            time.sleep(retry_seconds)


def run_live(cfg, paper=False, dashboard=None, switch=None, keep_alive=True):
    """
    Live loop. All clock reads are IST (now_ist), matching the naive-IST candle data.

    alert mode (default): prints one line per valid trade plan.
    paper mode (--paper or trade_mode: paper): additionally prints every simulated exit with
      P&L, writes trades.csv after each exit, and prints a day summary at close. No orders.

    Entries are decided on closed candles. Exits (exit_mode tick, the default): while a position
    is open the loop also reads the spot LTP every tick_poll_seconds and exits the instant the stop
    or a target trades, at that LTP, with the option legs quoted at the same moment. Only the
    15:15 square off and the force close remain candle/clock driven.

    The loop polls Dhan continuously every poll_seconds and acts only on candles that have
    closed (start + candle_minutes <= now). One poll is always scheduled boundary_offset_seconds
    after each candle close, so a decision is normally taken about a second after the close.
    Any open position is force-closed force_close_grace_minutes after square_off_at if the
    square-off candle has not arrived, and again at market close as a last resort.

    The process does not exit on its own (keep_alive): after the close it keeps the dashboard and
    the journal available and waits for the next session; a failed Dhan login leaves the dashboard
    up in view-only mode and retries. Ctrl-C stops it.
    """
    mode = str(cfg.get("trade_mode", "paper")).lower()
    paper = paper or mode in ("paper", "live")
    switch = switch or TradeModeSwitch("live" if mode == "live" else "paper")
    out_dir = cfg["output_dir"]
    candle_minutes = int(cfg["candle_minutes"])
    poll = max(1, int(cfg["poll_seconds"]))
    boundary_offset = float(cfg.get("boundary_offset_seconds", 1))
    square_off = to_time(cfg["square_off_at"])
    tick_mode = str(cfg.get("exit_mode", "tick")).lower() == "tick"
    tick_every = max(1, int(cfg.get("tick_poll_seconds", 2)))
    grace = int(cfg.get("force_close_grace_minutes", 1))
    force_close_after = (datetime.datetime.combine(datetime.date.today(), square_off)
                         + datetime.timedelta(minutes=grace)).time()

    def on_alert(plan, ts, replay):
        line = format_alert(plan, ts, replay=replay)
        send_alert(tsl, cfg, line)
        log("ALERT " + line)                                        # also lands in the dashboard log
        if not replay:
            activity.record("alert", line, {"plan": {k: plan.get(k) for k in ("picture", "dir", "entry", "stop", "target1",
                                                                                 "target2", "lots", "risk", "reward")},
                                            "option": plan.get("option")}, when=now_ist())

    def on_signal(row):
        if not row.get("replay"):
            side = "SELL" if row["dir"] == -1 else "BUY"
            outcome = "TAKEN" if row["valid"] else f"rejected: {row['reject_reason']}"
            activity.record("signal", f"{row.get('symbol', '')} {side} picture {row['picture']} {outcome}".strip(),
                            row, when=now_ist())

    def on_trade(row):
        journal.record(row)
        if not row.get("replay"):
            activity.record("trade", f"{row['exit_reason']} -> {row['rupees']}", row, when=now_ist())

    def on_exit(row, ts):
        e = engines[row["symbol"]]
        if paper:
            send_alert(tsl, cfg, format_exit(row, ts, governor.totals()["pnl"], e.day.position["dir"]))
            write_outputs()
        if not e.replay:
            activity.record("exit", f"{row['reason']} {row['lots']} lot(s) at {row['exit_fill']:.2f}",
                            {k: row.get(k) for k in ("lots", "exit_fill", "points", "rupees", "reason", "legs", "charges")},
                            when=now_ist())

    # Journal and dashboard first: they need no broker, so previous days are viewable even when the
    # login fails or the market is shut.
    journal = TradeJournal(os.path.join(out_dir, "journal.json"))     # every completed trade, per day, with notes
    activity = ActivityLog(os.path.join(out_dir, "activity"))         # everything that happened, one JSON per day
    _vh.LOG_SINKS.append(lambda line: activity.record("log", line, when=now_ist()))
    if dashboard is None and bool(cfg.get("dashboard", True)):
        state = DashboardState(cfg, switch, journal=journal, activity=activity)
        state.restore_log(now_ist().date())
        _vh.LOG_SINKS.append(state.add_log)
        server = DashboardServer(state, switch, port=int(cfg.get("dashboard_port", 8787)),
                                 on_mode_change=lambda m: (log(f"CONTROL from dashboard: {m}"),
                                                           activity.record("control", str(m), when=now_ist())),
                                 cfg=cfg, journal=journal)
        server.start()
        dashboard = state
        log(f"Dashboard at {server.url}")

    def notice(text):
        if dashboard is not None and hasattr(dashboard, "set_notice"):
            dashboard.set_notice(text)

    tsl = _connect_dhan(notice, retry_seconds=int(cfg.get("login_retry_seconds", 300)))
    # One engine (and one option pricer) per index. All of them share the day's limits and one
    # position through the governor, which also ranks setups that fire on the same candle.
    icfgs = instrument_configs(cfg)
    symbols = list(icfgs)
    pricers = {sym: TradePricer(tsl, icfg, switch) for sym, icfg in icfgs.items()}
    engines = {sym: VwapEngine(icfg, on_alert=on_alert, on_exit=on_exit, on_trade=on_trade, on_signal=on_signal,
                               pricer=pricers[sym]) for sym, icfg in icfgs.items()}
    governor = DayGovernor(cfg, engines)
    activity.record("session", f"started in {switch.mode.upper()} mode, exit strategy {cfg.get('exit_strategy')}, "
                                f"instruments {', '.join(symbols)}", when=now_ist())
    def _mode_changed(m):
        log(f"TRADE MODE is now {m.upper()}"
            + (" - real MARKET orders will be placed for new entries and their exits" if m == "live" else ""))
        activity.record("control", f"trade mode -> {m}", when=now_ist())
    switch.on_change = _mode_changed
    log(f"Trade mode: {switch.mode.upper()} ({'simulated fills on real quotes, no orders' if switch.mode == 'paper' else 'REAL ORDERS'}); "
        f"candles polled every {poll}s; "
        f"{'exits on spot LTP every ' + str(tick_every) + 's while in a position' if tick_mode else 'candle-close exits'}")
    log(f"Instruments: {', '.join(symbols)}; shared limits: {cfg['max_trades_per_day']} trade(s), "
        f"{cfg['max_losses_per_day']} loss(es), {cfg['max_daily_loss']:.0f} rupees per day; one position at a time")
    for sym, icfg in icfgs.items():
        if len(symbols) > 1:
            log(f"  {sym}: max stop {float(icfg['max_stop']):g}, stop buffer {float(icfg['stop_buffer']):g}, "
                f"touch {float(icfg['touch_tolerance']):g}, slope {float(icfg['slope_min']):g}, "
                f"impulse {float(icfg['impulse_min']):g}, trail {float(icfg['trail_start_points']):g}/"
                f"{float(icfg['trail_distance_points']):g}/{float(icfg['trail_step_points']):g} pts")
    if not paper:
        log("Alert mode: plans only, exits are not reported")

    last_spot_ltp = None               # {symbol: ltp} while a position is on
    option_live = None
    live_candles = {sym: None for sym in symbols}

    def all_trades():
        return sorted((t for e in engines.values() for t in e.trades),
                      key=lambda t: (str(t["date"]), str(t["entry_time"]), str(t["exit_time"])))

    def all_signals():
        return sorted((x for e in engines.values() for x in e.signals), key=lambda x: pd.Timestamp(x["timestamp"]))

    def write_outputs():
        write_signals_csv(os.path.join(out_dir, "signals.csv"), all_signals())
        write_trades_csv(os.path.join(out_dir, "trades.csv"), all_trades())

    def publish(alert=None):
        if dashboard is None:
            return
        try:
            err = next((p.last_error for p in pricers.values() if p.last_error), None)
            dashboard.publish(engines, now_ist(), spot_ltp=last_spot_ltp, option_live=option_live,
                              alert=alert or err, fut_symbol=fut_symbols, live_candle=live_candles)
        except Exception:
            traceback.print_exc()

    last_ts = {}                       # {symbol: newest candle fed to its engine}
    today = None
    fut_symbols = {}
    sync_wait = float(cfg.get("candle_sync_wait_seconds", 10))
    hold = {"ts": None, "since": None}

    def fetch_closed(now, sym):
        """Closed, aligned candles of `sym` newer than its last_ts. Returns a DataFrame (possibly
        empty). Also records the candle still forming (for the dashboard only; the engine never sees it)."""
        spot_df = get_spot_data(tsl, sym, cfg["timeframe"])
        fut_df = get_fut_data(tsl, sym, cfg["timeframe"], fut_symbol=fut_symbols[sym])
        if spot_df.empty:
            live_candles[sym] = None
            return pd.DataFrame()
        forming = spot_df[spot_df["timestamp"] + pd.Timedelta(minutes=candle_minutes) > now]
        if len(forming):
            f = forming.iloc[-1]
            live_candles[sym] = {"t": f["timestamp"], "o": float(f["open"]), "h": float(f["high"]),
                                 "l": float(f["low"]), "c": float(f["close"])}
        else:
            live_candles[sym] = None
        if fut_df.empty:
            return pd.DataFrame()
        merged, _ = align_spot_fut(spot_df, fut_df)
        closed = merged[merged["timestamp"] + pd.Timedelta(minutes=candle_minutes) <= now]
        if last_ts.get(sym) is not None:
            closed = closed[closed["timestamp"] > last_ts[sym]]
        return closed

    def fetch_all(now):
        """{symbol: closed candles}. When one index's newest candle has been published and another's
        has not yet, that candle is held back for up to candle_sync_wait_seconds so that setups on
        the same candle are ranked against each other rather than taken first-come."""
        batches = {sym: fetch_closed(now, sym) for sym in symbols}
        if len(symbols) > 1:
            tops = {sym: (df["timestamp"].max() if len(df) else last_ts.get(sym)) for sym, df in batches.items()}
            known = [t for t in tops.values() if t is not None]
            newest = max(known) if known else None
            lagging = [sym for sym, t in tops.items() if newest is not None and (t is None or t < newest)]
            if lagging:
                if hold["ts"] != newest:
                    hold["ts"], hold["since"] = newest, now
                if (now - hold["since"]).total_seconds() < sync_wait:
                    for sym in symbols:
                        if sym not in lagging and len(batches[sym]):
                            batches[sym] = batches[sym][batches[sym]["timestamp"] < newest]
                else:
                    log(f"Candle {newest:%H:%M} still missing for {', '.join(lagging)} after {sync_wait:.0f}s; going ahead")
            else:
                hold["ts"] = hold["since"] = None
        return batches

    def process(batches):
        rows = []
        for sym, df in batches.items():
            for _, row in df.iterrows():
                rows.append((pd.Timestamp(row["timestamp"]), sym, row))
        if not rows:
            return
        rows.sort(key=lambda r: (r[0], symbols.index(r[1])))
        newest = rows[-1][0]
        for ts, grp in itertools.groupby(rows, key=lambda r: r[0]):
            grp = list(grp)
            for _, sym, row in grp:
                spot_c, fut_c = split_merged_row(row)
                e = engines[sym]
                # Everything but the newest candle is history (mid-day start or catch-up): mark its alerts.
                e.replay = ts < newest
                e.on_candle(spot_c, fut_c)
                last_ts[sym] = row["timestamp"]
            governor.resolve()
            for e in engines.values():
                e.replay = False
            h = governor.holder()
            pos = h.day.position if h is not None else None
            status = f"in position {h.symbol} dir {pos['dir']} fill {pos['fill']:.2f}" if pos else "flat"
            tot = governor.totals()
            syms = ", ".join(sym for _, sym, _ in grp)
            log(f"Processed candle {ts.strftime('%H:%M')} [{syms}] | {status} | "
                f"day pnl {tot['pnl']:.0f} | trades {tot['trades']}")
        write_outputs()
        publish()

    def end_of_session(now):
        h = governor.holder()
        if h is not None:
            log(f"Position still open at session end on {h.symbol}; force-closing at last known close")
            h.force_close(now, "session end")
            write_outputs()
        if paper and any(e.day is not None for e in engines.values()):
            tot = governor.totals()
            date = next(e.day.date for e in engines.values() if e.day is not None)
            log(f"Paper day summary {date}: {tot['trades']} trade(s), {tot['pnl']:.0f} rupees, {tot['losses']} loss(es)")

    session_closed = None          # date whose end_of_session has run

    while True:
        now = now_ist()
        if now.time() < MARKET_OPEN or now.weekday() >= 5:
            nxt = _next_open(now)
            wait = (nxt - now).total_seconds()
            notice(f"Waiting for market open at {nxt:%a %d %b %H:%M} IST. Dashboard and journal are live.")
            log(f"Waiting for market open at {nxt:%Y-%m-%d %H:%M} IST ({int(wait)}s)")
            time.sleep(min(wait, 300))
            continue
        if now.time() >= LOOP_END:
            if session_closed != now.date():
                end_of_session(now)
                publish()
                session_closed = now.date()
                if not keep_alive:
                    log("Market over. Bye.")
                    break
                log("Market over. Dashboard stays up; waiting for the next session (Ctrl-C to stop).")
            nxt = _next_open(now)
            notice(f"Market closed. Next session {nxt:%a %d %b %H:%M} IST. Dashboard and journal are live.")
            time.sleep(min((nxt - now).total_seconds(), 300))
            continue
        notice("")

        if today != now.date():
            today = now.date()
            last_ts = {}
            try:
                for sym in symbols:
                    fut_symbols[sym] = current_month_fut_symbol(sym, tsl.instrument_df, today)
                    log(f"Futures contract for {sym} {today}: {fut_symbols[sym]}")
                    n = index_lot_size(sym, tsl.instrument_df, today)
                    if n and n != int(icfgs[sym]["lot_size"]):
                        log(f"{sym}: lot size {n} from the instrument master (config said {icfgs[sym]['lot_size']})")
                        icfgs[sym]["lot_size"] = n
            except Exception:
                traceback.print_exc()
                time.sleep(poll)
                today = None
                continue
            for sym, e in engines.items():
                e.start_day(today, day_levels_live(tsl, icfgs[sym], today))
            # Restart during the day: the replay below rebuilds positions and counters, but replayed
            # exits are unpriced. Seed realised P&L and the loss count from the journal so the daily
            # loss gates still hold.
            prior = journal.day(str(today))
            if prior["trades"]:
                for sym, e in engines.items():
                    mine = [t for t in prior["trades"] if (t.get("symbol") or symbols[0]) == sym]
                    priced = [float(t["rupees"]) for t in mine if t.get("rupees") is not None]
                    e.day.pnl = sum(priced)
                    e.day.losses = sum(1 for r in priced if r < 0)
                log(f"Restored from journal: {len(prior['trades'])} trade(s) today, {prior['rupees']:.0f} rupees, "
                    f"{prior['losses']} loss(es)")
            publish()

        try:
            # Tick exit path first: nothing waits for a candle close while a position is open.
            h = governor.holder()
            if tick_mode and h is not None:
                ltp = get_spot_ltp(tsl, h.symbol)
                last_spot_ltp = {h.symbol: ltp}
                reason = h.on_tick(ltp, now_ist())
                if reason or h.day.position is None or h.day.position.get("half_booked"):
                    write_outputs()
                pos = h.day.position
                option_live = None
                if pos is not None and pos.get("option") and dashboard is not None:
                    try:
                        option_live = pricers[h.symbol].ltp([l["symbol"] for l in pos["option"]["legs"]])
                    except Exception:
                        option_live = None
                publish()
            elif dashboard is not None and h is None:
                option_live = None
                last_spot_ltp = None
            batches = fetch_all(now)
            if any(len(b) for b in batches.values()):
                process(batches)
            else:
                publish()                      # flat and between closes: still refresh the forming candle
            # Intraday guarantee: nothing stays open past square_off_at even if that candle never arrives.
            now = now_ist()
            h = governor.holder()
            if h is not None and now.time() >= force_close_after:
                log(f"Square-off candle not received by {force_close_after}; force-closing {h.symbol}")
                h.force_close(now, "session end")
                write_outputs()
        except Exception:
            traceback.print_exc()

        in_position = governor.holder() is not None
        time.sleep(_sleep_until_next_poll(now_ist(), poll, candle_minutes, boundary_offset,
                                          cap=tick_every if (tick_mode and in_position) else None))


# =============================================================================
# Backtest mode
# =============================================================================

def run_backtest(cfg, spot_path, fut_path, levels_path=None, out_dir=None):
    out_dir = out_dir or cfg["output_dir"]
    spot_df = pd.read_csv(spot_path)
    fut_df = pd.read_csv(fut_path)
    merged, dropped = align_spot_fut(spot_df, fut_df)
    log(f"Loaded {len(merged)} aligned candles; dropped {dropped} unmatched timestamps")

    manual = load_manual_levels(levels_path or cfg["levels_file"]) if cfg["levels_mode"] == "manual" else {}
    if str(cfg.get("exit_mode", "tick")).lower() != "candle":
        log("Backtest: CSV candles carry no ticks; using candle-close exit checks (exit_mode candle)")
        cfg = dict(cfg, exit_mode="candle")
    engine = VwapEngine(cfg, on_alert=lambda plan, ts, replay: print(format_alert(plan, ts)))

    merged["date"] = merged["timestamp"].dt.date
    prev_day = None
    for date, day_rows in merged.groupby("date", sort=True):
        if cfg["levels_mode"] == "manual":
            levels = manual.get(date, [])
        elif prev_day is not None:
            levels = [float(prev_day["high_spot"].max()), float(prev_day["low_spot"].min()),
                      float(prev_day["close_spot"].iloc[-1])]
        else:
            levels = []                       # first day in the file has no previous day
        engine.start_day(date, levels)
        for _, row in day_rows.iterrows():
            spot_c, fut_c = split_merged_row(row)
            engine.on_candle(spot_c, fut_c)
        prev_day = day_rows

    os.makedirs(out_dir, exist_ok=True)
    write_signals_csv(os.path.join(out_dir, "signals.csv"), engine.signals)
    write_trades_csv(os.path.join(out_dir, "trades.csv"), engine.trades)
    summary = write_summary(os.path.join(out_dir, "summary.txt"), engine.signals, engine.trades)
    print("Backtest rupees are a fixed-delta estimate (no option data in CSV backtests).")
    print(summary)
    return engine


# =============================================================================

def main():
    parser = argparse.ArgumentParser(description="Index VWAP intraday strategy (NIFTY, BANKNIFTY, ...)")
    parser.add_argument("--config", default=CONFIG_PATH)
    parser.add_argument("--backtest", action="store_true", help="run on CSV files instead of live Dhan data")
    parser.add_argument("--paper", action="store_true",
                        help="live paper-trade mode (the default): simulated fills on real quotes, no orders")
    parser.add_argument("--no-dashboard", action="store_true", help="do not serve the local dashboard")
    parser.add_argument("--dashboard-port", type=int, help="dashboard port (default from config, 8787)")
    parser.add_argument("--spot", help="spot candles CSV (backtest)")
    parser.add_argument("--fut", help="futures candles CSV (backtest)")
    parser.add_argument("--levels", help="manual levels CSV of date,price (overrides config levels_file)")
    parser.add_argument("--out", help="output folder (overrides config output_dir)")
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.levels:
        cfg["levels_mode"] = "manual"
        cfg["levels_file"] = args.levels
    if args.out:
        cfg["output_dir"] = args.out
    if args.no_dashboard:
        cfg["dashboard"] = False
    if args.dashboard_port:
        cfg["dashboard_port"] = args.dashboard_port

    if args.backtest:
        if not args.spot or not args.fut:
            parser.error("--backtest requires --spot and --fut")
        run_backtest(cfg, args.spot, args.fut, args.levels, cfg["output_dir"])
    else:
        try:
            run_live(cfg, paper=args.paper)
        except KeyboardInterrupt:
            log("Stopped by user.")


if __name__ == "__main__":
    main()
