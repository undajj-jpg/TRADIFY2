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
import os
import time
from typing import List, Optional

from .alerts import Alerter
from .analytics import daily_summary
from .broker import Broker, BrokerError
from .config import Config, api_credentials
from .feed import FeedDown, LiveFeed
from .marketdata import MarketState
from .mexc import LiveBroker, MexcConnector, assert_maker_fee_zero
from .paper import PaperBroker
from .risk import DailyLossShutdown, RiskManager, build_limits
from .storage import TradeStore
from .strategy import Strategy, StrategyParams, TradeRecord
from .supasync import SupabaseSync
from .types import BookTop, FeeRates, Fill, Order, Rejection, Side, Trade

IGNORE_BALANCE_ENV = "TRADIFY_IGNORE_BASE_BALANCE"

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
        self.alerts = Alerter()
        self.supasync = SupabaseSync(mode=self.mode)
        self._day = time.strftime("%Y-%m-%d", time.gmtime())
        # May be downgraded to "long" by live reconciliation (no inventory).
        self._direction = cfg.strategy.direction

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
        # Crash-safe daily limits: restore today's realized PnL and stop
        # streak from the trade log so a restart can't reset them.
        today = time.strftime("%Y-%m-%d", time.gmtime())
        risk.seed_daily_state(
            today,
            self.store.daily_net_pnl(today),
            self.store.recent_outcomes(today),
        )

        if self.live:
            await self._reconcile_live()

        # Exchange order constraints from market metadata.
        m = self.connector.market or {}
        prec_amt = (m.get("precision") or {}).get("amount")
        if prec_amt is None:
            qty_step = 1e-6
        elif prec_amt < 1:
            qty_step = float(prec_amt)
        else:
            qty_step = 10 ** -int(prec_amt)
        limits_m = m.get("limits") or {}
        min_qty = float((limits_m.get("amount") or {}).get("min") or 0.0)
        min_notional = float((limits_m.get("cost") or {}).get("min") or 1.0)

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
            qty_step=qty_step,
            min_qty=min_qty,
            min_notional=min_notional,
            direction=self._direction,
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

    async def _reconcile_live(self) -> None:
        """Live-mode startup reconciliation: never quote on top of leftovers.

        1. Cancel any resting orders on the symbol (strays from a crash).
        2. If the free base-asset balance looks like an orphaned position,
           refuse to start — the operator must resolve it manually (or
           explicitly acknowledge a legitimately held balance via
           TRADIFY_IGNORE_BASE_BALANCE=YES).
        """
        assert self.connector is not None
        client = self.connector.client
        symbol = self.cfg.exchange.symbol
        try:
            open_orders = await client.fetch_open_orders(symbol)
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"startup reconciliation: cannot fetch open orders: {exc}") from exc
        if open_orders:
            log.warning("reconciliation: %d stray open order(s) on %s — cancelling all", len(open_orders), symbol)
            await client.cancel_all_orders(symbol)

        base = symbol.split("/")[0]
        try:
            bal = await client.fetch_balance()
            free_base = float(((bal.get(base) or {}).get("free")) or 0.0)
            ticker = await client.fetch_ticker(symbol)
            last = float(ticker.get("last") or 0.0)
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"startup reconciliation: cannot fetch balance/ticker: {exc}") from exc
        if last <= 0:
            raise BrokerError("startup reconciliation: no last price for dust threshold")

        one_position = self.cfg.sizing.position_notional_usd / last
        if self._direction in ("short", "both"):
            # Spot shorts sell from inventory: the base balance is the
            # inventory, not an orphan. Without enough of it, run long-only.
            if free_base + 1e-12 < one_position:
                log.warning(
                    "shorts requested but free %s balance %.6f < one position (%.6f) — "
                    "running LONG-ONLY. Fund the account with %s to enable shorts.",
                    base, free_base, one_position, base,
                )
                self._direction = "long"
            else:
                log.info(
                    "short inventory OK: %.6f %s free (>= %.6f per position)",
                    free_base, base, one_position,
                )
        elif free_base > 0.1 * one_position and os.environ.get(IGNORE_BALANCE_ENV) != "YES":
            raise BrokerError(
                f"startup reconciliation: {free_base:.6f} {base} free in the account "
                f"(> dust threshold {0.1 * one_position:.6f}). This may be an orphaned "
                f"position from a previous run. Sell or move it manually, or set "
                f"{IGNORE_BALANCE_ENV}=YES if this balance is intentionally held outside the bot."
            )
        log.info("reconciliation done: no stray orders, free %s balance %.8f", base, free_base)

    def _on_trade_closed(self, record: TradeRecord) -> None:
        self.store.log_trade(record)
        self.supasync.push(record, day=time.strftime("%Y-%m-%d", time.gmtime(record.closed_ts)))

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
                self._maybe_send_daily_summary()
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

    def _maybe_send_daily_summary(self) -> None:
        """On UTC day rollover, push yesterday's summary to alert channels."""
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if day == self._day:
            return
        prev, self._day = self._day, day
        try:
            s = daily_summary(self.cfg.storage.db_path, day=prev, mode=self.mode)
            if s is not None:
                self.alerts.send(
                    f"📊 TRADIFY {prev} [{self.mode}]: {s.n_trades} trades · "
                    f"net {s.total_net_pnl:+.2f} USD · expectancy {s.net_expectancy_usd:+.4f}/trade · "
                    f"win {s.win_rate * 100:.0f}% · stops {s.stop_out_rate * 100:.0f}% · "
                    f"scratch {s.scratch_rate * 100:.0f}% · fees {s.total_fees:.2f} USD"
                )
        except Exception as exc:  # noqa: BLE001 - summaries must not kill the loop
            log.warning("daily summary alert failed: %s", exc)

    async def _emergency_halt(self, reason: str) -> None:
        """Cancel all orders, flatten any position, then stop for good."""
        if self._halt_reason:
            return
        self._halt_reason = reason
        log.critical("HALT: %s — cancelling all orders and flattening", reason)
        self.alerts.send(f"🛑 TRADIFY HALT [{self.mode}]: {reason} — all orders cancelled, position flattened. Manual attention required.")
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
