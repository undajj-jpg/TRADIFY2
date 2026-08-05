"""Tests del agente de voz que no requieren dependencias externas."""
from pathlib import Path

from voiceagent.agent_config import AgentConfig, Objection, Service, load_config, save_config
from voiceagent.prompts import build_system_prompt


def test_default_config_roundtrip(tmp_path: Path):
    cfg = AgentConfig()
    save_config(tmp_path, cfg)
    loaded = load_config(tmp_path)
    assert loaded.to_dict() == cfg.to_dict()


def test_load_missing_returns_defaults(tmp_path: Path):
    cfg = load_config(tmp_path / "no-existe")
    assert cfg.agent_name == "Valentina"
    assert cfg.language == "es"


def test_from_dict_sanitizes_bad_values():
    cfg = AgentConfig.from_dict({
        "agent_name": "Luna",
        "effort": "ultra",              # inválido -> low
        "max_reply_tokens": 999999,     # se acota
        "services": [{"name": "SEO", "price": "cien dólares", "description": "posicionamiento"}],
        "objections": [{"objection": "caro", "response": "vale cada centavo"}],
        "voice": {"voice_id": "abc123", "stability": "0.5"},
        "desconocido": "ignorado",
    })
    assert cfg.agent_name == "Luna"
    assert cfg.effort == "low"
    assert cfg.max_reply_tokens == 8192
    assert cfg.services[0].name == "SEO"
    assert cfg.objections[0].response == "vale cada centavo"
    assert cfg.voice.voice_id == "abc123"
    assert cfg.voice.stability == 0.5


def test_system_prompt_includes_business_data():
    cfg = AgentConfig(
        agent_name="Luna",
        company="DevUps",
        services=[Service(name="Automatización", price="doscientos dólares", description="bots a medida")],
        objections=[Objection(objection="no tengo tiempo", response="por eso mismo le sirve")],
    )
    prompt = build_system_prompt(cfg)
    assert "Luna" in prompt
    assert "DevUps" in prompt
    assert "Automatización" in prompt
    assert "doscientos dólares" in prompt
    assert "no tengo tiempo" in prompt
    assert "español" in prompt


def test_greeting_formatting_and_bad_template():
    cfg = AgentConfig(agent_name="Luna", company="DevUps")
    assert "Luna" in cfg.formatted_greeting()
    assert "DevUps" in cfg.formatted_greeting()
    cfg.greeting = "Hola {noexiste}"
    assert cfg.formatted_greeting() == "Hola {noexiste}"
