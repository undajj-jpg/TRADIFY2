"""Paper broker: simulates maker fills against the LIVE order book.

Fill model (deliberately conservative):

* A resting limit BUY at price P fills only when a public trade prints at a
  price strictly BELOW P — i.e. the market traded *through* the level, not
  merely touched it. Symmetrically, a limit SELL fills only on a print
  strictly above P. Touching your price proves nothing about queue position;
  trading through it proves everyone at the level got filled.
* Fill quantity is capped by the printed trade size — a 0.001 BTC print can
  not fill a 0.05 BTC order in one go. Partial fills accumulate.
* Post-only semantics are enforced at placement: a limit that would cross
  the current book is REJECTED (as MEXC does for post-only), never filled
  as taker.
* Market orders (the stop-loss leg only) fill immediately at the opposite
  top of book plus configurable slippage ticks, and pay the taker fee.

Maker fee is 0 (asserted at startup against the real account), taker fee is
whatever the API reported.
"""

from __future__ import annotations

import logging
import time
from typing import Dict, List, Optional

from .broker import Broker
from .types import (
    BookTop,
    Fill,
    Order,
    OrderStatus,
    OrderType,
    Rejection,
    Side,
    Trade,
    next_client_id,
)

log = logging.getLogger("tradify.paper")


class PaperBroker(Broker):
    def __init__(
        self,
        tick_size: float,
        maker_fee: float,
        taker_fee: float,
        taker_slippage_ticks: int = 1,
        require_trade_through: bool = True,
    ):
        self.tick_size = tick_size
        self.maker_fee = maker_fee
        self.taker_fee = taker_fee
        self.taker_slippage_ticks = taker_slippage_ticks
        self.require_trade_through = require_trade_through
        self._orders: Dict[str, Order] = {}
        self._fills: List[Fill] = []
        self._rejections: List[Rejection] = []
        self._top: Optional[BookTop] = None

    # -- market data hooks (driven by the engine) --------------------------

    def on_book(self, top: BookTop) -> None:
        self._top = top

    def on_trade(self, trade: Trade) -> None:
        """Match a public print against resting simulated limit orders."""
        for order in list(self._orders.values()):
            if not order.is_active or order.type is not OrderType.LIMIT_MAKER:
                continue
            assert order.price is not None
            if order.side is Side.BUY:
                traded_through = trade.price < order.price if self.require_trade_through else trade.price <= order.price
            else:
                traded_through = trade.price > order.price if self.require_trade_through else trade.price >= order.price
            if not traded_through:
                continue
            remaining = order.qty - order.filled_qty
            fill_qty = min(remaining, trade.amount)
            if fill_qty <= 0:
                continue
            self._apply_fill(order, price=order.price, qty=fill_qty, liquidity="maker", ts=trade.ts)

    # -- Broker interface --------------------------------------------------

    def place_limit_maker(self, side: Side, price: float, qty: float, role: str) -> Order:
        order = Order(
            client_id=next_client_id("p"),
            side=side,
            type=OrderType.LIMIT_MAKER,
            qty=qty,
            price=price,
            role=role,
        )
        # Post-only check against the current book, mirroring MEXC behaviour.
        if self._top is not None:
            crosses = (side is Side.BUY and price >= self._top.ask) or (
                side is Side.SELL and price <= self._top.bid
            )
            if crosses:
                order.status = OrderStatus.REJECTED
                order.reason = "post-only order would cross the book"
                self._rejections.append(Rejection(order.client_id, order.reason, time.time()))
                log.debug("rejected post-only %s %s @ %s (book %s/%s)", side.value, qty, price, self._top.bid, self._top.ask)
                return order
        order.status = OrderStatus.OPEN
        self._orders[order.client_id] = order
        return order

    def place_market(self, side: Side, qty: float, role: str) -> Order:
        order = Order(
            client_id=next_client_id("p"),
            side=side,
            type=OrderType.MARKET,
            qty=qty,
            role=role,
        )
        if self._top is None:
            order.status = OrderStatus.REJECTED
            order.reason = "no order book for market order"
            self._rejections.append(Rejection(order.client_id, order.reason, time.time()))
            return order
        slip = self.taker_slippage_ticks * self.tick_size
        price = (self._top.ask + slip) if side is Side.BUY else (self._top.bid - slip)
        order.status = OrderStatus.OPEN
        self._orders[order.client_id] = order
        self._apply_fill(order, price=price, qty=qty, liquidity="taker", ts=self._top.ts)
        return order

    def cancel(self, order: Order) -> bool:
        live = self._orders.get(order.client_id)
        if live is None or not live.is_active:
            return False
        live.status = OrderStatus.CANCELED
        return True

    def cancel_all(self) -> None:
        for o in self._orders.values():
            if o.is_active:
                o.status = OrderStatus.CANCELED

    def poll_fills(self) -> List[Fill]:
        out, self._fills = self._fills, []
        return out

    def poll_rejections(self) -> List[Rejection]:
        out, self._rejections = self._rejections, []
        return out

    def open_orders(self) -> List[Order]:
        return [o for o in self._orders.values() if o.is_active]

    # -- internals ---------------------------------------------------------

    def _apply_fill(self, order: Order, price: float, qty: float, liquidity: str, ts: float) -> None:
        fee_rate = self.maker_fee if liquidity == "maker" else self.taker_fee
        fee = price * qty * fee_rate
        prev_notional = order.avg_fill_price * order.filled_qty
        order.filled_qty += qty
        order.avg_fill_price = (prev_notional + price * qty) / order.filled_qty
        order.fee_paid += fee
        if order.filled_qty >= order.qty - 1e-12:
            order.status = OrderStatus.FILLED
        self._fills.append(
            Fill(
                client_id=order.client_id,
                side=order.side,
                price=price,
                qty=qty,
                fee=fee,
                fee_rate=fee_rate,
                liquidity=liquidity,
                ts=ts,
                role=order.role,
            )
        )
