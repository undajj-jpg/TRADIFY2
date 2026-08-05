"""Puente de una llamada: Twilio Media Streams <-> STT <-> Claude <-> TTS.

Flujo por llamada:
  1. Twilio abre el websocket /ws/media y envía el evento "start".
  2. El audio del cliente (mulaw 8 kHz) se reenvía a Deepgram.
  3. Cada frase completa del cliente pasa a Claude (streaming).
  4. El texto de Claude se convierte a voz con ElevenLabs y vuelve a Twilio.
  5. Si el cliente habla mientras la agente habla (barge-in), se corta el audio
     al instante y se escucha al cliente.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging

from . import calllog
from .agent_config import AgentConfig
from .brain import Brain
from .stt import DeepgramStream
from .tts import stream_speak

log = logging.getLogger("voiceagent.bridge")


async def _aiter_one(text: str):
    yield text


class CallBridge:
    def __init__(self, ws, cfg: AgentConfig):
        self.ws = ws  # starlette WebSocket, ya aceptado
        self.cfg = cfg
        self.brain = Brain(cfg)
        self.stream_sid = ""
        self.call_sid = ""
        self.stopped = asyncio.Event()
        self.utterances: asyncio.Queue[str] = asyncio.Queue()
        self.speak_task: asyncio.Task | None = None
        self.dg: DeepgramStream | None = None

    # ---------- salida de audio hacia Twilio ----------

    async def _send_audio(self, payload_b64: str) -> None:
        await self.ws.send_text(json.dumps({
            "event": "media",
            "streamSid": self.stream_sid,
            "media": {"payload": payload_b64},
        }))

    async def _clear_audio(self) -> None:
        await self.ws.send_text(json.dumps({"event": "clear", "streamSid": self.stream_sid}))

    # ---------- hablar ----------

    async def _speak_text(self, text: str) -> None:
        calllog.add_utterance(self.call_sid, "agente", text)
        await stream_speak(self.cfg.voice, _aiter_one(text), self._send_audio)

    async def _speak_reply(self, user_text: str) -> None:
        collected: list[str] = []

        async def tap():
            async for chunk in self.brain.stream_reply(user_text):
                collected.append(chunk)
                yield chunk

        try:
            await stream_speak(self.cfg.voice, tap(), self._send_audio)
        finally:
            calllog.add_utterance(self.call_sid, "agente", "".join(collected))

    def _cancel_speaking(self) -> None:
        if self.speak_task and not self.speak_task.done():
            self.speak_task.cancel()

    async def _barge_in(self) -> None:
        if self.speak_task and not self.speak_task.done():
            log.info("[%s] barge-in: el cliente interrumpió", self.call_sid)
            self._cancel_speaking()
            try:
                await self._clear_audio()
            except Exception:
                pass

    # ---------- tareas ----------

    async def _twilio_rx(self) -> None:
        """Recibe audio y eventos del websocket de Twilio."""
        try:
            while True:
                raw = await self.ws.receive_text()
                msg = json.loads(raw)
                event = msg.get("event")
                if event == "media":
                    if self.dg:
                        await self.dg.send_audio(base64.b64decode(msg["media"]["payload"]))
                elif event == "stop":
                    break
        except Exception:
            pass
        finally:
            self.stopped.set()

    async def _stt_rx(self) -> None:
        """Consume eventos de Deepgram: barge-in y frases completas."""
        assert self.dg is not None
        try:
            async for kind, text in self.dg.events():
                if kind in ("speech_started", "partial"):
                    await self._barge_in()
                elif kind == "utterance":
                    log.info("[%s] cliente: %s", self.call_sid, text)
                    calllog.add_utterance(self.call_sid, "cliente", text)
                    await self.utterances.put(text)
        except Exception as exc:
            if not self.stopped.is_set():
                log.error("[%s] STT terminó: %s", self.call_sid, exc)
        finally:
            self.stopped.set()

    async def _conversation(self) -> None:
        """Saluda y responde cada frase del cliente."""
        greeting = self.cfg.formatted_greeting()
        self.brain.history.append({"role": "user", "content": "(la llamada conecta; saluda)"})
        self.brain.history.append({"role": "assistant", "content": greeting})
        self.speak_task = asyncio.ensure_future(self._speak_text(greeting))

        while not self.stopped.is_set():
            user_text = await self.utterances.get()
            # Si llegaron varias frases mientras hablaba, únelas en un turno.
            while not self.utterances.empty():
                user_text += " " + self.utterances.get_nowait()
            self._cancel_speaking()
            self.speak_task = asyncio.ensure_future(self._speak_reply(user_text))

    # ---------- ciclo de vida ----------

    async def run(self) -> None:
        # Espera el evento "start" para conocer streamSid/callSid.
        try:
            while True:
                msg = json.loads(await self.ws.receive_text())
                if msg.get("event") == "start":
                    start = msg["start"]
                    self.stream_sid = start["streamSid"]
                    self.call_sid = start.get("callSid", self.stream_sid)
                    break
                if msg.get("event") == "stop":
                    return
        except Exception:
            return

        log.info("[%s] llamada conectada (stream %s)", self.call_sid, self.stream_sid)
        calllog.record_call_start(self.call_sid, "desconocida", "", "")

        try:
            self.dg = await DeepgramStream.connect(self.cfg.language)
        except Exception as exc:
            log.error("[%s] no se pudo conectar a Deepgram: %s", self.call_sid, exc)
            return

        tasks = [
            asyncio.ensure_future(self._twilio_rx()),
            asyncio.ensure_future(self._stt_rx()),
            asyncio.ensure_future(self._conversation()),
        ]
        try:
            await self.stopped.wait()
        finally:
            self._cancel_speaking()
            for t in tasks:
                t.cancel()
            for t in tasks + ([self.speak_task] if self.speak_task else []):
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
            if self.dg:
                await self.dg.close()
            calllog.record_call_end(self.call_sid, "finalizada")
            log.info("[%s] llamada finalizada", self.call_sid)
