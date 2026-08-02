"""Market data feed: order book tops + public trades from MEXC.

Prefers ccxt.pro websockets (``watch_order_book`` / ``watch_trades``); falls
back to REST polling if websockets are unavailable. Either way the engine
consumes the same queue of events.

Kill switch contract: if the feed loses connectivity and cannot recover
within ``max_silence_s``, it pushes a ``FeedDown`` event. The engine reacts
by cancelling all orders, flattening any position and halting.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import AsyncIterator, Optional, Union

from .types import BookTop, Trade

log = logging.getLogger("tradify.feed")


@dataclass(frozen=True)
class FeedDown:
    reason: str
    ts: float


FeedEvent = Union[BookTop, Trade, FeedDown]


class LiveFeed:
    """Streams book tops and trades into an asyncio queue."""

    def __init__(
        self,
        symbol: str,
        use_websocket: bool = True,
        rest_poll_interval_s: float = 0.25,
        max_silence_s: float = 10.0,
        max_reconnect_attempts: int = 3,
    ):
        self.symbol = symbol
        self.use_websocket = use_websocket
        self.rest_poll_interval_s = rest_poll_interval_s
        self.max_silence_s = max_silence_s
        self.max_reconnect_attempts = max_reconnect_attempts
        self.queue: asyncio.Queue[FeedEvent] = asyncio.Queue(maxsize=10000)
        self._tasks: list[asyncio.Task] = []
        self._ws_client = None
        self._rest_client = None
        self._last_event_ts = time.time()
        self._stopped = False

    async def start(self) -> None:
        ws_started = False
        if self.use_websocket:
            try:
                import ccxt.pro as ccxtpro  # type: ignore

                self._ws_client = ccxtpro.mexc({"enableRateLimit": True, "options": {"defaultType": "spot"}})
                self._tasks.append(asyncio.create_task(self._ws_loop("book")))
                self._tasks.append(asyncio.create_task(self._ws_loop("trades")))
                ws_started = True
                log.info("websocket feed started for %s", self.symbol)
            except Exception as exc:  # noqa: BLE001 - fall back to REST
                log.warning("ccxt.pro websocket unavailable (%s); falling back to REST polling", exc)
        if not ws_started:
            import ccxt.async_support as ccxt_async

            self._rest_client = ccxt_async.mexc({"enableRateLimit": True, "options": {"defaultType": "spot"}})
            self._tasks.append(asyncio.create_task(self._rest_loop()))
            log.info("REST polling feed started for %s (interval %.2fs)", self.symbol, self.rest_poll_interval_s)
        self._tasks.append(asyncio.create_task(self._watchdog()))

    async def stop(self) -> None:
        self._stopped = True
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for client in (self._ws_client, self._rest_client):
            if client is not None:
                try:
                    await client.close()
                except Exception:  # noqa: BLE001
                    pass

    async def _emit(self, event: FeedEvent) -> None:
        self._last_event_ts = time.time()
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            # Engine is stalled — treat as a disconnect-grade failure.
            log.error("feed queue full; engine stalled")
            while not self.queue.empty():
                self.queue.get_nowait()
            await self.queue.put(FeedDown("feed queue overflow (engine stalled)", time.time()))

    async def _ws_loop(self, kind: str) -> None:
        failures = 0
        while not self._stopped:
            try:
                if kind == "book":
                    ob = await self._ws_client.watch_order_book(self.symbol, 5)
                    if ob["bids"] and ob["asks"]:
                        await self._emit(
                            BookTop(
                                bid=float(ob["bids"][0][0]),
                                ask=float(ob["asks"][0][0]),
                                bid_size=float(ob["bids"][0][1]),
                                ask_size=float(ob["asks"][0][1]),
                                ts=time.time(),
                            )
                        )
                else:
                    trades = await self._ws_client.watch_trades(self.symbol)
                    for t in trades:
                        await self._emit(
                            Trade(
                                price=float(t["price"]),
                                amount=float(t["amount"]),
                                ts=(t["timestamp"] or time.time() * 1000) / 1000.0,
                                side=t.get("side"),
                            )
                        )
                failures = 0
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                failures += 1
                log.warning("websocket %s stream error (%d/%d): %s", kind, failures, self.max_reconnect_attempts, exc)
                if failures > self.max_reconnect_attempts:
                    await self.queue.put(FeedDown(f"websocket {kind} stream lost: {exc}", time.time()))
                    return
                await asyncio.sleep(min(2 ** failures, 10))

    async def _rest_loop(self) -> None:
        failures = 0
        last_trade_ts_ms: Optional[int] = None
        while not self._stopped:
            try:
                ob = await self._rest_client.fetch_order_book(self.symbol, 5)
                if ob["bids"] and ob["asks"]:
                    await self._emit(
                        BookTop(
                            bid=float(ob["bids"][0][0]),
                            ask=float(ob["asks"][0][0]),
                            bid_size=float(ob["bids"][0][1]),
                            ask_size=float(ob["asks"][0][1]),
                            ts=time.time(),
                        )
                    )
                trades = await self._rest_client.fetch_trades(self.symbol, limit=50)
                for t in trades:
                    ts_ms = t.get("timestamp") or 0
                    if last_trade_ts_ms is not None and ts_ms <= last_trade_ts_ms:
                        continue
                    await self._emit(
                        Trade(
                            price=float(t["price"]),
                            amount=float(t["amount"]),
                            ts=ts_ms / 1000.0 if ts_ms else time.time(),
                            side=t.get("side"),
                        )
                    )
                if trades:
                    last_trade_ts_ms = max((t.get("timestamp") or 0) for t in trades)
                failures = 0
                await asyncio.sleep(self.rest_poll_interval_s)
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                failures += 1
                log.warning("REST feed error (%d/%d): %s", failures, self.max_reconnect_attempts, exc)
                if failures > self.max_reconnect_attempts:
                    await self.queue.put(FeedDown(f"REST feed lost: {exc}", time.time()))
                    return
                await asyncio.sleep(min(2 ** failures, 10))

    async def _watchdog(self) -> None:
        """Silence detector — no events for max_silence_s means the feed is
        effectively down even if no exception fired."""
        while not self._stopped:
            await asyncio.sleep(1.0)
            silence = time.time() - self._last_event_ts
            if silence > self.max_silence_s:
                log.error("feed silent for %.1fs — declaring feed down", silence)
                await self.queue.put(FeedDown(f"feed silent for {silence:.1f}s", time.time()))
                return
