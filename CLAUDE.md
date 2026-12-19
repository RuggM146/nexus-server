# Nexus Voice Assistant — xiaozhi-server

Server per l'assistente vocale Nexus (Waveshare ESP32-S3-AUDIO-Board), derivato da xinnan-tech/xiaozhi-esp32-server.
Firmware: 78/xiaozhi-esp32 (ESP-IDF 6.1), in un repository separato (oggi solo in locale: `C:\Users\nuovoaccount\nexus\xiaozhi-esp32`).

## Server
- `app.py` avvia `core/unified_server.py` (aiohttp, una sola porta `$PORT`): OTA `/xiaozhi/ota/`, WebSocket `/xiaozhi/v1/`, Web Console `/` (`data/web/index.html`), API `/api/config|prompt|mcp|status|chat`.
- Deploy: Render (Docker, piano Free, 512 MB, disco azzerato a ogni riavvio) → https://xiaozhi-server-icnq.onrender.com
- Provider (`data/.config.yaml`): ASR Groq `whisper-large-v3` (lingua `it`), LLM Gemini `gemini-flash-lite-latest` (endpoint OpenAI-compatibile), TTS Edge `it-IT-IsabellaNeural` (gratuito, senza chiave). SiliconFlow abbandonato: chiede un documento cinese e non supporta l'italiano. Niente modelli locali: non stanno in 512 MB.
- Render Free spegne il servizio dopo 15 min senza traffico (riaccensione ~1 min) e azzera il disco: lo tiene sveglio la scheda con il controllo ogni 10 min descritto sotto (firmware: `InitializeServerKeepAwake` nel file della board, `Application::CheckServerWhileIdle`). Un ping del server verso il proprio URL pubblico non bastava: Render lo spegneva lo stesso. Acceso 24/7 usa ~744 delle 750 ore gratuite al mese del workspace.
- Impostazioni dalla console (personalità = chiave `prompt`, modello, temperatura, token, voce): applicate subito e salvate in `data/console.yaml` (`core/console_settings.py`), che vince su `data/.config.yaml`. Con `GITHUB_TOKEN` su Render il file viene committato su main e Render si riaggiorna: prima di pushare dal clone locale fai `git pull`. Le chiavi API non ci finiscono mai.
- Scheda ↔ server: da ferma la scheda rifà il controllo versione (`POST /xiaozhi/ota/`) ogni 10 min. Tiene sveglio Render e nella risposta riceve:
  - il blocco `nexus`: wake word e soglia da `nexus_device`; si riavvia da sola per applicarle;
  - una rete Wi-Fi inviata dal pannello. La password resta solo in memoria (`core/console_settings.py`, mai in `console.yaml`) e va solo alla scheda che si era collegata per ultima;
  - il firmware nuovo, se c'è.
- Aggiornare il firmware via Wi-Fi:
  1. alza `PROJECT_VER` nel `CMakeLists.txt` del firmware e compila;
  2. copia `build/xiaozhi.bin` in `data/bin/esp32-s3-audio-board_<versione>.bin`, cancellando il precedente;
  3. fai commit e push. Entro 10 minuti la scheda, se è ferma, lo scarica da `server.vision_explain` e si riavvia.
- Chat: `core/chat_history.py` tiene la conversazione di ogni scheda tra una connessione e l'altra, finché non passa un'ora di silenzio o cambia la personalità. Sta solo in memoria: si perde a ogni deploy.
- `/api/*` richiede l'header `X-Admin-Token` = `WEB_ADMIN_TOKEN`; senza token risponde solo da localhost. Le chiavi in `GET /api/config` restano mascherate.
- Test: `python -m pytest tests/test_web_console.py -q` (stub dei moduli pesanti, servono solo aiohttp, PyYAML, pytest).

## Segreti
- Mai chiavi API nei file del repository (è pubblico): solo variabili d'ambiente (`GEMINI_API_KEY`, `GROQ_API_KEY`, `WEB_ADMIN_TOKEN`, `GITHUB_TOKEN` fine-grained con solo Contents read/write su questo repository).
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
