"""Hard risk controls: clamps, daily-loss shutdown, cooldown, no martingale."""

import pytest

from tradify.risk import (
    HARD_MAX_CONSECUTIVE_STOPS,
    HARD_MAX_DAILY_LOSS_USD,
    HALT_SENTINEL,
    DailyLossShutdown,
    RiskManager,
    build_limits,
)


class TestClamps:
    def test_config_cannot_exceed_hard_ceilings(self):
        limits = build_limits(
            max_daily_loss_usd=1_000_000.0,
            consecutive_stops_pause=99,
            cooldown_minutes=0.001,
        )
        assert limits.max_daily_loss_usd == HARD_MAX_DAILY_LOSS_USD
        assert limits.consecutive_stops_pause == HARD_MAX_CONSECUTIVE_STOPS
        assert limits.cooldown_s == 15 * 60  # floor

    def test_sane_config_passes_through(self):
        limits = build_limits(25.0, 3, 20.0)
        assert limits.max_daily_loss_usd == 25.0
        assert limits.consecutive_stops_pause == 3
        assert limits.cooldown_s == 20 * 60


class TestDailyLoss:
    def test_breach_halts_and_writes_sentinel(self, tmp_path):
        rm = RiskManager(build_limits(25.0, 3, 15.0), 1000.0, halt_dir=tmp_path)
        rm.on_position_opened()
        rm.on_trade_closed(-20.0, was_stop=True, now=0.0, day="2026-08-02")
        assert not rm.halted  # -20 of -25: still trading
        rm.on_position_opened()
        with pytest.raises(DailyLossShutdown):
            rm.on_trade_closed(-6.0, was_stop=True, now=1.0, day="2026-08-02")
        assert (tmp_path / HALT_SENTINEL).exists()
        ok, why = rm.can_open(2.0)
        assert not ok and "HALTED" in why

    def test_sentinel_blocks_fresh_instance(self, tmp_path):
        (tmp_path / HALT_SENTINEL).write_text("halted")
        rm = RiskManager(build_limits(25.0, 3, 15.0), 1000.0, halt_dir=tmp_path)
        ok, why = rm.can_open(0.0)
        assert not ok and "HALTED" in why

    def test_day_rollover_resets_pnl(self, tmp_path):
        rm = RiskManager(build_limits(25.0, 3, 15.0), 1000.0, halt_dir=tmp_path)
        rm.on_position_opened()
        rm.on_trade_closed(-20.0, was_stop=False, now=0.0, day="2026-08-01")
        rm.on_position_opened()
        rm.on_trade_closed(-20.0, was_stop=False, now=1.0, day="2026-08-02")
        assert rm.daily_pnl == -20.0  # not -40: new day


class TestCooldown:
    def test_win_resets_consecutive_stops(self, tmp_path):
        rm = RiskManager(build_limits(100.0, 3, 15.0), 1000.0, halt_dir=tmp_path)
        for _ in range(2):
            rm.on_position_opened()
            rm.on_trade_closed(-1.0, was_stop=True, now=0.0, day="d")
        assert rm.consecutive_stops == 2
        rm.on_position_opened()
        rm.on_trade_closed(2.0, was_stop=False, now=0.0, day="d")
        assert rm.consecutive_stops == 0

    def test_third_stop_pauses_15_minutes(self, tmp_path):
        rm = RiskManager(build_limits(100.0, 3, 15.0), 1000.0, halt_dir=tmp_path)
        for i in range(3):
            rm.on_position_opened()
            rm.on_trade_closed(-1.0, was_stop=True, now=float(i), day="d")
        ok, why = rm.can_open(3.0)
        assert not ok and "cooldown" in why
        assert rm.cooldown_until == pytest.approx(2.0 + 15 * 60)
        ok, _ = rm.can_open(2.0 + 15 * 60 + 1)
        assert ok


class TestNoMartingale:
    def test_position_size_constant_after_losses(self, tmp_path):
        rm = RiskManager(build_limits(200.0, 5, 15.0), 1234.0, halt_dir=tmp_path)
        before = rm.position_notional()
        for i in range(4):
            rm.on_position_opened()
            rm.on_trade_closed(-5.0, was_stop=True, now=float(i), day="d")
        assert rm.position_notional() == before == 1234.0

    def test_double_open_raises(self, tmp_path):
        rm = RiskManager(build_limits(200.0, 5, 15.0), 1000.0, halt_dir=tmp_path)
        rm.on_position_opened()
        with pytest.raises(AssertionError):
            rm.on_position_opened()
