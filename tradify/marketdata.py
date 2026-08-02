"""Market state: rolling VWAP fair value, 1-minute realized volatility,
spread monitoring.

All calculations are pure and driven by data pushed in from the connector
(order book tops and public trade prints), so paper and live mode share the
exact same code path.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional, Tuple

from .types import BookTop, Trade


class RollingVWAP:
    """Volume-weighted average price over a trailing time window.

    Fed with public trade prints. Falls back to None until at least one
    trade is inside the window.
    """

    def __init__(self, window_s: float):
        self.window_s = window_s
        self._trades: Deque[Trade] = deque()
        self._pv_sum = 0.0  # sum(price * amount)
        self._v_sum = 0.0  # sum(amount)

    def add_trade(self, trade: Trade) -> None:
        if trade.amount <= 0:
            return
        self._trades.append(trade)
        self._pv_sum += trade.price * trade.amount
        self._v_sum += trade.amount
        self._evict(trade.ts)

    def _evict(self, now: float) -> None:
        cutoff = now - self.window_s
        while self._trades and self._trades[0].ts < cutoff:
            old = self._trades.popleft()
            self._pv_sum -= old.price * old.amount
            self._v_sum -= old.amount
        if not self._trades:
            self._pv_sum = 0.0
            self._v_sum = 0.0

    def value(self, now: Optional[float] = None) -> Optional[float]:
        if now is not None:
            self._evict(now)
        if self._v_sum <= 0:
            return None
        return self._pv_sum / self._v_sum


class RealizedVolatility:
    """Realized volatility of the mid price in basis points.

    Samples the mid on a fixed grid (default 1s), computes the stdev of log
    returns over the trailing window and scales it to the full window
    horizon:  vol_bps = stdev(log returns) * sqrt(n_samples_per_window) * 1e4.

    With a 60s window and 1s samples this is "1-minute realized vol".
    """

    def __init__(self, sample_interval_s: float = 1.0, window_s: float = 60.0):
        self.sample_interval_s = sample_interval_s
        self.window_s = window_s
        self._samples: Deque[Tuple[float, float]] = deque()  # (ts, mid)
        self._last_sample_ts: Optional[float] = None

    def update(self, mid: float, ts: float) -> None:
        if mid <= 0:
            return
        if self._last_sample_ts is not None and ts - self._last_sample_ts < self.sample_interval_s:
            return
        self._samples.append((ts, mid))
        self._last_sample_ts = ts
        cutoff = ts - self.window_s
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

    @property
    def n_samples(self) -> int:
        return len(self._samples)

    def value_bps(self) -> Optional[float]:
        """None until the window is at least half full — do not trade on a
        cold estimate."""
        min_samples = max(3, int(self.window_s / self.sample_interval_s / 2))
        if len(self._samples) < min_samples:
            return None
        rets = []
        prev = None
        for _, mid in self._samples:
            if prev is not None:
                rets.append(math.log(mid / prev))
            prev = mid
        n = len(rets)
        if n < 2:
            return None
        mean = sum(rets) / n
        var = sum((r - mean) ** 2 for r in rets) / (n - 1)
        per_sample = math.sqrt(var)
        samples_per_window = self.window_s / self.sample_interval_s
        return per_sample * math.sqrt(samples_per_window) * 1e4


@dataclass
class FilterVerdict:
    ok: bool
    reason: str = ""


class MarketState:
    """Aggregated market view consumed by the strategy every tick."""

    def __init__(
        self,
        tick_size: float,
        vwap_window_s: float,
        vol_sample_interval_s: float,
        vol_window_s: float,
        max_spread_ticks: float,
        vol_min_bps: float,
        vol_max_bps: float,
        stale_after_s: float = 5.0,
    ):
        self.tick_size = tick_size
        self.vwap = RollingVWAP(vwap_window_s)
        self.vol = RealizedVolatility(vol_sample_interval_s, vol_window_s)
        self.max_spread_ticks = max_spread_ticks
        self.vol_min_bps = vol_min_bps
        self.vol_max_bps = vol_max_bps
        self.stale_after_s = stale_after_s
        self.top: Optional[BookTop] = None

    def on_book(self, top: BookTop) -> None:
        self.top = top
        self.vol.update(top.mid, top.ts)

    def on_trade(self, trade: Trade) -> None:
        self.vwap.add_trade(trade)

    # -- derived values ----------------------------------------------------

    def fair_value(self, now: float) -> Optional[float]:
        """Rolling VWAP; falls back to mid only when no trades exist yet."""
        v = self.vwap.value(now)
        if v is not None:
            return v
        return self.top.mid if self.top else None

    def spread_ticks(self) -> Optional[float]:
        if self.top is None:
            return None
        return self.top.spread / self.tick_size

    # -- filters -----------------------------------------------------------

    def check_filters(self, now: float) -> FilterVerdict:
        """All conditions that must hold for the bot to quote."""
        if self.top is None:
            return FilterVerdict(False, "no order book yet")
        if now - self.top.ts > self.stale_after_s:
            return FilterVerdict(False, f"stale book ({now - self.top.ts:.1f}s old)")
        spread = self.spread_ticks()
        if spread is None or spread > self.max_spread_ticks:
            return FilterVerdict(False, f"spread {spread:.1f} ticks > max {self.max_spread_ticks}")
        vol = self.vol.value_bps()
        if vol is None:
            return FilterVerdict(False, f"vol warming up ({self.vol.n_samples} samples)")
        if vol < self.vol_min_bps:
            return FilterVerdict(False, f"vol {vol:.1f}bps below band [{self.vol_min_bps}, {self.vol_max_bps}]")
        if vol > self.vol_max_bps:
            return FilterVerdict(False, f"vol {vol:.1f}bps above band [{self.vol_min_bps}, {self.vol_max_bps}]")
        if self.fair_value(now) is None:
            return FilterVerdict(False, "no fair value (no trades in VWAP window)")
        return FilterVerdict(True)


def round_to_tick(price: float, tick: float, direction: str = "nearest") -> float:
    """Round a price to the exchange tick grid.

    direction: "down" (bid-safe), "up" (ask-safe) or "nearest".
    """
    steps = price / tick
    if direction == "down":
        steps = math.floor(steps + 1e-9)
    elif direction == "up":
        steps = math.ceil(steps - 1e-9)
    else:
        steps = round(steps)
    # Round to the tick's own precision to kill float dust (e.g. 0.01 grids).
    decimals = max(0, -int(math.floor(math.log10(tick) + 1e-9)))
    return round(steps * tick, decimals + 2)
