"""Print the daily summary + expectancy report from the SQLite trade log.

    python -m tradify.report [--config config.yaml] [--day YYYY-MM-DD]
                             [--last-n 1000] [--mode paper|live]
"""

from __future__ import annotations

import argparse
import sys

from .analytics import format_report
from .config import load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TRADIFY2 analytics report")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--db", default=None, help="override the SQLite db path")
    parser.add_argument("--day", default=None, help="UTC day YYYY-MM-DD (default: latest with trades)")
    parser.add_argument("--last-n", type=int, default=1000, help="sample size for the expectancy verdict")
    parser.add_argument("--mode", choices=["paper", "live"], default=None, help="filter by trading mode")
    args = parser.parse_args(argv)

    db_path = args.db or load_config(args.config).storage.db_path
    print(format_report(db_path, day=args.day, last_n=args.last_n, mode=args.mode))
    return 0


if __name__ == "__main__":
    sys.exit(main())
