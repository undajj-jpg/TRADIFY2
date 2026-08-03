"""Analytics over the SQLite trade log.

The one question this module must answer clearly:

    "Is net expectancy per trade positive over the last 1,000+ trades?"

Everything is computed on NET PnL — after taker fees on stops — because
that is the only number that matters for this strategy.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


@dataclass
class ExpectancyReport:
    n_trades: int
    net_expectancy_usd: float  # mean net pnl per trade
    stderr_usd: float  # standard error of that mean
    total_net_pnl: float
    verdict: str  # human-readable answer to THE question


@dataclass
class DailySummary:
    day: str
    n_trades: int
    win_rate: float
    net_expectancy_usd: float
    scratch_rate: float  # breakeven + scratch exits / trades
    breakeven_rate: float
    stop_out_rate: float
    tp_rate: float
    total_gross_pnl: float
    total_fees: float
    total_net_pnl: float
    avg_spread_at_entry_ticks: float
    avg_time_in_trade_s: float
    outcome_counts: Dict[str, int] = field(default_factory=dict)


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def expectancy(db_path: str | Path, last_n: int = 1000, mode: Optional[str] = None) -> ExpectancyReport:
    """Net expectancy per trade over the last ``last_n`` trades."""
    conn = _connect(db_path)
    try:
        q = "SELECT net_pnl FROM trades"
        params: List = []
        if mode:
            q += " WHERE mode = ?"
            params.append(mode)
        q += " ORDER BY closed_ts DESC LIMIT ?"
        params.append(last_n)
        pnls = [r["net_pnl"] for r in conn.execute(q, params)]
    finally:
        conn.close()

    n = len(pnls)
    if n == 0:
        return ExpectancyReport(0, 0.0, 0.0, 0.0, "NO DATA: no trades recorded yet")
    mean = sum(pnls) / n
    if n > 1:
        var = sum((p - mean) ** 2 for p in pnls) / (n - 1)
        stderr = math.sqrt(var / n)
    else:
        stderr = float("inf")

    if n < last_n:
        confidence = f"INSUFFICIENT SAMPLE: only {n} trades (need {last_n}+)"
    elif mean - 2 * stderr > 0:
        confidence = "YES — positive and > 2 standard errors above zero"
    elif mean > 0:
        confidence = "MAYBE — positive but within 2 standard errors of zero"
    else:
        confidence = "NO — net expectancy is not positive"
    verdict = (
        f"Net expectancy over last {n} trades: {mean:+.4f} USD/trade "
        f"(± {stderr:.4f} SE) -> {confidence}"
    )
    return ExpectancyReport(n, mean, stderr, sum(pnls), verdict)


def daily_summary(db_path: str | Path, day: Optional[str] = None, mode: Optional[str] = None) -> Optional[DailySummary]:
    conn = _connect(db_path)
    try:
        if day is None:
            row = conn.execute("SELECT MAX(day) AS d FROM trades").fetchone()
            day = row["d"]
            if day is None:
                return None
        q = "SELECT * FROM trades WHERE day = ?"
        params: List = [day]
        if mode:
            q += " AND mode = ?"
            params.append(mode)
        rows = list(conn.execute(q, params))
    finally:
        conn.close()

    n = len(rows)
    if n == 0:
        return None
    outcomes: Dict[str, int] = {}
    for r in rows:
        outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
    wins = sum(1 for r in rows if r["net_pnl"] > 0)
    return DailySummary(
        day=day,
        n_trades=n,
        win_rate=wins / n,
        net_expectancy_usd=sum(r["net_pnl"] for r in rows) / n,
        scratch_rate=(outcomes.get("breakeven", 0) + outcomes.get("scratch", 0)) / n,
        breakeven_rate=outcomes.get("breakeven", 0) / n,
        stop_out_rate=outcomes.get("sl", 0) / n,
        tp_rate=outcomes.get("tp", 0) / n,
        total_gross_pnl=sum(r["gross_pnl"] for r in rows),
        total_fees=sum(r["fees_paid"] for r in rows),
        total_net_pnl=sum(r["net_pnl"] for r in rows),
        avg_spread_at_entry_ticks=sum(r["spread_at_entry_ticks"] for r in rows) / n,
        avg_time_in_trade_s=sum(r["time_in_trade_s"] for r in rows) / n,
        outcome_counts=outcomes,
    )


def cumulative_pnl_curve(db_path: str | Path, day: Optional[str] = None, mode: Optional[str] = None) -> List[float]:
    conn = _connect(db_path)
    try:
        q = "SELECT net_pnl FROM trades"
        clauses, params = [], []
        if day:
            clauses.append("day = ?")
            params.append(day)
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY closed_ts ASC"
        pnls = [r["net_pnl"] for r in conn.execute(q, params)]
    finally:
        conn.close()
    curve, total = [], 0.0
    for p in pnls:
        total += p
        curve.append(total)
    return curve


SPREAD_BUCKETS = [(0.0, 1.0), (1.0, 2.0), (2.0, 3.0), (3.0, float("inf"))]
VOL_BUCKETS = [(0.0, 4.0), (4.0, 10.0), (10.0, 17.0), (17.0, 25.0), (25.0, float("inf"))]


def expectancy_by_conditions(db_path: str | Path, mode: Optional[str] = None) -> List[dict]:
    """Net expectancy bucketed by conditions at entry (spread, vol).

    Answers *which* market states are profitable, not just whether the
    aggregate is. Rows with fewer than 20 trades are still returned but
    should be read as noise.
    """
    conn = _connect(db_path)
    try:
        q = "SELECT spread_at_entry_ticks, vol_at_entry_bps, direction, net_pnl FROM trades"
        params: List = []
        if mode:
            q += " WHERE mode = ?"
            params.append(mode)
        rows = list(conn.execute(q, params))
    finally:
        conn.close()

    out: List[dict] = []
    for dim, buckets, key in (
        ("spread_ticks", SPREAD_BUCKETS, "spread_at_entry_ticks"),
        ("vol_bps", VOL_BUCKETS, "vol_at_entry_bps"),
    ):
        for lo, hi in buckets:
            pnls = [r["net_pnl"] for r in rows if lo <= r[key] < hi]
            if not pnls:
                continue
            label = f"[{lo:g}, {'∞' if hi == float('inf') else f'{hi:g}'})"
            out.append({
                "dimension": dim,
                "bucket": label,
                "n": len(pnls),
                "expectancy_usd": sum(pnls) / len(pnls),
                "total_net_pnl": sum(pnls),
            })
    # Direction split — the "which side actually works?" table.
    for direction in ("long", "short"):
        pnls = [r["net_pnl"] for r in rows if r["direction"] == direction]
        if not pnls:
            continue
        out.append({
            "dimension": "direction",
            "bucket": direction,
            "n": len(pnls),
            "expectancy_usd": sum(pnls) / len(pnls),
            "total_net_pnl": sum(pnls),
        })
    return out


def _sparkline(values: List[float], width: int = 60) -> str:
    if not values:
        return "(empty)"
    if len(values) > width:  # downsample
        step = len(values) / width
        values = [values[int(i * step)] for i in range(width)]
    lo, hi = min(values), max(values)
    blocks = "▁▂▃▄▅▆▇█"
    if hi - lo < 1e-12:
        return blocks[0] * len(values)
    return "".join(blocks[int((v - lo) / (hi - lo) * (len(blocks) - 1))] for v in values)


def format_report(db_path: str | Path, day: Optional[str] = None, last_n: int = 1000, mode: Optional[str] = None) -> str:
    if not Path(db_path).exists():
        return (
            f"No trade database at {db_path} — run the bot first:\n"
            "    python -m tradify.run"
        )
    lines: List[str] = []
    summ = daily_summary(db_path, day, mode)
    exp = expectancy(db_path, last_n, mode)
    lines.append("=" * 72)
    lines.append("TRADIFY2 — daily summary")
    lines.append("=" * 72)
    if summ is None:
        lines.append("No trades recorded" + (f" for {day}" if day else "") + ".")
    else:
        curve = cumulative_pnl_curve(db_path, summ.day, mode)
        lines.append(f"Day:                    {summ.day}")
        lines.append(f"Trades:                 {summ.n_trades}")
        lines.append(f"Win rate:               {summ.win_rate * 100:.1f}%")
        lines.append(f"Net expectancy/trade:   {summ.net_expectancy_usd:+.4f} USD")
        lines.append(f"TP rate:                {summ.tp_rate * 100:.1f}%")
        lines.append(f"Stop-out rate:          {summ.stop_out_rate * 100:.1f}%")
        lines.append(f"Scratch rate:           {summ.scratch_rate * 100:.1f}%  (breakeven {summ.breakeven_rate * 100:.1f}%)")
        lines.append(f"Gross PnL:              {summ.total_gross_pnl:+.2f} USD")
        lines.append(f"Fees paid:              {summ.total_fees:.2f} USD  (taker legs on stops)")
        lines.append(f"Net PnL:                {summ.total_net_pnl:+.2f} USD")
        lines.append(f"Avg spread at entry:    {summ.avg_spread_at_entry_ticks:.2f} ticks")
        lines.append(f"Avg time in trade:      {summ.avg_time_in_trade_s:.1f} s")
        lines.append(f"Outcome distribution:   {summ.outcome_counts}")
        lines.append(f"Cumulative PnL curve:   {_sparkline(curve)}")
        if curve:
            lines.append(f"                        start 0.00 -> end {curve[-1]:+.2f} USD")
    buckets = expectancy_by_conditions(db_path, mode)
    if buckets:
        lines.append("-" * 72)
        lines.append("Expectancy by conditions at entry (all trades, <20 n = noise):")
        for dim in ("direction", "spread_ticks", "vol_bps"):
            rows = [b for b in buckets if b["dimension"] == dim]
            if rows:
                lines.append(f"  {dim}:")
                for b in rows:
                    lines.append(
                        f"    {b['bucket']:<12} n={b['n']:<6} "
                        f"exp {b['expectancy_usd']:+.4f} USD/t   total {b['total_net_pnl']:+.2f}"
                    )
    lines.append("-" * 72)
    lines.append("THE question — is net expectancy positive over the last "
                 f"{last_n}+ trades?")
    lines.append(f"  {exp.verdict}")
    lines.append("=" * 72)
    return "\n".join(lines)
