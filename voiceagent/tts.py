"""Voz natural con ElevenLabs (websocket stream-input, salida ulaw 8 kHz para Twilio)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import AsyncIterator, Awaitable, Callable

from .agent_config import VoiceSettings
from .stt import _ws_connect
from . import settings

log = logging.getLogger("voiceagent.tts")

EL_URL = "wss://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream-input"


async def stream_speak(
    voice: VoiceSettings,
    text_chunks: AsyncIterator[str],
    on_audio_b64: Callable[[str], Awaitable[None]],
) -> None:
    """Convierte texto en streaming a audio y lo entrega según llega.

    Abre una conexión por locución: el texto de Claude entra por fragmentos y
    el audio ulaw_8000 en base64 sale hacia Twilio con latencia mínima.
    Es cancelable (barge-in): al cancelar se cierra la conexión y se descarta
    el audio restante.
    """
    url = (
        EL_URL.format(voice_id=voice.voice_id)
        + f"?model_id={voice.model_id}&output_format=ulaw_8000"
    )
    ws = await _ws_connect(url, {"xi-api-key": settings.ELEVENLABS_API_KEY})
    try:
        await ws.send(json.dumps({
            "text": " ",
            "voice_settings": {
                "stability": voice.stability,
                "similarity_boost": voice.similarity_boost,
                "style": voice.style,
                "speed": voice.speed,
            },
            # Fragmentos cortos al inicio para que la primera sílaba suene antes.
            "generation_config": {"chunk_length_schedule": [50, 120, 160, 290]},
        }))

        async def sender():
            async for chunk in text_chunks:
                if chunk:
                    await ws.send(json.dumps({"text": chunk}))
            await ws.send(json.dumps({"text": ""}))  # fin de la locución

        async def receiver():
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if msg.get("audio"):
                    await on_audio_b64(msg["audio"])
                if msg.get("isFinal"):
                    return
                if msg.get("error"):
                    log.error("ElevenLabs: %s", msg)
                    return

        send_task = asyncio.ensure_future(sender())
        try:
            await receiver()
        finally:
            if not send_task.done():
                send_task.cancel()
            try:
                await send_task
            except (asyncio.CancelledError, Exception):
                pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass
