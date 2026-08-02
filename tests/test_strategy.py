"""Full trade lifecycles through the state machine, on the paper broker."""

import pytest

from tradify.types import Outcome, TradeState
from tests.conftest import Harness, TAKER


class TestEntryQuoting:
    def test_places_entry_below_fair_value(self, harness):
        harness.feed_book(9999.0, 10000.0)
        harness.feed_trade(10000.0)
        harness.tick()
        c = harness.strategy.cycle
        assert c.state is TradeState.ORDER_PLACED
        assert c.entry_order.price == 9998.0  # fv 10000 - 2 ticks
        assert c.dist_from_vwap_ticks == pytest.approx(2.0)
        assert c.spread_at_entry_ticks == pytest.approx(1.0)

    def test_no_quote_when_spread_wide(self, harness):
        harness.feed_book(9990.0, 10000.0)  # 10 ticks
        harness.feed_trade(9995.0)
        harness.tick()
        assert harness.strategy.cycle.state is TradeState.IDLE

    def test_no_quote_when_vol_outside_band(self, harness):
        harness.vol_bps = 100.0
        harness.feed_book(9999.0, 10000.0)
        harness.feed_trade(10000.0)
        harness.tick()
        assert harness.strategy.cycle.state is TradeState.IDLE

    def test_requote_when_fair_value_drifts(self, harness):
        harness.feed_book(9999.0, 10000.0)
        harness.feed_trade(10000.0)
        harness.tick()
        first = harness.strategy.cycle.entry_order
        # New prints drag VWAP > 1 tick away.
        harness.feed_trade(10010.0, amount=50.0)
        harness.tick()  # cancels
        assert not first.is_active
        harness.tick()  # requotes at the new fair value
        second = harness.strategy.cycle.entry_order
        assert second is not None and second.client_id != first.client_id
        assert second.price > first.price

    def test_entry_ttl_expiry_cancels(self, harness):
        harness.feed_book(9999.0, 10000.0)
        harness.feed_trade(10000.0)
        harness.tick()
        order = harness.strategy.cycle.entry_order
        harness.tick(dt=31.0)  # > entry_order_ttl_s, book now stale too
        assert not order.is_active

    def test_max_one_position(self, harness):
        harness.open_position()
        assert harness.risk.open_positions == 1
        ok, why = harness.risk.can_open(harness.now)
        assert not ok and "max open positions" in why


class TestTakeProfit:
    def test_tp_cycle_net_equals_target(self, harness):
        c = harness.open_position()
        assert c.state is TradeState.MANAGING
        tp = c.tp_order
        assert tp is not None and tp.price == 10003.0  # entry 9998 + ~5
        # market trades through the TP; fill is consumed on the next tick
        harness.feed_trade(10004.0, amount=5.0)
        harness.tick()
        (rec,) = harness.closed
        assert rec.outcome is Outcome.TP
        assert rec.fees_paid == 0.0  # both legs maker
        assert rec.net_pnl == pytest.approx(5.0, abs=0.01)
        assert harness.risk.open_positions == 0
        # the closing tick also reset the cycle: fresh IDLE, no leftovers
        assert harness.strategy.cycle.entry_qty == 0.0


class TestStopLoss:
    def test_stop_cycle_includes_taker_fee(self, harness):
        c = harness.open_position()
        stop = c.stop_price
        assert stop == 9990.0  # 9998 - 1.5*5 rounded down
        harness.feed_book(stop, stop + 1.0)  # bid touches the stop
        harness.tick()  # fires the taker market exit
        harness.tick()  # consumes the exit fill -> CLOSED
        (rec,) = harness.closed
        assert rec.outcome is Outcome.SL
        exit_price = stop - 1.0  # bid - 1 tick slippage
        expected_fee = exit_price * c.entry_qty * TAKER
        assert rec.fees_paid == pytest.approx(expected_fee)
        expected_net = (exit_price - 9998.0) * c.entry_qty - expected_fee
        assert rec.net_pnl == pytest.approx(expected_net)
        assert rec.net_pnl < -8.0  # price loss + fee, clearly not free
        # TP was canceled before the market exit
        assert not c.tp_order.is_active

    def test_consecutive_stops_trigger_cooldown(self, harness):
        for _ in range(3):
            c = harness.open_position()
            harness.feed_book(c.stop_price, c.stop_price + 1.0)
            harness.tick()  # fires the stop
            harness.tick()  # consumes the exit fill -> CLOSED -> reset
        assert harness.risk.consecutive_stops == 3
        ok, why = harness.risk.can_open(harness.now)
        assert not ok and "cooldown" in why
        # cooldown is >= 15 minutes
        assert harness.risk.cooldown_until - harness.now > 14 * 60


class TestBreakeven:
    def test_amend_to_breakeven_then_scratch(self, harness):
        c = harness.open_position()
        # unrealized >= 50% of target: bid at entry + 3 (> 2.5)
        harness.feed_book(10001.0, 10002.0)
        harness.tick()
        assert c.breakeven_amended
        assert c.stop_price == 9998.0  # literal entry price
        # pull back to entry -> breakeven stop fires
        harness.feed_book(9998.0, 9999.0)
        harness.tick()  # fires the market exit
        harness.tick()  # consumes the exit fill
        (rec,) = harness.closed
        assert rec.outcome is Outcome.BREAKEVEN
        # scratch costs slippage + taker fee, small but nonzero
        assert -6.5 < rec.net_pnl < 0
        assert rec.breakeven_amended

    def test_no_amend_below_trigger(self, harness):
        c = harness.open_position()
        harness.feed_book(9999.5, 10000.5)  # +1.5 unrealized < 2.5
        harness.tick()
        assert not c.breakeven_amended

    def test_fee_covering_breakeven_falls_back_when_above_tp(self, tmp_path):
        h = Harness(tmp_path, breakeven_covers_fees=True)
        c = h.open_position()
        # fee-covering BE = 9998*(1.0005)+1 ≈ 10004 >= TP 10003 - 1 -> fallback
        h.feed_book(10001.0, 10002.0)
        h.tick()
        assert c.breakeven_amended
        assert c.stop_price == 9998.0

    def test_fee_covering_breakeven_used_when_room(self, tmp_path):
        # target dist ~20 ticks leaves room below TP for a fee-covering stop
        h = Harness(tmp_path, target_usd=20.0, breakeven_covers_fees=True)
        c = h.open_position()
        h.feed_book(10009.0, 10010.0)  # +11 >= 10
        h.tick()
        assert c.breakeven_amended
        # BE = 9998*1.0005 + 1 ≈ 10004 < TP 10018 - 1 -> fee-covering price used
        assert c.stop_price == pytest.approx(10004.0)


class TestVolatilityFlatten:
    def test_vol_spike_flattens_open_position(self, harness):
        c = harness.open_position()
        harness.vol_bps = 200.0  # spike outside band
        harness.feed_book(9999.0, 10000.0)
        harness.tick()  # flattens (taker market exit)
        harness.tick()  # consumes the exit fill
        (rec,) = harness.closed
        assert rec.outcome is Outcome.SCRATCH
        assert not c.tp_order.is_active


class TestKillSwitch:
    def test_shutdown_cancels_and_flattens(self, harness):
        c = harness.open_position()
        harness.strategy.shutdown("websocket disconnect")
        harness.tick()
        assert harness.broker.open_orders() == []
        (rec,) = harness.closed
        assert rec.outcome is Outcome.SCRATCH
        assert not harness.strategy.has_position

    def test_shutdown_while_quoting_only_cancels(self, harness):
        harness.feed_book(9999.0, 10000.0)
        harness.feed_trade(10000.0)
        harness.tick()
        assert harness.strategy.cycle.state is TradeState.ORDER_PLACED
        harness.strategy.shutdown("websocket disconnect")
        assert harness.broker.open_orders() == []
        assert harness.closed == []  # nothing was filled, nothing to record


class TestPartialFills:
    def test_partial_entry_managed_with_filled_qty(self, harness):
        harness.feed_book(9999.0, 10000.0)
        harness.feed_trade(10000.0)
        harness.tick()
        # only 0.4 of ~1.0 fills before the market bounces
        harness.feed_trade(9997.0, amount=0.4)
        harness.tick()
        c = harness.strategy.cycle
        assert c.entry_qty == pytest.approx(0.4)
        assert c.state is TradeState.MANAGING
        assert c.entry_order.status.value == "canceled"  # remainder pulled
        assert c.tp_order.qty == pytest.approx(0.4)
