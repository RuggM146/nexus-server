# Nexus Voice Assistant — xiaozhi-server

Server per l'assistente vocale Nexus (Waveshare ESP32-S3-AUDIO-Board), derivato da xinnan-tech/xiaozhi-esp32-server.
Firmware: 78/xiaozhi-esp32 (ESP-IDF 5.x), in un repository separato.

## Server
- `app.py` avvia `core/unified_server.py` (aiohttp, una sola porta `$PORT`): OTA `/xiaozhi/ota/`, WebSocket `/xiaozhi/v1/`, Web Console `/` (`data/web/index.html`), API `/api/config|prompt|mcp|status|chat`.
- Deploy: Render (Docker, piano Free, 512 MB, disco azzerato a ogni riavvio) → https://xiaozhi-server-icnq.onrender.com
- Provider (`data/.config.yaml`): ASR Groq `whisper-large-v3-turbo` (lingua `it`), LLM Gemini `gemini-flash-lite-latest` (endpoint OpenAI-compatibile), TTS Edge `it-IT-IsabellaNeural` (gratuito, senza chiave). SiliconFlow abbandonato: chiede un documento cinese e non supporta l'italiano. Niente modelli locali: non stanno in 512 MB.
- `/api/*` richiede l'header `X-Admin-Token` = `WEB_ADMIN_TOKEN`; senza token risponde solo da localhost. Le chiavi in `GET /api/config` restano mascherate.
- Test: `python -m pytest tests/test_web_console.py -q` (stub dei moduli pesanti, servono solo aiohttp, PyYAML, pytest).

## Segreti
- Mai chiavi API nei file del repository (è pubblico): solo variabili d'ambiente (`GEMINI_API_KEY`, `GROQ_API_KEY`, `WEB_ADMIN_TOKEN`).
- L'hook `.claude/hooks/no_secrets.py` blocca le scritture che contengono chiavi `sk-`, `gsk_` o `AIza`.

## Hardware (per il firmware)
- ESP32-S3R8, 16 MB flash, 8 MB PSRAM OPI, USB su COM5.
- I2C SDA 11 / SCL 10: ES8311 DAC 0x18, ES7210 ADC 0x40, TCA9555 0x20, PCF85063 RTC 0x51.
- I2S: MCLK 12, BCLK 13, WS 14, DIN 15, DOUT 16.
- LED: 7× WS2812B su GPIO 38.
- Ampli NS4150B: PA_EN = EXIO8 del TCA9555 (Port 1 bit 0).
- Tasti attivi bassi sulla Port 1 del TCA9555: K1 = EXIO9 (Vol+), K2 = EXIO10 (PTT), K3 = EXIO11 (Vol−). BOOT = GPIO 0.
- NVS custom a 0x9000 (`nvs_custom.csv` → `nvs_custom.bin`): Wi-Fi e URL OTA/WebSocket.
- Backup firmware di fabbrica v2.4.2: `..\vexa_esp32s3\firmware_backup\factory_v2.4.2_official\`.
