"""Short and two-sided quoting: mirrored entries, TP, stop, breakeven."""

import pytest

from tradify.types import Outcome, Side
from tests.conftest import Harness

# Harness numbers: tick=1, notional=10_000, target_usd=5 -> at ~10k entry,
# qty ~1 and target distance ~5 ticks.


class ShortHarness(Harness):
    def open_short(self, fv: float = 10_000.0):
        """Quote, get the ask filled by an up-print, TP placed -> MANAGING."""
        self.feed_book(fv, fv + 1)
        self.feed_trade(fv)
        self.tick()  # places the entry quote(s)
        entry = self.strategy.cycle.entry_short_order
        assert entry is not None and entry.is_active
        self.feed_trade(entry.price + 1)  # trades through the ask -> fill
        self.tick()  # consumes fill, places TP, -> MANAGING
        return self.strategy.cycle


class TestShortCycle:
    def test_short_entry_above_vwap(self, tmp_path):
        h = ShortHarness(tmp_path, direction="short")
        h.feed_book(10_000.0, 10_001.0)
        h.feed_trade(10_000.0)
        h.tick()
        c = h.strategy.cycle
        assert c.entry_order is None  # no long side quoted
        assert c.entry_short_order is not None
        assert c.entry_short_order.side is Side.SELL
        assert c.entry_short_order.price >= 10_002.0  # vwap + 2 ticks

    def test_short_tp_full_cycle(self, tmp_path):
        h = ShortHarness(tmp_path, direction="short")
        c = h.open_short()
        assert c.direction == "short"
        entry = c.entry_price
        assert c.tp_order is not None and c.tp_order.side is Side.BUY
        assert c.tp_order.price == pytest.approx(entry - c.target_distance, abs=1.01)
        assert c.stop_price > entry  # stop sits ABOVE a short entry
        # print through the TP (below it) -> maker buy-back fill
        h.feed_trade(c.tp_order.price - 1)
        h.tick()
        assert len(h.closed) == 1
        r = h.closed[0]
        assert r.direction == "short" and r.outcome is Outcome.TP
        # target ($5) + up to one tick of maker-favorable rounding, no fees
        assert 4.4 <= r.net_pnl <= 6.05 and r.fees_paid == 0.0

    def test_short_stop_is_taker_buy_with_fee(self, tmp_path):
        h = ShortHarness(tmp_path, direction="short")
        c = h.open_short()
        # market rips: ask through the stop -> taker buy-back above entry
        h.feed_book(c.stop_price + 1, c.stop_price + 2)
        h.tick()
        h.tick()
        assert len(h.closed) == 1
        r = h.closed[0]
        assert r.direction == "short" and r.outcome is Outcome.SL
        assert r.net_pnl < 0 and r.fees_paid > 0  # loss + taker fee

    def test_short_breakeven_amend_moves_stop_down(self, tmp_path):
        h = ShortHarness(tmp_path, direction="short")
        c = h.open_short()
        original_stop = c.stop_price
        # price falls >= 50% of target in our favor -> stop amends to entry
        h.feed_book(c.entry_price - 4, c.entry_price - 3)
        h.tick()
        assert c.breakeven_amended
        assert c.stop_price < original_stop
        assert c.stop_price == pytest.approx(c.entry_price, abs=1.01)


class TestBothSides:
    def test_two_quotes_first_fill_wins(self, tmp_path):
        h = Harness(tmp_path, direction="both")
        h.feed_book(9_999.0, 10_001.0)
        h.feed_trade(10_000.0)
        h.tick()
        c = h.strategy.cycle
        assert c.entry_order is not None and c.entry_short_order is not None
        bid, ask = c.entry_order, c.entry_short_order
        assert bid.price < 10_000.0 < ask.price
        # down-print fills the bid; the ask must be cancelled immediately
        h.feed_trade(bid.price - 1)
        h.tick()
        assert c.direction == "long"
        assert not ask.is_active
        assert h.strategy.has_position

    def test_both_short_side_can_win(self, tmp_path):
        h = Harness(tmp_path, direction="both")
        h.feed_book(9_999.0, 10_001.0)
        h.feed_trade(10_000.0)
        h.tick()
        c = h.strategy.cycle
        ask = c.entry_short_order
        h.feed_trade(ask.price + 1)  # up-print fills the ask first
        h.tick()
        assert c.direction == "short"
        assert not c.entry_order.is_active  # long bid cancelled
        # complete the short via TP for a positive net
        h.feed_trade(c.tp_order.price - 1)
        h.tick()
        assert h.closed and h.closed[0].direction == "short"
        assert h.closed[0].net_pnl > 0

    def test_long_only_default_unchanged(self, tmp_path):
        h = Harness(tmp_path)  # default direction="long"
        h.feed_book(9_999.0, 10_000.0)
        h.feed_trade(10_000.0)
        h.tick()
        c = h.strategy.cycle
        assert c.entry_order is not None
        assert c.entry_short_order is None
