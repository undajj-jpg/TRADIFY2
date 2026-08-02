"""Bot entrypoint.

Paper trading is the DEFAULT. Live trading requires BOTH:
  1. the --live flag, and
  2. the environment variable TRADIFY_LIVE_CONFIRM=YES

Anything less runs in paper mode. There is no config option to enable live.

    python -m tradify.run                 # paper mode (default)
    python -m tradify.run --live          # refused unless TRADIFY_LIVE_CONFIRM=YES
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import os
import sys
from pathlib import Path

from .config import load_config
from .engine import Engine

LIVE_CONFIRM_ENV = "TRADIFY_LIVE_CONFIRM"
LIVE_CONFIRM_VALUE = "YES"


def setup_logging(log_dir: str, verbose: bool) -> None:
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    fmt = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        # Rotate at 10 MB, keep 5 files — a HFT loop can log a lot.
        logging.handlers.RotatingFileHandler(
            Path(log_dir) / "tradify.log", maxBytes=10 * 1024 * 1024, backupCount=5
        ),
    ]
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=fmt,
        handlers=handlers,
    )
    logging.getLogger("ccxt").setLevel(logging.WARNING)


def resolve_mode(live_flag: bool) -> bool:
    """Returns True for live mode ONLY when flag + confirmation env agree."""
    if not live_flag:
        return False
    confirm = os.environ.get(LIVE_CONFIRM_ENV, "")
    if confirm != LIVE_CONFIRM_VALUE:
        print(
            f"REFUSING to start live trading: --live was passed but the environment\n"
            f"variable {LIVE_CONFIRM_ENV} is not set to {LIVE_CONFIRM_VALUE!r} (got {confirm!r}).\n"
            f"This double-opt-in is intentional. Run paper mode instead, or set:\n"
            f"    export {LIVE_CONFIRM_ENV}={LIVE_CONFIRM_VALUE}",
            file=sys.stderr,
        )
        sys.exit(2)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TRADIFY2 BTC micro-scalping bot (MEXC spot)")
    parser.add_argument("--config", default="config.yaml", help="path to config.yaml")
    parser.add_argument(
        "--live",
        action="store_true",
        help=f"enable LIVE trading (also requires {LIVE_CONFIRM_ENV}={LIVE_CONFIRM_VALUE})",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    live = resolve_mode(args.live)
    setup_logging(cfg.storage.log_dir, args.verbose)
    log = logging.getLogger("tradify.run")

    mode = "LIVE" if live else "PAPER"
    log.info("starting in %s mode (symbol=%s, notional=%.0f USD, target=%.2f USD)",
             mode, cfg.exchange.symbol, cfg.sizing.position_notional_usd, cfg.strategy.target_usd)
    if not live:
        log.info("paper mode: maker fills are simulated against the live book "
                 "(fill only when price trades THROUGH the limit)")

    engine = Engine(cfg, live=live)

    async def _run() -> None:
        await engine.setup()
        await engine.run()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        log.info("interrupted — engine has flattened and halted")
    return 0


if __name__ == "__main__":
    sys.exit(main())
