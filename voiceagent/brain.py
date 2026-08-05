"""Cerebro conversacional: Claude en streaming, optimizado para latencia de voz."""
from __future__ import annotations

import logging
from typing import AsyncIterator

import anthropic

from .agent_config import AgentConfig
from .prompts import build_system_prompt

log = logging.getLogger("voiceagent.brain")

FALLBACK_LINE = (
    "Disculpe, con eso no puedo ayudarle. Pero cuénteme, "
    "¿qué es lo que más le interesa resolver?"
)


class Brain:
    """Mantiene el historial de una llamada y genera respuestas en streaming."""

    def __init__(self, cfg: AgentConfig):
        self.cfg = cfg
        self.client = anthropic.AsyncAnthropic()
        self.system = [{
            "type": "text",
            "text": build_system_prompt(cfg),
            "cache_control": {"type": "ephemeral"},
        }]
        self.history: list[dict] = []
        # Reintento automático en otro modelo si los clasificadores de seguridad
        # declinan la petición (server-side fallbacks). Si la cuenta no soporta
        # el beta, se desactiva solo tras el primer 400.
        self._use_fallbacks = True

    def _open_stream(self):
        kwargs = dict(
            model=self.cfg.model,
            max_tokens=self.cfg.max_reply_tokens,
            system=self.system,
            messages=self.history,
            output_config={"effort": self.cfg.effort},
        )
        if self._use_fallbacks:
            return self.client.beta.messages.stream(
                betas=["server-side-fallback-2026-07-01"],
                extra_body={"fallbacks": "default"},
                **kwargs,
            )
        return self.client.messages.stream(**kwargs)

    async def stream_reply(self, user_text: str) -> AsyncIterator[str]:
        """Añade el turno del usuario y emite la respuesta por fragmentos.

        Si la tarea se cancela a mitad (interrupción del cliente / barge-in),
        el texto parcial ya emitido queda igualmente en el historial.
        """
        self.history.append({"role": "user", "content": user_text})
        parts: list[str] = []
        try:
            try:
                stream_cm = self._open_stream()
                async with stream_cm as stream:
                    async for text in stream.text_stream:
                        parts.append(text)
                        yield text
                    final = await stream.get_final_message()
            except anthropic.BadRequestError as exc:
                if self._use_fallbacks:
                    log.warning("fallbacks beta rechazado, reintentando sin él: %s", exc)
                    self._use_fallbacks = False
                    async with self._open_stream() as stream:
                        async for text in stream.text_stream:
                            parts.append(text)
                            yield text
                        final = await stream.get_final_message()
                else:
                    raise
            if final.stop_reason == "refusal" and not parts:
                parts.append(FALLBACK_LINE)
                yield FALLBACK_LINE
        finally:
            # Historial válido incluso tras cancelación: nunca un turno vacío.
            self.history.append({"role": "assistant", "content": "".join(parts) or "…"})

    async def reply(self, user_text: str) -> str:
        """Respuesta completa (para la prueba de chat del portal)."""
        return "".join([chunk async for chunk in self.stream_reply(user_text)])
