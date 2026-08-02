"""Broker interface shared by paper and live implementations."""

from __future__ import annotations

import abc
from typing import List, Optional

from .types import Fill, Order, OrderType, Rejection, Side


class BrokerError(Exception):
    """Persistent, non-retryable broker failure. The engine halts on this."""


class Broker(abc.ABC):
    """Minimal order-management surface the strategy needs.

    Implementations must guarantee:
    * ``place_limit_maker`` is post-only: if the order would cross the book it
      is REJECTED (a Rejection event is emitted), never converted to taker.
    * ``place_market`` is the only taker path and is used exclusively for the
      stop-loss exit / emergency flatten.
    * Events (fills, rejections) are drained via ``poll_events`` — the
      strategy consumes them in its main loop.
    """

    @abc.abstractmethod
    def place_limit_maker(self, side: Side, price: float, qty: float, role: str) -> Order: ...

    @abc.abstractmethod
    def place_market(self, side: Side, qty: float, role: str) -> Order: ...

    @abc.abstractmethod
    def cancel(self, order: Order) -> bool:
        """Cancel; False if the order was already in a terminal state."""

    @abc.abstractmethod
    def cancel_all(self) -> None: ...

    @abc.abstractmethod
    def poll_fills(self) -> List[Fill]: ...

    @abc.abstractmethod
    def poll_rejections(self) -> List[Rejection]: ...

    @abc.abstractmethod
    def open_orders(self) -> List[Order]: ...

    def get_order(self, client_id: str) -> Optional[Order]:
        for o in self.open_orders():
            if o.client_id == client_id:
                return o
        return None
