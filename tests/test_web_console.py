"""Tests for the Web Console API (core/unified_server.py + core/web_security.py).

The heavy runtime modules (ASR/LLM/TTS providers, connection handler) are
replaced with stubs, so these tests need only aiohttp, PyYAML and pytest.
"""

import asyncio
import importlib
import sys
import types

import pytest
from aiohttp.test_utils import TestClient, TestServer

STUBBED_MODULES = {
    "config.logger": {"setup_logging": lambda *a, **k: None},
    "core.api.ota_handler": {"OTAHandler": object},
    "core.api.vision_handler": {"VisionHandler": object},
    "core.connection": {"ConnectionHandler": object},
    "core.auth": {"AuthManager": object, "AuthenticationError": Exception},
    "core.utils.modules_initialize": {"initialize_modules": lambda *a, **k: {}},
}


class _Logger:
    def bind(self, **kwargs):
        return self

    def info(self, *a, **k):
        pass

    error = warning = info


class SyncGeneratorLLM:
    """Like the OpenAI provider: response() is a synchronous generator."""

    def __init__(self, chunks):
        self.chunks = chunks
        self.calls = []

    def response(self, session_id, dialogue, **kwargs):
        self.calls.append((session_id, dialogue))
        for c in self.chunks:
            yield c


class AsyncGeneratorLLM:
    async def _gen(self):
        for c in ["Ciao", " ", "async"]:
            yield c

    def response(self, session_id, dialogue, **kwargs):
        return self._gen()


class CoroutineLLM:
    async def response(self, session_id, dialogue, **kwargs):
        return "da coroutine"


class FailingLLM:
    def response(self, session_id, dialogue, **kwargs):
        raise RuntimeError("chiave non valida")
        yield  # pragma: no cover


@pytest.fixture
def unified(monkeypatch):
    for name, attrs in STUBBED_MODULES.items():
        mod = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(mod, k, v)
        monkeypatch.setitem(sys.modules, name, mod)
    sys.modules.pop("core.unified_server", None)
    module = importlib.import_module("core.unified_server")
    yield module
    sys.modules.pop("core.unified_server", None)


def make_server(module, llm, config=None):
    server = module.UnifiedServer.__new__(module.UnifiedServer)
    server.config = config or {
        "server": {"auth_key": "jwt-secret"},
        "selected_module": {"LLM": "GeminiLLM", "TTS": "EdgeTTS"},
        "LLM": {"GeminiLLM": {"api_key": "sk-abcdefghijklmnop1234", "model_name": "gemini"}},
        "TTS": {"EdgeTTS": {"voice": "it-IT-IsabellaNeural"}},
    }
    server.logger = _Logger()
    server.config_lock = asyncio.Lock()
    server._llm = llm
    server.last_connected_device = "test"
    server.active_sessions_count = 0
    async def _noop(request):
        from aiohttp import web

        return web.Response(text="ok")

    server.ota_handler = types.SimpleNamespace(
        handle_get=_noop, handle_post=_noop, handle_options=_noop, handle_download=_noop
    )
    server.vision_handler = types.SimpleNamespace(handle_get=_noop, handle_post=_noop, handle_options=_noop)
    return server


async def _client(server):
    client = TestClient(TestServer(server.create_app()))
    await client.start_server()
    return client


TOKEN = {"X-Admin-Token": "s3cret"}


@pytest.fixture(autouse=True)
def admin_token(monkeypatch):
    monkeypatch.setenv("WEB_ADMIN_TOKEN", "s3cret")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


@pytest.mark.parametrize(
    "llm, expected",
    [
        (SyncGeneratorLLM(["Ciao", ", come ", "stai?"]), "Ciao, come stai?"),
        (AsyncGeneratorLLM(), "Ciao async"),
        (CoroutineLLM(), "da coroutine"),
    ],
)
def test_chat_handles_every_llm_return_type(unified, llm, expected):
    async def run():
        client = await _client(make_server(unified, llm))
        try:
            res = await client.post("/api/chat", json={"message": "ciao"}, headers=TOKEN)
            assert res.status == 200
            assert (await res.json())["reply"] == expected
        finally:
            await client.close()

    asyncio.run(run())


def test_chat_passes_session_id_and_system_prompt(unified):
    llm = SyncGeneratorLLM(["ok"])

    async def run():
        client = await _client(make_server(unified, llm))
        try:
            await client.post("/api/chat", json={"message": "domanda"}, headers=TOKEN)
        finally:
            await client.close()

    asyncio.run(run())
    session_id, dialogue = llm.calls[0]
    assert session_id == "web-session"
    assert dialogue[0]["role"] == "system"
    assert dialogue[-1] == {"role": "user", "content": "domanda"}


def test_chat_reports_llm_errors_without_crashing(unified):
    async def run():
        client = await _client(make_server(unified, FailingLLM()))
        try:
            res = await client.post("/api/chat", json={"message": "ciao"}, headers=TOKEN)
            assert res.status == 502
            assert "chiave non valida" in (await res.json())["reply"]
        finally:
            await client.close()

    asyncio.run(run())


def test_api_requires_admin_token(unified):
    async def run():
        client = await _client(make_server(unified, SyncGeneratorLLM(["x"])))
        try:
            for method, path in [("GET", "/api/config"), ("POST", "/api/mcp"), ("POST", "/api/chat")]:
                res = await client.request(method, path, json={})
                assert res.status == 401, path
                res = await client.request(method, path, json={}, headers={"X-Admin-Token": "wrong"})
                assert res.status == 401, path
        finally:
            await client.close()

    asyncio.run(run())


def test_api_refused_from_internet_without_configured_token(unified, monkeypatch):
    monkeypatch.delenv("WEB_ADMIN_TOKEN")

    async def run():
        client = await _client(make_server(unified, SyncGeneratorLLM(["x"])))
        try:
            # Requests through Render's proxy carry X-Forwarded-For
            res = await client.get("/api/config", headers={"X-Forwarded-For": "203.0.113.5"})
            assert res.status == 403
            # Plain localhost (local development) is allowed
            res = await client.get("/api/config")
            assert res.status == 200
        finally:
            await client.close()

    asyncio.run(run())


def test_index_page_stays_public(unified):
    async def run():
        client = await _client(make_server(unified, None))
        try:
            res = await client.get("/")
            assert res.status == 200
        finally:
            await client.close()

    asyncio.run(run())


def test_get_config_masks_secrets(unified):
    async def run():
        client = await _client(make_server(unified, None))
        try:
            res = await client.get("/api/config", headers=TOKEN)
            body = await res.text()
            data = await res.json()
        finally:
            await client.close()
        assert "sk-abcdefghijklmnop1234" not in body
        assert "jwt-secret" not in body
        assert data["LLM"]["GeminiLLM"]["api_key"] == "••••1234"
        assert data["LLM"]["GeminiLLM"]["model_name"] == "gemini"

    asyncio.run(run())


def test_post_config_ignores_masked_key(unified, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    server = make_server(unified, None)

    async def run():
        client = await _client(server)
        try:
            res = await client.post(
                "/api/config",
                json={"api_key": "••••1234", "temperature": 0.3},
                headers=TOKEN,
            )
            assert res.status == 200
        finally:
            await client.close()

    asyncio.run(run())
    llm_cfg = server.config["LLM"]["GeminiLLM"]
    assert llm_cfg["api_key"] == "sk-abcdefghijklmnop1234"
    assert llm_cfg["temperature"] == 0.3


def test_env_secrets_fill_config_and_are_not_saved(monkeypatch):
    from core.web_security import apply_env_secrets, strip_env_secrets

    monkeypatch.setenv("GEMINI_API_KEY", "gemini-from-env")
    monkeypatch.setenv("GROQ_API_KEY", "groq-from-env")
    config = {
        "LLM": {"GeminiLLM": {"api_key": ""}},
        "ASR": {"GroqASR": {"api_key": ""}},
        "TTS": {"EdgeTTS": {"voice": "it-IT-IsabellaNeural"}},
    }
    apply_env_secrets(config)
    assert config["LLM"]["GeminiLLM"]["api_key"] == "gemini-from-env"
    assert config["ASR"]["GroqASR"]["api_key"] == "groq-from-env"

    saved = strip_env_secrets(config)
    assert saved["LLM"]["GeminiLLM"]["api_key"] == ""
    assert saved["ASR"]["GroqASR"]["api_key"] == ""
    assert config["LLM"]["GeminiLLM"]["api_key"] == "gemini-from-env"  # original untouched


def test_voice_tone_is_applied_and_saved(unified, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = make_server(unified, None)

    async def run():
        client = await _client(server)
        try:
            res = await client.post("/api/config", json={
                "voice": "en-US-AndrewMultilingualNeural", "pitch": -8, "rate": -99}, headers=TOKEN)
            assert res.status == 200
        finally:
            await client.close()

    asyncio.run(run())
    assert server.config["TTS"]["EdgeTTS"] == {"voice": "en-US-AndrewMultilingualNeural", "pitch": -8, "rate": -50}
    saved = (tmp_path / "data" / "console.yaml").read_text(encoding="utf-8")
    assert "pitch: -8" in saved and "rate: -50" in saved


def test_prompt_is_the_personality_and_is_saved_without_keys(unified, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = make_server(unified, None)

    async def run():
        client = await _client(server)
        try:
            res = await client.post("/api/prompt", json={"prompt": "  Sei Socrate.  "}, headers=TOKEN)
            data = await res.json()
            assert res.status == 200
            assert data["persisted"] is False and "GITHUB_TOKEN" in data["warning"]
            res = await client.get("/api/prompt", headers=TOKEN)
            assert await res.text() == "Sei Socrate."
            res = await client.post("/api/prompt", json={"prompt": " "}, headers=TOKEN)
            assert res.status == 400
        finally:
            await client.close()

    asyncio.run(run())
    assert server.config["prompt"] == "Sei Socrate."
    saved = (tmp_path / "data" / "console.yaml").read_text(encoding="utf-8")
    assert "Sei Socrate." in saved and "gemini" in saved and "IsabellaNeural" in saved
    assert "sk-abcdefghijklmnop1234" not in saved and "api_key" not in saved


def test_save_settings_commits_to_github(tmp_path, monkeypatch):
    import base64
    import yaml
    from aiohttp import web
    from core import console_settings

    monkeypatch.chdir(tmp_path)
    puts = []

    broken = []

    async def get_file(request):
        if broken:
            return web.json_response({}, status=503)
        if not puts:
            return web.json_response({"message": "Not Found"}, status=404)
        return web.json_response({"sha": "abc", "content": puts[-1]["content"]})

    async def put_file(request):
        assert request.headers["Authorization"] == "Bearer gh-test"
        puts.append(await request.json())
        return web.json_response({}, status=201)

    async def run():
        app = web.Application()
        app.router.add_get("/repos/o/r/contents/data/console.yaml", get_file)
        app.router.add_put("/repos/o/r/contents/data/console.yaml", put_file)
        fake = TestServer(app)
        await fake.start_server()
        monkeypatch.setattr(console_settings, "GITHUB_API", str(fake.make_url("")).rstrip("/"))
        monkeypatch.setenv("GITHUB_TOKEN", "gh-test")
        monkeypatch.setenv("GITHUB_REPO", "o/r")
        config = {"prompt": "Sei Platone.", "selected_module": {"LLM": "L"},
                  "LLM": {"L": {"api_key": "sk-secret-value-123456789", "model_name": "m"}}}
        try:
            assert await console_settings.save_settings(config) is True
            assert await console_settings.save_settings(config) is True  # unchanged: no commit
            # A restart comes back with the old file: the saved one replaces it
            (tmp_path / "data" / "console.yaml").write_text("prompt: vecchio", encoding="utf-8")
            await console_settings.fetch_settings()
            # GitHub was down at start-up: the old settings must not be saved over the newer ones
            broken.append(1)
            with pytest.raises(RuntimeError):
                await console_settings.fetch_settings()
            broken.clear()
            with pytest.raises(RuntimeError):
                await console_settings.save_settings(config)
            await console_settings.fetch_settings()
            assert await console_settings.save_settings(config) is True
        finally:
            await fake.close()

    asyncio.run(run())
    assert len(puts) == 1 and "sha" not in puts[0]
    assert "[skip render]" in puts[0]["message"]  # saving must not restart the server
    assert "Sei Platone." in (tmp_path / "data" / "console.yaml").read_text(encoding="utf-8")
    committed = yaml.safe_load(base64.b64decode(puts[0]["content"]))
    assert committed == {"prompt": "Sei Platone.", "LLM": {"L": {"model_name": "m"}}}


def test_board_settings_and_wifi_handoff(unified, tmp_path, monkeypatch):
    from core import console_settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(console_settings, "pending_wifi", {})
    monkeypatch.setattr(console_settings, "last_device_id", None)
    monkeypatch.setattr(console_settings, "board_state", {"version": None, "last_seen": None, "sd": None})
    server = make_server(unified, None)

    async def run():
        client = await _client(server)
        try:
            for wrong in ({"wake_word": "Ciao 2", "wake_sensitivity": 3}, {"wake_word": "nexus", "wake_sensitivity": 6},
                          {"wake_word": "nexus", "wake_sensitivity": [3]}, {"wake_word": "nexus"}):
                res = await client.post("/api/device", json=wrong, headers=TOKEN)
                assert res.status == 400
            res = await client.post("/api/device", json={"wake_word": " Hey  Nexus ", "wake_sensitivity": 2}, headers=TOKEN)
            assert res.status == 200
            # No board has checked in yet: nowhere to send the network
            res = await client.post("/api/device/wifi", json={"ssid": "Casa", "password": "segreta123"}, headers=TOKEN)
            assert res.status == 409

            assert console_settings.device_settings_for(server.config, "board") == {
                "wake_word": "hey nexus", "wake_threshold": 15, "wake_cutoff": 95, "wake_phonemes": "fm NfKSoS"}
            # Settings saved before the levels existed; "nexus" scores very low in the general model
            old = console_settings.device_settings_for({"nexus_device": {"wake_word": "nexus", "wake_threshold": 2}}, "board")
            assert (old["wake_threshold"], old["wake_cutoff"]) == (2, 90)
            res = await client.post("/api/device/city", json={"city": " "}, headers=TOKEN)
            assert res.status == 400
            res = await client.post("/api/device/city", json={"city": " Milano "}, headers=TOKEN)
            assert res.status == 200
            res = await client.post("/api/device/wifi", json={"ssid": "Casa", "password": "corta"}, headers=TOKEN)
            assert res.status == 400
            res = await client.post("/api/device/wifi", json={"ssid": "Casa", "password": "segreta123"}, headers=TOKEN)
            assert res.status == 200

            res = await client.get("/api/device", headers=TOKEN)
            assert "segreta123" not in await res.text()
            state = await res.json()
            assert state["wake_sensitivity"] == 2 and state["last_seen"] is None and state["sd"] is None
            for songs, sd in ((34, {"present": True, "songs": 34}), (-1, {"present": False, "songs": 0}), (None, None)):
                console_settings.board_seen("2.8.0", songs)
                console_settings.board_seen()  # a conversation: it says nothing about the card
                state = await (await client.get("/api/device", headers=TOKEN)).json()
                assert (state["version"], state["sd"]) == ("2.8.0", sd) and state["last_seen"] > 0
        finally:
            await client.close()

    asyncio.run(run())
    assert server.config["wakeup_words"] == ["heynexus"]
    # Another device does not get the password; the board gets it once
    assert "wifi" not in console_settings.device_settings_for(server.config, "intruder")
    assert "wifi" not in console_settings.device_settings_for(server.config, "intruder")
    assert console_settings.device_settings_for(server.config, "board")["wifi"] == {
        "ssid": "Casa", "password": "segreta123"}
    assert "wifi" not in console_settings.device_settings_for(server.config, "board")
    saved = (tmp_path / "data" / "console.yaml").read_text(encoding="utf-8")
    assert "hey nexus" in saved and "Milano" in saved and "segreta123" not in saved


def test_italian_wake_word_phonemes():
    from core.console_settings import italian_phonemes

    assert italian_phonemes("ehi socrate") == "fm SbKRnTf"
    assert italian_phonemes("ciao maggiordomo") == "pnb MnqbRDbMb"  # silent i, double g
    assert italian_phonemes("gnocchi figlio quadro") == "NYbKm FmLYb KWnDRb"


def test_tool_catalog(unified, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    server = make_server(unified, None, {
        "selected_module": {"Intent": "function_call"},
        "Intent": {"function_call": {"functions": ["get_weather", "hass_state"]}},
    })

    async def run():
        client = await _client(server)
        try:
            tools = {t["id"]: t for t in (await (await client.get("/api/tools", headers=TOKEN)).json())["tools"]}
            assert tools["get_weather"]["enabled"] and not tools["play_radio"]["enabled"]
            assert not tools["web_search"]["available"]  # no TAVILY_API_KEY
            res = await client.post("/api/tools", json={"enabled": ["play_radio", "rm -rf"]}, headers=TOKEN)
            assert res.status == 400
            res = await client.post("/api/tools", json={"enabled": ["get_news", "play_radio"]}, headers=TOKEN)
            assert res.status == 200
        finally:
            await client.close()

    assert "Intent" not in unified.console_settings.extract_settings(server.config)  # not chosen yet
    asyncio.run(run())
    # Outside the catalog stays; catalog tools in catalog order
    assert server.config["Intent"]["function_call"]["functions"] == ["hass_state", "play_radio", "get_news"]
    assert "play_radio" in (tmp_path / "data" / "console.yaml").read_text(encoding="utf-8")
