import json
import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.handle.nexusEvents import send_colors, send_event
from core.utils.util import remove_punctuation_and_length
from core.providers.tools.device_mcp import (
    MCPClient,
    send_mcp_initialize_message,
    send_mcp_tools_list_request,
)

TAG = __name__


async def handleHelloMessage(conn: "ConnectionHandler", msg_json):
    """处理hello消息"""
    audio_params = msg_json.get("audio_params")
    if audio_params:
        format = audio_params.get("format")
        conn.logger.bind(tag=TAG).debug(f"客户端音频格式: {format}")
        conn.audio_format = format
        # Annuncia la frequenza con cui il server codifica davvero il TTS (conn.sample_rate),
        # non quella del microfono del dispositivo: altrimenti il dispositivo decodifica a 16 kHz e ricampiona.
        conn.welcome_msg["audio_params"] = {**audio_params, "sample_rate": conn.sample_rate}
    features = msg_json.get("features")
    if features:
        conn.logger.bind(tag=TAG).debug(f"客户端特性: {features}")
        conn.features = features
        if features.get("mcp"):
            conn.logger.bind(tag=TAG).debug("客户端支持MCP")
            conn.mcp_client = MCPClient()
        if features.get("aec"):
            conn.logger.bind(tag=TAG).debug("客户端启用了服务端AEC")
            conn.client_aec = True

    await conn.websocket.send(json.dumps(conn.welcome_msg))
    await send_colors(conn)

    # The device waits for the server hello before processing MCP messages.
    if features and features.get("mcp"):
        asyncio.create_task(send_mcp_initialize_message(conn))
        # 并发预发 tools/list，让帧排在 audio 流之前到达 client
        asyncio.create_task(send_mcp_tools_list_request(conn))


async def checkWakeupWords(conn: "ConnectionHandler", text):
    # Nexus: the board also sends the wake word's audio, so the transcript can be just
    # "Nexus." Nothing to answer: the board keeps listening for the question.
    _, filtered_text = remove_punctuation_and_length(text)
    if filtered_text.lower() not in conn.config.get("wakeup_words", []):
        return False
    await send_event(conn, "nothing")
    return True
