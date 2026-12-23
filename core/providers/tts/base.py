import re
import time
import uuid
import queue
import asyncio
import threading
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from core import watch
from core.utils import textUtils
from abc import ABC, abstractmethod
from config.logger import setup_logging
from core.utils.opus_encoder_utils import OpusEncoderUtils
from core.utils.tts import MarkdownCleaner
from core.handle.nexusEvents import send_event
from core.handle.sendAudioHandle import sendAudioMessage
from core.utils.util import stream_url_to_opus
from core.providers.tts.dto.dto import TTSMessageDTO, SentenceType, ContentType

TAG = __name__
logger = setup_logging()

SYNTH_MAX_S = 15  # one sentence with a voice service in trouble; then the answer goes on without it


class TTSProviderBase(ABC):
    def __init__(self):
        self.conn = None
        self.tts_text_queue = queue.Queue()
        self.tts_audio_queue = queue.Queue()
        # Sentences being synthesized ahead, in speaking order (_prefetch, _emit_ready)
        self._synth_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="tts-prefetch")
        self._synth_queue = deque()
        self._speaking = None  # the one whose text has been announced
        self._mute = False  # a sentence of this answer has failed
        self._started = None  # when its first sentence was ready
        self.tts_audio_first_sentence = True
        self.tts_text_buff = []
        self.processed_chars = 0

    def handle_opus(self, opus_data: bytes):
        self.tts_audio_queue.put((SentenceType.MIDDLE, opus_data, None, getattr(self, 'current_sentence_id', None)))

    def set_voice(self, voice, pitch, rate):
        """Another voice from the next sentence on, for a change of character."""

    def apology(self):
        """The packets of a recorded sentence, for an answer that could not be spoken at all."""
        return []

    def prepare(self):
        """Called as soon as a question arrives: time to open the connection for its answer."""

    @abstractmethod
    def _make_audio(self, text, put):
        """Gives put the Opus packets of the text, one by one as they arrive."""

    @abstractmethod
    def _get_segment_text(self):
        """The next complete sentence of what the model has written; None when there is none."""

    def tts_one_sentence(
        self,
        conn,
        content_type,
        content_detail=None,
        sentence_id=None,
    ):
        """发送一句话"""
        if not sentence_id:
            if conn.sentence_id:
                sentence_id = conn.sentence_id
            else:
                sentence_id = str(uuid.uuid4().hex)
                conn.sentence_id = sentence_id
        # 对于单句的文本，进行分段处理
        segments = re.split(r"([。！？!?；;\n])", content_detail)
        for seg in segments:
            self.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id=sentence_id,
                    sentence_type=SentenceType.MIDDLE,
                    content_type=content_type,
                    content_detail=seg,
                )
            )

    async def open_audio_channels(self, conn):
        self.conn = conn

        # tts 消化线程
        self.tts_priority_thread = threading.Thread(
            target=self.tts_text_priority_thread, daemon=True
        )
        self.tts_priority_thread.start()

        # 音频播放 消化线程
        self.audio_play_priority_thread = threading.Thread(
            target=self._audio_play_priority_thread, daemon=True
        )
        self.audio_play_priority_thread.start()

    def tts_text_priority_thread(self):
        while not self.conn.stop_event.is_set():
            try:
                self._emit_ready(wait=False)
                message = self.tts_text_queue.get(timeout=0.05 if self._synth_queue else 1)
                if self.conn.client_abort:
                    logger.bind(tag=TAG).info("收到打断信息，终止TTS文本处理线程")
                    continue
                # 过滤旧消息：检查sentence_id是否匹配
                if message.sentence_id != self.conn.sentence_id:
                    continue
                if message.sentence_type == SentenceType.FIRST:
                    self.current_sentence_id = message.sentence_id
                    self._synth_queue.clear()
                    self._speaking, self._mute, self._started = None, False, None
                    self.processed_chars = 0
                    self.tts_text_buff = []
                    self.tts_audio_first_sentence = True
                    self.prepare()
                elif ContentType.TEXT == message.content_type:
                    self.tts_text_buff.append(message.content_detail)
                    while segment_text := self._get_segment_text():
                        self._prefetch(segment_text)
                # Internet radio and podcasts (plugins_func/functions/play_radio.py). The address comes from
                # public lists: only the web, or ffmpeg would open the server's own files too
                elif ContentType.FILE == message.content_type and message.content_file.startswith(("http://", "https://")):
                    self._speak_the_rest()
                    self._emit_ready(wait=True)
                    self._mute = False  # something is heard anyway
                    self._tell_music(True)
                    try:
                        rate = self.conn.sample_rate  # the voice arrives as Opus already, this does not
                        stream_url_to_opus(self.conn, message.content_file, message.sentence_id,
                                           OpusEncoderUtils(rate, channels=1, frame_size_ms=60), self.handle_opus, rate)
                    finally:
                        self._tell_music(False)
                if message.sentence_type == SentenceType.LAST:
                    self._speak_the_rest()
                    self._emit_ready(wait=True)
                    if self._speaking:
                        watch.tell("voice", works=True)
                    elif self._mute and not self.conn.stop_event.is_set():
                        watch.tell("voice", works=False)
                        # Not for a reminder: any voice counts as said, and the board would not try again
                        if message.sentence_id != self.conn.reminder_id:
                            self.tts_audio_queue.put((SentenceType.FIRST, None, "La voce non funziona", message.sentence_id))
                            for packet in self.apology():
                                self.handle_opus(packet)
                    self.tts_audio_queue.put(
                        (message.sentence_type, [], message.content_detail, message.sentence_id)
                    )

            except queue.Empty:
                continue
            except Exception as e:
                logger.bind(tag=TAG).error(
                    f"处理TTS文本失败: {str(e)}, 类型: {type(e).__name__}, 堆栈: {traceback.format_exc()}"
                )
                continue

    def _tell_music(self, on):
        """For the lights that follow the music."""
        asyncio.run_coroutine_threadsafe(send_event(self.conn, "music", on=on), self.conn.loop)

    def _audio_play_priority_thread(self):
        while not self.conn.stop_event.is_set():
            try:
                try:
                    sentence_type, audio_datas, text, sentence_id = self.tts_audio_queue.get(timeout=1)
                except queue.Empty:
                    continue

                if self.conn.client_abort:
                    logger.bind(tag=TAG).debug("收到打断信号，跳过当前音频数据")
                    continue

                # 发送音频
                future = asyncio.run_coroutine_threadsafe(
                    sendAudioMessage(self.conn, sentence_type, audio_datas, text, sentence_id),
                    self.conn.loop,
                )
                future.result()

            except Exception as e:
                logger.bind(tag=TAG).error(f"audio_play_priority_thread: {e}")

    async def close(self):
        """资源清理方法"""
        self._synth_pool.shutdown(wait=False, cancel_futures=True)

    def _prefetch(self, text):
        """Starts synthesizing a sentence at once, while the earlier ones are still being
        spoken: one at a time, each sentence waited 1-2 s for the previous one's synthesis."""
        self.conn.mark("sentence")
        self._started = self._started or time.monotonic()
        pieces = queue.SimpleQueue()  # of its audio, as they arrive
        self._synth_queue.append((text, self._synth_pool.submit(
            self._synthesize, text, pieces.put, getattr(self, "current_sentence_id", None)), pieces))

    def _synthesize(self, original_text, put, sentence_id=None):
        text = MarkdownCleaner.clean_markdown(original_text)
        if not text.strip():
            return

        def interrupted():
            return sentence_id and (self.conn.client_abort or sentence_id != self.conn.sentence_id)

        done = 0  # pieces already given: a second attempt starts after them
        started = time.monotonic()
        # The earlier sentences have waited in vain: the board gives up after 30 s of silence, before the apology
        if self._mute and not self._speaking and started - self._started > SYNTH_MAX_S:
            return
        for attempt in range(5):
            if interrupted():
                return  # the next answer needs this thread
            if time.monotonic() - started > SYNTH_MAX_S:
                break
            made = 0

            def put_new(piece):
                nonlocal made, done
                made += 1
                if made > done:
                    if not done:
                        self.conn.mark("voice")
                    done = made
                    put(piece)

            try:
                self._make_audio(text, put_new)
                if done:
                    return
            except Exception as e:
                logger.bind(tag=TAG).warning(f"语音生成失败{attempt + 1}次: {len(original_text)} characters，错误: {e!r}")
        if interrupted():
            return
        self._mute = True
        logger.bind(tag=TAG).error(f"语音生成失败: {len(original_text)} characters，请检查网络或服务是否正常")

    def _emit_ready(self, wait):
        """Queues the audio of the sentences for sending, in order: every one when wait,
        else only what has already arrived. Sentences of an interrupted reply are dropped."""
        while self._synth_queue:
            text, future, pieces = self._synth_queue[0]
            sentence_id = getattr(self, "current_sentence_id", None)
            if self.conn.client_abort or sentence_id != self.conn.sentence_id:
                self._synth_queue.clear()
                return
            finished = future.done()  # asked before looking for pieces: none comes after
            try:
                packet = pieces.get(timeout=0.05 if wait and not finished else 0)
            except queue.Empty:
                if finished:
                    self._synth_queue.popleft()
                elif not wait:
                    return
                continue
            if pieces is not self._speaking:
                self._speaking = pieces
                self.tts_audio_queue.put((SentenceType.FIRST, None, text, sentence_id))
            self.handle_opus(packet)

    def _speak_the_rest(self):
        """What the model wrote after the last complete sentence."""
        full_text = "".join(self.tts_text_buff)
        rest = textUtils.get_string_no_punctuation_or_emoji(full_text[self.processed_chars :])
        if rest:
            self._prefetch(rest)
        self.processed_chars = len(full_text)
