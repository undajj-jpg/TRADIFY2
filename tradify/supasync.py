"""Optional Supabase mirror of closed trades.

If SUPABASE_URL and SUPABASE_SERVICE_KEY are set in the environment, every
closed trade is POSTed to the ``tradify_trades`` table (in addition to the
local SQLite log, which remains the source of truth). The deployed command
deck reads that table with the public anon key.

Design constraints:
* never block or crash the trading loop — a background daemon thread drains
  a queue with light retries and drops rows on persistent failure (SQLite
  still has them);
* zero new dependencies — plain urllib.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import urllib.request
from typing import Optional

from .strategy import TradeRecord

log = logging.getLogger("tradify.supasync")


class SupabaseSync:
    def __init__(self, mode: str, url: Optional[str] = None, key: Optional[str] = None):
        self.mode = mode
        self.url = (url or os.environ.get("SUPABASE_URL", "")).rstrip("/")
        self.key = key or os.environ.get("SUPABASE_SERVICE_KEY", "")
        self._q: "queue.Queue[Optional[dict]]" = queue.Queue(maxsize=1000)
        self._thread: Optional[threading.Thread] = None
        if self.enabled:
            self._thread = threading.Thread(target=self._worker, daemon=True, name="supasync")
            self._thread.start()
            log.info("Supabase trade mirror enabled -> %s (table tradify_trades)", self.url)

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.key)

    def push(self, tr: TradeRecord, day: str) -> None:
        if not self.enabled:
            return
        row = {
            "opened_ts": tr.opened_ts,
            "closed_ts": tr.closed_ts,
            "day": day,
            "entry_price": tr.entry_price,
            "exit_price": tr.exit_price,
            "qty": tr.qty,
            "outcome": tr.outcome.value,
            "gross_pnl": tr.gross_pnl,
            "fees_paid": tr.fees_paid,
            "net_pnl": tr.net_pnl,
            "spread_at_entry_ticks": tr.spread_at_entry_ticks,
            "dist_from_vwap_ticks": tr.dist_from_vwap_ticks,
            "time_in_trade_s": tr.time_in_trade_s,
            "breakeven_amended": tr.breakeven_amended,
            "vol_at_entry_bps": tr.vol_at_entry_bps,
            "direction": tr.direction,
            "mode": self.mode,
        }
        try:
            self._q.put_nowait(row)
        except queue.Full:
            log.warning("supabase sync queue full — dropping row (SQLite still has it)")

    def _worker(self) -> None:
        endpoint = f"{self.url}/rest/v1/tradify_trades"
        while True:
            row = self._q.get()
            if row is None:
                return
            for attempt in range(3):
                try:
                    req = urllib.request.Request(
                        endpoint,
                        data=json.dumps(row).encode(),
                        headers={
                            "apikey": self.key,
                            "Authorization": f"Bearer {self.key}",
                            "Content-Type": "application/json",
                            "Prefer": "return=minimal",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        resp.read()
                    break
                except Exception as exc:  # noqa: BLE001 - retry then drop
                    if attempt == 2:
                        log.warning("supabase sync failed after retries: %s", exc)
                    else:
                        import time as _t
                        _t.sleep(1.5 * (attempt + 1))
