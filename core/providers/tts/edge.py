import asyncio
import itertools
import re
import time
from pathlib import Path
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
FIRST_SILENCE_FRAMES = 5  # and begin it with at least 0.16 s
IDLE_S = 20  # Edge closes an unused connection after about 30 s, and here it still looks open
# A sentence ends at . ! ? ; : … before a space (so not in "12.5" or "9:30") or at a new line;
# very short ones ("Certo!") are spoken together with the next
SENTENCE = re.compile(r".{15,}?(?:[.!?;:…]+[\"”»)]*(?=\s)|\n)", re.S)


class WebmReader:
    """Takes the Opus frames out of a WebM file while the file arrives."""

    def __init__(self):
        self.webm = bytearray()
        self.at = 0

    def _number(self, i, keep_marker):  # EBML: the leading zero bits tell how many bytes it takes
        end = i + 9 - self.webm[i].bit_length()
        value = int.from_bytes(self.webm[i:end], "big")
        return (value if keep_marker else value & ((1 << 7 * (end - i)) - 1)), end

    def feed(self, data, last=False):
        """The frames completed by this piece of the file."""
        self.webm += data
        frames = []
        while self.at + (0 if last else 11) < len(self.webm):  # an element starts with 12 bytes at most
            element, i = self._number(self.at, True)
            size, i = self._number(i, False)
            if element in (0xA3, 0xA1):  # SimpleBlock, Block: 4 bytes of track, time and flags first
                if i + size > len(self.webm):
                    break  # the rest is in the next piece
                frames.append(bytes(self.webm[i + 4 : i + size]))
            if element not in (0x18538067, 0x1F43B675, 0xA0):  # Segment, Cluster, BlockGroup: go inside
                i += size
            self.at = i
        return frames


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

    def __init__(self, config):
        super().__init__()
        self.volume = int(config.get("volume") or 50)
        self.set_voice(config.get("voice"), int(config.get("pitch") or 0), int(config.get("rate") or 0))
        self._session = None
        self._idle = []  # open connections, each with the time of its last use

    def set_voice(self, voice, pitch, rate):
        self.voice = voice
        self._settings = TTSConfig(voice, f"{rate:+}%", f"{self.volume:+}%", f"{pitch:+}Hz", "SentenceBoundary")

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
            self._idle = self._usable() or [(await self._connect(), time.monotonic())]

        asyncio.run_coroutine_threadsafe(open_one(), self.conn.loop)

    def _usable(self):
        return [(ws, used) for ws, used in self._idle if not ws.closed and time.monotonic() - used < IDLE_S]

    def apology(self):
        """A sentence recorded once, for when Edge does not speak: without it Nexus would seem broken."""
        frames = WebmReader().feed(Path("data/voice_down.webm").read_bytes(), last=True)
        same = [list(group) for _, group in itertools.groupby(frames, key=lambda frame: frame[0])]
        return [join_frames(group[i : i + 3]) for group in same for i in range(0, len(group), 3)]

    async def _speak(self, text, put):
        """Gives put the packets of the speech, as soon as they arrive."""
        self._idle = self._usable()
        ws = self._idle.pop()[0] if self._idle else await self._connect()
        reader, frames = WebmReader(), []
        skip, silence = (0, 0) if "Multilingual" in self.voice else (FIRST_SILENCE_FRAMES, EXTRA_SILENCE_FRAMES)
        await ws.send_str(ssml_headers_plus_data(connect_id(), date_to_string(), mkssml(self._settings, text)))
        async for message in ws:
            last = message.type == aiohttp.WSMsgType.TEXT and "Path:turn.end" in message.data
            if message.type == aiohttp.WSMsgType.BINARY:  # header length (2 bytes), header, audio
                frames += reader.feed(message.data[2 + int.from_bytes(message.data[:2], "big") :])
            elif last:
                frames += reader.feed(b"", last=True)
                self._idle.append((ws, time.monotonic()))
            if skip and frames:
                skipped = min(skip, len(frames))
                del frames[:skipped]
                skip -= skipped
            # The last frames wait: they may be the silence at the end, which is not sent
            while (ready := len(frames) - silence) > 0:
                n = 1
                while n < min(3, ready) and frames[n][0] == frames[0][0]:
                    n += 1
                if n < 3 and n == ready and not last:
                    break  # the board expects packets of 60 ms: wait for the missing frames
                packet = join_frames(frames[:n])
                del frames[:n]
                put(packet)
            if last:
                return
        raise ConnectionError("Edge closed the connection")

    def _make_audio(self, text, put):
        for piece in split_text_by_byte_length(escape(remove_incompatible_characters(text)), 4096):
            # The connections belong to the server's loop, the callers run in worker threads
            asyncio.run_coroutine_threadsafe(
                asyncio.wait_for(self._speak(piece, put), 10), self.conn.loop).result()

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
