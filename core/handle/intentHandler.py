import json
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.utils.dialogue import Message
from core.providers.tts.dto.dto import ContentType
from core.handle.abortHandle import handleAbortMessage
from core.handle.helloHandle import checkWakeupWords
from core.handle.sendAudioHandle import send_stt_message
from core.utils.util import remove_punctuation_and_length
from core.providers.tts.dto.dto import TTSMessageDTO, SentenceType

TAG = __name__


async def handle_user_intent(conn: "ConnectionHandler", text):
    # 预处理输入文本，处理可能的JSON格式
    try:
        if text.strip().startswith("{") and text.strip().endswith("}"):
            parsed_data = json.loads(text)
            if isinstance(parsed_data, dict) and "content" in parsed_data:
                text = parsed_data["content"]  # 提取content用于意图分析
                conn.current_speaker = parsed_data.get("speaker")  # 保留说话人信息
    except (json.JSONDecodeError, TypeError):
        pass

    # 检查是否有明确的退出命令
    _, filtered_text = remove_punctuation_and_length(text)
    if await check_direct_exit(conn, text):
        return True

    # 检查是否是唤醒词
    if await checkWakeupWords(conn, filtered_text):
        return True

    return False  # the model decides by itself which tool to call


async def check_direct_exit(conn: "ConnectionHandler", text):
    """检查是否有明确的退出命令"""
    if not is_exit(text, conn.cmd_exit):
        return False
    conn.logger.bind(tag=TAG).info("识别到明确的退出命令")
    await send_stt_message(conn, text)
    await handleAbortMessage(conn)  # its "stop": closed while it "speaks", the board reports a missing server
    await conn.close()
    return True


def is_exit(text, commands):
    """"Basta.", "Ehi Nexus, basta, grazie", but not "Basta, metti la radio"; "smettila" always."""
    said = []
    for clause in re.split(r"[.,;:!?…]+", text.lower()):
        words = clause.split()
        while words and words[0] in ("ehi", "hey", "oh", "no", "ok", "dai", "nexus", "e"):
            words.pop(0)
        if words:
            said.append("".join(words))
    return "smettila" in said or "staizitto" in said or (
        any(clause in commands for clause in said)
        and all(clause in commands or clause in ("grazie", "ciao") for clause in said))


def speak_txt(conn: "ConnectionHandler", text):
    sentence_id = conn.sentence_id  # once: an interruption meanwhile changes it
    # 记录文本到 sentence_id 映射
    conn.tts.store_tts_text(sentence_id, text)

    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=sentence_id,
            sentence_type=SentenceType.FIRST,
            content_type=ContentType.ACTION,
        )
    )
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=text, sentence_id=sentence_id)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=sentence_id,
            sentence_type=SentenceType.LAST,
            content_type=ContentType.ACTION,
        )
    )
    conn.dialogue.put(Message(role="assistant", content=text))
