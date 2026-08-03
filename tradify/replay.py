"""Replay a recorded tape through the strategy at full speed.

    python -m tradify.replay --tape data/tape-20260802.jsonl.gz
    python -m tradify.replay --tape tape.jsonl --config experiments/wider-stop.yaml

The replay is event-time driven: the strategy's clock is the tape's
timestamps, so a multi-hour tape runs in seconds and results are identical
run-to-run. Trades land in a separate DB (mode="replay", default
data/replay.db, wiped per run unless --append) and the standard analytics
report prints at the end — so parameter variants can be compared on the
same tape instead of burning days of live paper trading per config change.
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import tempfile
from pathlib import Path

from .config import load_config
from .engine import LoggingBroker
from .marketdata import MarketState
from .paper import PaperBroker
from .risk import DailyLossShutdown, RiskManager, build_limits
from .analytics import format_report
from .storage import TradeStore
from .strategy import Strategy, StrategyParams
from .types import BookTop, Trade


def iter_tape(path: Path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as f:
        for line in f:
            line = line.strip()
            if line:
                yield json.loads(line)


def replay(config_path: str, tape_path: str, db_path: str, append: bool) -> int:
    cfg = load_config(config_path)
    tape = Path(tape_path)
    if not tape.exists():
        print(f"tape not found: {tape}", file=sys.stderr)
        return 1
    db = Path(db_path)
    if db.exists() and not append:
        db.unlink()

    tick = cfg.exchange.tick_size or 0.01
    store = TradeStore(db, mode="replay")
    market = MarketState(
        tick_size=tick,
        vwap_window_s=cfg.strategy.vwap_window_s,
        vol_sample_interval_s=cfg.volatility.sample_interval_s,
        vol_window_s=cfg.volatility.window_s,
        max_spread_ticks=cfg.strategy.max_spread_ticks,
        vol_min_bps=cfg.volatility.min_bps,
        vol_max_bps=cfg.volatility.max_bps,
    )
    broker = PaperBroker(
        tick_size=tick,
        maker_fee=0.0,
        taker_fee=cfg.exchange.expected_taker_fee,
        taker_slippage_ticks=cfg.paper.taker_slippage_ticks,
        require_trade_through=cfg.paper.require_trade_through,
    )
    limits = build_limits(cfg.risk.max_daily_loss_usd, cfg.risk.consecutive_stops_pause, cfg.risk.cooldown_minutes)
    # Halt sentinel goes to a temp dir: a replay must never trip (or trip on)
    # the real bot's daily-loss halt file.
    risk = RiskManager(limits, cfg.sizing.position_notional_usd, halt_dir=tempfile.mkdtemp(prefix="tradify-replay-"))
    params = StrategyParams(
        tick_size=tick,
        entry_offset_ticks=cfg.strategy.entry_offset_ticks,
        requote_threshold_ticks=cfg.strategy.requote_threshold_ticks,
        target_usd=cfg.strategy.target_usd,
        stop_multiple=cfg.strategy.stop_multiple,
        breakeven_trigger_frac=cfg.strategy.breakeven_trigger_frac,
        breakeven_covers_fees=cfg.strategy.breakeven_covers_fees,
        entry_order_ttl_s=cfg.strategy.entry_order_ttl_s,
        min_target_ticks=cfg.sizing.min_target_ticks,
        taker_fee=cfg.exchange.expected_taker_fee,
        taker_slippage_ticks=cfg.paper.taker_slippage_ticks,
        direction=cfg.strategy.direction,
    )
    strategy = Strategy(params, market, LoggingBroker(broker, store), risk, on_trade_closed=store.log_trade)

    n_events = 0
    last_ts = 0.0
    halted = ""
    try:
        for ev in iter_tape(tape):
            ts = float(ev["t"])
            last_ts = max(last_ts, ts)
            if ev["k"] == "b":
                top = BookTop(bid=float(ev["bid"]), ask=float(ev["ask"]),
                              bid_size=float(ev.get("bs", 0)), ask_size=float(ev.get("asz", 0)), ts=ts)
                market.on_book(top)
                broker.on_book(top)
            elif ev["k"] == "t":
                trade = Trade(price=float(ev["p"]), amount=float(ev["v"]), ts=ts)
                market.on_trade(trade)
                broker.on_trade(trade)
            strategy.on_tick(ts)
            n_events += 1
            if n_events % 100000 == 0:
                print(f"  {n_events} events replayed…", end="\r")
    except DailyLossShutdown as exc:
        halted = f"daily loss limit tripped during replay: {exc}"

    # End of tape: flatten anything still open so the last trade is recorded.
    if strategy.has_position:
        strategy.flatten("end of tape", last_ts)
        strategy.on_tick(last_ts + 1)
    store.close()

    print(f"\nreplayed {n_events} events from {tape}")
    if halted:
        print(f"NOTE: {halted}")
    print(format_report(db, last_n=1000, mode="replay"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TRADIFY2 tape replay")
    parser.add_argument("--tape", required=True)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--db", default="data/replay.db")
    parser.add_argument("--append", action="store_true", help="keep existing replay DB instead of wiping it")
    args = parser.parse_args(argv)
    return replay(args.config, args.tape, args.db, args.append)


if __name__ == "__main__":
    sys.exit(main())
