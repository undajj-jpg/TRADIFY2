"""Mean-reversion micro-scalping strategy and per-trade state machine.

State machine (single position at a time):

    IDLE -> ORDER_PLACED -> FILLED -> MANAGING -> CLOSED -> (IDLE)

* IDLE: if risk gates and market filters pass, place a post-only limit buy
  ``entry_offset_ticks`` below the rolling-VWAP fair value.
* ORDER_PLACED: cancel/replace when fair value drifts more than
  ``requote_threshold_ticks``; cancel on TTL, spread guard or filter failure.
* FILLED: immediately place the post-only TP sell at entry + target distance
  and arm the (bot-managed) stop at entry - stop_multiple * target distance.
* MANAGING: watch for TP fill, stop trigger, breakeven amendment
  (at >= breakeven_trigger_frac of target) and the volatility flatten rule.
* CLOSED: emit a TradeRecord, inform the risk manager, reset.

The strategy is synchronous and side-effect free except through the Broker
interface, so the identical code runs in paper and live mode.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from .broker import Broker
from .marketdata import MarketState, round_to_tick
from .risk import RiskManager
from .types import Fill, Order, Outcome, Side, TradeState

log = logging.getLogger("tradify.strategy")


@dataclass
class StrategyParams:
    tick_size: float
    entry_offset_ticks: int
    requote_threshold_ticks: float
    target_usd: float
    stop_multiple: float
    breakeven_trigger_frac: float
    breakeven_covers_fees: bool
    entry_order_ttl_s: float
    min_target_ticks: int
    taker_fee: float
    taker_slippage_ticks: int = 1
    # Exchange order constraints (from ccxt market metadata in live/paper):
    qty_step: float = 1e-6      # lot size step for the base asset
    min_qty: float = 0.0        # exchange minimum order amount
    min_notional: float = 1.0   # exchange minimum order cost (quote units)


@dataclass
class TradeRecord:
    """One closed round-trip; the unit the analytics operate on."""

    opened_ts: float
    closed_ts: float
    entry_price: float
    exit_price: float
    qty: float
    outcome: Outcome
    gross_pnl: float
    fees_paid: float
    net_pnl: float
    spread_at_entry_ticks: float
    dist_from_vwap_ticks: float
    time_in_trade_s: float
    breakeven_amended: bool
    vol_at_entry_bps: float = 0.0


@dataclass
class TradeCycle:
    state: TradeState = TradeState.IDLE
    entry_order: Optional[Order] = None
    tp_order: Optional[Order] = None
    stop_order: Optional[Order] = None
    quoted_fair_value: float = 0.0
    entry_price: float = 0.0
    entry_qty: float = 0.0
    entry_fees: float = 0.0
    exit_price: float = 0.0
    exit_qty: float = 0.0
    exit_fees: float = 0.0
    stop_price: float = 0.0
    target_distance: float = 0.0
    breakeven_amended: bool = False
    stop_fired: bool = False
    flatten_reason: str = ""
    opened_ts: float = 0.0
    spread_at_entry_ticks: float = 0.0
    dist_from_vwap_ticks: float = 0.0
    vol_at_entry_bps: float = 0.0


class Strategy:
    def __init__(
        self,
        params: StrategyParams,
        market: MarketState,
        broker: Broker,
        risk: RiskManager,
        on_trade_closed: Callable[[TradeRecord], None],
    ):
        self.p = params
        self.market = market
        self.broker = broker
        self.risk = risk
        self.on_trade_closed = on_trade_closed
        self.cycle = TradeCycle()
        self.paused_reason: str = ""

    # ------------------------------------------------------------------ tick

    def on_tick(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        for fill in self.broker.poll_fills():
            self._on_fill(fill, now)
        for rej in self.broker.poll_rejections():
            self._on_rejection(rej.client_id, rej.reason, now)

        state = self.cycle.state
        if state is TradeState.IDLE:
            self._tick_idle(now)
        elif state is TradeState.ORDER_PLACED:
            self._tick_order_placed(now)
        elif state is TradeState.FILLED:
            self._tick_filled(now)
        elif state is TradeState.MANAGING:
            self._tick_managing(now)
        elif state is TradeState.CLOSED:
            self.cycle = TradeCycle()  # back to IDLE

    # ------------------------------------------------------------------ IDLE

    def _tick_idle(self, now: float) -> None:
        ok, why = self.risk.can_open(now)
        if not ok:
            self._pause(why)
            return
        verdict = self.market.check_filters(now)
        if not verdict.ok:
            self._pause(verdict.reason)
            return
        self.paused_reason = ""

        fv = self.market.fair_value(now)
        top = self.market.top
        assert fv is not None and top is not None
        tick = self.p.tick_size

        entry_price = round_to_tick(fv - self.p.entry_offset_ticks * tick, tick, "down")
        if entry_price >= top.ask:  # would cross: post-only would be rejected
            entry_price = round_to_tick(top.ask - tick, tick, "down")
        if entry_price <= 0:
            return

        # Size to notional, then snap DOWN to the exchange lot-size grid and
        # verify the result still clears the venue's minimums.
        qty = self.risk.position_notional() / entry_price
        qty = math.floor(qty / self.p.qty_step + 1e-9) * self.p.qty_step
        qty = round(qty, 9)
        if qty < self.p.min_qty or qty * entry_price < self.p.min_notional:
            self._pause(
                f"qty {qty} below exchange minimums (min_qty={self.p.min_qty}, "
                f"min_notional={self.p.min_notional}) — raise position_notional_usd"
            )
            return
        target_distance = self.p.target_usd / qty
        if target_distance < self.p.min_target_ticks * tick:
            self._pause(
                f"target distance {target_distance:.2f} < {self.p.min_target_ticks} ticks — "
                "reduce position_notional_usd or raise target_usd"
            )
            return

        order = self.broker.place_limit_maker(Side.BUY, entry_price, qty, role="entry")
        if not order.is_active:
            return  # rejected (would cross) — retry next tick
        order.created_ts = now  # strategy clock, so TTL works in replay too
        c = self.cycle
        c.entry_order = order
        c.quoted_fair_value = fv
        c.target_distance = target_distance
        c.spread_at_entry_ticks = self.market.spread_ticks() or 0.0
        c.dist_from_vwap_ticks = (fv - entry_price) / tick
        c.vol_at_entry_bps = self.market.vol.value_bps() or 0.0
        c.state = TradeState.ORDER_PLACED

    # ---------------------------------------------------------- ORDER_PLACED

    def _tick_order_placed(self, now: float) -> None:
        c = self.cycle
        assert c.entry_order is not None
        if not c.entry_order.is_active:
            # Filled/rejected — handled via events; nothing to do here.
            if c.entry_order.status.value in ("canceled", "rejected") and c.entry_qty == 0:
                c.state = TradeState.IDLE
                c.entry_order = None
            return

        ok, why = self.risk.can_open(now)
        verdict = self.market.check_filters(now)
        if not ok or not verdict.ok:
            self._cancel_entry(why or verdict.reason)
            return
        if now - c.entry_order.created_ts > self.p.entry_order_ttl_s:
            self._cancel_entry(f"entry TTL {self.p.entry_order_ttl_s}s expired")
            return
        fv = self.market.fair_value(now)
        if fv is not None:
            drift_ticks = abs(fv - c.quoted_fair_value) / self.p.tick_size
            if drift_ticks > self.p.requote_threshold_ticks:
                self._cancel_entry(f"fair value drifted {drift_ticks:.1f} ticks — requote")

    def _cancel_entry(self, reason: str) -> None:
        c = self.cycle
        if c.entry_order is not None and c.entry_order.is_active:
            self.broker.cancel(c.entry_order)
        if c.entry_qty > 0:
            # Partial fill happened before the cancel: manage what we hold.
            log.info("entry canceled (%s) with partial fill %.6f — managing position", reason, c.entry_qty)
            c.state = TradeState.FILLED
        else:
            log.debug("entry canceled: %s", reason)
            c.state = TradeState.IDLE
            c.entry_order = None

    # ---------------------------------------------------------------- FILLED

    def _tick_filled(self, now: float) -> None:
        """Position on: place the maker TP and arm the stop."""
        c = self.cycle
        tick = self.p.tick_size
        tp_price = round_to_tick(c.entry_price + c.target_distance, tick, "up")
        top = self.market.top
        if top is not None and tp_price <= top.bid:
            tp_price = round_to_tick(top.bid + tick, tick, "up")
        tp = self.broker.place_limit_maker(Side.SELL, tp_price, c.entry_qty, role="tp")
        if not tp.is_active:
            return  # post-only rejected (book moved) — retry next tick
        c.tp_order = tp
        c.stop_price = round_to_tick(c.entry_price - self.p.stop_multiple * c.target_distance, tick, "down")
        c.state = TradeState.MANAGING
        log.info(
            "position open: %.6f @ %.2f | TP %.2f | stop %.2f",
            c.entry_qty, c.entry_price, tp_price, c.stop_price,
        )

    # -------------------------------------------------------------- MANAGING

    def _tick_managing(self, now: float) -> None:
        c = self.cycle
        top = self.market.top
        if top is None or c.stop_fired:
            return

        # Volatility flatten rule: outside the band -> cancel and flatten.
        vol = self.market.vol.value_bps()
        if vol is not None and not (self.market.vol_min_bps <= vol <= self.market.vol_max_bps):
            self.flatten(f"volatility {vol:.1f}bps outside band", now)
            return

        # Breakeven amendment at >= trigger fraction of the target.
        if not c.breakeven_amended:
            unrealized = (top.bid - c.entry_price) * c.entry_qty
            target_pnl = c.target_distance * c.entry_qty
            if unrealized >= self.p.breakeven_trigger_frac * target_pnl:
                c.stop_price = self._breakeven_price()
                c.breakeven_amended = True
                log.info("stop amended to breakeven %.2f", c.stop_price)

        # Stop trigger: bid trades at/through the stop -> taker market exit.
        if top.bid <= c.stop_price:
            self._fire_stop(now)

    def _breakeven_price(self) -> float:
        c = self.cycle
        tick = self.p.tick_size
        entry_be = round_to_tick(c.entry_price, tick, "up")
        if not self.p.breakeven_covers_fees:
            return entry_be
        # The stop exit is a taker order: cover its fee + expected slippage so
        # a "breakeven" scratch is actually ~$0 net, not -taker_fee*notional.
        # CAVEAT: the fee in price terms is taker_fee * entry (~5.5bps with
        # slippage), while the target distance may be smaller (e.g. $0.75 on
        # $2500 is 3bps). If the fee-covering price would sit at/above the TP,
        # fall back to the literal entry price — a cheap scratch beats an
        # unreachable stop.
        be = c.entry_price * (1 + self.p.taker_fee) + self.p.taker_slippage_ticks * tick
        be = round_to_tick(be, tick, "up")
        tp_price = c.tp_order.price if (c.tp_order and c.tp_order.price) else c.entry_price + c.target_distance
        if be >= tp_price - tick:
            return entry_be
        return be

    def _fire_stop(self, now: float) -> None:
        c = self.cycle
        c.stop_fired = True
        if c.tp_order is not None and c.tp_order.is_active:
            self.broker.cancel(c.tp_order)
        remaining = c.entry_qty - c.exit_qty
        if remaining > 0:
            c.stop_order = self.broker.place_market(Side.SELL, remaining, role="stop")
        log.info("stop fired at bid<=%.2f (%s)", c.stop_price, "breakeven" if c.breakeven_amended else "stop-loss")

    # ------------------------------------------------------------- flatten

    def flatten(self, reason: str, now: Optional[float] = None) -> None:
        """Cancel everything and market-out of any position (kill switch,
        volatility filter, shutdown)."""
        now = time.time() if now is None else now
        c = self.cycle
        log.warning("FLATTEN: %s (state=%s)", reason, c.state.value)
        if c.state is TradeState.ORDER_PLACED:
            self._cancel_entry(reason)
            if c.state is TradeState.FILLED:  # partial fill discovered
                c.flatten_reason = reason
                self._exit_market_now()
            return
        if c.state in (TradeState.FILLED, TradeState.MANAGING):
            c.flatten_reason = reason
            if c.tp_order is not None and c.tp_order.is_active:
                self.broker.cancel(c.tp_order)
            self._exit_market_now()

    def _exit_market_now(self) -> None:
        c = self.cycle
        c.stop_fired = True  # blocks further stop logic
        remaining = c.entry_qty - c.exit_qty
        if remaining > 0:
            c.stop_order = self.broker.place_market(Side.SELL, remaining, role="flatten")

    def shutdown(self, reason: str) -> None:
        """Kill switch: cancel all orders, flatten, leave nothing resting."""
        self.broker.cancel_all()
        self.flatten(reason)

    # --------------------------------------------------------------- events

    def _on_fill(self, fill: Fill, now: float) -> None:
        c = self.cycle
        if fill.role == "entry":
            new_total = c.entry_qty + fill.qty
            c.entry_price = (c.entry_price * c.entry_qty + fill.price * fill.qty) / new_total
            c.entry_qty = new_total
            c.entry_fees += fill.fee
            if c.opened_ts == 0.0:
                c.opened_ts = fill.ts
                self.risk.on_position_opened()
            if c.entry_order is not None and not c.entry_order.is_active:
                c.state = TradeState.FILLED
            elif c.entry_order is not None and c.entry_order.is_active:
                # Partial fill: cancel the remainder, manage what we hold.
                self.broker.cancel(c.entry_order)
                c.state = TradeState.FILLED
        elif fill.role in ("tp", "stop", "flatten"):
            new_total = c.exit_qty + fill.qty
            c.exit_price = (c.exit_price * c.exit_qty + fill.price * fill.qty) / new_total
            c.exit_qty = new_total
            c.exit_fees += fill.fee
            if c.exit_qty >= c.entry_qty - 1e-12:
                self._close_trade(fill.role, now)

    def _on_rejection(self, client_id: str, reason: str, now: float) -> None:
        c = self.cycle
        if c.entry_order is not None and c.entry_order.client_id == client_id:
            log.debug("entry rejected: %s", reason)
            c.state = TradeState.IDLE
            c.entry_order = None
        elif c.tp_order is not None and c.tp_order.client_id == client_id:
            log.warning("TP rejected (%s) — will retry placement", reason)
            c.tp_order = None
            c.state = TradeState.FILLED

    # ---------------------------------------------------------------- close

    def _close_trade(self, exit_role: str, now: float) -> None:
        c = self.cycle
        if exit_role == "tp":
            outcome = Outcome.TP
        elif exit_role == "flatten":
            outcome = Outcome.SCRATCH
        elif c.breakeven_amended:
            outcome = Outcome.BREAKEVEN
        else:
            outcome = Outcome.SL

        gross = (c.exit_price - c.entry_price) * c.exit_qty
        fees = c.entry_fees + c.exit_fees
        net = gross - fees
        record = TradeRecord(
            opened_ts=c.opened_ts,
            closed_ts=now,
            entry_price=c.entry_price,
            exit_price=c.exit_price,
            qty=c.exit_qty,
            outcome=outcome,
            gross_pnl=gross,
            fees_paid=fees,
            net_pnl=net,
            spread_at_entry_ticks=c.spread_at_entry_ticks,
            dist_from_vwap_ticks=c.dist_from_vwap_ticks,
            time_in_trade_s=now - c.opened_ts,
            breakeven_amended=c.breakeven_amended,
            vol_at_entry_bps=c.vol_at_entry_bps,
        )
        c.state = TradeState.CLOSED
        log.info("trade closed: %s net %.4f USD (gross %.4f, fees %.4f)", outcome.value, net, gross, fees)
        self.on_trade_closed(record)
        # Risk manager last: it may raise DailyLossShutdown, which must
        # propagate AFTER the trade record has been persisted.
        was_stop = outcome in (Outcome.SL,)
        self.risk.on_trade_closed(net, was_stop=was_stop, now=now)

    # ---------------------------------------------------------------- misc

    def _pause(self, reason: str) -> None:
        if reason != self.paused_reason:
            log.info("not quoting: %s", reason)
            self.paused_reason = reason

    @property
    def has_position(self) -> bool:
        return self.cycle.entry_qty > self.cycle.exit_qty
