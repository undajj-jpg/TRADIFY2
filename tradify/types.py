"""Core value types shared by the market data, broker and strategy layers."""

from __future__ import annotations

import enum
import itertools
import time
from dataclasses import dataclass, field
from typing import Optional


class Side(str, enum.Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, enum.Enum):
    LIMIT_MAKER = "limit_maker"  # post-only; rejected if it would cross
    MARKET = "market"  # taker; only ever used for the stop-loss exit


class OrderStatus(str, enum.Enum):
    NEW = "new"
    OPEN = "open"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"


class Outcome(str, enum.Enum):
    """How a round-trip trade ended."""

    TP = "tp"  # maker take-profit filled
    SL = "sl"  # original stop hit (taker)
    BREAKEVEN = "breakeven"  # stop hit after it was amended to breakeven
    SCRATCH = "scratch"  # flattened by a filter, kill switch or shutdown


class TradeState(str, enum.Enum):
    IDLE = "IDLE"
    ORDER_PLACED = "ORDER_PLACED"
    FILLED = "FILLED"
    MANAGING = "MANAGING"
    CLOSED = "CLOSED"


_client_ids = itertools.count(1)


def next_client_id(prefix: str = "t") -> str:
    return f"{prefix}-{int(time.time() * 1000)}-{next(_client_ids)}"


@dataclass(frozen=True)
class BookTop:
    """Top of book snapshot."""

    bid: float
    ask: float
    bid_size: float
    ask_size: float
    ts: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread(self) -> float:
        return self.ask - self.bid


@dataclass(frozen=True)
class Trade:
    """A public trade print."""

    price: float
    amount: float
    ts: float
    side: Optional[str] = None


@dataclass
class Order:
    client_id: str
    side: Side
    type: OrderType
    qty: float
    price: Optional[float] = None  # None for MARKET
    status: OrderStatus = OrderStatus.NEW
    exchange_id: Optional[str] = None
    filled_qty: float = 0.0
    avg_fill_price: float = 0.0
    fee_paid: float = 0.0
    created_ts: float = field(default_factory=time.time)
    reason: str = ""
    role: str = ""  # "entry" | "tp" | "stop" — bookkeeping for the strategy

    @property
    def is_active(self) -> bool:
        return self.status in (OrderStatus.NEW, OrderStatus.OPEN)


@dataclass(frozen=True)
class Fill:
    client_id: str
    side: Side
    price: float
    qty: float
    fee: float
    fee_rate: float
    liquidity: str  # "maker" | "taker"
    ts: float
    role: str = ""


@dataclass(frozen=True)
class Rejection:
    client_id: str
    reason: str
    ts: float


@dataclass(frozen=True)
class FeeRates:
    maker: float
    taker: float
    source: str  # "api" | "config-fallback"
