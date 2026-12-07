"""Broker-side safety net: each real leg is a Dhan super order (entry + target + stop-loss legs) whose
levels are the delta-estimated option prices at the strategy's spot stop/target pushed out by a buffer.
The program's own tick exit fires first; the broker legs only matter if the program is dead."""
import pandas as pd
import pytest

import vwap_helper as vh
import vwap_options as vo
import vwap_dashboard as vd
import vwap_main as vm
from vwap_helper import VwapEngine
from conftest import open_position
from test_options import FakeTsl, PRICES


# ---------------------------------------------------------------------------
# Estimation math
# ---------------------------------------------------------------------------

def test_long_put_levels_sell_signal():
    # SELL signal: entry 25640, stop 25675 (+35), target 25570 (-70). Put at 142.50, delta 0.5, buffer 5.
    lv = vo.safety_levels("BUY", "PE", 142.5, entry=25640.0, stop=25675.0, target=25570.0, delta=0.5, buffer=5.0)
    # at spot stop the put is worth ~142.5 - 17.5 = 125 -> SL 120; at target ~142.5 + 35 = 177.5 -> target 182.5
    assert lv == {"stop_loss": 120.0, "target": 182.5}


def test_long_call_levels_buy_signal():
    lv = vo.safety_levels("BUY", "CE", 150.0, entry=25640.0, stop=25605.0, target=25710.0, delta=0.5, buffer=5.0)
    assert lv == {"stop_loss": 150.0 - 17.5 - 5, "target": 150.0 + 35 + 5}


def test_short_call_levels_sell_signal():
    # bear call spread short leg: loses when spot rises to the stop, gains when it falls to the target
    lv = vo.safety_levels("SELL", "CE", 150.0, entry=25640.0, stop=25675.0, target=25570.0, delta=0.5, buffer=5.0)
    assert lv == {"stop_loss": 150.0 + 17.5 + 5, "target": 150.0 - 35 - 5}


def test_hedge_leg_of_bear_call_spread_has_sides_worked_out_from_the_leg():
    # long OTM call hedge in a SELL trade: it GAINS at the spot stop and LOSES at the spot target.
    lv = vo.safety_levels("BUY", "CE", 60.0, entry=25640.0, stop=25675.0, target=25570.0, delta=0.5, buffer=5.0)
    assert lv == {"stop_loss": 60.0 - 35 - 5, "target": 60.0 + 17.5 + 5}


def test_levels_round_to_tick_and_floor_at_tick():
    lv = vo.safety_levels("BUY", "PE", 20.0, entry=25640.0, stop=25700.0, target=25570.0, delta=0.5, buffer=5.0)
    assert lv["stop_loss"] == 0.05                      # 20 - 30 - 5 would be negative
    lv = vo.safety_levels("BUY", "PE", 142.53, entry=25640.0, stop=25675.0, target=25570.0, delta=0.5, buffer=5.0)
    assert lv["stop_loss"] == 120.05 and lv["target"] == 182.55   # multiples of 0.05


def test_buffer_example_from_the_brief():
    """Estimated stop 35 below the buy price becomes 40 below with a 5 point buffer."""
    lv = vo.safety_levels("BUY", "CE", 200.0, entry=25600.0, stop=25530.0, target=25740.0, delta=0.5, buffer=5.0)
    assert lv["stop_loss"] == 200.0 - 40.0


# ---------------------------------------------------------------------------
# Fake broker with super orders
# ---------------------------------------------------------------------------

class SuperTsl(FakeTsl):
    def __init__(self, *a, executed=None, reject_super=False, **k):
        super().__init__(*a, **k)
        self.placed = []          # plain orders
        self.supers = {}          # order_id -> dict
        self.modified = []
        self.cancelled = []
        self.executed = executed or {}
        self.reject_super = reject_super
        self._n = 0

    def _id(self):
        self._n += 1
        return f"ord{self._n}"

    def order_placement(self, tradingsymbol, exchange, quantity, price, trigger_price, order_type,
                        transaction_type, trade_type, **kw):
        oid = self._id()
        self.placed.append({"id": oid, "symbol": tradingsymbol, "side": transaction_type, "qty": quantity,
                            "type": order_type})
        return oid

    def place_super_order(self, tradingsymbol, exchange, transaction_type, quantity, order_type, trade_type,
                          price=0, target_price=0, stop_loss_price=0, trailing_jump=0):
        if self.reject_super:
            return None
        oid = self._id()
        self.supers[oid] = {"symbol": tradingsymbol, "side": transaction_type, "qty": quantity,
                            "type": order_type, "product": trade_type, "exchange": exchange,
                            "target": target_price, "stop_loss": stop_loss_price, "trailing_jump": trailing_jump,
                            "legs": {"TARGET_LEG": "PENDING", "STOP_LOSS_LEG": "PENDING"}, "fired": None}
        return oid

    def modify_super_order(self, order_id, leg_name, quantity, order_type, price=0, target_price=0,
                           stop_loss_price=0, trailing_jump=0):
        self.modified.append({"id": order_id, "leg": leg_name, "qty": quantity, "target": target_price,
                              "stop_loss": stop_loss_price, "trailing_jump": trailing_jump})
        return order_id

    def cancel_super_order(self, order_id, leg_name="ENTRY_LEG"):
        self.cancelled.append((order_id, leg_name))
        if order_id in self.supers:
            self.supers[order_id]["legs"][leg_name] = "CANCELLED"
        return "CANCELLED"

    def get_super_orders(self):
        out = []
        for oid, s in self.supers.items():
            legs = [{"orderId": oid + "e", "legName": "ENTRY_LEG", "orderStatus": "TRADED", "price": 0}]
            for leg, st in s["legs"].items():
                legs.append({"orderId": oid + leg[0], "legName": leg, "orderStatus": st,
                             "price": s["fired"] if st == "TRADED" else 0,
                             "averageTradedPrice": s["fired"] if st == "TRADED" else 0})
            out.append({"orderId": oid, "tradingSymbol": s["symbol"], "legDetails": legs})
        return out

    def get_executed_price(self, orderid, debug="NO"):
        if orderid in self.supers:
            s = self.supers[orderid]
            return self.executed.get((s["symbol"], s["side"]), self.prices[s["symbol"]])
        last = [o for o in self.placed if o["id"] == orderid][0]
        return self.executed.get((last["symbol"], last["side"]), self.prices[last["symbol"]])

    def fire(self, order_id, leg, price):
        """Simulate the broker filling a safety leg while the program is away."""
        s = self.supers[order_id]
        s["legs"][leg] = "TRADED"
        s["legs"]["TARGET_LEG" if leg == "STOP_LOSS_LEG" else "STOP_LOSS_LEG"] = "CANCELLED"
        s["fired"] = price


@pytest.fixture
def scfg():
    return dict(vh.DEFAULT_CONFIG, levels_mode="manual", exit_mode="tick", option_slippage_points=0.0,
                exit_strategy="fixed")      # the trail strategy's broker legs are covered in test_trailing.py


PLAN_SELL = {"picture": 2, "dir": -1, "lots": 1, "entry": 25640.0, "stop": 25675.0, "target1": 25570.0,
             "target2": None}


def test_default_safety_config():
    assert vh.DEFAULT_CONFIG["safety_net"] is True
    assert vh.DEFAULT_CONFIG["safety_buffer_points"] == 5.0


# ---------------------------------------------------------------------------
# Entry: super order per leg with the buffered levels
# ---------------------------------------------------------------------------

def test_real_entry_places_super_order_with_buffered_levels(scfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES, executed={(FakeTsl.ATM_PE, "BUY"): 143.0})
    pricer = vm.TradePricer(tsl, scfg, sw)
    opt = pricer.price_entry(dict(PLAN_SELL), pd.Timestamp("2026-12-03 11:25"))
    assert opt["execution"] == "live" and tsl.placed == []            # super order, not a plain one
    (oid, s), = tsl.supers.items()
    assert (s["symbol"], s["side"], s["qty"], s["type"], s["product"], s["exchange"]) == \
        (FakeTsl.ATM_PE, "BUY", 65, "MARKET", "MIS", "NFO")
    assert s["stop_loss"] == 120.0 and s["target"] == 182.5          # from the 142.50 quote
    assert opt["legs"][0]["entry"] == 143.0                           # executed price booked
    assert opt["safety"][FakeTsl.ATM_PE] == {"order_id": oid, "stop_loss": 120.0, "target": 182.5, "qty": 65}


def test_spread_gets_one_super_order_per_leg(scfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES)
    opt = vm.TradePricer(tsl, scfg, sw).price_entry({"picture": 3, "dir": -1, "lots": 1, "entry": 25640.0,
                                                     "stop": 25675.0, "target1": 25570.0, "target2": None},
                                                    pd.Timestamp("2026-12-03 11:25"))
    sides = {s["symbol"]: s for s in tsl.supers.values()}
    assert sides[FakeTsl.ATM_CE]["stop_loss"] == 150.0 + 17.5 + 5 and sides[FakeTsl.ATM_CE]["target"] == 150.0 - 35 - 5
    assert sides[FakeTsl.OTM_CE]["stop_loss"] == 60.0 - 35 - 5 and sides[FakeTsl.OTM_CE]["target"] == 60.0 + 17.5 + 5
    assert list(tsl.supers.values())[0]["side"] == "BUY"             # hedge first


def test_super_order_rejected_falls_back_to_plain_order_and_flags_it(scfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES, reject_super=True)
    pricer = vm.TradePricer(tsl, scfg, sw)
    opt = pricer.price_entry(dict(PLAN_SELL), pd.Timestamp("2026-12-03 11:25"))
    assert opt["execution"] == "live" and len(tsl.placed) == 1 and opt["safety"] == {}
    assert "SAFETY NET" in pricer.last_error and "no broker-side stop" in pricer.last_error


def test_safety_net_off_uses_plain_orders(scfg):
    scfg["safety_net"] = False
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES)
    pricer = vm.TradePricer(tsl, scfg, sw)
    opt = pricer.price_entry(dict(PLAN_SELL), pd.Timestamp("2026-12-03 11:25"))
    assert len(tsl.placed) == 1 and tsl.supers == {} and opt["safety"] == {} and pricer.last_error is None


def test_paper_mode_places_nothing_at_all(scfg):
    sw = vd.TradeModeSwitch()
    tsl = SuperTsl(PRICES)
    opt = vm.TradePricer(tsl, scfg, sw).price_entry(dict(PLAN_SELL), pd.Timestamp("2026-12-03 11:25"))
    assert tsl.placed == [] and tsl.supers == {} and opt["execution"] == "paper"


# ---------------------------------------------------------------------------
# Exit: cancel the broker legs, then market out; or book the broker's fill
# ---------------------------------------------------------------------------

def test_program_exit_cancels_safety_legs_then_markets_out(scfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES, executed={(FakeTsl.ATM_PE, "SELL"): 160.0})
    pricer = vm.TradePricer(tsl, scfg, sw)
    opt = pricer.price_entry(dict(PLAN_SELL), pd.Timestamp("2026-12-03 11:25"))
    (oid,) = tsl.supers
    rupees, exits, charges = pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 11:45"))
    assert set(tsl.cancelled) == {(oid, "TARGET_LEG"), (oid, "STOP_LOSS_LEG")}
    assert [(o["side"], o["symbol"], o["type"]) for o in tsl.placed] == [("SELL", FakeTsl.ATM_PE, "MARKET")]
    assert exits[0]["exit"] == 160.0
    assert opt["safety"] == {}                                         # nothing left at the broker


def test_broker_fired_leg_is_booked_and_no_exit_order_is_sent(scfg):
    """The machine was away: the broker stop filled at 119.80. The program must not sell again."""
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES)
    pricer = vm.TradePricer(tsl, scfg, sw)
    opt = pricer.price_entry(dict(PLAN_SELL), pd.Timestamp("2026-12-03 11:25"))
    (oid,) = tsl.supers
    tsl.fire(oid, "STOP_LOSS_LEG", 119.8)
    rupees, exits, charges = pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 12:10"))
    assert tsl.placed == []                                            # no market exit sent
    assert exits[0]["exit"] == 119.8
    assert rupees == pytest.approx((119.8 - 142.5) * 65 - charges["total"])
    assert "broker stop-loss leg" in pricer.last_error


def test_half_book_modifies_remaining_legs(scfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES, executed={(FakeTsl.ATM_PE, "BUY"): 142.5, (FakeTsl.ATM_PE, "SELL"): 180.0})
    pricer = vm.TradePricer(tsl, scfg, sw)
    plan = dict(PLAN_SELL, lots=2, target2=25500.0)
    opt = pricer.price_entry(plan, pd.Timestamp("2026-12-03 11:25"))
    (oid,) = tsl.supers
    assert tsl.supers[oid]["qty"] == 130
    pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 11:45"))      # half: plain market order
    assert tsl.cancelled == [] and len(tsl.placed) == 1 and tsl.placed[0]["qty"] == 65
    # engine then moves the stop to the fill; the pricer is told to re-arm the broker legs
    pricer.on_half_book(opt, lots_open=1, stop=25640.0, target=25500.0, entry=25640.0)
    mods = {m["leg"]: m for m in tsl.modified}
    assert mods["TARGET_LEG"]["qty"] == 65 and mods["STOP_LOSS_LEG"]["qty"] == 65
    # new stop at 25640 (0 points away): SL = 142.5 - 0 - 5; new target 25500 (-140): 142.5 + 70 + 5
    assert mods["STOP_LOSS_LEG"]["stop_loss"] == 137.5 and mods["TARGET_LEG"]["target"] == 217.5
    assert opt["safety"][FakeTsl.ATM_PE]["qty"] == 65


def test_engine_half_book_calls_on_half_book(scfg):
    sw = vd.TradeModeSwitch("live")
    tsl = SuperTsl(PRICES)
    pricer = vm.TradePricer(tsl, scfg, sw)
    eng = VwapEngine(scfg, pricer=pricer)
    eng.start_day(pd.Timestamp("2026-12-03").date(), [])
    open_position(eng, direction=-1, entry=25700.0, stop=25735.0, target1=25600.0, target2=25500.0, lots=2,
                  ts=pd.Timestamp("2026-12-03 10:30"))
    eng.on_tick(25599.0, pd.Timestamp("2026-12-03 10:40"))
    assert {m["leg"] for m in tsl.modified} == {"TARGET_LEG", "STOP_LOSS_LEG"}
    assert all(m["qty"] == 65 for m in tsl.modified)


def test_status_check_failure_still_cancels_and_exits(scfg):
    class Blind(SuperTsl):
        def get_super_orders(self):
            raise RuntimeError("api down")
    sw = vd.TradeModeSwitch("live")
    tsl = Blind(PRICES)
    pricer = vm.TradePricer(tsl, scfg, sw)
    opt = pricer.price_entry(dict(PLAN_SELL), pd.Timestamp("2026-12-03 11:25"))
    pricer.price_exit(opt, 1, pd.Timestamp("2026-12-03 11:45"))
    assert len(tsl.cancelled) == 2 and len(tsl.placed) == 1
