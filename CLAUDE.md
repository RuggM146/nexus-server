# Nexus Voice Assistant — nexus-server

Server per l'assistente vocale Nexus (Waveshare ESP32-S3-AUDIO-Board), derivato da xinnan-tech/xiaozhi-esp32-server.
Firmware: fork https://github.com/RuggM146/nexus-firmware di 78/xiaozhi-esp32 (ESP-IDF 6.1; clone locale `C:\Users\nuovoaccount\nexus\xiaozhi-esp32`, remote `upstream` = 78/xiaozhi-esp32). A ogni modifica del firmware: commit e push su `origin main`.

## Server
- `app.py` avvia `core/unified_server.py` (aiohttp, una sola porta `$PORT`): OTA `/xiaozhi/ota/`, WebSocket `/xiaozhi/v1/`, Web Console `/` (`data/web/index.html`), API `/api/config|prompt|mcp|status|chat`.
- Deploy: Render, servizio `nexus-server` (Docker, piano Free, 512 MB, disco azzerato a ogni riavvio) → https://xiaozhi-server-icnq.onrender.com (l'indirizzo onrender non si può rinominare: per cambiarlo serve un servizio nuovo). Ora italiana: `TZ=Europe/Rome` nel Dockerfile.
- Provider (`data/.config.yaml`): ASR Groq `whisper-large-v3` (lingua `it`), LLM Gemini `gemini-3.1-flash-lite` (endpoint OpenAI-compatibile; `gemini-flash-lite-latest` tiene in coda le domande anche 3-5 s), TTS Edge (gratuito, senza chiave): voce e tono (`pitch` in Hz, `rate` in %) scelti dal pannello; oltre alle italiane Diego e Isabella, le voci `*MultilingualNeural` di Edge parlano italiano con un leggero accento. SiliconFlow abbandonato: chiede un documento cinese e non supporta l'italiano. Niente modelli locali: non stanno in 512 MB.
  - Modello di riserva (`LLM.GeminiLLM.backup`, Groq `openai/gpt-oss-120b`, stessa `GROQ_API_KEY` dell'ASR): interviene se Gemini non comincia a rispondere entro 0,9 s o dà errore (`core/providers/llm/openai/openai.py`). Il piano gratuito di Groq ha pochi token al minuto: non usarlo come modello principale.
- Render Free spegne il servizio dopo 15 min senza traffico (riaccensione ~1 min) e azzera il disco: lo tiene sveglio la scheda con il controllo ogni 10 min descritto sotto (firmware: `InitializeServerKeepAwake` nel file della board, `Application::CheckServerWhileIdle`). Un ping del server verso il proprio URL pubblico non bastava: Render lo spegneva lo stesso. Acceso 24/7 usa ~744 delle 750 ore gratuite al mese del workspace.
- Impostazioni dalla console (personalità = chiave `prompt`, modello, temperatura, token, voce): applicate subito e salvate in `data/console.yaml` (`core/console_settings.py`), che vince su `data/.config.yaml`. Con `GITHUB_TOKEN` su Render il file viene committato su main con `[skip render]`: il server non riparte, e a ogni avvio riscarica il file da GitHub (`fetch_settings`). Prima di pushare dal clone locale fai `git pull`. Le chiavi API non ci finiscono mai.
- Scheda ↔ server: da ferma la scheda rifà il controllo versione (`POST /xiaozhi/ota/`) ogni 10 min. Tiene sveglio Render e nella risposta riceve:
  - il blocco `nexus`: wake word e sensibilità (1-5 dal pannello) tradotte in `wake_threshold` per il modello generico e `wake_cutoff` per quello addestrato su «nexus», più `wake_phonemes`, la lettura all'italiana (`italian_phonemes` in `core/console_settings.py`, alfabeto di esp-sr `multinet_g2p.py`): la scheda registra entrambe le pronunce e si riavvia da sola per applicarle;
  - una rete Wi-Fi inviata dal pannello. La password resta solo in memoria (`core/console_settings.py`, mai in `console.yaml`) e va solo alla scheda che si era collegata per ultima;
  - il firmware nuovo, se c'è.
  Nella richiesta la scheda dice anche la versione del firmware e quante canzoni ha la microSD (`board.sd_songs`, -1 = assente): il pannello le mostra (`/api/device`).
- Aggiornare il firmware via Wi-Fi:
  1. alza `PROJECT_VER` nel `CMakeLists.txt` del firmware e compila;
  2. copia `build/xiaozhi.bin` in `data/bin/esp32-s3-audio-board_<versione>.bin`, cancellando il precedente;
  3. fai commit e push. Entro 10 minuti la scheda, se è ferma, lo scarica da `server.vision_explain` e si riavvia (o subito, riavviandola: `python -m esptool --chip esp32s3 -p COM5 --after hard-reset chip-id`, non scrive niente).
  - Via USB non usare `idf.py app-flash`: scrive ota_0, ma dopo un aggiornamento via Wi-Fi la scheda parte da ota_1 e resta sul firmware vecchio.
- Wake word: MultiNet7 inglese; una parola sola («nexus») prende punteggi 0,01-0,02, quasi come il rumore (0,011), da qui la soglia 2; due parole dette all'inglese arrivano a 0,15-0,27. La scheda non manda l'audio della wake word (`CONFIG_SEND_WAKE_WORD_DATA` spento: il server lo trascriveva, «Lexus»), e una trascrizione uguale a una `wakeup_words` non ha risposta (`checkWakeupWords`).
- Ascolto (firmware `StartFollowUpWindow`): dopo la wake word o K2 5 s per iniziare a parlare; dopo una risposta 5 s se era una domanda, altrimenti 2; mentre sente voce al massimo 15 s.
- Sveglie e timer: strumenti della scheda (`self.alarm.set_timer|set_alarm|list|cancel_all`, nel file della board), salvati in NVS: suonano anche senza server e dopo un riavvio; il suono dura un minuto o finché si preme K2.
- Chat: `core/chat_history.py` tiene la conversazione di ogni scheda tra una connessione e l'altra, finché non passa un'ora di silenzio, cambia la personalità o l'utente dice «nuova conversazione» (strumento `nuova_conversazione`). Le chat chiuse vanno nell'archivio (`/api/chats`, sezione Conversazioni, scaricabile). Tutto solo in memoria: si perde a ogni deploy.
- Strumenti: catalogo nel pannello (sezione Strumenti, `TOOL_CATALOG` in `core/console_settings.py`, `/api/tools`). Finché il catalogo non viene salvato valgono i default di `data/.config.yaml`; dopo, `console.yaml` tiene `tools_chosen` e la lista `Intent.function_call.functions`.
  - `get_weather`: Open-Meteo, e se rifiuta MET Norway (Render condivide l'indirizzo con altri e i limiti gratuiti finiscono); senza chiavi; città dal pannello = `plugins.get_weather.default_location`, usata anche come posizione nel prompt.
  - `play_radio`: Radio Browser, senza chiave. Il plugin mette l'URL del flusso come "file" nella coda TTS; `stream_url_to_opus` (`core/utils/util.py`, ffmpeg `-re`) lo suona finché arriva un'interruzione, una nuova risposta o passano 2 ore (un thread uccide ffmpeg anche se il flusso si è bloccato). Sulla scheda la wake word è spenta mentre parla (niente AEC: sentiva la propria voce come «Nexus» e si interrompeva): si ferma con K2.
  - `get_news`: feed RSS dell'ANSA. `play_podcast`: elenco di Apple e feed RSS. `get_football`: API non documentata di ESPN. `convert_currency`: cambi BCE da Frankfurter. Gli strumenti hanno 6 s in tutto (`MAX_S` in `plugins_func/functions/_shared.py`) e un solo contesto SSL: crearlo costa 2 s della CPU di Render.
  - `web_search`: Tavily, attivo solo con `TAVILY_API_KEY` su Render.
  - `nuova_conversazione`. La musica dell'utente sta sulla microSD della scheda (`self.music.*`), non sul server.
  - Tolto `change_role` (personaggi cinesi). Nessun server MCP esterno attivo: `mcp_server_settings.json` è solo l'esempio di upstream.
- Domanda: la trascrizione parte alla prima pausa di 0,4 s e si butta se la voce riprende (`EARLY_PAUSE_MS` in `core/providers/asr/base.py`); le pause si misurano sull'audio ricevuto, non sull'orologio, così un intoppo della rete non taglia la frase.
- Voce: ogni frase della risposta va a Edge TTS appena è pronta, fino a 3 in parallelo (`_prefetch`/`_emit_ready` in `core/providers/tts/base.py`), e parte in ordine: una alla volta lasciavano 1-2 s di silenzio tra una frase e l'altra. Edge manda già Opus (`core/providers/tts/edge.py`), girato alla scheda mentre arriva e senza ffmpeg: la conversione da MP3 costava 1 s a frase su Render.
- Tempi: nel log `Seconds from the question` (modello, prima frase, voce, primo audio) e `Heard in`. Dopo ogni deploy fai una domanda a voce intera e controlla che arrivi audio, non solo testo.
- `/api/*` richiede l'header `X-Admin-Token` = `WEB_ADMIN_TOKEN`; senza token risponde solo da localhost. Le chiavi in `GET /api/config` restano mascherate.
- Test: `python -m pytest tests/test_web_console.py tests/test_chat_memory.py tests/test_tools.py tests/test_audio_pipeline.py -q` (stub dei moduli pesanti, servono solo aiohttp, PyYAML, pytest).

## Segreti
- Mai chiavi API nei file del repository (è pubblico): solo variabili d'ambiente (`GEMINI_API_KEY`, `GROQ_API_KEY`, `TAVILY_API_KEY` facoltativa, `WEB_ADMIN_TOKEN`, `GITHUB_TOKEN` fine-grained con solo Contents read/write su questo repository), lette in `core/web_security.py` (`ENV_SECRET_PATHS`).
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
