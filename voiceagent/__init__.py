"""Agente de ventas de voz: Twilio <-> Deepgram STT <-> Claude <-> ElevenLabs TTS.

Este paquete es independiente del bot de trading (tradify). El módulo
`voiceagent.server` expone la app FastAPI; `agent_config` y `prompts` no
tienen dependencias externas para poder testearse en CI sin instalar nada.
"""
