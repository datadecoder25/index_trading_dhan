"""Paper-or-real branch in vwap_main.TradePricer, and the order helpers in vwap_helper.

paper_trade True  -> simulated fills, nothing placed.
paper_trade False -> vwap_helper.place_option_orders places MARKET orders and executed prices are booked.
"""
import pandas as pd
import pytest

import vwap_helper as vh
import vwap_dashboard as vd
import vwap_main as vm
from vwap_helper import VwapEngine
from conftest import open_position
from test_options import FakeTsl, PRICES


class OrderingTsl(FakeTsl):
    def __init__(self, *a, executed=None, reject_after=None, **k):
        super().__init__(*a, **k)
        self.placed = []
        self.executed = executed or {}
        self.reject_after = reject_after        # None: accept all; n: reject the (n+1)th order

    def order_placement(self, tradingsymbol, exchange, quantity, price, trigger_price, order_type,
                        transaction_type, trade_type, **kw):
        self.placed.append({"symbol": tradingsymbol, "side": transaction_type, "qty": quantity,
                            "type": order_type, "product": trade_type, "exchange": exchange})
        if self.reject_after is not None and len(self.placed) > self.reject_after:
            return None
        return f"ord{len(self.placed)}"

    def get_executed_price(self, orderid, debug="NO"):
        last = self.placed[int(orderid[3:]) - 1]
        return self.executed.get((last["symbol"], last["side"]), self.prices[last["symbol"]])


@pytest.fixture
def rcfg():
    # safety_net off: these tests cover the plain MARKET order path. The super-order path has its
    # own suite in test_safety_net.py.
    return dict(vh.DEFAULT_CONFIG, levels_mode="manual", exit_mode="tick", option_slippage_points=0.0,
                safety_net=False)


# ---- helper functions ------------------------------------------------------

def test_place_market_order_sends_market_mis_nfo_and_reads_fill():
    tsl = OrderingTsl(PRICES, executed={(FakeTsl.ATM_PE, "BUY"): 143.2})
    rec = vh.place_market_order(tsl, FakeTsl.ATM_PE, "BUY", 65)
    assert tsl.placed == [{"symbol": FakeTsl.ATM_PE, "side": "BUY", "qty": 65, "type": "MARKET",
                           "product": "MIS", "exchange": "NFO"}]
    assert rec["price"] == 143.2 and rec["order_id"] == "ord1"


def test_place_option_orders_buys_first_and_reports_partial_fill_on_failure():
    tsl = OrderingTsl(PRICES, reject_after=1)
    legs = [{"side": "SELL", "symbol": FakeTsl.ATM_CE}, {"side": "BUY", "symbol": FakeTsl.OTM_CE}]
    with pytest.raises(vh.OrderError) as e:
        vh.place_option_orders(tsl, legs, 65)
    assert [o["side"] for o in tsl.placed] == ["BUY", "SELL"]           # hedge first, then the rejected sell
    assert "legs already filled" in str(e.value) and FakeTsl.OTM_CE in str(e.value)


def test_rejected_order_raises():
    tsl = OrderingTsl(PRICES, reject_after=0)
    with pytest.raises(vh.OrderError):
        vh.place_market_order(tsl, FakeTsl.ATM_PE, "BUY", 65)


# ---- the branch in vwap_main --------------------------------------------------

def test_paper_trade_branch_places_no_orders(rcfg):
    sw = vd.TradeModeSwitch()
    assert sw.paper_trade
    tsl = OrderingTsl(PRICES)
    pricer = vm.TradePricer(tsl, rcfg, sw)
    opt = pricer.price_entry({"picture": 2, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 11:45"))
    assert tsl.placed == [] and opt["execution"] == "paper"


def test_real_trade_branch_orders_legs_and_books_executed_prices(rcfg):
    sw = vd.TradeModeSwitch("live")
    assert not sw.paper_trade
    executed = {(FakeTsl.ATM_CE, "SELL"): 149.0, (FakeTsl.OTM_CE, "BUY"): 61.0,
                (FakeTsl.ATM_CE, "BUY"): 101.0, (FakeTsl.OTM_CE, "SELL"): 39.0}
    tsl = OrderingTsl(PRICES, executed=executed)
    pricer = vm.TradePricer(tsl, rcfg, sw)
    opt = pricer.price_entry({"picture": 3, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    assert opt["execution"] == "live"
    assert [(o["side"], o["symbol"], o["qty"]) for o in tsl.placed] == [
        ("BUY", FakeTsl.OTM_CE, 65), ("SELL", FakeTsl.ATM_CE, 65)]
    assert {l["symbol"]: l["entry"] for l in opt["legs"]} == {FakeTsl.ATM_CE: 149.0, FakeTsl.OTM_CE: 61.0}
    assert opt["net_premium"] == pytest.approx(-(149.0 - 61.0))
    rupees, exits, charges = pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 12:00"))
    assert [(o["side"], o["symbol"]) for o in tsl.placed[2:]] == [("BUY", FakeTsl.ATM_CE), ("SELL", FakeTsl.OTM_CE)]
    gross = (149.0 - 101.0) * 65 + (39.0 - 61.0) * 65
    assert rupees == pytest.approx(gross - charges["total"])
    assert charges["brokerage"] == 80.0                                 # four orders


def test_real_long_put_amount_uses_executed_premium(rcfg):
    sw = vd.TradeModeSwitch("live")
    tsl = OrderingTsl(PRICES, executed={(FakeTsl.ATM_PE, "BUY"): 144.0})
    opt = vm.TradePricer(tsl, rcfg, sw).price_entry({"picture": 2, "dir": -1, "lots": 2}, pd.Timestamp("2026-12-03 11:25"))
    assert opt["amount"] == pytest.approx(144.0 * 65 * 2) and opt["amount_kind"] == "premium"


def test_position_keeps_the_mode_it_was_opened_in(rcfg):
    sw = vd.TradeModeSwitch()
    tsl = OrderingTsl(PRICES)
    pricer = vm.TradePricer(tsl, rcfg, sw)
    opt = pricer.price_entry({"picture": 2, "dir": -1, "lots": 1}, pd.Timestamp("2026-12-03 11:25"))
    sw.request("live", "LIVE")                                          # dashboard flips mid-trade
    pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 11:45"))
    assert tsl.placed == []                                             # paper position closed on paper
    opt2 = pricer.price_entry({"picture": 2, "dir": 1, "lots": 1}, pd.Timestamp("2026-12-03 12:00"))
    assert opt2["execution"] == "live" and len(tsl.placed) == 1
    sw.request("paper")                                                 # flipped back
    pricer.price_exit(opt2, 1, pd.Timestamp("2026-12-03 12:30"))
    assert len(tsl.placed) == 2                                         # real position still exits with a real order


def test_rejected_real_entry_marks_trade_unpriced_and_raises_dashboard_alert(rcfg):
    sw = vd.TradeModeSwitch("live")
    tsl = OrderingTsl(PRICES, reject_after=0)
    pricer = vm.TradePricer(tsl, rcfg, sw)
    eng = VwapEngine(rcfg, pricer=pricer)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    pos = open_position(eng, lots=1)
    assert pos["option"] is None and "ENTRY ORDER FAILED" in pricer.last_error
    st = vd.DashboardState(rcfg, sw)
    st.publish(eng, pd.Timestamp("2026-12-03 10:31"), alert=pricer.last_error)
    assert "ORDER FAILED" in st.snapshot()["alert"]


def test_every_engine_exit_path_goes_through_the_branch(rcfg):
    """Tick stop, square off and force close all call the pricer, so a real position always gets
    real closing orders."""
    sw = vd.TradeModeSwitch("live")
    tsl = OrderingTsl(PRICES)
    pricer = vm.TradePricer(tsl, rcfg, sw)
    for reason, action in [
        ("stop", lambda e: e.on_tick(25736.0, pd.Timestamp("2026-12-03 11:00"))),
        ("session end", lambda e: e.force_close(pd.Timestamp("2026-12-03 15:16"))),
    ]:
        eng = VwapEngine(rcfg, pricer=pricer)
        eng.start_day(pd.Timestamp("2026-12-03").date(), [])
        eng.day.spot.append({"timestamp": pd.Timestamp("2026-12-03 10:30"), "open": 25700.0, "high": 25705.0,
                             "low": 25695.0, "close": 25700.0, "volume": 0})
        before = len(tsl.placed)
        open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, lots=1)
        action(eng)
        assert eng.trades[-1]["exit_reason"] == reason
        assert len(tsl.placed) == before + 2                            # one entry order, one exit order
