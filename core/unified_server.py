import os
import json
import asyncio
import inspect
from aiohttp import web
from typing import Dict, Any, List

from config.logger import setup_logging
from core.api.ota_handler import OTAHandler
from core.api.vision_handler import VisionHandler
from core.connection import ConnectionHandler
from core.auth import AuthManager, AuthenticationError
from core.utils.modules_initialize import initialize_modules
from core.chat_history import get_chat_history, list_chats, record_chat_message
from core import console_settings
from core.console_settings import save_settings
from core.web_security import (
    admin_api_middleware,
    is_masked,
    mask_secrets,
)

TAG = __name__

# Max seconds to wait for the LLM in the web chat before answering with an error.
WEB_CHAT_TIMEOUT_S = 45
# Previous web-chat turns sent to the LLM as context.
WEB_CHAT_CONTEXT_MESSAGES = 6


def _drain_llm_chunks(chunks) -> str:
    """Consumes a synchronous LLM stream. Runs in a worker thread so the
    blocking HTTP reads never stall the event loop (and the device audio)."""
    parts: List[str] = []
    for chunk in chunks:
        # response_with_functions() yields (content, tool_calls) tuples
        if isinstance(chunk, tuple):
            chunk = chunk[0]
        if chunk:
            parts.append(str(chunk))
    return "".join(parts)


async def collect_llm_reply(llm, session_id: str, dialogue: List[Dict[str, str]]) -> str:
    """Returns the full text of llm.response(), whatever the provider returns:
    a sync generator, an async generator, a coroutine or a plain string."""
    result = llm.response(session_id, dialogue)
    if inspect.isawaitable(result):
        result = await result
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if hasattr(result, "__aiter__"):
        parts = []
        async for chunk in result:
            if isinstance(chunk, tuple):
                chunk = chunk[0]
            if chunk:
                parts.append(str(chunk))
        return "".join(parts)
    if hasattr(result, "__iter__"):
        return await asyncio.to_thread(_drain_llm_chunks, result)
    return str(result)

class AiohttpWsAdapter:
    """Adapts aiohttp.web.WebSocketResponse to match websockets.ServerConnection interface"""
    def __init__(self, ws: web.WebSocketResponse, request: web.Request):
        self._ws = ws
        self.request = type("Req", (), {
            "headers": dict(request.headers),
            "path": request.path_qs,
            "query": dict(request.query),
        })()
        self.remote_address = request.remote

    @property
    def closed(self) -> bool:
        return self._ws.closed

    @property
    def state(self):
        class State:
            name = "OPEN" if not self._ws.closed else "CLOSED"
        return State()

    async def send(self, data):
        if self._ws.closed:
            return
        if isinstance(data, str):
            await self._ws.send_str(data)
        elif isinstance(data, (bytes, bytearray)):
            await self._ws.send_bytes(data)

    async def close(self, code=1000, reason=""):
        if not self._ws.closed:
            msg = reason.encode("utf-8") if isinstance(reason, str) else (reason or b"")
            await self._ws.close(code=code, message=msg)

    def __aiter__(self):
        return self

    async def __anext__(self):
        msg = await self._ws.receive()
        if msg.type == web.WSMsgType.TEXT:
            return msg.data
        elif msg.type == web.WSMsgType.BINARY:
            return msg.data
        elif msg.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSING, web.WSMsgType.CLOSED):
            raise StopAsyncIteration
        elif msg.type == web.WSMsgType.ERROR:
            raise StopAsyncIteration
        return msg.data


class UnifiedServer:
    def __init__(self, config: dict):
        self.config = config
        self.logger = setup_logging(config)
        self.config_lock = asyncio.Lock()

        # Initialize core AI modules
        modules = initialize_modules(
            self.logger,
            self.config,
            "VAD" in self.config.get("selected_module", {}),
            "ASR" in self.config.get("selected_module", {}),
            "LLM" in self.config.get("selected_module", {}),
            False,
            "Memory" in self.config.get("selected_module", {}),
            "Intent" in self.config.get("selected_module", {}),
        )
        self._vad = modules.get("vad")
        self._asr = modules.get("asr")
        self._llm = modules.get("llm")
        self._memory = modules.get("memory")
        self._intent = modules.get("intent")

        # Handlers
        self.ota_handler = OTAHandler(config)
        self.vision_handler = VisionHandler(config)

        # Auth
        auth_config = self.config["server"].get("auth", {})
        self.auth_enable = auth_config.get("enabled", False)
        self.allowed_devices = set(auth_config.get("allowed_devices", []))
        secret_key = self.config["server"].get("auth_key", "default-key")
        expire_seconds = auth_config.get("expire_seconds", None)
        self.auth = AuthManager(secret_key=secret_key, expire_seconds=expire_seconds)

        self.last_connected_device = "90:70:69:eb:12:60"
        self.active_sessions_count = 0

    async def handle_index(self, request: web.Request) -> web.Response:
        html_path = os.path.join(os.getcwd(), "data", "web", "index.html")
        if os.path.exists(html_path):
            with open(html_path, "r", encoding="utf-8") as f:
                content = f.read()
            return web.Response(text=content, content_type="text/html", charset="utf-8")
        return web.Response(text="<h1>Nexus</h1>", content_type="text/html")

    async def handle_get_config(self, request: web.Request) -> web.Response:
        # Never send API keys to the browser in clear text.
        return web.json_response(mask_secrets(self.config))

    async def handle_post_config(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
            async with self.config_lock:
                selected = self.config.get("selected_module", {})
                llm = self.config.get("LLM", {}).get(selected.get("LLM"))
                tts = self.config.get("TTS", {}).get(selected.get("TTS"))

                # Update the selected LLM
                if llm is not None:
                    if "model_name" in data:
                        llm["model_name"] = data["model_name"]
                    if "temperature" in data:
                        llm["temperature"] = float(data["temperature"])
                    if "max_tokens" in data:
                        llm["max_tokens"] = int(data["max_tokens"])
                    if data.get("api_key") and not is_masked(data["api_key"]):
                        llm["api_key"] = data["api_key"]

                # Update the selected TTS voice
                if "voice" in data and tts is not None:
                    tts["voice"] = data["voice"]
                for key in ("pitch", "rate"):  # Edge TTS: Hz and %, below zero = deeper, slower
                    if key in data and tts is not None:
                        tts[key] = max(-50, min(50, int(data[key])))

                # Re-initialize modules
                modules = initialize_modules(
                    self.logger,
                    self.config,
                    False,
                    False,
                    True,
                    False,
                    False,
                    False,
                )
                if "llm" in modules:
                    self._llm = modules["llm"]

                result = await self._persist_settings()

            self.logger.bind(tag=TAG).info("Config updated from Web Manager")
            return web.json_response(result)
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"Error updating config: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def _persist_settings(self) -> dict:
        """Saves the console settings; tells the page whether they survive a restart."""
        try:
            if await save_settings(self.config):
                return {"success": True, "persisted": True}
            warning = "Applicato, ma senza GITHUB_TOKEN su Render si perde al prossimo riavvio."
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"Saving console settings to GitHub failed: {e}")
            warning = f"Applicato, ma non salvato su GitHub ({e}): si perde al prossimo riavvio."
        return {"success": True, "persisted": False, "warning": warning}

    async def handle_get_prompt(self, request: web.Request) -> web.Response:
        # The personality: rendered as {{base_prompt}} inside agent-base-prompt.txt
        return web.Response(text=self.config.get("prompt", ""), content_type="text/plain", charset="utf-8")

    async def handle_post_prompt(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "JSON atteso"}, status=400)
        prompt = data.get("prompt") if isinstance(data, dict) else None
        if not isinstance(prompt, str) or not prompt.strip():
            return web.json_response({"success": False, "error": "Il prompt è vuoto"}, status=400)
        async with self.config_lock:
            # New connections copy self.config, so the next conversation uses it
            self.config["prompt"] = prompt.strip()
            result = await self._persist_settings()
        self.logger.bind(tag=TAG).info("Personality prompt updated from Web Manager")
        return web.json_response(result)

    async def handle_get_device(self, request: web.Request) -> web.Response:
        wifi = console_settings.pending_wifi
        device = self.config.get("nexus_device") or {}
        return web.json_response({
            "wake_word": device.get("wake_word", ""),
            "wake_sensitivity": device.get("wake_sensitivity", 3),
            **console_settings.board_state,
            "city": self.config.get("plugins", {}).get("get_weather", {}).get("default_location", ""),
            "device_id": console_settings.last_device_id,
            # never the password
            "wifi": {k: wifi[k] for k in ("ssid", "device_id", "delivered_at") if k in wifi} or None,
        })

    async def handle_post_device(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "JSON atteso"}, status=400)
        data = data if isinstance(data, dict) else {}
        wake_word = " ".join(str(data.get("wake_word", "")).lower().split())
        sensitivity = data.get("wake_sensitivity")
        error = console_settings.wake_word_error(wake_word, sensitivity)
        if error:
            return web.json_response({"success": False, "error": error}, status=400)
        async with self.config_lock:
            self.config["nexus_device"] = {"wake_word": wake_word, "wake_sensitivity": sensitivity}
            # The board sends the wake word as text: the server stays silent on it (listenMessageHandler)
            self.config["wakeup_words"] = [wake_word.replace(" ", "")]
            result = await self._persist_settings()
        return web.json_response(result)

    async def handle_post_city(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "JSON atteso"}, status=400)
        city = data.get("city") if isinstance(data, dict) else None
        error = console_settings.city_error(city)
        if error:
            return web.json_response({"success": False, "error": error}, status=400)
        async with self.config_lock:
            self.config.setdefault("plugins", {}).setdefault("get_weather", {})["default_location"] = city.strip()
            result = await self._persist_settings()
        return web.json_response(result)

    async def handle_get_tools(self, request: web.Request) -> web.Response:
        return web.json_response({"tools": console_settings.tool_catalog(self.config)})

    async def handle_post_tools(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "JSON atteso"}, status=400)
        async with self.config_lock:
            error = console_settings.set_enabled_tools(
                self.config, data.get("enabled") if isinstance(data, dict) else None)
            if error:
                return web.json_response({"success": False, "error": error}, status=400)
            result = await self._persist_settings()
        return web.json_response(result)

    async def handle_get_chats(self, request: web.Request) -> web.Response:
        return web.json_response({"chats": list_chats()})

    async def handle_post_device_wifi(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "JSON atteso"}, status=400)
        data = data if isinstance(data, dict) else {}
        ssid, password = data.get("ssid"), data.get("password", "")
        error = console_settings.wifi_error(ssid, password)
        if error:
            return web.json_response({"success": False, "error": error}, status=400)
        if not console_settings.last_device_id:
            return web.json_response(
                {"success": False, "error": "La scheda non si è ancora collegata: accendila e riprova."}, status=409
            )
        console_settings.pending_wifi.clear()
        console_settings.pending_wifi.update(
            {"ssid": ssid, "password": password, "device_id": console_settings.last_device_id}
        )
        return web.json_response({"success": True})

    async def handle_get_mcp(self, request: web.Request) -> web.Response:
        mcp_paths = [
            os.path.join(os.getcwd(), "data", ".mcp_server_settings.json"),
            os.path.join(os.getcwd(), "mcp_server_settings.json"),
        ]
        for p in mcp_paths:
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8") as f:
                    try:
                        return web.json_response(json.load(f))
                    except Exception:
                        pass
        return web.json_response({"mcpServers": {}})

    async def handle_post_mcp(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
            mcp_path = os.path.join(os.getcwd(), "data", ".mcp_server_settings.json")
            with open(mcp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            self.logger.bind(tag=TAG).info("MCP settings updated from Web Manager")
            return web.json_response({"success": True})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_get_status(self, request: web.Request) -> web.Response:
        return web.json_response({
            "online": True,
            "device_id": self.last_connected_device,
            "active_sessions": self.active_sessions_count,
            "history": get_chat_history()
        })

    async def handle_post_chat(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError("JSON object expected")
        except Exception:
            return web.json_response({"reply": "Richiesta non valida (JSON atteso)."}, status=400)
        message = str(data.get("message", "")).strip()
        if not message:
            return web.json_response({"reply": "Messaggio vuoto."}, status=400)

        if not self._llm:
            return web.json_response(
                {"reply": "LLM non inizializzato: controlla la configurazione e la chiave API."},
                status=503,
            )

        system_prompt = self.config.get("prompt") or "You are a helpful assistant."

        # Short context: the last turns of the shared chat history
        context = [
            {"role": m["role"], "content": m["content"]}
            for m in get_chat_history()[-WEB_CHAT_CONTEXT_MESSAGES:]
            if m.get("role") in ("user", "assistant")
        ]
        dialogue = [{"role": "system", "content": system_prompt}, *context,
                    {"role": "user", "content": message}]
        record_chat_message("user", message)

        try:
            full_reply = await asyncio.wait_for(
                collect_llm_reply(self._llm, "web-session", dialogue),
                timeout=WEB_CHAT_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            self.logger.bind(tag=TAG).error(f"Web chat: LLM timeout after {WEB_CHAT_TIMEOUT_S}s")
            return web.json_response(
                {"reply": f"L'LLM non ha risposto entro {WEB_CHAT_TIMEOUT_S} secondi."},
                status=504,
            )
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"Error in web chat: {type(e).__name__}: {e}")
            return web.json_response(
                {"reply": f"Errore durante l'elaborazione: {type(e).__name__}: {e}"},
                status=502,
            )

        clean_reply = full_reply.strip() or "Nessuna risposta."
        record_chat_message("assistant", clean_reply)
        return web.json_response({"reply": clean_reply})

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        adapter = AiohttpWsAdapter(ws, request)

        device_id = request.headers.get("device-id") or request.query.get("device-id")
        if device_id:
            self.last_connected_device = device_id
            console_settings.board_seen()
            adapter.request.headers["device-id"] = device_id
        if "client-id" in request.query:
            adapter.request.headers["client-id"] = request.query["client-id"]
        if "authorization" in request.query:
            adapter.request.headers["authorization"] = request.query["authorization"]

        self.logger.bind(tag=TAG).info(f"WebSocket client connection established for device: {device_id}")
        self.active_sessions_count += 1

        handler = ConnectionHandler(
            self.config,
            self._vad,
            self._asr,
            self._llm,
            self._memory,
            self._intent,
            self,
        )

        try:
            await handler.handle_connection(adapter)
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"WebSocket connection error: {e}")
        finally:
            self.active_sessions_count = max(0, self.active_sessions_count - 1)
            await adapter.close()

        return ws

    def create_app(self) -> web.Application:
        # /api/* (config, prompt, MCP, chat) requires WEB_ADMIN_TOKEN
        app = web.Application(middlewares=[admin_api_middleware])

        # Web Manager & REST APIs
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/api/config", self.handle_get_config)
        app.router.add_post("/api/config", self.handle_post_config)
        app.router.add_get("/api/prompt", self.handle_get_prompt)
        app.router.add_post("/api/prompt", self.handle_post_prompt)
        app.router.add_get("/api/device", self.handle_get_device)
        app.router.add_post("/api/device", self.handle_post_device)
        app.router.add_post("/api/device/wifi", self.handle_post_device_wifi)
        app.router.add_post("/api/device/city", self.handle_post_city)
        app.router.add_get("/api/chats", self.handle_get_chats)
        app.router.add_get("/api/tools", self.handle_get_tools)
        app.router.add_post("/api/tools", self.handle_post_tools)
        app.router.add_get("/api/mcp", self.handle_get_mcp)
        app.router.add_post("/api/mcp", self.handle_post_mcp)
        app.router.add_get("/api/status", self.handle_get_status)
        app.router.add_post("/api/chat", self.handle_post_chat)

        # OTA endpoints (for ESP32 hardware handshake)
        app.router.add_get("/xiaozhi/ota/", self.ota_handler.handle_get)
        app.router.add_post("/xiaozhi/ota/", self.ota_handler.handle_post)
        app.router.add_options("/xiaozhi/ota/", self.ota_handler.handle_options)
        app.router.add_get("/xiaozhi/ota/download/{filename}", self.ota_handler.handle_download)
        app.router.add_options("/xiaozhi/ota/download/{filename}", self.ota_handler.handle_options)

        # Vision endpoints
        app.router.add_get("/mcp/vision/explain", self.vision_handler.handle_get)
        app.router.add_post("/mcp/vision/explain", self.vision_handler.handle_post)
        app.router.add_options("/mcp/vision/explain", self.vision_handler.handle_options)

        # WebSocket endpoints (Audio stream for ESP32)
        app.router.add_get("/xiaozhi/v1/", self.handle_ws)
        app.router.add_get("/ws", self.handle_ws)

        return app
