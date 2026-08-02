"""Live MEXC spot connector built on ccxt (async).

Responsibilities:
* fetch and verify the ACTUAL account fee rates at startup (abort if
  maker > 0 — the whole strategy depends on 0% maker);
* post-only order placement, market orders for the stop leg only;
* client-side rate limiting: max 20 order requests/sec with exponential
  backoff on 429s;
* MEXC-specific failure classification: API-disabled-for-pair, order
  rejections, rate limits, persistent errors.

The stop-loss is bot-managed: MEXC spot has no reliable native stop-market
via the public API, so the engine watches the book and fires a market order
when the stop price trades. That market order is the strategy's only taker
leg.

Threading model: the strategy is synchronous and calls the ``Broker``
interface, which only enqueues operations. The async engine pumps the queue
(:meth:`LiveBroker.drain_ops`) and reconciles order state
(:meth:`LiveBroker.sync_orders`) every loop, so paper and live mode run the
identical strategy code.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

import ccxt.async_support as ccxt_async
from ccxt.base.errors import (
    AuthenticationError,
    DDoSProtection,
    ExchangeError,
    ExchangeNotAvailable,
    InvalidOrder,
    NetworkError,
    PermissionDenied,
    RateLimitExceeded,
)

from .broker import Broker, BrokerError
from .types import (
    FeeRates,
    Fill,
    Order,
    OrderStatus,
    OrderType,
    Rejection,
    Side,
    next_client_id,
)

log = logging.getLogger("tradify.mexc")

# Substrings MEXC uses when API trading is disabled for a pair (error 10007
# and friends). Treated as fatal for this symbol.
_API_DISABLED_MARKERS = (
    "symbol not support api",
    "api market order is disabled",
    "trade is not allowed",
    "10007",
)


class ApiDisabledForPair(BrokerError):
    """MEXC refuses API trading on this symbol — fatal, do not retry."""


class RateLimiter:
    """Sliding-window limiter for order endpoints (MEXC: 20 req/s)."""

    def __init__(self, max_per_second: float = 20.0):
        self.max_per_second = max_per_second
        self._stamps: Deque[float] = deque()

    async def acquire(self) -> None:
        while True:
            now = time.monotonic()
            while self._stamps and now - self._stamps[0] > 1.0:
                self._stamps.popleft()
            if len(self._stamps) < self.max_per_second:
                self._stamps.append(now)
                return
            await asyncio.sleep(self._stamps[0] + 1.0 - now + 0.001)


def classify_exchange_error(exc: Exception) -> str:
    """Map a ccxt exception to an action: 'fatal' | 'retry' | 'reject'."""
    msg = str(exc).lower()
    if isinstance(exc, (AuthenticationError, PermissionDenied)):
        return "fatal"
    if any(m in msg for m in _API_DISABLED_MARKERS):
        return "fatal"
    if isinstance(exc, (RateLimitExceeded, DDoSProtection)):
        return "retry"
    if isinstance(exc, (NetworkError, ExchangeNotAvailable)):
        return "retry"
    if isinstance(exc, InvalidOrder):
        return "reject"
    if isinstance(exc, ExchangeError):
        return "reject"
    return "retry"


class MexcConnector:
    """Thin async wrapper around ccxt's mexc client."""

    def __init__(self, api_key: Optional[str], api_secret: Optional[str], symbol: str):
        self.symbol = symbol
        self.client = ccxt_async.mexc(
            {
                "apiKey": api_key or "",
                "secret": api_secret or "",
                "enableRateLimit": True,
                "options": {"defaultType": "spot"},
            }
        )
        self.market: Optional[Dict[str, Any]] = None

    async def load(self) -> None:
        await self.client.load_markets()
        if self.symbol not in self.client.markets:
            raise BrokerError(f"{self.symbol} not found on MEXC spot")
        self.market = self.client.markets[self.symbol]
        if self.market.get("contract") or self.market.get("swap") or self.market.get("future"):
            raise BrokerError(
                f"{self.symbol} is not a spot market — spot only, futures fees kill this strategy"
            )

    @property
    def tick_size(self) -> float:
        assert self.market is not None
        prec = self.market.get("precision", {}).get("price")
        if prec is None:
            raise BrokerError("cannot determine tick size from market metadata")
        # ccxt >= 4 reports the tick size directly; older styles use decimals.
        return float(prec) if prec < 1 else 10 ** -int(prec)

    async def fetch_fee_rates(self) -> FeeRates:
        """Fetch the account's real fee rates. Falls back to market defaults
        (marked as such) only if the per-account endpoint is unavailable."""
        try:
            fee = await self.client.fetch_trading_fee(self.symbol)
            return FeeRates(maker=float(fee["maker"]), taker=float(fee["taker"]), source="api")
        except Exception as exc:  # noqa: BLE001 - fall back, but say so loudly
            log.warning("fetch_trading_fee failed (%s); falling back to market defaults", exc)
            assert self.market is not None
            return FeeRates(
                maker=float(self.market.get("maker") or 0.0),
                taker=float(self.market.get("taker") or 0.0005),
                source="config-fallback",
            )

    async def close(self) -> None:
        await self.client.close()


def assert_maker_fee_zero(fees: FeeRates) -> None:
    """The strategy has no edge with a nonzero maker fee. Refuse to run."""
    if fees.maker > 0:
        raise BrokerError(
            f"ABORT: account maker fee is {fees.maker * 100:.4f}% (source={fees.source}). "
            "This strategy is only viable with a 0% maker fee — every expectancy "
            "number assumes free maker legs. Check your MEXC fee tier / promo status."
        )


class LiveBroker(Broker):
    """Order management against real MEXC spot.

    Sync ``Broker`` calls enqueue operations; the async engine pumps them via
    :meth:`drain_ops` and reconciles state via :meth:`sync_orders`. All
    exchange calls go through the rate limiter; transient errors retry with
    exponential backoff (0.5s, 1s, 2s, 4s); persistent errors raise
    :class:`BrokerError`, which makes the engine cancel everything and halt.
    """

    MAX_RETRIES = 4

    def __init__(
        self,
        connector: MexcConnector,
        maker_fee: float,
        taker_fee: float,
        max_orders_per_second: float = 20.0,
        max_consecutive_errors: int = 5,
    ):
        self.conn = connector
        self.maker_fee = maker_fee
        self.taker_fee = taker_fee
        self.limiter = RateLimiter(max_orders_per_second)
        self.max_consecutive_errors = max_consecutive_errors
        self._orders: Dict[str, Order] = {}
        self._fills: List[Fill] = []
        self._rejections: List[Rejection] = []
        self._ops: Deque[Tuple[str, Optional[Order]]] = deque()
        self._consecutive_errors = 0

    # ------------------------------------------------- sync Broker interface

    def place_limit_maker(self, side: Side, price: float, qty: float, role: str) -> Order:
        order = Order(
            client_id=next_client_id("l"), side=side, type=OrderType.LIMIT_MAKER,
            qty=qty, price=price, role=role,
        )
        self._orders[order.client_id] = order
        self._ops.append(("place", order))
        return order

    def place_market(self, side: Side, qty: float, role: str) -> Order:
        order = Order(client_id=next_client_id("l"), side=side, type=OrderType.MARKET, qty=qty, role=role)
        self._orders[order.client_id] = order
        self._ops.append(("place", order))
        return order

    def cancel(self, order: Order) -> bool:
        if not order.is_active:
            return False
        self._ops.append(("cancel", order))
        return True

    def cancel_all(self) -> None:
        self._ops.append(("cancel_all", None))

    def poll_fills(self) -> List[Fill]:
        out, self._fills = self._fills, []
        return out

    def poll_rejections(self) -> List[Rejection]:
        out, self._rejections = self._rejections, []
        return out

    def open_orders(self) -> List[Order]:
        return [o for o in self._orders.values() if o.is_active]

    # ---------------------------------------------------------- async pump

    async def drain_ops(self) -> None:
        """Execute queued order operations. Called by the engine every loop."""
        while self._ops:
            op, order = self._ops.popleft()
            try:
                if op == "place":
                    assert order is not None
                    await self._exec_place(order)
                elif op == "cancel":
                    assert order is not None
                    await self._exec_cancel(order)
                elif op == "cancel_all":
                    await self.cancel_all_now()
                self._consecutive_errors = 0
            except ApiDisabledForPair:
                raise
            except BrokerError:
                self._consecutive_errors += 1
                if self._consecutive_errors >= self.max_consecutive_errors:
                    raise
                log.error("op %s failed (%d/%d consecutive)", op, self._consecutive_errors, self.max_consecutive_errors)

    async def _request(self, coro_factory, what: str):
        delay = 0.5
        last: Optional[Exception] = None
        for attempt in range(self.MAX_RETRIES + 1):
            await self.limiter.acquire()
            try:
                return await coro_factory()
            except Exception as exc:  # noqa: BLE001 - classified below
                action = classify_exchange_error(exc)
                last = exc
                if action == "fatal":
                    if any(m in str(exc).lower() for m in _API_DISABLED_MARKERS):
                        raise ApiDisabledForPair(f"{what}: API trading disabled for pair: {exc}") from exc
                    raise BrokerError(f"{what}: fatal exchange error: {exc}") from exc
                if action == "reject":
                    raise InvalidOrder(str(exc)) from exc
                log.warning(
                    "%s failed (attempt %d/%d): %s — backing off %.1fs",
                    what, attempt + 1, self.MAX_RETRIES + 1, exc, delay,
                )
                await asyncio.sleep(delay)
                delay *= 2
        raise BrokerError(f"{what}: persistent error after {self.MAX_RETRIES + 1} attempts: {last}")

    async def _exec_place(self, order: Order) -> None:
        try:
            if order.type is OrderType.LIMIT_MAKER:
                resp = await self._request(
                    lambda: self.conn.client.create_order(
                        self.conn.symbol, "limit", order.side.value, order.qty, order.price,
                        {"postOnly": True, "clientOrderId": order.client_id},
                    ),
                    f"place post-only {order.side.value} {order.qty} @ {order.price}",
                )
            else:
                resp = await self._request(
                    lambda: self.conn.client.create_order(
                        self.conn.symbol, "market", order.side.value, order.qty, None,
                        {"clientOrderId": order.client_id},
                    ),
                    f"place market {order.side.value} {order.qty}",
                )
            order.exchange_id = resp.get("id")
            if order.status is OrderStatus.NEW:
                order.status = OrderStatus.OPEN
        except InvalidOrder as exc:
            # Post-only rejected because it would cross — expected, not fatal.
            order.status = OrderStatus.REJECTED
            order.reason = str(exc)
            self._rejections.append(Rejection(order.client_id, order.reason, time.time()))

    async def _exec_cancel(self, order: Order) -> None:
        if order.exchange_id is None:
            # Placement never reached the exchange (or failed) — cancel locally.
            if order.is_active:
                order.status = OrderStatus.CANCELED
            return
        try:
            await self._request(
                lambda: self.conn.client.cancel_order(order.exchange_id, self.conn.symbol),
                f"cancel {order.client_id}",
            )
            if order.is_active:
                order.status = OrderStatus.CANCELED
        except InvalidOrder:
            # Already filled/canceled on the exchange; sync_orders reconciles.
            pass

    async def cancel_all_now(self) -> None:
        """Immediate cancel-everything, also used by the kill switch."""
        try:
            await self._request(
                lambda: self.conn.client.cancel_all_orders(self.conn.symbol),
                "cancel all orders",
            )
        except Exception as exc:  # noqa: BLE001 - best effort, then per-order
            log.error("cancel_all_orders failed (%s); falling back to per-order cancels", exc)
            for o in list(self._orders.values()):
                if o.is_active and o.exchange_id is not None:
                    try:
                        await self._exec_cancel(o)
                    except Exception as inner:  # noqa: BLE001
                        log.error("cancel %s failed: %s", o.client_id, inner)
        for o in self._orders.values():
            if o.is_active:
                o.status = OrderStatus.CANCELED

    async def sync_orders(self) -> None:
        """Reconcile local order state with the exchange and emit fills."""
        for order in [o for o in self._orders.values() if o.is_active and o.exchange_id]:
            resp = await self._request(
                lambda oid=order.exchange_id: self.conn.client.fetch_order(oid, self.conn.symbol),
                f"fetch order {order.client_id}",
            )
            filled = float(resp.get("filled") or 0.0)
            status = resp.get("status")
            if filled > order.filled_qty + 1e-12:
                new_qty = filled - order.filled_qty
                price = float(resp.get("average") or resp.get("price") or order.price or 0.0)
                liquidity = "maker" if order.type is OrderType.LIMIT_MAKER else "taker"
                fee_rate = self.maker_fee if liquidity == "maker" else self.taker_fee
                fee_info = resp.get("fee") or {}
                fee = float(fee_info.get("cost") or price * new_qty * fee_rate)
                order.filled_qty = filled
                order.avg_fill_price = price
                order.fee_paid += fee
                self._fills.append(
                    Fill(
                        client_id=order.client_id, side=order.side, price=price, qty=new_qty,
                        fee=fee, fee_rate=fee_rate, liquidity=liquidity, ts=time.time(),
                        role=order.role,
                    )
                )
            if status == "closed" or order.filled_qty >= order.qty - 1e-12:
                order.status = OrderStatus.FILLED
            elif status == "canceled" and order.is_active:
                order.status = OrderStatus.CANCELED
