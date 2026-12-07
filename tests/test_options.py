"""Option structures per picture, Dhan-priced entries/exits, and the amount needed to place the order."""
import pandas as pd
import pytest

import vwap_helper as vh
import vwap_options as vo
from vwap_helper import VwapEngine, format_alert, format_exit
from conftest import open_position


# ---------------------------------------------------------------------------
# A fake Tradehull that knows four option symbols and their prices
# ---------------------------------------------------------------------------

class FakeDhanAPI:
    def __init__(self, multi_margin=48500.0, fail=False):
        self.multi_margin = multi_margin
        self.fail = fail
        self.calls = []

    def margin_calculator_multi(self, scrip_list, include_position=False, include_order=False):
        self.calls.append(scrip_list)
        if self.fail:
            return {"status": "failure", "remarks": "boom"}
        return {"status": "success", "data": {"totalMargin": self.multi_margin}}


class FakeTsl:
    ATM_CE, ATM_PE = "NIFTY 09 DEC 25650 CALL", "NIFTY 09 DEC 25650 PUT"
    OTM_CE, OTM_PE = "NIFTY 09 DEC 25750 CALL", "NIFTY 09 DEC 25550 PUT"

    def __init__(self, prices, lot_size=65, multi_margin=48500.0, margin_fail=False):
        self.prices = dict(prices)
        self.lot = lot_size
        self.Dhan = FakeDhanAPI(multi_margin, fail=margin_fail)
        self.ltp_calls = []
        self.instrument_df = pd.DataFrame([
            {"SEM_CUSTOM_SYMBOL": s, "SEM_TRADING_SYMBOL": s.replace(" ", "-"), "SEM_SMST_SECURITY_ID": i,
             "SEM_LOT_UNITS": lot_size}
            for i, s in enumerate([self.ATM_CE, self.ATM_PE, self.OTM_CE, self.OTM_PE], start=100)])

    def ATM_Strike_Selection(self, Underlying, Expiry):
        return self.ATM_CE, self.ATM_PE, 25650.0

    def OTM_Strike_Selection(self, Underlying, Expiry, OTM_count=1):
        assert OTM_count == 2
        return self.OTM_CE, self.OTM_PE, 25750.0, 25550.0

    def get_ltp_data(self, names, debug="NO"):
        names = names if isinstance(names, list) else [names]
        self.ltp_calls.append(list(names))
        return {n: self.prices[n] for n in names}

    def get_lot_size(self, tradingsymbol):
        return self.lot

    def margin_calculator(self, tradingsymbol, exchange, transaction_type, quantity, trade_type, price, **kw):
        return {"totalMargin": 60000.0}


PRICES = {FakeTsl.ATM_CE: 150.0, FakeTsl.ATM_PE: 142.5, FakeTsl.OTM_CE: 60.0, FakeTsl.OTM_PE: 55.0}


@pytest.fixture
def ocfg():
    # option_slippage_points 0 here so the pricing tests read directly off the fake LTPs;
    # slippage has its own tests below.
    return dict(vh.DEFAULT_CONFIG, levels_mode="manual", option_slippage_points=0.0)


# ---------------------------------------------------------------------------
# Structure selection follows the cheat sheet
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("picture,direction,expected", [
    (2, -1, "long_put"), (2, 1, "long_call"),
    (4, -1, "long_put"), (4, 1, "long_call"),
    (3, -1, "bear_call_spread"), (3, 1, "bull_put_spread"),
    (5, -1, "bear_call_spread"), (5, 1, "bull_put_spread"),
])
def test_default_structure_per_picture(ocfg, picture, direction, expected):
    assert vo.structure_for(picture, direction, ocfg) == expected


def test_structure_override_from_config(ocfg):
    ocfg["option_structures"] = {"picture_3": {"sell": "short_call", "buy": "short_put"}}
    assert vo.structure_for(3, -1, ocfg) == "short_call"
    assert vo.structure_for(3, 1, ocfg) == "short_put"
    assert vo.structure_for(2, -1, ocfg) == "long_put"          # untouched pictures keep defaults


def test_unknown_structure_is_rejected(ocfg):
    ocfg["option_structures"] = {"picture_2": {"sell": "iron_condor"}}
    with pytest.raises(ValueError):
        vo.structure_for(2, -1, ocfg)


def test_load_config_keeps_structure_mapping(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("option_structures:\n  picture_5: {sell: short_call, buy: short_put}\nspread_width_strikes: 3\n")
    cfg = vh.load_config(str(p))
    assert cfg["option_structures"]["picture_5"] == {"sell": "short_call", "buy": "short_put"}
    assert cfg["spread_width_strikes"] == 3


# ---------------------------------------------------------------------------
# Pricing on entry: real LTPs and the amount needed
# ---------------------------------------------------------------------------

def test_long_put_entry_amount_is_premium(ocfg):
    tsl = FakeTsl(PRICES)
    pricer = vo.DhanOptionPricer(tsl, ocfg)
    opt = pricer.price_entry({"picture": 2, "dir": -1, "lots": 2}, pd.Timestamp("2026-12-03 11:25"))
    assert opt["structure"] == "long_put"
    assert [(l["side"], l["symbol"], l["entry"]) for l in opt["legs"]] == [("BUY", FakeTsl.ATM_PE, 142.5)]
    assert opt["lot_size"] == 65
    assert opt["net_premium"] == 142.5                     # per unit, positive = debit
    assert opt["amount"] == pytest.approx(142.5 * 65 * 2)
    assert opt["amount_kind"] == "premium"
    assert not tsl.Dhan.calls                              # no margin call for a debit structure


def test_bear_call_spread_entry_uses_dhan_margin_with_hedge(ocfg):
    tsl = FakeTsl(PRICES)
    pricer = vo.DhanOptionPricer(tsl, ocfg)
    opt = pricer.price_entry({"picture": 3, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    assert opt["structure"] == "bear_call_spread"
    assert [(l["side"], l["symbol"], l["entry"]) for l in opt["legs"]] == [
        ("SELL", FakeTsl.ATM_CE, 150.0), ("BUY", FakeTsl.OTM_CE, 60.0)]
    assert opt["net_premium"] == pytest.approx(-90.0)     # credit
    assert opt["amount"] == 48500.0
    assert opt["amount_kind"] == "margin"
    legs_sent = tsl.Dhan.calls[0]
    assert {l["transactionType"] for l in legs_sent} == {"BUY", "SELL"}
    assert all(l["quantity"] == 65 and l["exchangeSegment"] == "NSE_FNO" for l in legs_sent)


def test_margin_falls_back_to_per_leg_sum_when_multi_fails(ocfg):
    tsl = FakeTsl(PRICES, margin_fail=True)
    pricer = vo.DhanOptionPricer(tsl, ocfg)
    opt = pricer.price_entry({"picture": 5, "dir": 1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    assert opt["structure"] == "bull_put_spread"
    # short leg margin from Dhan + premium of the long hedge leg (55 * 65 * 1 lot)
    assert opt["amount"] == pytest.approx(60000.0 + 55.0 * 65)
    assert opt["amount_kind"] == "margin (per leg, no hedge benefit)"


# ---------------------------------------------------------------------------
# Pricing on exit: P&L from the legs' LTP movement
# ---------------------------------------------------------------------------

def test_exit_pnl_long_put(ocfg):
    tsl = FakeTsl(PRICES)
    pricer = vo.DhanOptionPricer(tsl, ocfg)
    opt = pricer.price_entry({"picture": 2, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    tsl.prices[FakeTsl.ATM_PE] = 180.0
    rupees, exits, charges = pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 11:45"))
    assert rupees == pytest.approx((180.0 - 142.5) * 65 - charges["total"])
    assert exits == [{"side": "BUY", "symbol": FakeTsl.ATM_PE, "entry": 142.5, "exit": 180.0, "exit_ltp": 180.0}]


def test_exit_pnl_credit_spread_partial_lots(ocfg):
    tsl = FakeTsl(PRICES)
    pricer = vo.DhanOptionPricer(tsl, ocfg)
    opt = pricer.price_entry({"picture": 3, "dir": -1, "lots": 2}, pd.Timestamp("2026-12-03 11:25"))
    tsl.prices[FakeTsl.ATM_CE] = 100.0      # short leg decays: +50
    tsl.prices[FakeTsl.OTM_CE] = 40.0       # long hedge loses: -20
    rupees, _, charges = pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 12:00"))
    assert rupees == pytest.approx((50.0 - 20.0) * 65 * 1 - charges["total"])


# ---------------------------------------------------------------------------
# Engine integration
# ---------------------------------------------------------------------------

def test_engine_uses_option_prices_not_delta(ocfg):
    tsl = FakeTsl(PRICES)
    eng = VwapEngine(ocfg, pricer=vo.DhanOptionPricer(tsl, ocfg))
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    alerts = []
    eng.on_alert = lambda plan, ts, replay: alerts.append(format_alert(plan, ts, replay))
    pos = open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=1)
    assert pos["option"]["structure"] == "long_put"
    assert "naked put buy" in alerts[0] and "@142.50" in alerts[0] and f"amount {142.5 * 65:.2f} (premium)" in alerts[0]

    tsl.prices[FakeTsl.ATM_PE] = 120.0
    eng.exit(1, 25710.0, "stop", pd.Timestamp("2026-12-03 11:00"))
    t = eng.trades[-1]
    charges = vo.round_trip_charges([("BUY", 142.5, 65)], [("SELL", 120.0, 65)], vo.DHAN_CHARGES)["total"]
    expected = (120.0 - 142.5) * 65 - charges
    assert t["rupees"] == pytest.approx(expected)
    assert t["charges"] == pytest.approx(charges)
    assert t["rupee_model"] == "option"
    assert t["structure"] == "long_put"
    assert FakeTsl.ATM_PE in t["legs"] and "142.50" in t["legs"] and "120.00" in t["legs"]
    assert t["amount"] == pytest.approx(142.5 * 65)
    assert eng.day.pnl == pytest.approx(expected)
    assert eng.day.losses == 1


def test_engine_half_book_prices_each_exit_separately(ocfg):
    tsl = FakeTsl(PRICES)
    eng = VwapEngine(ocfg, pricer=vo.DhanOptionPricer(tsl, ocfg))
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, target2=25500.0, lots=2)
    tsl.prices[FakeTsl.ATM_PE] = 200.0
    eng.exit(1, 25600.0, "target 1 (half)", pd.Timestamp("2026-12-03 11:00"))
    tsl.prices[FakeTsl.ATM_PE] = 260.0
    eng.exit(1, 25500.0, "target 2", pd.Timestamp("2026-12-03 11:30"))
    t = eng.trades[-1]
    # Entry: one order for 130 qty. Exits: two separate orders of 65 each (two brokerages).
    c_entry = vo.order_charges("BUY", 142.5, 130, vo.DHAN_CHARGES)["total"]
    c_x1 = vo.order_charges("SELL", 200.0, 65, vo.DHAN_CHARGES)["total"]
    c_x2 = vo.order_charges("SELL", 260.0, 65, vo.DHAN_CHARGES)["total"]
    expected = (200.0 - 142.5) * 65 + (260.0 - 142.5) * 65 - (c_entry + c_x1 + c_x2)
    assert t["rupees"] == pytest.approx(expected)
    assert t["lots"] == 2


def test_replay_entry_is_not_priced_and_does_not_touch_pnl(ocfg):
    tsl = FakeTsl(PRICES)
    eng = VwapEngine(ocfg, pricer=vo.DhanOptionPricer(tsl, ocfg))
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    eng.replay = True
    pos = open_position(eng, direction=-1, lots=1)
    eng.replay = False
    assert pos["option"] is None
    assert not tsl.ltp_calls
    eng.exit(1, 25710.0, "stop", pd.Timestamp("2026-12-03 11:00"))
    t = eng.trades[-1]
    assert t["rupees"] is None and t["rupee_model"] == "unpriced (replay)"
    assert eng.day.pnl == 0.0
    assert eng.day.losses == 0


def test_pricing_failure_does_not_crash_the_engine(ocfg):
    class Broken(FakeTsl):
        def get_ltp_data(self, names, debug="NO"):
            raise RuntimeError("network down")
    eng = VwapEngine(ocfg, pricer=vo.DhanOptionPricer(Broken(PRICES), ocfg))
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    pos = open_position(eng, lots=1)
    assert pos["option"] is None
    eng.exit(1, 25710.0, "stop", pd.Timestamp("2026-12-03 11:00"))
    assert eng.trades[-1]["rupee_model"].startswith("unpriced")


def test_engine_without_pricer_keeps_delta_model_for_backtests(ocfg):
    eng = VwapEngine(ocfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=1)
    eng.exit(1, 25600.0, "target 1", pd.Timestamp("2026-12-03 11:00"))
    t = eng.trades[-1]
    pts = 25700.0 - 25600.0                          # raw spot points, no spot slippage
    assert t["rupees"] == pytest.approx(pts * 0.5 * 65 - 100)
    assert t["rupee_model"] == "delta estimate"


def test_format_exit_shows_leg_prices():
    row = {"lots": 1, "exit_fill": 25702.0, "points": -4.0, "rupees": -392.5, "reason": "square off",
           "legs": [{"side": "BUY", "symbol": FakeTsl.ATM_PE, "entry": 142.5, "exit": 138.0, "exit_ltp": 138.0}]}
    line = format_exit(row, pd.Timestamp("2026-12-03 15:10"), -392.5, -1)
    assert line.startswith("15:10 EXIT SELL square off | 1 lot at 25702.00")
    assert f"{FakeTsl.ATM_PE} 142.50 -> 138.00" in line and "-392 rupees" in line


def test_summary_counts_unpriced_trades(tmp_path):
    trades = [{"picture": 2, "rupees": 500.0, "exit_reason": "target 1", "rupee_model": "option"},
              {"picture": 2, "rupees": None, "exit_reason": "stop", "rupee_model": "unpriced (replay)"}]
    text = vh.write_summary(str(tmp_path / "s.txt"), [], trades)
    assert "trades: 2" in text and "unpriced trades: 1" in text and "total rupees: 500.00" in text


# ---------------------------------------------------------------------------
# Option slippage: fills are always worse than the LTP, on entry and on exit
# ---------------------------------------------------------------------------

def test_default_option_slippage_is_half_a_point():
    assert vh.DEFAULT_CONFIG["option_slippage_points"] == 0.5


def test_long_put_slippage_on_entry_and_exit(ocfg):
    ocfg["option_slippage_points"] = 0.5
    tsl = FakeTsl(PRICES)
    pricer = vo.DhanOptionPricer(tsl, ocfg)
    opt = pricer.price_entry({"picture": 2, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    leg = opt["legs"][0]
    assert leg["ltp"] == 142.5 and leg["entry"] == 143.0           # bought above the quote
    assert opt["amount"] == pytest.approx(143.0 * 65)              # amount uses the fill
    tsl.prices[FakeTsl.ATM_PE] = 180.0
    rupees, exits, charges = pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 11:45"))
    assert exits[0]["exit_ltp"] == 180.0 and exits[0]["exit"] == 179.5   # sold below the quote
    assert rupees == pytest.approx((179.5 - 143.0) * 65 - charges["total"])


def test_credit_spread_slippage_on_both_legs(ocfg):
    ocfg["option_slippage_points"] = 0.5
    tsl = FakeTsl(PRICES)
    pricer = vo.DhanOptionPricer(tsl, ocfg)
    opt = pricer.price_entry({"picture": 3, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    short, long_ = opt["legs"]
    assert (short["side"], short["ltp"], short["entry"]) == ("SELL", 150.0, 149.5)   # sold below quote
    assert (long_["side"], long_["ltp"], long_["entry"]) == ("BUY", 60.0, 60.5)      # bought above quote
    assert opt["net_premium"] == pytest.approx(-(149.5 - 60.5))
    tsl.prices[FakeTsl.ATM_CE] = 100.0
    tsl.prices[FakeTsl.OTM_CE] = 40.0
    rupees, exits, charges = pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 12:00"))
    assert exits[0]["exit"] == 100.5 and exits[1]["exit"] == 39.5    # buy back above, sell below
    assert rupees == pytest.approx(((149.5 - 100.5) + (39.5 - 60.5)) * 65 - charges["total"])


def test_alert_shows_fill_and_quote(ocfg):
    ocfg["option_slippage_points"] = 0.5
    tsl = FakeTsl(PRICES)
    opt = vo.DhanOptionPricer(tsl, ocfg).price_entry({"picture": 2, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    txt = vo.describe_option(opt)
    assert "naked put buy: BUY NIFTY 09 DEC 25650 PUT @143.00 (ltp 142.50)" in txt
    assert f"amount {143.0 * 65:.2f} (premium)" in txt


def test_zero_slippage_shows_plain_price(ocfg):
    tsl = FakeTsl(PRICES)
    opt = vo.DhanOptionPricer(tsl, ocfg).price_entry({"picture": 2, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    assert "@142.50 |" in vo.describe_option(opt) and "(ltp" not in vo.describe_option(opt)


def test_backtest_estimate_charges_option_slippage_per_leg(ocfg):
    """Delta estimate minus option_slippage_points on entry and exit of every leg of the structure."""
    ocfg["option_slippage_points"] = 0.5
    # picture 2 sell -> long_put, one leg
    eng = VwapEngine(ocfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    pos = open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=1)
    pos["picture"] = 2
    eng.exit(1, 25600.0, "target 1", pd.Timestamp("2026-12-03 11:00"))
    assert eng.trades[-1]["rupees"] == pytest.approx(100 * 0.5 * 65 - 2 * 1 * 0.5 * 65 - 100)
    # picture 3 sell -> bear_call_spread, two legs, two lots
    eng = VwapEngine(ocfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    pos = open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=2)
    pos["picture"] = 3
    eng.exit(2, 25600.0, "target 1", pd.Timestamp("2026-12-03 11:00"))
    assert eng.trades[-1]["rupees"] == pytest.approx(100 * 0.5 * 65 * 2 - 2 * 2 * 0.5 * 65 * 2 - 100 * 2)


def test_backtest_estimate_half_book_charges_slippage_per_exited_lot(ocfg):
    ocfg["option_slippage_points"] = 0.5
    eng = VwapEngine(ocfg)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, target2=25500.0, lots=2)
    eng.exit(1, 25600.0, "target 1 (half)", pd.Timestamp("2026-12-03 11:00"))
    eng.exit(1, 25500.0, "target 2", pd.Timestamp("2026-12-03 11:30"))
    gross = (100 + 200) * 0.5 * 65
    assert eng.trades[-1]["rupees"] == pytest.approx(gross - 2 * 1 * 0.5 * 65 * 2 - 100 * 2)


# ---------------------------------------------------------------------------
# Dhan charges: brokerage per executed order plus statutory charges at actuals
# ---------------------------------------------------------------------------

def test_charge_schedule_defaults_match_official_rates():
    c = vo.DHAN_CHARGES
    assert c["brokerage_per_order"] == 20.0            # Dhan: Rs 20 per executed order, F&O
    assert c["stt_sell_pct"] == 0.15                   # Finance Act 2026, on sell-side premium from 1 Apr 2026
    assert c["exchange_txn_pct"] == 0.03553            # NSE/FA/73061: Rs 3,553 per crore of premium each side
    assert c["sebi_pct"] == 0.0001                     # Rs 10 per crore
    assert c["stamp_buy_pct"] == 0.003                 # buy side premium
    assert c["gst_pct"] == 18.0                        # on brokerage + exchange + SEBI


def test_order_charges_buy_and_sell_breakdown():
    buy = vo.order_charges("BUY", 143.0, 65, vo.DHAN_CHARGES)
    turnover = 143.0 * 65
    assert buy["turnover"] == pytest.approx(turnover)
    assert buy["brokerage"] == 20.0
    assert buy["stt"] == 0.0                                          # STT only on sells
    assert buy["exchange"] == pytest.approx(turnover * 0.03553 / 100)
    assert buy["sebi"] == pytest.approx(turnover * 0.0001 / 100)
    assert buy["stamp"] == pytest.approx(turnover * 0.003 / 100)
    assert buy["gst"] == pytest.approx(0.18 * (20.0 + buy["exchange"] + buy["sebi"]))
    assert buy["total"] == pytest.approx(buy["brokerage"] + buy["exchange"] + buy["sebi"] + buy["stamp"] + buy["gst"])

    sell = vo.order_charges("SELL", 142.0, 65, vo.DHAN_CHARGES)
    t2 = 142.0 * 65
    assert sell["stt"] == pytest.approx(t2 * 0.15 / 100)
    assert sell["stamp"] == 0.0                                       # stamp only on buys
    assert sell["total"] == pytest.approx(20.0 + sell["stt"] + sell["exchange"] + sell["sebi"] + sell["gst"])


def test_round_trip_long_put_worked_example():
    """Buy 1 lot (65) at 143, sell at 142: about Rs 69 all-in, dominated by two brokerages and STT."""
    c = vo.round_trip_charges([("BUY", 143.0, 65)], [("SELL", 142.0, 65)], vo.DHAN_CHARGES)
    assert c["brokerage"] == 40.0
    assert c["stt"] == pytest.approx(142.0 * 65 * 0.0015)
    assert 68.0 < c["total"] < 70.0


def test_credit_spread_charges_each_leg_each_side(ocfg):
    tsl = FakeTsl(PRICES)
    pricer = vo.DhanOptionPricer(tsl, ocfg)
    opt = pricer.price_entry({"picture": 3, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    assert opt["entry_charges"]["brokerage"] == 40.0                  # two legs, two orders
    assert opt["entry_charges"]["stt"] == pytest.approx(150.0 * 65 * 0.0015)   # only the sold call
    tsl.prices[FakeTsl.ATM_CE] = 100.0
    tsl.prices[FakeTsl.OTM_CE] = 40.0
    rupees, exits, charges = pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 12:00"))
    gross = (150.0 - 100.0) * 65 + (40.0 - 60.0) * 65
    # exit: buy back ATM call (stamp, no STT) and sell OTM call (STT, no stamp)
    x = vo.round_trip_charges([("SELL", 150.0, 65), ("BUY", 60.0, 65)],
                              [("BUY", 100.0, 65), ("SELL", 40.0, 65)], vo.DHAN_CHARGES)
    assert charges["total"] == pytest.approx(x["total"])
    assert rupees == pytest.approx(gross - x["total"])


def test_charge_rates_overridable_from_config(ocfg):
    ocfg["charges"] = {"brokerage_per_order": 0.0, "stt_sell_pct": 0.0, "exchange_txn_pct": 0.0,
                       "sebi_pct": 0.0, "stamp_buy_pct": 0.0, "gst_pct": 0.0}
    tsl = FakeTsl(PRICES)
    pricer = vo.DhanOptionPricer(tsl, ocfg)
    opt = pricer.price_entry({"picture": 2, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    tsl.prices[FakeTsl.ATM_PE] = 150.0
    rupees, _, charges = pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 11:45"))
    assert charges["total"] == 0.0 and rupees == pytest.approx((150.0 - 142.5) * 65)


def test_exit_line_shows_charges():
    row = {"lots": 1, "exit_fill": 25702.0, "points": -4.0, "rupees": -134.1, "reason": "square off",
           "legs": [{"side": "BUY", "symbol": FakeTsl.ATM_PE, "entry": 143.0, "exit": 142.0, "exit_ltp": 142.5}],
           "charges": 69.1}
    line = format_exit(row, pd.Timestamp("2026-12-03 15:10"), -134.1, -1)
    assert "charges 69.10" in line and "-134 rupees" in line


@pytest.mark.parametrize("picture,name", [(2, "First pullback"), (3, "VWAP reclaim"),
                                          (4, "Failed breakout"), (5, "Flat VWAP")])
def test_alert_prints_cheat_sheet_picture_name(picture, name):
    plan = {"picture": picture, "dir": 1, "entry": 25600.0, "stop": 25570.0, "target1": 25700.0,
            "risk": 30.0, "lots": 1}
    line = format_alert(plan, pd.Timestamp("2026-12-03 11:25"))
    assert line.startswith(f"11:25 BUY {name} (picture {picture}) | entry 25600.00")


def test_summary_names_pictures(tmp_path):
    trades = [{"picture": 3, "rupees": 500.0, "exit_reason": "target 1", "rupee_model": "option"}]
    text = vh.write_summary(str(tmp_path / "s.txt"), [], trades)
    assert "VWAP reclaim (picture 3): 1 trades" in text
