import math

import pytest

from tradify.marketdata import MarketState, RealizedVolatility, RollingVWAP, round_to_tick
from tradify.types import BookTop, Trade


def T(price, amount, ts):
    return Trade(price=price, amount=amount, ts=ts)


class TestRollingVWAP:
    def test_basic_weighting(self):
        v = RollingVWAP(45.0)
        v.add_trade(T(100.0, 1.0, 0.0))
        v.add_trade(T(200.0, 3.0, 1.0))
        assert v.value(1.0) == (100 * 1 + 200 * 3) / 4

    def test_window_eviction(self):
        v = RollingVWAP(45.0)
        v.add_trade(T(100.0, 1.0, 0.0))
        v.add_trade(T(200.0, 1.0, 40.0))
        assert v.value(50.0) == 200.0  # first trade evicted at t=50
        assert v.value(90.0) is None  # everything evicted

    def test_empty(self):
        assert RollingVWAP(45.0).value(0.0) is None


class TestRealizedVolatility:
    def test_warmup_returns_none(self):
        rv = RealizedVolatility(1.0, 60.0)
        for i in range(5):
            rv.update(100.0, float(i))
        assert rv.value_bps() is None  # < half window

    def test_constant_price_zero_vol(self):
        rv = RealizedVolatility(1.0, 10.0)
        for i in range(11):
            rv.update(100.0, float(i))
        assert rv.value_bps() == 0.0

    def test_oscillating_price_scales_to_window(self):
        rv = RealizedVolatility(1.0, 10.0)
        prices = [100.0 * (1.001 if i % 2 else 1.0) for i in range(11)]
        for i, p in enumerate(prices):
            rv.update(p, float(i))
        vol = rv.value_bps()
        # per-sample stdev of +-10bps log returns, scaled by sqrt(10)
        per_sample = 10.0  # ~bps
        assert vol == pytest.approx(per_sample * math.sqrt(10), rel=0.1)

    def test_subinterval_samples_ignored(self):
        rv = RealizedVolatility(1.0, 10.0)
        rv.update(100.0, 0.0)
        rv.update(999.0, 0.5)  # inside the sample interval -> dropped
        assert rv.n_samples == 1


class TestRoundToTick:
    def test_directions(self):
        assert round_to_tick(100.4, 1.0, "down") == 100.0
        assert round_to_tick(100.4, 1.0, "up") == 101.0
        assert round_to_tick(100.4, 1.0) == 100.0
        assert round_to_tick(99.999, 0.01, "down") == 99.99  # float dust safe
        assert round_to_tick(100.001, 0.01, "up") == 100.01

    def test_exact_multiples_unchanged(self):
        assert round_to_tick(100.0, 0.01, "up") == 100.0
        assert round_to_tick(100.0, 0.01, "down") == 100.0


class TestFilters:
    def _ms(self, **kw):
        args = dict(
            tick_size=1.0, vwap_window_s=45.0, vol_sample_interval_s=1.0,
            vol_window_s=10.0, max_spread_ticks=3.0, vol_min_bps=1.0, vol_max_bps=50.0,
        )
        args.update(kw)
        return MarketState(**args)

    def test_no_book_blocks(self):
        ms = self._ms()
        assert not ms.check_filters(0.0).ok

    def test_wide_spread_blocks(self):
        ms = self._ms()
        ms.on_book(BookTop(100.0, 104.0, 1, 1, 10.0))
        v = ms.check_filters(10.0)
        assert not v.ok and "spread" in v.reason

    def test_vol_band_blocks(self):
        ms = self._ms()
        ms.on_book(BookTop(100.0, 101.0, 1, 1, 10.0))
        ms.on_trade(Trade(100.5, 1.0, 10.0))
        ms.vol.value_bps = lambda: 100.0  # above band
        assert "above band" in ms.check_filters(10.0).reason
        ms.vol.value_bps = lambda: 0.5  # below band
        assert "below band" in ms.check_filters(10.0).reason
        ms.vol.value_bps = lambda: 10.0
        assert ms.check_filters(10.0).ok

    def test_stale_book_blocks(self):
        ms = self._ms()
        ms.on_book(BookTop(100.0, 101.0, 1, 1, 10.0))
        ms.vol.value_bps = lambda: 10.0
        ms.on_trade(Trade(100.5, 1.0, 10.0))
        assert ms.check_filters(10.1).ok
        assert "stale" in ms.check_filters(20.0).reason
