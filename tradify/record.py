"""Record the live market feed to a tape file for later replay.

    python -m tradify.record --out data/tape-20260802.jsonl.gz --duration 3600

Tape format: one JSON object per line —
  {"k":"b","t":<ts>,"bid":..,"ask":..,"bs":..,"asz":..}   (book top)
  {"k":"t","t":<ts>,"p":..,"v":..}                        (trade print)

Gzip is used automatically when the path ends in .gz.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import sys
import time
from pathlib import Path

from .config import load_config
from .feed import FeedDown, LiveFeed
from .types import BookTop, Trade


async def record(config_path: str, out_path: str, duration_s: float | None) -> int:
    cfg = load_config(config_path)
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    opener = gzip.open if path.suffix == ".gz" else open

    feed = LiveFeed(
        cfg.exchange.symbol,
        use_websocket=cfg.exchange.use_websocket,
        rest_poll_interval_s=cfg.exchange.rest_poll_interval_s,
    )
    await feed.start()
    deadline = time.time() + duration_s if duration_s else None
    n_book = n_trade = 0
    print(f"recording {cfg.exchange.symbol} -> {path} " + (f"for {duration_s:.0f}s" if duration_s else "(Ctrl-C to stop)"))
    try:
        with opener(path, "at") as f:
            while deadline is None or time.time() < deadline:
                try:
                    event = await asyncio.wait_for(feed.queue.get(), timeout=5.0)
                except asyncio.TimeoutError:
                    continue
                if isinstance(event, FeedDown):
                    print(f"feed down: {event.reason} — stopping", file=sys.stderr)
                    break
                if isinstance(event, BookTop):
                    f.write(json.dumps({"k": "b", "t": event.ts, "bid": event.bid, "ask": event.ask,
                                        "bs": event.bid_size, "asz": event.ask_size}) + "\n")
                    n_book += 1
                elif isinstance(event, Trade):
                    f.write(json.dumps({"k": "t", "t": event.ts, "p": event.price, "v": event.amount}) + "\n")
                    n_trade += 1
                if (n_book + n_trade) % 5000 == 0:
                    print(f"  {n_book} book updates, {n_trade} trades", end="\r")
    except KeyboardInterrupt:
        pass
    finally:
        await feed.stop()
    print(f"\ntape written: {path} ({n_book} book updates, {n_trade} trades)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TRADIFY2 feed recorder")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--out", required=True, help="tape path (.jsonl or .jsonl.gz)")
    parser.add_argument("--duration", type=float, default=None, help="seconds to record (default: until Ctrl-C)")
    args = parser.parse_args(argv)
    return asyncio.run(record(args.config, args.out, args.duration))


if __name__ == "__main__":
    sys.exit(main())
