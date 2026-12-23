import io
import wave
import uuid
import time
import queue
import re
import asyncio
import traceback
import threading

from abc import ABC, abstractmethod
from config.logger import setup_logging
from core import watch
from core.handle.receiveAudioHandle import startToChat
from core.handle.intentHandler import speak_txt
from core.handle.nexusEvents import send_event
from core.handle.sendAudioHandle import send_stt_message
from core.utils.util import get_system_error_response, remove_punctuation_and_length
from core.handle.receiveAudioHandle import handleAudioMessage
from typing import Optional, TYPE_CHECKING


if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

# What Whisper writes when there are no words, only the noise of the room. Answered, a "Grazie" nobody
# said went on for ever: after each question the board listens again.
NOISE = re.compile(r"\W*(grazie( mille| a tutti| per (la visione|l'attenzione|aver guardato).*)?|sottotitoli .*)\W*", re.I)

EARLY_PAUSE_MS = 400  # half of the pauses this long are the end of the sentence


class ASRProviderBase(ABC):
    # 打开音频通道
    async def open_audio_channels(self, conn: "ConnectionHandler"):
        conn.asr_priority_thread = threading.Thread(
            target=self.asr_text_priority_thread, args=(conn,), daemon=True
        )
        conn.asr_priority_thread.start()

    # 有序处理ASR音频
    def asr_text_priority_thread(self, conn: "ConnectionHandler"):
        while not conn.stop_event.is_set():
            try:
                message = conn.asr_audio_queue.get(timeout=1)
                future = asyncio.run_coroutine_threadsafe(
                    handleAudioMessage(conn, message),
                    conn.loop,
                )
                future.result()
            except queue.Empty:
                continue
            except Exception as e:
                logger.bind(tag=TAG).error(
                    f"处理ASR文本失败: {str(e)}, 类型: {type(e).__name__}, 堆栈: {traceback.format_exc()}"
                )
                continue

    # 接收音频
    async def receive_audio(self, conn: "ConnectionHandler", pcm_frame, audio_have_voice):
        if conn.client_listen_mode == "manual":
            # 手动模式：缓存音频用于ASR识别
            conn.asr_audio.append(pcm_frame)
        else:
            # 自动/实时模式：使用VAD检测
            conn.asr_audio.append(pcm_frame)

            # 如果没有语音，且之前也没有声音，缓存部分音频
            if not audio_have_voice and not conn.client_have_voice:
                conn.asr_audio = conn.asr_audio[-30:]  # 1.8 s: a soft or far voice is noticed late
                return

            # The text is asked for at the first pause, so it is ready when the pause turns out to be
            # the end; a finished question needs no longer pause
            if not conn.client_voice_stop:
                if audio_have_voice:
                    conn.early_text = None
                elif conn.early_text is None and conn.vad_silence_ms >= EARLY_PAUSE_MS:
                    conn.early_text = asyncio.ensure_future(
                        self.transcribe(b"".join(conn.asr_audio))
                    )
                elif conn.early_text and conn.early_text.done():
                    text = conn.early_text.result()
                    conn.client_voice_stop = isinstance(text, str) and text.rstrip().endswith("?")

            # 自动模式下通过VAD检测到语音停止时触发识别
            if conn.client_voice_stop:
                # 直接使用asr_audio中的PCM数据
                pcm_bytes = b"".join(conn.asr_audio)
                conn.asr_audio = []  # a "listen stop" arriving meanwhile would answer the same audio twice
                # 检查是否有足够的音频数据（每帧1920字节，15帧约28800字节）
                if len(pcm_bytes) > 1920 * 15:
                    await self.handle_voice_stop(conn, pcm_bytes)
                conn.reset_audio_states()

    # 处理语音停止
    async def handle_voice_stop(self, conn: "ConnectionHandler", pcm_bytes: bytes):
        await send_event(conn, "thinking")
        aborts = conn.aborts
        try:
            started = time.monotonic()
            text = await conn.early_text if conn.early_text else None
            if text is None:
                text = await self.transcribe(pcm_bytes)
            watch.tell("listening", works=text is not None)
            if text and NOISE.fullmatch(text):
                text = ""
            logger.bind(tag=TAG).debug(f"识别文本: {text}，总处理耗时: {time.monotonic() - started:.3f}s")

            if conn.aborts != aborts:
                return  # interrupted while it was being understood: nobody waits for this answer any more
            if remove_punctuation_and_length(text or "")[0] > 0:
                await startToChat(conn, text)
            elif text is None:  # say so: silence looks like a question not heard
                conn.sentence_id = uuid.uuid4().hex
                conn.client_abort = False
                await send_stt_message(conn, "")
                speak_txt(conn, get_system_error_response(conn.config))
            else:  # only a noise
                await send_event(conn, "nothing")
        except Exception as e:
            await send_event(conn, "nothing")
            logger.bind(tag=TAG).error(f"处理语音停止失败: {e!r}")
            logger.bind(tag=TAG).debug(f"异常详情: {traceback.format_exc()}")

    async def transcribe(self, pcm_bytes: bytes) -> Optional[str]:
        """The words of 16 kHz mono audio: None = failed, "" = no words heard."""
        wav = io.BytesIO()
        with wave.open(wav, "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(16000)
            f.writeframes(pcm_bytes)
        return await self.speech_to_text(wav.getvalue())

    @abstractmethod
    async def speech_to_text(self, wav: bytes) -> Optional[str]:
        """The words of a WAV file: None = failed, "" = no words heard."""
