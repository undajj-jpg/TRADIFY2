"""Variables de entorno del agente de voz."""
from __future__ import annotations

import os
from pathlib import Path


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")
ELEVENLABS_API_KEY = env("ELEVENLABS_API_KEY")
DEEPGRAM_API_KEY = env("DEEPGRAM_API_KEY")

TWILIO_ACCOUNT_SID = env("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = env("TWILIO_AUTH_TOKEN")
TWILIO_FROM_NUMBER = env("TWILIO_FROM_NUMBER")

# URL pública HTTPS del servidor (ngrok, Cloud Run, etc.), sin barra final.
PUBLIC_BASE_URL = env("PUBLIC_BASE_URL").rstrip("/")

# Token opcional para proteger el portal y la API (header X-Portal-Token).
PORTAL_TOKEN = env("PORTAL_TOKEN")

DATA_DIR = Path(env("VOICEAGENT_DATA_DIR", str(Path(__file__).parent / "data")))


def ws_media_url() -> str:
    """URL wss:// del stream de medios de Twilio, derivada de PUBLIC_BASE_URL."""
    base = PUBLIC_BASE_URL.replace("https://", "wss://").replace("http://", "ws://")
    return f"{base}/ws/media"


def status() -> dict:
    """Qué credenciales están configuradas (solo booleanos, nunca valores)."""
    return {
        "anthropic": bool(ANTHROPIC_API_KEY),
        "elevenlabs": bool(ELEVENLABS_API_KEY),
        "deepgram": bool(DEEPGRAM_API_KEY),
        "twilio": bool(TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER),
        "public_url": bool(PUBLIC_BASE_URL),
        "portal_protegido": bool(PORTAL_TOKEN),
    }
