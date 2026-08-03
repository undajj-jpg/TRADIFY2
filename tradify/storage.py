"""SQLite persistence for orders, fills and closed trades."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Optional

from .strategy import TradeRecord
from .types import Fill, Order

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    client_id TEXT NOT NULL,
    exchange_id TEXT,
    side TEXT NOT NULL,
    type TEXT NOT NULL,
    role TEXT NOT NULL,
    price REAL,
    qty REAL NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    mode TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    client_id TEXT NOT NULL,
    side TEXT NOT NULL,
    role TEXT NOT NULL,
    price REAL NOT NULL,
    qty REAL NOT NULL,
    fee REAL NOT NULL,
    fee_rate REAL NOT NULL,
    liquidity TEXT NOT NULL,
    mode TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opened_ts REAL NOT NULL,
    closed_ts REAL NOT NULL,
    day TEXT NOT NULL,
    entry_price REAL NOT NULL,
    exit_price REAL NOT NULL,
    qty REAL NOT NULL,
    outcome TEXT NOT NULL,          -- tp | sl | breakeven | scratch
    gross_pnl REAL NOT NULL,
    fees_paid REAL NOT NULL,
    net_pnl REAL NOT NULL,          -- gross - all fees (incl. taker on stops)
    spread_at_entry_ticks REAL NOT NULL,
    dist_from_vwap_ticks REAL NOT NULL,
    time_in_trade_s REAL NOT NULL,
    breakeven_amended INTEGER NOT NULL,
    vol_at_entry_bps REAL NOT NULL DEFAULT 0,
    direction TEXT NOT NULL DEFAULT 'long',
    mode TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trades_closed ON trades (closed_ts);
CREATE INDEX IF NOT EXISTS idx_trades_day ON trades (day);
"""


class TradeStore:
    def __init__(self, db_path: str | Path, mode: str = "paper"):
        path = Path(db_path)
        if path.parent and str(path.parent) not in (".", ""):
            path.parent.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self.conn = sqlite3.connect(str(path))
        self.conn.executescript(SCHEMA)
        # Migrations for DBs created before these columns existed.
        for ddl in (
            "ALTER TABLE trades ADD COLUMN vol_at_entry_bps REAL NOT NULL DEFAULT 0",
            "ALTER TABLE trades ADD COLUMN direction TEXT NOT NULL DEFAULT 'long'",
        ):
            try:
                self.conn.execute(ddl)
            except sqlite3.OperationalError:
                pass  # column already present
        self.conn.commit()

    def log_order(self, order: Order, ts: Optional[float] = None) -> None:
        self.conn.execute(
            "INSERT INTO orders (ts, client_id, exchange_id, side, type, role, price, qty, status, reason, mode)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                ts or time.time(),
                order.client_id,
                order.exchange_id,
                order.side.value,
                order.type.value,
                order.role,
                order.price,
                order.qty,
                order.status.value,
                order.reason,
                self.mode,
            ),
        )
        self.conn.commit()

    def log_fill(self, fill: Fill) -> None:
        self.conn.execute(
            "INSERT INTO fills (ts, client_id, side, role, price, qty, fee, fee_rate, liquidity, mode)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                fill.ts,
                fill.client_id,
                fill.side.value,
                fill.role,
                fill.price,
                fill.qty,
                fill.fee,
                fill.fee_rate,
                fill.liquidity,
                self.mode,
            ),
        )
        self.conn.commit()

    def log_trade(self, tr: TradeRecord) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime(tr.closed_ts))
        self.conn.execute(
            "INSERT INTO trades (opened_ts, closed_ts, day, entry_price, exit_price, qty, outcome,"
            " gross_pnl, fees_paid, net_pnl, spread_at_entry_ticks, dist_from_vwap_ticks,"
            " time_in_trade_s, breakeven_amended, vol_at_entry_bps, direction, mode)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                tr.opened_ts,
                tr.closed_ts,
                day,
                tr.entry_price,
                tr.exit_price,
                tr.qty,
                tr.outcome.value,
                tr.gross_pnl,
                tr.fees_paid,
                tr.net_pnl,
                tr.spread_at_entry_ticks,
                tr.dist_from_vwap_ticks,
                tr.time_in_trade_s,
                1 if tr.breakeven_amended else 0,
                tr.vol_at_entry_bps,
                tr.direction,
                self.mode,
            ),
        )
        self.conn.commit()

    # -- queries used for risk-state rehydration on startup -----------------

    def daily_net_pnl(self, day: str) -> float:
        """Realized net PnL already booked for this UTC day (this mode)."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(net_pnl), 0) FROM trades WHERE day = ? AND mode = ?",
            (day, self.mode),
        ).fetchone()
        return float(row[0] or 0.0)

    def recent_outcomes(self, day: str, limit: int = 20) -> list:
        """Most-recent-first outcomes for the day, for stop-streak rehydration."""
        rows = self.conn.execute(
            "SELECT outcome FROM trades WHERE day = ? AND mode = ? ORDER BY closed_ts DESC LIMIT ?",
            (day, self.mode, limit),
        ).fetchall()
        return [r[0] for r in rows]

    def close(self) -> None:
        self.conn.close()
