"""
Option expression of a spot-point trade plan, priced with real Dhan quotes.

The cheat sheet names an option structure per picture:

  picture 2 (first pullback)   sell: naked put buy  or bear put spread   buy: naked call buy or bull call spread
  picture 3 (VWAP reclaim)     sell: bear call spread or naked call sell  buy: bull put spread or naked put sell
  picture 4 (failed breakout)  sell: naked put buy  or bear put spread   buy: naked call buy or bull call spread
  picture 5 (flat VWAP)        sell: bear call spread or naked call sell  buy: bull put spread or naked put sell

Defaults pick the first debit structure for 2 and 4 and the defined-risk spread for 3 and 5
(the sheet itself notes naked sells have no loss cap). Each is overridable in the config under
`option_structures`.

Nothing here places an order. DhanOptionPricer resolves the legs, reads their last traded
prices, asks Dhan for the margin a credit structure needs, and later prices every exit from the
legs' current LTPs. All rupee figures in live/paper mode come from here; no delta estimates.
`option_slippage_points` is applied per leg against the trade on every fill: buys fill above
the LTP, sells below it, both when opening and when closing a leg.

Charges follow Dhan's published schedule for NSE options: Rs 20 brokerage per executed order
(one order per leg per side) and statutory charges passed through at actuals. See DHAN_CHARGES.
"""
import pandas as pd

# Dhan brokerage + statutory charges for NSE index options, as published (verified 5 Dec 2026):
#   brokerage        Rs 20 per executed order                      dhan.co/pricing
#   STT              0.15% of premium, sell side only              Finance Act 2026, w.e.f. 1 Apr 2026
#   exchange txn     Rs 3,553 per crore of premium, each side       NSE/FA/73061 (27 Feb 2026, w.e.f. 1 Mar 2026)
#                    (Rs 3,552.99 transaction charge + Rs 0.01 NSE IPFT)
#   SEBI turnover    Rs 10 per crore, each side
#   stamp duty       0.003% of premium, buy side only
#   GST              18% on brokerage + exchange txn + SEBI
# Override any value under `charges:` in the config when a rate changes.
DHAN_CHARGES = {
    "brokerage_per_order": 20.0,
    "stt_sell_pct": 0.15,
    "exchange_txn_pct": 0.03553,
    "sebi_pct": 0.0001,
    "stamp_buy_pct": 0.003,
    "gst_pct": 18.0,
}


def charge_rates(cfg):
    rates = dict(DHAN_CHARGES)
    for k, v in (cfg.get("charges") or {}).items():
        if k in rates and v is not None:
            rates[k] = float(v)
    return rates


def order_charges(side, price, qty, rates):
    """Charges for one executed option order: side BUY/SELL, premium per unit, quantity in units."""
    turnover = float(price) * int(qty)
    brokerage = float(rates["brokerage_per_order"]) if qty else 0.0
    stt = turnover * rates["stt_sell_pct"] / 100.0 if side == "SELL" else 0.0
    exchange = turnover * rates["exchange_txn_pct"] / 100.0
    sebi = turnover * rates["sebi_pct"] / 100.0
    stamp = turnover * rates["stamp_buy_pct"] / 100.0 if side == "BUY" else 0.0
    gst = (brokerage + exchange + sebi) * rates["gst_pct"] / 100.0
    total = brokerage + stt + exchange + sebi + stamp + gst
    return {"turnover": turnover, "brokerage": brokerage, "stt": stt, "exchange": exchange,
            "sebi": sebi, "stamp": stamp, "gst": gst, "total": total}


def sum_charges(parts):
    keys = ("turnover", "brokerage", "stt", "exchange", "sebi", "stamp", "gst", "total")
    return {k: sum(p[k] for p in parts) for k in keys}


def round_trip_charges(entries, exits, rates):
    """entries/exits: lists of (side, price, qty). Total charges across all the orders."""
    return sum_charges([order_charges(*o, rates) for o in list(entries) + list(exits)])

# side, option type, strike selection
STRUCTURES = {
    "long_call":        [("BUY", "CE", "atm")],
    "long_put":         [("BUY", "PE", "atm")],
    "bull_call_spread": [("BUY", "CE", "atm"), ("SELL", "CE", "otm")],
    "bear_put_spread":  [("BUY", "PE", "atm"), ("SELL", "PE", "otm")],
    "bear_call_spread": [("SELL", "CE", "atm"), ("BUY", "CE", "otm")],
    "bull_put_spread":  [("SELL", "PE", "atm"), ("BUY", "PE", "otm")],
    "short_call":       [("SELL", "CE", "atm")],
    "short_put":        [("SELL", "PE", "atm")],
}

# Cheat-sheet names, printed in alerts and summaries alongside the picture number.
PICTURE_NAMES = {
    1: "Slope and side",
    2: "First pullback",
    3: "VWAP reclaim",
    4: "Failed breakout",
    5: "Flat VWAP",
}

STRUCTURE_LABELS = {
    "long_call": "naked call buy",
    "long_put": "naked put buy",
    "bull_call_spread": "bull call spread",
    "bear_put_spread": "bear put spread",
    "bear_call_spread": "bear call spread",
    "bull_put_spread": "bull put spread",
    "short_call": "naked call sell",
    "short_put": "naked put sell",
}


def picture_label(picture):
    """'First pullback (picture 2)'."""
    n = int(picture)
    name = PICTURE_NAMES.get(n)
    return f"{name} (picture {n})" if name else f"picture {n}"


DEFAULT_STRUCTURES = {
    "picture_2": {"sell": "long_put", "buy": "long_call"},
    "picture_3": {"sell": "bear_call_spread", "buy": "bull_put_spread"},
    "picture_4": {"sell": "long_put", "buy": "long_call"},
    "picture_5": {"sell": "bear_call_spread", "buy": "bull_put_spread"},
}


def structure_for(picture, direction, cfg):
    """Structure name for a picture and direction, from config overrides falling back to defaults."""
    key = f"picture_{int(picture)}"
    side = "sell" if int(direction) == -1 else "buy"
    overrides = cfg.get("option_structures") or {}
    name = (overrides.get(key) or {}).get(side) or DEFAULT_STRUCTURES.get(key, {}).get(side)
    if name is None:
        raise ValueError(f"no option structure configured for {key} {side}")
    name = str(name).strip().lower()
    if name not in STRUCTURES:
        raise ValueError(f"unknown option structure '{name}' for {key} {side}; "
                         f"choose one of {sorted(STRUCTURES)}")
    return name


def legs_for(structure, symbols):
    """Expand a structure into legs using resolved symbols {('CE','atm'): name, ...}."""
    return [{"side": side, "type": typ, "moneyness": m, "symbol": symbols[(typ, m)]}
            for side, typ, m in STRUCTURES[structure]]


def net_premium(legs):
    """Per-unit premium paid (positive = debit, negative = credit)."""
    return sum((l["entry"] if l["side"] == "BUY" else -l["entry"]) for l in legs)


def legs_pnl(legs, exits, lot_size, lots):
    """Rupees across legs for `lots` lots, before costs. exits: {symbol: exit price}."""
    total = 0.0
    for l in legs:
        move = exits[l["symbol"]] - l["entry"]
        total += (move if l["side"] == "BUY" else -move) * lot_size * lots
    return total


def _first_number(d, keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            try:
                return float(d[k])
            except (TypeError, ValueError):
                continue
    return None


class DhanOptionPricer:
    """Resolve, price and margin the option legs of a plan through a Dhan_Tradehull client."""

    MARGIN_KEYS = ("totalMargin", "total_margin", "totalMarginRequired", "requiredMargin")

    def __init__(self, tsl, cfg):
        self.tsl = tsl
        self.cfg = cfg
        self.symbol = str(cfg.get("symbol", "NIFTY"))
        self.expiry = int(cfg.get("option_expiry_index", 0))
        self.width = int(cfg.get("spread_width_strikes", 2))
        self.slip = float(cfg.get("option_slippage_points", 0.0))   # per unit, always against the trade
        self.rates = charge_rates(cfg)

    def _fill(self, ltp, buying):
        """Assumed fill for a quote: pay above the LTP when buying, receive below it when selling."""
        return ltp + self.slip if buying else ltp - self.slip

    # ---- resolution ---------------------------------------------------------

    def resolve_symbols(self):
        atm_ce, atm_pe, _ = self.tsl.ATM_Strike_Selection(Underlying=self.symbol, Expiry=self.expiry)
        otm_ce, otm_pe, _, _ = self.tsl.OTM_Strike_Selection(Underlying=self.symbol, Expiry=self.expiry,
                                                            OTM_count=self.width)
        if not all([atm_ce, atm_pe, otm_ce, otm_pe]):
            raise RuntimeError("Dhan could not resolve ATM/OTM option symbols")
        return {("CE", "atm"): atm_ce, ("PE", "atm"): atm_pe, ("CE", "otm"): otm_ce, ("PE", "otm"): otm_pe}

    def ltp(self, symbols):
        data = self.tsl.get_ltp_data(names=list(symbols))
        out = {}
        for s in symbols:
            if s not in data or data[s] is None:
                raise RuntimeError(f"no LTP for {s}")
            out[s] = float(data[s])
        return out

    def lot_size(self, any_symbol):
        try:
            n = int(self.tsl.get_lot_size(any_symbol) or 0)
        except Exception:
            n = 0
        return n if n > 0 else int(self.cfg["lot_size"])

    def _security_id(self, symbol):
        df = self.tsl.instrument_df
        hit = df[(df["SEM_CUSTOM_SYMBOL"] == symbol) | (df["SEM_TRADING_SYMBOL"] == symbol)]
        if hit.empty:
            raise RuntimeError(f"{symbol} not in instrument master")
        return str(hit.iloc[-1]["SEM_SMST_SECURITY_ID"])

    # ---- margin -------------------------------------------------------------

    def margin(self, legs, lot_size, lots):
        """(amount, kind). Combined margin with hedge benefit first; per-leg sum as fallback."""
        qty = int(lot_size * lots)
        try:
            scrips = [{"exchangeSegment": "NSE_FNO", "transactionType": l["side"], "quantity": qty,
                       "productType": "INTRADAY", "securityId": self._security_id(l["symbol"]),
                       "price": float(l["entry"]), "triggerPrice": 0.0} for l in legs]
            resp = self.tsl.Dhan.margin_calculator_multi(scrips)
            if isinstance(resp, dict) and resp.get("status") == "success":
                m = _first_number(resp.get("data") or {}, self.MARGIN_KEYS)
                if m is not None:
                    return m, "margin"
        except Exception:
            pass
        total = 0.0
        for l in legs:
            if l["side"] == "BUY":
                total += float(l["entry"]) * qty
                continue
            resp = self.tsl.margin_calculator(tradingsymbol=l["symbol"], exchange="NFO",
                                              transaction_type="SELL", quantity=qty, trade_type="MIS",
                                              price=float(l["entry"]))
            m = _first_number(resp, self.MARGIN_KEYS) if isinstance(resp, dict) else None
            if m is None:
                return None, "margin unavailable"
            total += m
        return total, "margin (per leg, no hedge benefit)"

    # ---- entry / exit -------------------------------------------------------

    def price_entry(self, plan, ts):
        """Legs with their current LTPs plus the amount needed to place the order."""
        structure = structure_for(plan["picture"], plan["dir"], self.cfg)
        legs = legs_for(structure, self.resolve_symbols())
        prices = self.ltp([l["symbol"] for l in legs])
        for l in legs:
            l["ltp"] = prices[l["symbol"]]
            l["entry"] = self._fill(l["ltp"], buying=(l["side"] == "BUY"))
        lot_size = self.lot_size(legs[0]["symbol"])
        lots = int(plan["lots"])
        premium = net_premium(legs)
        if premium > 0 and legs[0]["side"] == "BUY":          # long option or debit spread: pay premium
            amount, kind = premium * lot_size * lots, "premium"
        else:
            amount, kind = self.margin(legs, lot_size, lots)
        qty = lot_size * lots
        entry_charges = sum_charges([order_charges(l["side"], l["entry"], qty, self.rates) for l in legs])
        return {"structure": structure, "legs": legs, "lot_size": lot_size, "lots": lots,
                "net_premium": premium, "amount": amount, "amount_kind": kind,
                "entry_charges": entry_charges, "entry_charges_booked": False,
                "entry_time": pd.Timestamp(ts)}

    def price_exit(self, option, lots, ts):
        """(net rupees, per-leg exit rows, charges) for closing `lots` lots now.

        Charges: one exit order per leg at Dhan's schedule, plus the entry orders' charges the first
        time any part of the position is closed (the entry was one order per leg for all lots)."""
        legs = option["legs"]
        prices = self.ltp([l["symbol"] for l in legs])
        # Closing a bought leg means selling it (fill below LTP); closing a sold leg means buying it back.
        fills = {l["symbol"]: self._fill(prices[l["symbol"]], buying=(l["side"] == "SELL")) for l in legs}
        gross = legs_pnl(legs, fills, option["lot_size"], int(lots))
        qty = option["lot_size"] * int(lots)
        parts = [order_charges("SELL" if l["side"] == "BUY" else "BUY", fills[l["symbol"]], qty, self.rates)
                 for l in legs]
        if not option.get("entry_charges_booked"):
            parts.append(option["entry_charges"])
            option["entry_charges_booked"] = True
        charges = sum_charges(parts)
        exits = [{"side": l["side"], "symbol": l["symbol"], "entry": l["entry"],
                  "exit": fills[l["symbol"]], "exit_ltp": prices[l["symbol"]]} for l in legs]
        return gross - charges["total"], exits, charges


TICK = 0.05


def _tick(x):
    return max(TICK, round(round(x / TICK) * TICK, 2))


def safety_levels(side, opt_type, premium, entry, stop, target, delta, buffer):
    """Broker-side stop-loss and target prices for one option leg, in premium.

    The leg's premium at the strategy's spot stop and spot target is estimated with a fixed delta
    (calls move with spot, puts against it). Whichever of the two is adverse for this leg's side
    becomes the stop-loss, the other the target, each pushed `buffer` points further out so the
    program's own exit (at the unbuffered level) always fires first. Works for hedge legs too,
    whose adverse side is the trade's target."""
    sign = 1.0 if opt_type == "CE" else -1.0
    at_stop = premium + sign * delta * (stop - entry)
    at_target = premium + sign * delta * (target - entry)
    if side == "BUY":
        adverse, favourable = min(at_stop, at_target), max(at_stop, at_target)
        return {"stop_loss": _tick(adverse - buffer), "target": _tick(favourable + buffer)}
    adverse, favourable = max(at_stop, at_target), min(at_stop, at_target)
    return {"stop_loss": _tick(adverse + buffer), "target": _tick(favourable - buffer)}


def far_target(side, premium):
    """A broker target leg that will not realistically fill (trail strategy: ride the trend)."""
    return _tick(premium * 5.0) if side == "BUY" else _tick(premium * 0.1)


def book_real_entry(opt, fills, rates):
    """Replace the simulated entry fills of `opt` with executed prices and recompute premium,
    amount (for debit structures) and entry charges. Marks the position as live."""
    qty = opt["lot_size"] * opt["lots"]
    for l in opt["legs"]:
        l["entry"] = float(fills[l["symbol"]])
    opt["execution"] = "live"
    opt["net_premium"] = net_premium(opt["legs"])
    if opt.get("amount_kind") == "premium":
        opt["amount"] = opt["net_premium"] * qty
    opt["entry_charges"] = sum_charges([order_charges(l["side"], l["entry"], qty, rates) for l in opt["legs"]])
    return opt


def closing_legs(opt):
    """The orders that close a position: sell what was bought, buy back what was sold."""
    return [{"side": "SELL" if l["side"] == "BUY" else "BUY", "symbol": l["symbol"]} for l in opt["legs"]]


def book_real_exit(opt, fills, lots, rates):
    """(net rupees, per-leg exit rows, charges) for `lots` lots closed at executed prices."""
    legs = opt["legs"]
    qty = opt["lot_size"] * int(lots)
    gross = legs_pnl(legs, fills, opt["lot_size"], int(lots))
    parts = [order_charges(cl["side"], float(fills[cl["symbol"]]), qty, rates) for cl in closing_legs(opt)]
    if not opt.get("entry_charges_booked"):
        parts.append(opt["entry_charges"])
        opt["entry_charges_booked"] = True
    charges = sum_charges(parts)
    exits = [{"side": l["side"], "symbol": l["symbol"], "entry": l["entry"],
              "exit": float(fills[l["symbol"]]), "exit_ltp": float(fills[l["symbol"]])} for l in legs]
    return gross - charges["total"], exits, charges


def describe_option(opt):
    """'long_put: BUY NIFTY 09 DEC 25650 PUT @142.50 | amount 9262.50 (premium)'."""
    if not opt:
        return "option legs unpriced"
    def leg_txt(l):
        q = f" (ltp {l['ltp']:.2f})" if "ltp" in l and abs(l["ltp"] - l["entry"]) > 1e-9 else ""
        return f"{l['side']} {l['symbol']} @{l['entry']:.2f}{q}"
    legs = ", ".join(leg_txt(l) for l in opt["legs"])
    prem = opt["net_premium"]
    prem_txt = f" | net {'debit' if prem >= 0 else 'credit'} {abs(prem):.2f}/unit" if len(opt["legs"]) > 1 else ""
    amt = f"{opt['amount']:.2f}" if opt.get("amount") is not None else "n/a"
    label = STRUCTURE_LABELS.get(opt["structure"], opt["structure"])
    return f"{label}: {legs}{prem_txt} | amount {amt} ({opt['amount_kind']})"


def describe_exits(exits):
    return ", ".join(f"{e['symbol']} {e['entry']:.2f} -> {e['exit']:.2f}" for e in exits)
