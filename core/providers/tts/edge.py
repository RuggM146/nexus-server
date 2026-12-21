import asyncio
import os
import re
import struct
import uuid
from datetime import datetime
from itertools import groupby
from xml.sax.saxutils import escape

import aiohttp
from edge_tts.communicate import (
    _SSL_CTX,
    connect_id,
    date_to_string,
    mkssml,
    remove_incompatible_characters,
    split_text_by_byte_length,
    ssml_headers_plus_data,
)
from edge_tts.constants import SEC_MS_GEC_VERSION, WSS_HEADERS, WSS_URL
from edge_tts.data_classes import TTSConfig
from edge_tts.drm import DRM

from core.providers.tts.base import TTSProviderBase
from core.utils import textUtils

SPEECH_CONFIG = (
    "Content-Type:application/json; charset=utf-8\r\nPath:speech.config\r\n\r\n"
    '{"context":{"synthesis":{"audio":{"metadataoptions":'
    '{"sentenceBoundaryEnabled":"false","wordBoundaryEnabled":"false"},'
    '"outputFormat":"webm-24khz-16bit-mono-opus"}}}}\r\n'
)
# Italian voices end every sentence with 0.8-0.9 s of silence: half of it is enough
EXTRA_SILENCE_FRAMES = 20
# A sentence ends at . ! ? ; : … before a space (so not in "12.5" or "9:30") or at a new line;
# very short ones ("Certo!") are spoken together with the next
SENTENCE = re.compile(r".{15,}?(?:[.!?;:…]+[\"”»)]*(?=\s)|\n)", re.S)


def webm_frames(webm):
    """The Opus frames inside a WebM file."""

    def number(i, keep_marker):  # EBML: the leading zero bits tell how many bytes it takes
        end = i + 9 - webm[i].bit_length()
        value = int.from_bytes(webm[i:end], "big")
        return (value if keep_marker else value & ((1 << 7 * (end - i)) - 1)), end

    i = 0
    while i < len(webm):
        element, i = number(i, True)
        size, i = number(i, False)
        if element in (0xA3, 0xA1):  # SimpleBlock, Block: 4 bytes of track, time and flags first
            yield webm[i + 4 : i + size]
        if element not in (0x18538067, 0x1F43B675, 0xA0):  # Segment, Cluster, BlockGroup: go inside
            i += size


def join_frames(frames):
    """Up to 3 Opus frames of 20 ms with the same settings as one packet (RFC 6716, 3.2.5)."""
    if len(frames) == 1:
        return frames[0]
    lengths = b""
    for frame in frames[:-1]:
        n = len(frame) - 1
        first = n if n < 252 else 252 + n % 4
        lengths += bytes([first]) if n < 252 else bytes([first, (n - first) // 4])
    return bytes([frames[0][0] | 3, 0x80 | len(frames)]) + lengths + b"".join(f[1:] for f in frames)


class TTSProvider(TTSProviderBase):
    """Edge TTS over connections that stay open between sentences. It asks for Opus, which goes to
    the board as it is: decoding MP3 with ffmpeg and encoding again took 1 s per sentence on Render."""

    TTS_PARAM_CONFIG = [
        ("ttsVolume", "volume", 0, 100, 50, int),
        ("ttsRate", "speech_rate", -100, 100, 0, int),
        ("ttsPitch", "pitch_rate", -100, 100, 0, int),
    ]

    def __init__(self, config, delete_audio_file):
        super().__init__(config, delete_audio_file)
        self.voice = config.get("private_voice") or config.get("voice")
        self.audio_file_type = "p3"  # Opus packets, each after its length (core/utils/p3.py)
        self.volume = int(config.get("volume") or 50)
        self.speech_rate = int(config.get("rate") or 0)
        self.pitch_rate = int(config.get("pitch") or 0)
        self._apply_percentage_params(config)
        self._settings = TTSConfig(
            self.voice, f"{self.speech_rate:+}%", f"{self.volume:+}%", f"{self.pitch_rate:+}Hz", "SentenceBoundary"
        )
        self._session = None
        self._idle = []  # open connections: Edge closes them after about 30 s without requests

    def generate_filename(self, extension=".p3"):
        return os.path.join(self.output_file, f"tts-{datetime.now().date()}@{uuid.uuid4().hex}{extension}")

    async def _connect(self):
        if self._session is None:
            self._session = aiohttp.ClientSession()
        ws = await self._session.ws_connect(
            f"{WSS_URL}&ConnectionId={connect_id()}&Sec-MS-GEC={DRM.generate_sec_ms_gec()}"
            f"&Sec-MS-GEC-Version={SEC_MS_GEC_VERSION}",
            headers=DRM.headers_with_muid(WSS_HEADERS), ssl=_SSL_CTX, heartbeat=15,
        )
        await ws.send_str(f"X-Timestamp:{date_to_string()}\r\n{SPEECH_CONFIG}")
        return ws

    def prepare(self):
        async def open_one():
            self._idle = [ws for ws in self._idle if not ws.closed] or [await self._connect()]

        asyncio.run_coroutine_threadsafe(open_one(), self.conn.loop)

    async def _speak(self, text):
        ws = self._idle.pop() if self._idle else await self._connect()
        webm = bytearray()
        await ws.send_str(ssml_headers_plus_data(connect_id(), date_to_string(), mkssml(self._settings, text)))
        async for message in ws:
            if message.type == aiohttp.WSMsgType.BINARY:  # header length (2 bytes), header, audio
                webm += message.data[2 + int.from_bytes(message.data[:2], "big") :]
            elif "Path:turn.end" in message.data:
                self._idle.append(ws)
                return list(webm_frames(bytes(webm)))
        raise ConnectionError("Edge closed the connection")

    async def text_to_speak(self, text, output_file):
        audio = b""
        for piece in split_text_by_byte_length(escape(remove_incompatible_characters(text)), 4096):
            # The connections belong to the server's loop, the callers run in worker threads
            frames = await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(asyncio.wait_for(self._speak(piece), 10), self.conn.loop)
            )
            if "Multilingual" not in self.voice:
                frames = frames[:-EXTRA_SILENCE_FRAMES]
            for _, run in groupby(frames, key=lambda frame: frame[0]):
                run = list(run)
                for i in range(0, len(run), 3):  # the board expects packets of 60 ms
                    packet = join_frames(run[i : i + 3])
                    audio += struct.pack(">BBH", 0, 0, len(packet)) + packet
        if not output_file:
            return audio
        os.makedirs(os.path.dirname(output_file), exist_ok=True)
        with open(output_file, "wb") as f:
            f.write(audio)

    def _get_segment_text(self):
        text = "".join(self.tts_text_buff)[self.processed_chars :]
        sentence = SENTENCE.match(text)
        if not sentence:
            return None
        self.processed_chars += sentence.end()
        return textUtils.get_string_no_punctuation_or_emoji(sentence.group())

    async def close(self):
        await super().close()
        if self._session:
            await self._session.close()
