"""Configuración persistente del agente (editable desde el portal web).

Sin dependencias externas: solo stdlib, para que los tests corran en CI.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

VALID_EFFORTS = ("low", "medium", "high")


@dataclass
class Service:
    name: str = ""
    price: str = ""
    description: str = ""


@dataclass
class Objection:
    objection: str = ""
    response: str = ""


@dataclass
class VoiceSettings:
    # Voz femenina multilingüe de ElevenLabs por defecto; se cambia en el portal.
    voice_id: str = "EXAVITQu4vr4xnSDxMaL"
    voice_name: str = "Sarah (femenina, cálida)"
    model_id: str = "eleven_flash_v2_5"
    stability: float = 0.45
    similarity_boost: float = 0.8
    style: float = 0.3
    speed: float = 1.0


@dataclass
class AgentConfig:
    agent_name: str = "Valentina"
    company: str = "Mi Empresa"
    role_description: str = "asesora comercial"
    tone: str = "cálido, cercano y seguro"
    extra_personality: str = (
        "Eres persuasiva sin ser agresiva. Escuchas con atención, haces preguntas "
        "para entender la necesidad del cliente y conectas cada servicio con esa necesidad."
    )
    language: str = "es"
    greeting: str = (
        "¡Hola, buen día! Le habla {agent_name} de {company}. "
        "¿Cómo está? Le llamo porque tenemos algo que le puede interesar mucho."
    )
    goal: str = (
        "Despertar interés en los servicios, resolver dudas y cerrar la venta o, "
        "como mínimo, agendar una reunión de seguimiento con un humano del equipo."
    )
    notes: str = ""
    services: list[Service] = field(default_factory=lambda: [
        Service(
            name="Servicio de ejemplo",
            price="99 dólares al mes",
            description="Describe aquí tu servicio desde el portal de configuración.",
        )
    ])
    objections: list[Objection] = field(default_factory=lambda: [
        Objection(
            objection="Está muy caro",
            response="Entiendo, pero compáralo con lo que cuesta no resolver el problema; "
                     "la mayoría de nuestros clientes recupera la inversión el primer mes.",
        )
    ])
    voice: VoiceSettings = field(default_factory=VoiceSettings)
    model: str = "claude-opus-5"
    effort: str = "low"
    max_reply_tokens: int = 2048

    # ---- serialización ----
    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "AgentConfig":
        cfg = cls()
        for key, value in data.items():
            if not hasattr(cfg, key) or value is None:
                continue
            if key == "services":
                cfg.services = [Service(**{k: str(v) for k, v in s.items() if k in Service.__dataclass_fields__})
                                for s in value if isinstance(s, dict)]
            elif key == "objections":
                cfg.objections = [Objection(**{k: str(v) for k, v in o.items() if k in Objection.__dataclass_fields__})
                                  for o in value if isinstance(o, dict)]
            elif key == "voice" and isinstance(value, dict):
                base = VoiceSettings()
                for k, v in value.items():
                    if hasattr(base, k):
                        setattr(base, k, type(getattr(base, k))(v))
                cfg.voice = base
            elif key == "max_reply_tokens":
                cfg.max_reply_tokens = max(256, min(8192, int(value)))
            elif key == "effort":
                cfg.effort = value if value in VALID_EFFORTS else "low"
            else:
                setattr(cfg, key, str(value))
        return cfg

    def formatted_greeting(self) -> str:
        try:
            return self.greeting.format(agent_name=self.agent_name, company=self.company)
        except (KeyError, IndexError, ValueError):
            return self.greeting


def config_path(data_dir: Path) -> Path:
    return data_dir / "agent_config.json"


def load_config(data_dir: Path) -> AgentConfig:
    path = config_path(data_dir)
    if not path.exists():
        return AgentConfig()
    try:
        return AgentConfig.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, TypeError, ValueError):
        return AgentConfig()


def save_config(data_dir: Path, cfg: AgentConfig) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = config_path(data_dir)
    fd, tmp = tempfile.mkstemp(dir=str(data_dir), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg.to_dict(), f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
