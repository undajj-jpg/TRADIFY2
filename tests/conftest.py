"""Shared fixtures: a synthetic market + paper broker + strategy harness.

Numbers are chosen for readability: tick = 1.0, prices around 10,000,
notional = 10,000 so qty = ~1.0 and target_usd = 5.0 => target distance
~5 ticks. Maker fee 0, taker fee 0.05%.
"""

from __future__ import annotations

import pytest

from tradify.marketdata import MarketState
from tradify.paper import PaperBroker
from tradify.risk import RiskManager, build_limits
from tradify.strategy import Strategy, StrategyParams, TradeRecord
from tradify.types import BookTop, Trade

TICK = 1.0
TAKER = 0.0005


def book(bid: float, ask: float, ts: float) -> BookTop:
    return BookTop(bid=bid, ask=ask, bid_size=5.0, ask_size=5.0, ts=ts)


def print_trade(price: float, ts: float, amount: float = 2.0) -> Trade:
    return Trade(price=price, amount=amount, ts=ts)


class Harness:
    """Drives market state + paper broker + strategy with synthetic data."""

    def __init__(self, tmp_path, **param_overrides):
        self.market = MarketState(
            tick_size=TICK,
            vwap_window_s=45.0,
            vol_sample_interval_s=1.0,
            vol_window_s=10.0,
            max_spread_ticks=3.0,
            vol_min_bps=1.0,
            vol_max_bps=50.0,
        )
        # Pin volatility inside the band by default; tests override as needed.
        self.vol_bps = 10.0
        self.market.vol.value_bps = lambda: self.vol_bps  # type: ignore[method-assign]

        self.broker = PaperBroker(
            tick_size=TICK, maker_fee=0.0, taker_fee=TAKER,
            taker_slippage_ticks=1, require_trade_through=True,
        )
        limits = build_limits(max_daily_loss_usd=100.0, consecutive_stops_pause=3, cooldown_minutes=15)
        self.risk = RiskManager(limits, position_notional_usd=10_000.0, halt_dir=tmp_path)
        self.closed: list[TradeRecord] = []
        params = dict(
            tick_size=TICK,
            entry_offset_ticks=2,
            requote_threshold_ticks=1.0,
            target_usd=5.0,
            stop_multiple=1.5,
            breakeven_trigger_frac=0.5,
            breakeven_covers_fees=False,
            entry_order_ttl_s=30.0,
            min_target_ticks=2,
            taker_fee=TAKER,
            taker_slippage_ticks=1,
        )
        params.update(param_overrides)
        self.strategy = Strategy(
            StrategyParams(**params), self.market, self.broker, self.risk,
            on_trade_closed=self.closed.append,
        )
        self.now = 1000.0

    def feed_book(self, bid: float, ask: float) -> None:
        b = book(bid, ask, self.now)
        self.market.on_book(b)
        self.broker.on_book(b)

    def feed_trade(self, price: float, amount: float = 2.0) -> None:
        t = print_trade(price, self.now, amount)
        self.market.on_trade(t)
        self.broker.on_trade(t)

    def tick(self, dt: float = 0.1) -> None:
        self.now += dt
        self.strategy.on_tick(self.now)

    def open_position(self, fv: float = 10_000.0):
        """Standard sequence: quote, get filled, TP placed -> MANAGING.

        On repeated calls the VWAP carries earlier prints, so the entry price
        is derived from the actual order rather than assumed.
        """
        self.feed_book(fv - 1, fv)
        self.feed_trade(fv)
        self.tick()  # places the entry quote
        entry = self.strategy.cycle.entry_order
        assert entry is not None and entry.is_active
        self.feed_trade(entry.price - 1)  # trades through the limit -> fill
        self.tick()  # consumes fill, places TP, -> MANAGING
        return self.strategy.cycle


@pytest.fixture
def harness(tmp_path):
    return Harness(tmp_path)
