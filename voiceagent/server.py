"""Servidor del agente de voz: webhooks de Twilio, stream de medios y portal web.

Ejecutar:
    uvicorn voiceagent.server:app --host 0.0.0.0 --port 8080
"""
from __future__ import annotations

import logging
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from . import calllog, settings
from .agent_config import AgentConfig, load_config, save_config
from .brain import Brain
from .bridge import CallBridge

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("voiceagent.server")

app = FastAPI(title="Agente de Ventas de Voz", docs_url=None, redoc_url=None)
PORTAL_DIR = Path(__file__).parent / "portal"

calllog.init(settings.DATA_DIR)


# ---------- auth simple del portal ----------

def _check_token(request: Request) -> None:
    if not settings.PORTAL_TOKEN:
        return
    supplied = request.headers.get("x-portal-token") or request.query_params.get("token")
    if supplied != settings.PORTAL_TOKEN:
        raise HTTPException(status_code=401, detail="Token del portal inválido")


# ---------- TwiML ----------

def _twiml_stream() -> Response:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response><Connect>"
        f'<Stream url="{settings.ws_media_url()}"/>'
        "</Connect></Response>"
    )
    return Response(content=xml, media_type="text/xml")


@app.post("/voice/incoming")
async def voice_incoming(request: Request):
    form = await request.form()
    calllog.record_call_start(
        str(form.get("CallSid", "")), "entrante",
        str(form.get("From", "")), str(form.get("To", "")),
    )
    return _twiml_stream()


@app.post("/voice/outbound")
async def voice_outbound():
    return _twiml_stream()


@app.post("/voice/status")
async def voice_status(request: Request):
    form = await request.form()
    sid = str(form.get("CallSid", ""))
    status = str(form.get("CallStatus", "completada"))
    if sid:
        calllog.record_call_end(sid, status)
    return Response(status_code=204)


# ---------- stream de medios de Twilio ----------

@app.websocket("/ws/media")
async def ws_media(ws: WebSocket):
    await ws.accept()
    cfg = load_config(settings.DATA_DIR)
    bridge = CallBridge(ws, cfg)
    try:
        await bridge.run()
    finally:
        try:
            await ws.close()
        except Exception:
            pass


# ---------- portal ----------

@app.get("/")
async def root():
    return RedirectResponse("/portal")


@app.get("/portal")
async def portal():
    return FileResponse(PORTAL_DIR / "index.html")


# ---------- API del portal ----------

@app.get("/api/status")
async def api_status(request: Request):
    _check_token(request)
    return settings.status()


@app.get("/api/config")
async def api_get_config(request: Request):
    _check_token(request)
    return load_config(settings.DATA_DIR).to_dict()


@app.put("/api/config")
async def api_put_config(request: Request):
    _check_token(request)
    data = await request.json()
    cfg = AgentConfig.from_dict(data)
    save_config(settings.DATA_DIR, cfg)
    return cfg.to_dict()


@app.get("/api/voices")
async def api_voices(request: Request):
    _check_token(request)
    if not settings.ELEVENLABS_API_KEY:
        raise HTTPException(400, "ELEVENLABS_API_KEY no está configurada")
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(
            "https://api.elevenlabs.io/v1/voices",
            headers={"xi-api-key": settings.ELEVENLABS_API_KEY},
        )
    if r.status_code != 200:
        raise HTTPException(502, f"ElevenLabs respondió {r.status_code}")
    voices = [
        {
            "voice_id": v.get("voice_id"),
            "name": v.get("name"),
            "labels": v.get("labels") or {},
            "preview_url": v.get("preview_url"),
        }
        for v in r.json().get("voices", [])
    ]
    return {"voices": voices}


@app.post("/api/test-chat")
async def api_test_chat(request: Request):
    _check_token(request)
    if not settings.ANTHROPIC_API_KEY:
        raise HTTPException(400, "ANTHROPIC_API_KEY no está configurada")
    body = await request.json()
    message = str(body.get("message", "")).strip()
    if not message:
        raise HTTPException(400, "Falta 'message'")
    history = body.get("history") or []
    cfg = load_config(settings.DATA_DIR)
    brain = Brain(cfg)
    for turn in history:
        role = turn.get("role")
        content = str(turn.get("content", "")).strip()
        if role in ("user", "assistant") and content:
            brain.history.append({"role": role, "content": content})
    reply = await brain.reply(message)
    return {"reply": reply}


@app.post("/api/calls")
async def api_make_call(request: Request):
    _check_token(request)
    st = settings.status()
    if not st["twilio"]:
        raise HTTPException(400, "Faltan credenciales de Twilio (SID, token o número)")
    if not st["public_url"]:
        raise HTTPException(400, "Configura PUBLIC_BASE_URL (URL pública HTTPS del servidor)")
    body = await request.json()
    to_number = str(body.get("to", "")).strip()
    if not to_number.startswith("+"):
        raise HTTPException(400, "El número debe ir en formato E.164, por ejemplo +5215512345678")

    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{settings.TWILIO_ACCOUNT_SID}/Calls.json",
            auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
            data={
                "To": to_number,
                "From": settings.TWILIO_FROM_NUMBER,
                "Url": f"{settings.PUBLIC_BASE_URL}/voice/outbound",
                "StatusCallback": f"{settings.PUBLIC_BASE_URL}/voice/status",
            },
        )
    if r.status_code >= 300:
        log.error("Twilio: %s %s", r.status_code, r.text[:500])
        raise HTTPException(502, f"Twilio rechazó la llamada ({r.status_code})")
    call = r.json()
    sid = call.get("sid", "")
    calllog.record_call_start(sid, "saliente", settings.TWILIO_FROM_NUMBER, to_number)
    return {"call_sid": sid, "status": call.get("status")}


@app.get("/api/calls")
async def api_list_calls(request: Request):
    _check_token(request)
    return {"calls": calllog.list_calls()}


@app.get("/api/calls/{call_sid}")
async def api_call_detail(call_sid: str, request: Request):
    _check_token(request)
    return {"call_sid": call_sid, "transcript": calllog.get_transcript(call_sid)}


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    log.exception("Error no manejado: %s", exc)
    return JSONResponse(status_code=500, content={"detail": "Error interno"})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080)
