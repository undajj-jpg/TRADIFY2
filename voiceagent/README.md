# 🎙️ Agente de Ventas de Voz

Una vendedora por teléfono impulsada por IA que **suena como una persona real**:
habla español natural (voz femenina), escucha, responde con latencia baja,
maneja objeciones, permite que la interrumpan (barge-in) y busca cerrar la venta.
Incluye un **portal web** para configurarla sin tocar código.

## Arquitectura

```
Teléfono ↔ Twilio (Media Streams, mulaw 8 kHz)
                │ websocket /ws/media
                ▼
        voiceagent.server (FastAPI)
                │
   ┌────────────┼───────────────┐
   ▼            ▼               ▼
Deepgram     Claude         ElevenLabs
(oído:       (cerebro:      (voz: TTS
 STT es      claude-opus-5   streaming
 en vivo)    en streaming)   ulaw 8 kHz)
```

- **Latencia**: todo es streaming de punta a punta — el audio del cliente entra a
  Deepgram según llega, el texto de Claude se envía a ElevenLabs por fragmentos y
  el audio vuelve a Twilio antes de que la respuesta termine de generarse.
- **Barge-in**: si el cliente habla mientras la agente está hablando, el audio se
  corta al instante (evento `clear` de Twilio) y se le escucha.
- **Fallbacks**: las peticiones a Claude van con *server-side fallbacks*
  (`fallbacks: "default"`), de modo que si un clasificador de seguridad declina una
  petición, la respuesta se reintenta automáticamente en otro modelo en la misma
  llamada. Si tu cuenta no soporta ese beta, se desactiva solo.

## Requisitos

Cuatro cuentas (todas con plan gratuito o de prueba para empezar):

| Servicio | Para qué | Variable |
|---|---|---|
| [Anthropic](https://platform.claude.com) | El cerebro (Claude) | `ANTHROPIC_API_KEY` |
| [ElevenLabs](https://elevenlabs.io) | La voz femenina natural | `ELEVENLABS_API_KEY` |
| [Deepgram](https://deepgram.com) | Transcripción en vivo | `DEEPGRAM_API_KEY` |
| [Twilio](https://twilio.com) | Las llamadas telefónicas | `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` |

## Puesta en marcha

```bash
pip install -r requirements-voice.txt

# Configura las variables (ver voiceagent/.env.example)
export ANTHROPIC_API_KEY=... ELEVENLABS_API_KEY=... DEEPGRAM_API_KEY=...
export TWILIO_ACCOUNT_SID=... TWILIO_AUTH_TOKEN=... TWILIO_FROM_NUMBER=+1...
export PUBLIC_BASE_URL=https://tu-dominio-publico.com

uvicorn voiceagent.server:app --host 0.0.0.0 --port 8080
```

Twilio necesita alcanzar tu servidor por HTTPS. Para desarrollo:

```bash
ngrok http 8080     # usa la URL https que te dé como PUBLIC_BASE_URL
```

### Conectar el número de Twilio (llamadas entrantes)

En la consola de Twilio → tu número → **Voice Configuration**:

- **A call comes in** → Webhook → `https://TU_URL/voice/incoming` (HTTP POST)
- **Call status changes** → `https://TU_URL/voice/status` (HTTP POST)

### Portal de configuración

Abre `https://TU_URL/portal` (o `http://localhost:8080/portal`). Desde ahí puedes:

- Definir **personalidad**: nombre, empresa, tono, saludo, objetivo de la llamada.
- Cargar los **servicios** con sus precios (la agente nunca inventa cifras).
- Preparar respuestas a **objeciones** comunes.
- Elegir la **voz** de ElevenLabs (con muestra de audio) y ajustar estabilidad/expresividad.
- **Probar por chat** la personalidad antes de gastar minutos de llamada.
- **Lanzar llamadas salientes** y leer las **transcripciones** completas.

Si defines `PORTAL_TOKEN`, el portal pedirá ese token al entrar.

## Consejos para que suene lo más humana posible

- Usa una voz de ElevenLabs **clonada o profesional en español** (las voces
  "Professional Voice Clone" suenan más naturales que las genéricas).
- Modelo TTS `eleven_flash_v2_5`: es el mejor equilibrio latencia/naturalidad.
- Estabilidad ~0.4–0.5 y expresividad ~0.3: demasiada estabilidad suena robótica.
- Escribe el saludo y las respuestas a objeciones **como se habla**, no como se
  escribe ("noventa y nueve dólares", muletillas, frases cortas).
- Prueba con el chat del portal y ajusta la personalidad hasta que te convenza.

## Nota legal

Las llamadas automatizadas de ventas están reguladas (consentimiento previo,
identificación, horarios, listas de exclusión — p. ej. TCPA en EE. UU., LFPDPPP
en México, RGPD en Europa). Asegúrate de cumplir la normativa de tu país y de
obtener el consentimiento necesario antes de llamar. En varios países es
obligatorio informar que la llamada usa un sistema automatizado; ajusta el
saludo si aplica en tu jurisdicción.
