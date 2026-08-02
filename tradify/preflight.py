"""Preflight check: verifies the environment before any trading session.

    python -m tradify.preflight [--config config.yaml]

* connects to MEXC and verifies API access to BTC/USDT spot
* fetches the REAL account fee rates (aborts the check if maker > 0)
* measures the current spread and 1-minute realized volatility
* prints whether current conditions pass the strategy's filters
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from .config import load_config, api_credentials
from .marketdata import RealizedVolatility
from .mexc import MexcConnector, assert_maker_fee_zero
from .broker import BrokerError

OK = "PASS"
BAD = "FAIL"
WARN = "WARN"


def line(status: str, label: str, detail: str) -> None:
    print(f"  [{status}] {label:<28} {detail}")


async def preflight(config_path: str, vol_seconds: float) -> int:
    cfg = load_config(config_path)
    failures = 0
    print(f"TRADIFY2 preflight — {cfg.exchange.symbol} on MEXC spot")
    print("-" * 64)

    key, secret = api_credentials()
    if key and secret:
        line(OK, "API credentials", "MEXC_API_KEY / MEXC_API_SECRET found in env")
    else:
        line(WARN, "API credentials", "not set — fee rates will use market defaults; live mode unavailable")

    conn = MexcConnector(key, secret, cfg.exchange.symbol)
    try:
        try:
            await conn.load()
            market = conn.market or {}
            active = market.get("active", True)
            if active is False:
                line(BAD, "market access", f"{cfg.exchange.symbol} is not active for trading")
                failures += 1
            else:
                line(OK, "market access", f"{cfg.exchange.symbol} spot market loaded (tick size {conn.tick_size})")
        except Exception as exc:  # noqa: BLE001
            line(BAD, "market access", f"cannot load {cfg.exchange.symbol}: {exc}")
            return 1

        # --- fees ---------------------------------------------------------
        fees = await conn.fetch_fee_rates()
        detail = f"maker={fees.maker * 100:.4f}% taker={fees.taker * 100:.4f}% (source={fees.source})"
        try:
            assert_maker_fee_zero(fees)
            line(OK, "maker fee is 0%", detail)
        except BrokerError:
            line(BAD, "maker fee is 0%", detail + " — STRATEGY NOT VIABLE")
            failures += 1
        if fees.source != "api":
            line(WARN, "fee source", "account fee endpoint unavailable; using market defaults — verify manually before live")
        if fees.taker > cfg.exchange.expected_taker_fee * 1.5:
            line(WARN, "taker fee", f"{fees.taker * 100:.4f}% exceeds configured expectation {cfg.exchange.expected_taker_fee * 100:.4f}%")

        # --- spread -------------------------------------------------------
        ob = await conn.client.fetch_order_book(cfg.exchange.symbol, 5)
        bid, ask = float(ob["bids"][0][0]), float(ob["asks"][0][0])
        tick = cfg.exchange.tick_size or conn.tick_size
        spread_ticks = (ask - bid) / tick
        detail = f"bid={bid} ask={ask} spread={ask - bid:.2f} ({spread_ticks:.1f} ticks, max {cfg.strategy.max_spread_ticks})"
        if spread_ticks <= cfg.strategy.max_spread_ticks:
            line(OK, "spread filter", detail)
        else:
            line(BAD, "spread filter", detail + " — bot would pause quoting right now")
            failures += 1

        # --- volatility ---------------------------------------------------
        print(f"  ...sampling mid price for {vol_seconds:.0f}s to measure 1-min realized vol...")
        vol = RealizedVolatility(cfg.volatility.sample_interval_s, cfg.volatility.window_s)
        deadline = time.time() + vol_seconds
        while time.time() < deadline:
            ob = await conn.client.fetch_order_book(cfg.exchange.symbol, 5)
            mid = (float(ob["bids"][0][0]) + float(ob["asks"][0][0])) / 2
            vol.update(mid, time.time())
            await asyncio.sleep(cfg.volatility.sample_interval_s)
        vol_bps = vol.value_bps()
        band = f"band [{cfg.volatility.min_bps}, {cfg.volatility.max_bps}] bps"
        if vol_bps is None:
            line(WARN, "volatility filter", f"not enough samples in {vol_seconds:.0f}s window — extend with --vol-seconds")
        elif cfg.volatility.min_bps <= vol_bps <= cfg.volatility.max_bps:
            line(OK, "volatility filter", f"{vol_bps:.1f} bps inside {band}")
        else:
            line(BAD, "volatility filter", f"{vol_bps:.1f} bps OUTSIDE {band} — bot would not quote right now")
            failures += 1

        # --- economics sanity check ---------------------------------------
        qty = cfg.sizing.position_notional_usd / ((bid + ask) / 2)
        target_dist = cfg.strategy.target_usd / qty
        target_ticks = target_dist / tick
        stop_cost = cfg.sizing.position_notional_usd * fees.taker
        detail = (
            f"target {cfg.strategy.target_usd:.2f} USD = {target_ticks:.1f} ticks at "
            f"{cfg.sizing.position_notional_usd:.0f} USD notional; a stop-out costs "
            f"~{stop_cost:.2f} USD in taker fees on top of the price loss"
        )
        if target_ticks >= cfg.sizing.min_target_ticks:
            line(OK, "trade economics", detail)
        else:
            line(BAD, "trade economics", detail + f" — below min_target_ticks={cfg.sizing.min_target_ticks}")
            failures += 1
    finally:
        await conn.close()

    print("-" * 64)
    if failures == 0:
        print("PREFLIGHT PASSED — current conditions pass the strategy's filters.")
    else:
        print(f"PREFLIGHT FAILED — {failures} check(s) failed. Do not trade until resolved.")
    return 0 if failures == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TRADIFY2 preflight check")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument(
        "--vol-seconds", type=float, default=65.0,
        help="how long to sample the mid price for the volatility measurement (default 65s)",
    )
    args = parser.parse_args(argv)
    return asyncio.run(preflight(args.config, args.vol_seconds))


if __name__ == "__main__":
    sys.exit(main())
