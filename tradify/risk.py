"""Hard risk controls.

Everything in this module is deliberately NOT tunable at runtime:

* max 1 open position — enforced structurally (a single ``TradeCycle``) and
  double-checked here;
* daily loss limit — breaching it triggers a full shutdown and writes a halt
  sentinel file; restart requires manually deleting that file;
* cooldown after N consecutive stop-outs;
* no martingale — position sizing lives in one place and never scales with
  past losses; :meth:`RiskManager.position_notional` returns a constant.

Config values are clamped against the hard ceilings below; nothing read from
config.yaml can widen them.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

log = logging.getLogger("tradify.risk")

# --- hard ceilings/floors; config cannot exceed these ------------------------
HARD_MAX_DAILY_LOSS_USD = 250.0
HARD_MAX_CONSECUTIVE_STOPS = 5
HARD_MIN_COOLDOWN_MINUTES = 15.0
HARD_MAX_OPEN_POSITIONS = 1  # structural; also asserted at runtime

HALT_SENTINEL = ".HALT_DAILY_LOSS"


@dataclass(frozen=True)
class RiskLimits:
    """Frozen at startup; constructed only via :func:`build_limits`."""

    max_daily_loss_usd: float
    consecutive_stops_pause: int
    cooldown_s: float


def build_limits(
    max_daily_loss_usd: float,
    consecutive_stops_pause: int,
    cooldown_minutes: float,
) -> RiskLimits:
    """Clamp config-provided values against the hard-coded limits."""
    clamped_loss = min(float(max_daily_loss_usd), HARD_MAX_DAILY_LOSS_USD)
    clamped_stops = max(1, min(int(consecutive_stops_pause), HARD_MAX_CONSECUTIVE_STOPS))
    clamped_cooldown = max(float(cooldown_minutes), HARD_MIN_COOLDOWN_MINUTES) * 60.0
    if clamped_loss != max_daily_loss_usd:
        log.warning("max_daily_loss_usd clamped from %s to %s", max_daily_loss_usd, clamped_loss)
    if clamped_stops != consecutive_stops_pause:
        log.warning("consecutive_stops_pause clamped from %s to %s", consecutive_stops_pause, clamped_stops)
    if clamped_cooldown != cooldown_minutes * 60.0:
        log.warning("cooldown clamped from %smin to %smin", cooldown_minutes, clamped_cooldown / 60.0)
    return RiskLimits(
        max_daily_loss_usd=clamped_loss,
        consecutive_stops_pause=clamped_stops,
        cooldown_s=clamped_cooldown,
    )


class DailyLossShutdown(Exception):
    """Raised when the daily loss limit is breached. Terminates the bot."""


class RiskManager:
    """Tracks realized PnL and gates whether new quotes may be placed.

    The position size it hands out is a constant — there is intentionally no
    code path anywhere that scales size up after a loss.
    """

    def __init__(self, limits: RiskLimits, position_notional_usd: float, halt_dir: str | Path = "."):
        self.limits = limits
        self._notional = float(position_notional_usd)  # constant, by design
        self._halt_path = Path(halt_dir) / HALT_SENTINEL
        self.daily_pnl = 0.0
        self.consecutive_stops = 0
        self.cooldown_until: float = 0.0
        self.open_positions = 0
        self._day: Optional[str] = None
        self.halted = False

    # -- sizing ------------------------------------------------------------

    def position_notional(self) -> float:
        """Constant notional. No martingale: never depends on PnL history."""
        return self._notional

    # -- startup rehydration -------------------------------------------------

    def seed_daily_state(self, day: str, realized_pnl: float, recent_outcomes: Optional[list] = None) -> None:
        """Restore today's realized PnL and stop-streak from the trade log.

        Without this, a crash + restart would silently reset the daily loss
        counter — a bot at -$24 of a -$25 limit could lose another full limit.
        Raises DailyLossShutdown immediately if the day's PnL already breaches.
        """
        self._day = day
        self.daily_pnl = float(realized_pnl)
        streak = 0
        for outcome in recent_outcomes or []:  # most-recent-first
            if outcome == "sl":
                streak += 1
            else:
                break
        self.consecutive_stops = streak
        if streak >= self.limits.consecutive_stops_pause:
            # Conservative: we don't know when the last stop hit, so serve a
            # full cooldown from now.
            self.cooldown_until = time.time() + self.limits.cooldown_s
            log.warning("rehydrated %d-stop streak — cooling down %.0f min", streak, self.limits.cooldown_s / 60)
        if self.daily_pnl:
            log.info("rehydrated daily PnL for %s: %+.2f USD (stop streak %d)", day, self.daily_pnl, streak)
        if self.daily_pnl <= -self.limits.max_daily_loss_usd:
            self._trip_daily_halt(day)

    def _trip_daily_halt(self, day: str) -> None:
        self.halted = True
        self._halt_path.write_text(
            f"Daily loss limit breached: {self.daily_pnl:.2f} USD on {day}.\n"
            "Delete this file to allow the bot to start again.\n"
        )
        log.critical(
            "DAILY LOSS LIMIT BREACHED (%.2f <= -%.2f) — full shutdown. "
            "Restart requires deleting %s",
            self.daily_pnl,
            self.limits.max_daily_loss_usd,
            self._halt_path,
        )
        raise DailyLossShutdown(f"daily pnl {self.daily_pnl:.2f} USD")

    # -- gating ------------------------------------------------------------

    def halt_sentinel_present(self) -> bool:
        return self._halt_path.exists()

    def can_open(self, now: Optional[float] = None) -> tuple[bool, str]:
        now = time.time() if now is None else now
        if self.halted or self.halt_sentinel_present():
            return False, f"HALTED (daily loss limit; delete {self._halt_path} to re-arm)"
        if self.open_positions >= HARD_MAX_OPEN_POSITIONS:
            return False, "max open positions reached"
        if now < self.cooldown_until:
            return False, f"cooldown for {self.cooldown_until - now:.0f}s more after {self.consecutive_stops} consecutive stops"
        return True, ""

    # -- event hooks -------------------------------------------------------

    def on_position_opened(self) -> None:
        self.open_positions += 1
        if self.open_positions > HARD_MAX_OPEN_POSITIONS:
            # Structurally unreachable; if it happens something is badly wrong.
            raise AssertionError("more than one open position — invariant violated")

    def on_trade_closed(self, net_pnl: float, was_stop: bool, now: Optional[float] = None, day: Optional[str] = None) -> None:
        """Record a closed round-trip. Raises DailyLossShutdown on breach."""
        now = time.time() if now is None else now
        day = day or time.strftime("%Y-%m-%d", time.gmtime(now))
        if self._day != day:
            self._day = day
            self.daily_pnl = 0.0
        self.open_positions = max(0, self.open_positions - 1)
        self.daily_pnl += net_pnl

        if was_stop and net_pnl < 0:
            self.consecutive_stops += 1
            if self.consecutive_stops >= self.limits.consecutive_stops_pause:
                self.cooldown_until = now + self.limits.cooldown_s
                log.warning(
                    "%d consecutive stop-outs — pausing quoting for %.0f minutes",
                    self.consecutive_stops,
                    self.limits.cooldown_s / 60.0,
                )
        else:
            self.consecutive_stops = 0

        if self.daily_pnl <= -self.limits.max_daily_loss_usd:
            self._trip_daily_halt(day)
