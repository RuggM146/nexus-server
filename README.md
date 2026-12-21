# Nexus Server

The server behind **Nexus**, a desk voice assistant on a Waveshare ESP32-S3-AUDIO-Board
(firmware: [nexus-firmware](https://github.com/RuggM146/nexus-firmware)). It listens to the
board over a WebSocket, understands the question, answers with the voice of Socrates, Plato or
any character you write, and is set up from a web page.

- **Speech to text**: Groq `whisper-large-v3`
- **Answers and tools**: Google Gemini, with a Groq model as a backup
- **Voice**: Edge TTS (Italian and multilingual voices)
- **Tools**: weather, radio, podcasts, relaxing sounds, news, football, currencies, web search
- **Web console** at `/`: character, voice, tools, conversations, board settings

It is made to run on Render's free plan (Docker, 512 MB). API keys are only read from the
environment: `GEMINI_API_KEY`, `GROQ_API_KEY`, `WEB_ADMIN_TOKEN`, and optionally
`TAVILY_API_KEY` (web search) and `GITHUB_TOKEN` (keeps the console's settings in
`data/console.yaml`). `CLAUDE.md` explains how everything fits together.

Tests: `python -m pytest tests/test_web_console.py tests/test_chat_memory.py tests/test_tools.py tests/test_audio_pipeline.py -q`

Derived from [xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server) (MIT license).
