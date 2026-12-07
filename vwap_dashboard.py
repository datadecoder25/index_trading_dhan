"""
Local web dashboard for the live loop and the paper/live trade-mode switch.

  TradeModeSwitch   paper (default) or live; switching to live needs the confirmation word.
                    Its `paper_trade` flag is what vwap_main's entry/exit branch reads.
  DashboardState    thread-safe snapshot the live loop publishes and the page polls.
  TradeJournal      per-day record of every completed trade with notes, persisted as JSON in the
                    output folder and reloaded on start.
  ActivityLog       per-day record of everything that happened (log lines, setups, alerts, entries,
                    exits, trades, control changes, errors) in <output_dir>/activity/<date>.json.
                    On restart the dashboard log is rebuilt from it and the day's priced trades,
                    P&L and loss count are restored, so a restart loses nothing.
  DashboardServer   stdlib HTTP server on localhost: GET / (page), GET /api/state, POST /api/mode.

No order code lives here: real orders are placed by vwap_helper.place_option_orders, called from
the paper-or-real branch in vwap_main.TradePricer. The dashboard only flips the switch.
The page itself (vwap_dashboard.html) is plain HTML + canvas, no CDN, no dependencies; it draws
the chart at device pixel ratio so it is crisp on HiDPI screens.
"""
import copy
import datetime
import json
import os
import threading
from urllib.parse import urlparse, parse_qs
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pandas as pd

from vwap_options import STRUCTURE_LABELS, legs_pnl, picture_label

CONFIRM_WORD = "LIVE"


# =============================================================================
# Trade mode switch
# =============================================================================

class TradeModeSwitch:
    """paper -> live requires confirm == CONFIRM_WORD; live -> paper is immediate."""

    def __init__(self, mode="paper", on_change=None):
        self._mode = "paper"
        self._lock = threading.Lock()
        self.on_change = on_change
        self.history = []
        if mode == "live":
            self.request("live", CONFIRM_WORD)

    @property
    def mode(self):
        with self._lock:
            return self._mode

    @property
    def paper_trade(self):
        """True: simulate fills, place nothing. False: place real orders (vwap_main's else branch)."""
        return self.mode == "paper"

    def request(self, mode, confirm=None):
        """Returns (ok, message)."""
        mode = str(mode).strip().lower()
        if mode not in ("paper", "live"):
            return False, f"unknown mode '{mode}'"
        if mode == "live" and (confirm or "").strip() != CONFIRM_WORD:
            return False, f"switching to live needs the confirmation word {CONFIRM_WORD}"
        with self._lock:
            if mode == self._mode:
                return True, f"already in {mode} mode"
            self._mode = mode
        self.history.append((datetime.datetime.now(), mode))
        if self.on_change:
            self.on_change(mode)
        return True, f"trade mode is now {mode.upper()}"


# =============================================================================
# Trade journal
# =============================================================================

JOURNAL_FIELDS = ("symbol", "entry_time", "exit_time", "picture", "dir", "fill", "exit_fill", "stop", "target1", "lots",
                  "points", "rupees", "exit_reason", "structure", "legs", "amount", "charges", "rupee_model",
                  "exit_strategy", "execution")


class TradeJournal:
    """{date: {"notes": str, "trades": [trade + "note"]}} on disk. Every completed trade is appended
    by the engine's on_trade callback; the dashboard reads day summaries and edits notes."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._data = {}
        self._load()

    def _load(self):
        if self.path and os.path.exists(self.path):
            try:
                with open(self.path) as f:
                    self._data = json.load(f) or {}
            except (OSError, ValueError):
                self._data = {}

    def _save(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._data, f, indent=1)
        os.replace(tmp, self.path)

    @staticmethod
    def _key(trade):
        return str(_jsonable(trade.get("date")))

    def record(self, trade):
        if trade.get("replay"):
            return False              # a restart's reconstruction of a trade already recorded live
        row = {k: _jsonable(trade.get(k)) for k in JOURNAL_FIELDS}
        row["note"] = ""
        with self._lock:
            day = self._data.setdefault(self._key(trade), {"notes": "", "trades": []})
            sig = (row["entry_time"], row["exit_time"], row["picture"], row["dir"], row["lots"])
            if any((t["entry_time"], t["exit_time"], t["picture"], t["dir"], t["lots"]) == sig for t in day["trades"]):
                return False
            day["trades"].append(row)
            self._save()
        return True

    def set_day_notes(self, date, notes):
        with self._lock:
            day = self._data.setdefault(str(date), {"notes": "", "trades": []})
            day["notes"] = str(notes or "")
            self._save()
        return True, "saved"

    def set_trade_note(self, date, index, note):
        with self._lock:
            day = self._data.get(str(date))
            try:
                day["trades"][int(index)]["note"] = str(note or "")
            except (TypeError, KeyError, IndexError, ValueError):
                return False, f"no trade {index} on {date}"
            self._save()
        return True, "saved"

    @staticmethod
    def _summary(date, day):
        trades = day["trades"]
        priced = [t for t in trades if t.get("rupees") is not None]
        by = {}
        for t in priced:
            k = t.get("exit_strategy") or "?"
            by.setdefault(k, {"trades": 0, "rupees": 0.0})
            by[k]["trades"] += 1
            by[k]["rupees"] += float(t["rupees"])
        return {"date": date, "trades": len(trades), "unpriced": len(trades) - len(priced),
                "wins": sum(1 for t in priced if t["rupees"] > 0),
                "losses": sum(1 for t in priced if t["rupees"] <= 0),
                "rupees": round(sum(float(t["rupees"]) for t in priced), 2),
                "charges": round(sum(float(t.get("charges") or 0.0) for t in trades), 2),
                "by_strategy": by, "has_notes": bool(day.get("notes")),
                "live_trades": sum(1 for t in trades if t.get("execution") == "live")}

    def days(self):
        with self._lock:
            return [self._summary(d, self._data[d]) for d in sorted(self._data, reverse=True)]

    def day(self, date):
        with self._lock:
            day = self._data.get(str(date), {"notes": "", "trades": []})
            out = self._summary(str(date), day)
            out["notes"] = day.get("notes", "")
            out["trades"] = copy.deepcopy(day["trades"])
            return out


# =============================================================================
# Activity log: one JSON per day with every event
# =============================================================================

class ActivityLog:
    """Append-only per-day event file. Events: {"time", "type", "text", "data"}. Types used:
    log, signal, alert, entry, exit, trade, control, error, session."""

    def __init__(self, directory):
        self.directory = directory
        self._lock = threading.Lock()
        self._cache = {}          # date -> list of events (today's, loaded on first touch)

    def path(self, date):
        return os.path.join(self.directory, f"{date}.json")

    def _load(self, date):
        date = str(date)
        if date in self._cache:
            return self._cache[date]
        events = []
        p = self.path(date)
        if os.path.exists(p):
            try:
                with open(p) as f:
                    events = (json.load(f) or {}).get("events", [])
            except (OSError, ValueError):
                events = []
        self._cache[date] = events
        return events

    def _save(self, date):
        os.makedirs(self.directory, exist_ok=True)
        tmp = self.path(date) + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"date": str(date), "events": self._cache[str(date)]}, f, indent=1)
        os.replace(tmp, self.path(date))

    def record(self, type_, text, data=None, when=None):
        when = pd.Timestamp(when) if when is not None else pd.Timestamp(datetime.datetime.now())
        ev = {"time": when.strftime("%Y-%m-%d %H:%M:%S"), "type": type_, "text": str(text),
              "data": _jsonable(data) if data is not None else None}
        date = when.strftime("%Y-%m-%d")
        with self._lock:
            self._load(date).append(ev)
            self._save(date)
        return ev

    def events(self, date, types=None):
        with self._lock:
            evs = list(self._load(str(date)))
        return [e for e in evs if types is None or e["type"] in types]

    def days(self):
        if not os.path.isdir(self.directory):
            return []
        return sorted(f[:-5] for f in os.listdir(self.directory) if f.endswith(".json") and len(f) == 15)


# =============================================================================
# Dashboard state
# =============================================================================

def _jsonable(v):
    if isinstance(v, (pd.Timestamp, datetime.datetime)):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, (datetime.date,)):
        return v.isoformat()
    if isinstance(v, datetime.time):
        return v.strftime("%H:%M:%S")
    if isinstance(v, float) and (v != v):          # NaN
        return None
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


def status_of(engine, now, cfg):
    """waiting | range ready | buy | sell | stopped out | exited"""
    day = engine.day
    if day is None:
        return "waiting"
    if day.position is not None:
        return "buy" if day.position["dir"] == 1 else "sell"
    todays = [t for t in engine.trades if t["date"] == day.date]
    if todays:
        return "stopped out" if "stop" in str(todays[-1]["exit_reason"]) else "exited"
    ind = getattr(engine, "last_ind", None) or {}
    from vwap_helper import to_time
    if ind.get("or_complete") and now.time() >= to_time(cfg["no_trade_before"]):
        return "range ready"
    return "waiting"


class DashboardState:
    def __init__(self, cfg, switch, log_lines=300, journal=None, activity=None):
        self.cfg = cfg
        self.switch = switch
        self.journal = journal
        self.activity = activity
        self._lock = threading.Lock()
        self.notice = ""
        self._snap = {"status": "waiting", "mode": switch.mode, "candles": [], "vwap": [], "levels": [],
                      "range": None, "position": None, "option": None, "trades": [], "signals": [], "day_pnl": 0.0,
                      "spot_ltp": None, "alert": None, "log": [], "symbol": cfg.get("symbol", "NIFTY"),
                      "updated": None, "fut_symbol": None}
        self.log_lines = deque(maxlen=log_lines)

    def add_log(self, line):
        self.log_lines.append(line)

    def restore_log(self, date):
        """Rebuild the log panel from the day's activity file (earlier sessions today)."""
        if self.activity is None:
            return 0
        prior = [e["text"] for e in self.activity.events(date, types=("log",))]
        if prior:
            for line in prior:
                self.log_lines.append(line)
            self.log_lines.append(f"{datetime.datetime.now():%H:%M:%S}  ---------- restarted: {len(prior)} earlier log lines restored ----------")
        return len(prior)

    def set_notice(self, text):
        """Header line for the loop's situation: waiting for open, market closed, login failed."""
        self.notice = str(text or "")

    def publish(self, engines, now, spot_ltp=None, option_live=None, alert=None, fut_symbol=None, live_candle=None):
        """`engines`: one VwapEngine or {symbol: VwapEngine}. spot_ltp, fut_symbol and live_candle may
        be scalars (single instrument) or {symbol: value}."""
        if not isinstance(engines, dict):
            engines = {getattr(engines, "symbol", self.cfg.get("symbol", "NIFTY")): engines}
        symbols = list(engines)

        def per(v, sym):
            if isinstance(v, dict) and (set(v) & set(symbols)):
                return v.get(sym)
            return v if len(symbols) == 1 else None

        inst = {}
        for sym, e in engines.items():
            inst[sym] = self._instrument_snapshot(e, now, per(spot_ltp, sym), option_live,
                                                  per(fut_symbol, sym), per(live_candle, sym))
        # The headline instrument: the one holding a position, else the first.
        selected = next((sym for sym in symbols if inst[sym]["position"] is not None), symbols[0])
        snap = dict(inst[selected])
        snap.update({"mode": self.switch.mode, "updated": now, "alert": alert, "log": list(self.log_lines),
                     "symbols": symbols, "selected": selected, "instruments": inst})
        # Trades and P&L for the day across every instrument.
        dates = [e.day.date for e in engines.values() if e.day is not None]
        if dates:
            date = dates[0]
            if self.journal is not None:
                # The journal holds the day's real, priced trades across restarts (replayed trades are
                # unpriced reconstructions and are not recorded there).
                todays = self.journal.day(str(date))["trades"]
            else:
                todays = sorted((t for e in engines.values() for t in e.trades if t["date"] == date),
                                key=lambda t: (str(t["entry_time"]), str(t["exit_time"])))
            snap["trades"] = [self._trade_row(t, symbols[0]) for t in todays]
            snap["day_pnl"] = float(sum(e.day.pnl for e in engines.values() if e.day is not None))
        else:
            snap["trades"], snap["day_pnl"] = [], 0.0
        with self._lock:
            self._snap = _jsonable(snap)

    @staticmethod
    def _trade_row(t, default_symbol):
        return {"symbol": t.get("symbol") or default_symbol,
                "entry_time": t["entry_time"], "exit_time": t["exit_time"],
                "picture": picture_label(t["picture"]), "side": "BUY" if t["dir"] == 1 else "SELL",
                "structure": STRUCTURE_LABELS.get(t.get("structure"), t.get("structure")) or "",
                "legs": t.get("legs", ""), "lots": t["lots"], "points": t["points"],
                "charges": t.get("charges"), "rupees": t["rupees"], "exit_reason": t["exit_reason"],
                "model": t.get("rupee_model", ""), "exit_strategy": t.get("exit_strategy", "")}

    def _instrument_snapshot(self, engine, now, spot_ltp, option_live, fut_symbol, live_candle):
        cfg = engine.cfg
        day = engine.day
        snap = {"status": status_of(engine, now, cfg), "symbol": getattr(engine, "symbol", cfg.get("symbol", "NIFTY")),
                "fut_symbol": fut_symbol, "spot_ltp": spot_ltp, "live_candle": live_candle,
                "lot_size": int(cfg.get("lot_size") or 0), "max_stop": float(cfg.get("max_stop") or 0)}
        if day is None:
            snap.update({"candles": [], "vwap": [], "levels": [], "range": None, "position": None,
                         "option": None, "signals": [], "day_pnl": 0.0})
            return snap
        ind = getattr(engine, "last_ind", None) or {}
        vwaps = getattr(day, "vwap_spot", [])
        snap["candles"] = [{"t": c["timestamp"], "o": c["open"], "h": c["high"], "l": c["low"], "c": c["close"]}
                           for c in day.spot]
        snap["vwap"] = list(vwaps)
        snap["levels"] = engine.current_levels(ind) if ind else list(day.levels)
        snap["range"] = ({"high": ind.get("or_high"), "low": ind.get("or_low"), "complete": bool(ind.get("or_complete")),
                          "start": cfg["opening_range_start"], "end": cfg["opening_range_end"]}
                         if ind.get("or_high") is not None else None)
        p = day.position
        if p is not None:
            opt = p.get("option") or {}
            legs = []
            for l in opt.get("legs", []):
                live = (option_live or {}).get(l["symbol"])
                sf = (opt.get("safety") or {}).get(l["symbol"]) or {}
                legs.append({"side": l["side"], "symbol": l["symbol"], "type": l["type"],
                             "entry": l["entry"], "ltp": live,
                             "broker_stop": sf.get("stop_loss"), "broker_target": sf.get("target")})
            unreal = None
            if legs and all(l["ltp"] is not None for l in legs):
                unreal = legs_pnl(opt["legs"], {l["symbol"]: l["ltp"] for l in legs}, opt["lot_size"], p["lots_open"])
            snap["position"] = {"dir": p["dir"], "side": "BUY" if p["dir"] == 1 else "SELL",
                                "picture": picture_label(p["picture"]), "entry": p["fill"],
                                "entry_time": p["entry_time"], "stop": p["stop"], "target1": p["target1"],
                                "target2": p["target2"], "lots": p["lots"], "lots_open": p["lots_open"],
                                "half_booked": p["half_booked"], "trailing": bool(p.get("trailing")),
                                "hwm": p.get("hwm"), "exit_strategy": p.get("exit_strategy", ""),
                                "execution": opt.get("execution", "paper")
                                if opt else ("unpriced: " + str(p.get("unpriced_reason")))}
            snap["option"] = ({"structure": STRUCTURE_LABELS.get(opt["structure"], opt["structure"]),
                               "legs": legs, "lot_size": opt["lot_size"], "lots": p["lots_open"],
                               "amount": opt.get("amount"), "amount_kind": opt.get("amount_kind"),
                               "unrealised": unreal} if opt else None)
        else:
            snap["position"] = None
            snap["option"] = None
        sigs = [x for x in engine.signals if pd.Timestamp(x["timestamp"]).date() == day.date]
        snap["signals"] = [{"time": x["timestamp"], "picture": picture_label(x["picture"]),
                            "side": "BUY" if x["dir"] == 1 else "SELL", "bias": x.get("bias"),
                            "entry": x.get("entry"), "stop": x.get("stop"), "target1": x.get("target1"),
                            "risk": x.get("risk"), "reward": x.get("reward"), "lots": x.get("lots"),
                            "valid": bool(x["valid"]), "reject_reason": x.get("reject_reason") or "",
                            "zone_low": x.get("zone_low"), "zone_high": x.get("zone_high"),
                            "confirmations": x.get("confirmations")} for x in sigs]
        snap["day_pnl"] = day.pnl
        return snap

    def snapshot(self):
        with self._lock:
            snap = copy.deepcopy(self._snap)
        snap["mode"] = self.switch.mode          # always current, not as of the last publish
        snap["exit_strategy"] = str(self.cfg.get("exit_strategy", "hybrid")).lower()
        snap["max_trades_per_day"] = int(self.cfg.get("max_trades_per_day", 0) or 0)
        snap["journal"] = self.journal.days() if self.journal is not None else []
        snap["notice"] = self.notice
        snap["log"] = snap.get("log") or list(self.log_lines)
        return snap


# =============================================================================
# HTTP server
# =============================================================================

def set_exit_strategy(cfg, value):
    """Dashboard toggle: trail or fixed, for NEW positions (open ones keep the strategy they entered with)."""
    v = str(value or "").strip().lower()
    if v not in ("hybrid", "trail", "fixed"):
        return False, f"exit strategy must be hybrid, trail or fixed, not '{value}'"
    cfg["exit_strategy"] = v
    return True, f"exit strategy for new trades is now {v.upper()}"


def _make_handler(state, switch, on_mode_change=None, cfg=None, journal=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a, **k):      # quiet
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.startswith("/api/state"):
                return self._send(200, json.dumps(state.snapshot()))
            if self.path.startswith("/api/activity"):
                act = getattr(state, "activity", None)
                if act is None:
                    return self._send(404, json.dumps({"error": "no activity log"}))
                q = parse_qs(urlparse(self.path).query)
                date = (q.get("date") or [""])[0]
                return self._send(200, json.dumps({"date": date, "events": act.events(date)} if date else {"days": act.days()}))
            if self.path.startswith("/api/journal"):
                if journal is None:
                    return self._send(404, json.dumps({"error": "no journal"}))
                q = parse_qs(urlparse(self.path).query)
                date = (q.get("date") or [""])[0]
                return self._send(200, json.dumps(journal.day(date) if date else journal.days()))
            if self.path == "/" or self.path.startswith("/index"):
                return self._send(200, page_html(), "text/html")
            return self._send(404, json.dumps({"error": "not found"}))

        def do_POST(self):
            if not (self.path.startswith("/api/mode") or self.path.startswith("/api/exit_strategy")
                    or self.path.startswith("/api/journal/notes")):
                return self._send(404, json.dumps({"error": "not found"}))
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, json.dumps({"ok": False, "message": "bad json"}))
            if self.path.startswith("/api/journal/notes"):
                if journal is None:
                    return self._send(404, json.dumps({"ok": False, "message": "no journal"}))
                if "index" in body:
                    ok, msg = journal.set_trade_note(body.get("date"), body.get("index"), body.get("note"))
                else:
                    ok, msg = journal.set_day_notes(body.get("date"), body.get("notes"))
                return self._send(200 if ok else 409, json.dumps({"ok": ok, "message": msg}))
            if self.path.startswith("/api/exit_strategy"):
                target_cfg = cfg if cfg is not None else state.cfg
                ok, msg = set_exit_strategy(target_cfg, body.get("exit_strategy"))
                if ok and on_mode_change:
                    on_mode_change(f"exit strategy {target_cfg['exit_strategy']}")
                return self._send(200 if ok else 409, json.dumps({"ok": ok, "message": msg,
                                                                  "exit_strategy": target_cfg.get("exit_strategy")}))
            ok, msg = switch.request(body.get("mode"), body.get("confirm"))
            if ok and on_mode_change:
                on_mode_change(switch.mode)
            return self._send(200 if ok else 409, json.dumps({"ok": ok, "message": msg, "mode": switch.mode}))
    return Handler


class DashboardServer:
    def __init__(self, state, switch, host="127.0.0.1", port=8787, on_mode_change=None, cfg=None, journal=None):
        self.httpd = ThreadingHTTPServer((host, port), _make_handler(state, switch, on_mode_change, cfg, journal))
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="dashboard", daemon=True)

    @property
    def url(self):
        h, p = self.httpd.server_address[:2]
        return f"http://{h}:{p}/"

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


# =============================================================================
# Page
# =============================================================================

PAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vwap_dashboard.html")


def page_html():
    """The dashboard page, read from vwap_dashboard.html on every request so edits show on reload."""
    with open(PAGE_PATH, encoding="utf-8") as f:
        return f.read()
