"""Async engine: wires feed -> market state -> strategy -> broker -> storage.

Paper and live mode run the identical strategy code; the only differences
are which Broker implementation is plugged in and whether the live order
pump (drain_ops / sync_orders) runs.

Failure policy (all paths end with: cancel all orders, flatten, halt):
* FeedDown (websocket disconnect / silence)  -> kill switch
* BrokerError / ApiDisabledForPair            -> persistent API failure
* DailyLossShutdown                           -> hard risk stop; restart is
  manual (delete the .HALT_DAILY_LOSS sentinel)
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import List, Optional

from .broker import Broker, BrokerError
from .config import Config, api_credentials
from .feed import FeedDown, LiveFeed
from .marketdata import MarketState
from .mexc import LiveBroker, MexcConnector, assert_maker_fee_zero
from .paper import PaperBroker
from .risk import DailyLossShutdown, RiskManager, build_limits
from .storage import TradeStore
from .strategy import Strategy, StrategyParams, TradeRecord
from .types import BookTop, FeeRates, Fill, Order, Rejection, Side, Trade

log = logging.getLogger("tradify.engine")


class LoggingBroker(Broker):
    """Decorator that persists every order and fill to SQLite."""

    def __init__(self, inner: Broker, store: TradeStore):
        self.inner = inner
        self.store = store

    def place_limit_maker(self, side: Side, price: float, qty: float, role: str) -> Order:
        order = self.inner.place_limit_maker(side, price, qty, role)
        self.store.log_order(order)
        return order

    def place_market(self, side: Side, qty: float, role: str) -> Order:
        order = self.inner.place_market(side, qty, role)
        self.store.log_order(order)
        return order

    def cancel(self, order: Order) -> bool:
        return self.inner.cancel(order)

    def cancel_all(self) -> None:
        self.inner.cancel_all()

    def poll_fills(self) -> List[Fill]:
        fills = self.inner.poll_fills()
        for f in fills:
            self.store.log_fill(f)
        return fills

    def poll_rejections(self) -> List[Rejection]:
        return self.inner.poll_rejections()

    def open_orders(self) -> List[Order]:
        return self.inner.open_orders()


class Engine:
    def __init__(self, cfg: Config, live: bool = False):
        self.cfg = cfg
        self.live = live
        self.mode = "live" if live else "paper"
        self.store = TradeStore(cfg.storage.db_path, mode=self.mode)
        self.feed: Optional[LiveFeed] = None
        self.connector: Optional[MexcConnector] = None
        self.live_broker: Optional[LiveBroker] = None
        self.strategy: Optional[Strategy] = None
        self.market: Optional[MarketState] = None
        self.paper_broker: Optional[PaperBroker] = None
        self.fees: Optional[FeeRates] = None
        self.tick_size: float = 0.0
        self._halt_reason: str = ""

    # ----------------------------------------------------------------- setup

    async def setup(self) -> None:
        cfg = self.cfg
        key, secret = api_credentials()
        if self.live and not (key and secret):
            raise BrokerError("live mode requires MEXC_API_KEY and MEXC_API_SECRET in the environment")

        # Fee verification runs in BOTH modes. Without credentials (paper) the
        # per-account endpoint fails and market defaults are used — logged as
        # such so nobody mistakes them for verified account rates.
        self.connector = MexcConnector(key, secret, cfg.exchange.symbol)
        await self.connector.load()
        self.tick_size = cfg.exchange.tick_size or self.connector.tick_size
        self.fees = await self.connector.fetch_fee_rates()
        log.info(
            "fee rates for %s: maker=%.4f%% taker=%.4f%% (source=%s)",
            cfg.exchange.symbol, self.fees.maker * 100, self.fees.taker * 100, self.fees.source,
        )
        assert_maker_fee_zero(self.fees)
        if self.fees.taker > cfg.exchange.expected_taker_fee * 1.5:
            log.warning(
                "taker fee %.4f%% is well above the configured expectation %.4f%% — "
                "stop-losses are more expensive than the config assumes",
                self.fees.taker * 100, cfg.exchange.expected_taker_fee * 100,
            )

        self.market = MarketState(
            tick_size=self.tick_size,
            vwap_window_s=cfg.strategy.vwap_window_s,
            vol_sample_interval_s=cfg.volatility.sample_interval_s,
            vol_window_s=cfg.volatility.window_s,
            max_spread_ticks=cfg.strategy.max_spread_ticks,
            vol_min_bps=cfg.volatility.min_bps,
            vol_max_bps=cfg.volatility.max_bps,
        )

        if self.live:
            self.live_broker = LiveBroker(
                self.connector,
                maker_fee=self.fees.maker,
                taker_fee=self.fees.taker,
                max_orders_per_second=cfg.runtime.max_order_requests_per_second,
                max_consecutive_errors=cfg.runtime.max_consecutive_api_errors,
            )
            broker: Broker = self.live_broker
        else:
            self.paper_broker = PaperBroker(
                tick_size=self.tick_size,
                maker_fee=self.fees.maker,
                taker_fee=self.fees.taker,
                taker_slippage_ticks=cfg.paper.taker_slippage_ticks,
                require_trade_through=cfg.paper.require_trade_through,
            )
            broker = self.paper_broker

        limits = build_limits(
            cfg.risk.max_daily_loss_usd,
            cfg.risk.consecutive_stops_pause,
            cfg.risk.cooldown_minutes,
        )
        risk = RiskManager(limits, cfg.sizing.position_notional_usd)
        if risk.halt_sentinel_present():
            raise DailyLossShutdown(
                "halt sentinel present from a previous daily-loss shutdown; "
                "delete .HALT_DAILY_LOSS to re-arm"
            )

        params = StrategyParams(
            tick_size=self.tick_size,
            entry_offset_ticks=cfg.strategy.entry_offset_ticks,
            requote_threshold_ticks=cfg.strategy.requote_threshold_ticks,
            target_usd=cfg.strategy.target_usd,
            stop_multiple=cfg.strategy.stop_multiple,
            breakeven_trigger_frac=cfg.strategy.breakeven_trigger_frac,
            breakeven_covers_fees=cfg.strategy.breakeven_covers_fees,
            entry_order_ttl_s=cfg.strategy.entry_order_ttl_s,
            min_target_ticks=cfg.sizing.min_target_ticks,
            taker_fee=self.fees.taker,
            taker_slippage_ticks=cfg.paper.taker_slippage_ticks,
        )
        self.strategy = Strategy(
            params, self.market, LoggingBroker(broker, self.store), risk,
            on_trade_closed=self._on_trade_closed,
        )

        self.feed = LiveFeed(
            cfg.exchange.symbol,
            use_websocket=cfg.exchange.use_websocket,
            rest_poll_interval_s=cfg.exchange.rest_poll_interval_s,
        )
        await self.feed.start()
        log.info("engine ready — mode=%s symbol=%s tick=%s", self.mode, cfg.exchange.symbol, self.tick_size)

    def _on_trade_closed(self, record: TradeRecord) -> None:
        self.store.log_trade(record)

    # ------------------------------------------------------------------ run

    async def run(self) -> None:
        assert self.feed and self.strategy and self.market
        loop_interval = self.cfg.runtime.loop_interval_s
        try:
            while True:
                feed_down = self._drain_feed()
                if feed_down is not None:
                    await self._emergency_halt(f"KILL SWITCH: {feed_down.reason}")
                    return
                if self.live_broker is not None:
                    await self.live_broker.drain_ops()
                    await self.live_broker.sync_orders()
                self.strategy.on_tick()
                if self.live_broker is not None:
                    # Execute anything the tick enqueued without a loop delay.
                    await self.live_broker.drain_ops()
                await asyncio.sleep(loop_interval)
        except DailyLossShutdown as exc:
            await self._emergency_halt(f"DAILY LOSS LIMIT: {exc}")
        except BrokerError as exc:
            await self._emergency_halt(f"PERSISTENT API ERROR: {exc}")
        except asyncio.CancelledError:
            await self._emergency_halt("engine cancelled (shutdown requested)")
            raise
        except KeyboardInterrupt:
            await self._emergency_halt("keyboard interrupt")
        finally:
            await self._teardown()

    def _drain_feed(self) -> Optional[FeedDown]:
        """Push all pending feed events into market state (and paper broker)."""
        assert self.feed and self.market
        down: Optional[FeedDown] = None
        while True:
            try:
                event = self.feed.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if isinstance(event, FeedDown):
                down = event
            elif isinstance(event, BookTop):
                self.market.on_book(event)
                if self.paper_broker is not None:
                    self.paper_broker.on_book(event)
            elif isinstance(event, Trade):
                self.market.on_trade(event)
                if self.paper_broker is not None:
                    self.paper_broker.on_trade(event)
        return down

    async def _emergency_halt(self, reason: str) -> None:
        """Cancel all orders, flatten any position, then stop for good."""
        if self._halt_reason:
            return
        self._halt_reason = reason
        log.critical("HALT: %s — cancelling all orders and flattening", reason)
        try:
            if self.strategy is not None:
                self.strategy.shutdown(reason)
            if self.live_broker is not None:
                # Execute the queued cancels/market-exit immediately; then a
                # belt-and-braces cancel-all straight at the exchange.
                await self.live_broker.drain_ops()
                await self.live_broker.cancel_all_now()
                await self.live_broker.sync_orders()
            if self.strategy is not None:
                # Let the flatten fill close the trade record in paper mode.
                self.strategy.on_tick()
        except Exception as exc:  # noqa: BLE001 - halting must not crash
            log.error("error during emergency halt: %s", exc)
        log.critical("engine halted: %s", reason)

    async def _teardown(self) -> None:
        if self.feed is not None:
            await self.feed.stop()
        if self.connector is not None:
            await self.connector.close()
        self.store.close()
