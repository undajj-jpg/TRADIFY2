"""Transcripción en vivo con Deepgram (websocket, audio mulaw 8 kHz de Twilio)."""
from __future__ import annotations

import json
import logging
from typing import AsyncIterator
from urllib.parse import urlencode

import websockets

from . import settings

log = logging.getLogger("voiceagent.stt")

DG_URL = "wss://api.deepgram.com/v1/listen"


async def _ws_connect(url: str, headers: dict):
    """Compatibilidad websockets >=14 (additional_headers) y 12/13 (extra_headers)."""
    try:
        return await websockets.connect(url, additional_headers=headers, max_size=2 ** 24)
    except TypeError:
        return await websockets.connect(url, extra_headers=headers, max_size=2 ** 24)


class DeepgramStream:
    """Conexión de streaming a Deepgram.

    Eventos que produce `events()`:
      ("speech_started", "")   el cliente empezó a hablar (para barge-in)
      ("partial", texto)       transcripción provisional
      ("utterance", texto)     frase completa terminada (endpoint detectado)
    """

    def __init__(self, ws):
        self.ws = ws
        self._pending: list[str] = []

    @classmethod
    async def connect(cls, language: str = "es") -> "DeepgramStream":
        params = urlencode({
            "encoding": "mulaw",
            "sample_rate": 8000,
            "channels": 1,
            "model": "nova-2",
            "language": language,
            "interim_results": "true",
            "smart_format": "true",
            "endpointing": 300,
            "vad_events": "true",
            "punctuate": "true",
        })
        ws = await _ws_connect(
            f"{DG_URL}?{params}",
            {"Authorization": f"Token {settings.DEEPGRAM_API_KEY}"},
        )
        return cls(ws)

    async def send_audio(self, chunk: bytes) -> None:
        await self.ws.send(chunk)

    async def close(self) -> None:
        try:
            await self.ws.send(json.dumps({"type": "CloseStream"}))
        except Exception:
            pass
        try:
            await self.ws.close()
        except Exception:
            pass

    async def events(self) -> AsyncIterator[tuple[str, str]]:
        async for raw in self.ws:
            if isinstance(raw, bytes):
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            mtype = msg.get("type")
            if mtype == "SpeechStarted":
                yield ("speech_started", "")
                continue
            if mtype != "Results":
                continue
            alts = msg.get("channel", {}).get("alternatives") or [{}]
            text = (alts[0].get("transcript") or "").strip()
            if msg.get("is_final"):
                if text:
                    self._pending.append(text)
                if msg.get("speech_final") and self._pending:
                    utterance = " ".join(self._pending)
                    self._pending = []
                    yield ("utterance", utterance)
            elif text:
                yield ("partial", text)
