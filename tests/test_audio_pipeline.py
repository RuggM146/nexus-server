"""Radio streaming stops at once, and reply sentences are synthesized ahead, in order."""

import asyncio
import socket
import sys
import threading
import time
import types

import aiohttp
import pytest


class _Logger:
    def bind(self, **kwargs):
        return self

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.fixture
def stubs(monkeypatch):
    for name, attrs in {
        "opuslib_next": {},
        "core.utils.opus_encoder_utils": {},
        "config.logger": {"setup_logging": lambda *a, **k: _Logger()},
        "core.handle.reportHandle": {"enqueue_tts_report": None},
        "core.handle.sendAudioHandle": {"sendAudioMessage": None},
        "core.utils.output_counter": {"add_device_output": None},
    }.items():
        monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(**attrs))
    for name in ("core.utils.util", "core.providers.tts.base"):
        monkeypatch.delitem(sys.modules, name, raising=False)


def _conn():
    return types.SimpleNamespace(mark=lambda step: None, client_abort=False, stop_event=threading.Event(),
                                 sentence_id="s1", sample_rate=16000)


def test_a_stalled_radio_stops_when_interrupted(stubs):
    from core.utils.util import stream_url_to_opus

    # A radio that answers and then sends nothing: ffmpeg's read blocks
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    def accept():
        client, _ = server.accept()
        client.recv(4096)
        client.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: audio/mpeg\r\n\r\n")
        time.sleep(15)
    threading.Thread(target=accept, daemon=True).start()

    conn = _conn()
    threading.Timer(1.0, lambda: setattr(conn, "client_abort", True)).start()
    start = time.time()
    stream_url_to_opus(conn, f"http://127.0.0.1:{server.getsockname()[1]}/", "s1", None, None)
    assert time.time() - start < 2  # not the 10 s of ffmpeg's own timeout
    server.close()


def test_sentences_are_synthesized_ahead_and_spoken_in_order(stubs, monkeypatch):
    from core.providers.tts import base

    monkeypatch.setattr(base, "audio_bytes_to_data_stream", lambda audio, callback, **k: callback(audio))

    class SlowTTS(base.TTSProviderBase):
        async def text_to_speak(self, text, output_file):
            time.sleep(0.4)
            return text.encode()

    tts = SlowTTS({}, delete_audio_file=True)
    tts.conn = _conn()
    tts.opus_encoder = None
    tts.current_sentence_id = "s1"
    start = time.time()
    for sentence in ("Uno", "Due", "Tre"):
        tts._prefetch(sentence)
    tts._emit_ready(wait=True)
    assert time.time() - start < 0.8  # together, not 3 x 0.4 s
    queued = []
    while not tts.tts_audio_queue.empty():
        queued.append(tts.tts_audio_queue.get()[1:3])
    assert queued == [(None, "Uno"), (b"Uno", None), (None, "Due"), (b"Due", None), (None, "Tre"), (b"Tre", None)]


def test_edge_audio_reaches_the_board_without_being_converted(stubs):
    from core.providers.tts.edge import EXTRA_SILENCE_FRAMES, TTSProvider, WebmReader, join_frames
    from core.utils.audioRateController import packet_ms

    hybrid, celt = b"\x68" + b"a" * 119, b"\xd8" + b"b" * 299  # the two kinds of 20 ms frame Edge sends

    def block(element, frame):
        return bytes([element]) + (0x4000 | len(frame) + 4).to_bytes(2, "big") + b"\x81\x00\x00\x80" + frame

    webm = (bytes.fromhex("1a45dfa38442868101")          # header, skipped
            + bytes.fromhex("1853806701ffffffffffffff")  # Segment and Cluster of unknown size
            + bytes.fromhex("1f43b67501ffffffffffffffe78100")
            + block(0xA3, hybrid) * 2 + block(0xA3, celt) + b"\xa0\x81" + block(0xA1, celt))
    for size in (1, 7, 200, len(webm)):  # however the network cuts it
        reader, frames = WebmReader(), []
        for i in range(0, len(webm), size):
            frames += reader.feed(webm[i : i + size])
        assert frames + reader.feed(b"", last=True) == [hybrid, hybrid, celt, celt]

    packet = join_frames([celt] * 3)
    assert packet == bytes([0xDB, 0x83, 255, 11, 255, 11]) + (b"b" * 299) * 3  # 255 + 4 x 11 = 299
    assert [packet_ms(p) for p in (packet, join_frames([hybrid] * 2), hybrid)] == [60, 40, 20]

    # The whole way from the voice service to the board's queue, as in a real answer
    tts = TTSProvider({"voice": "it-IT-DiegoNeural"}, delete_audio_file=True)
    tts.conn = _conn()
    tts.conn.loop = asyncio.new_event_loop()
    tts.opus_encoder = None
    tts.current_sentence_id = "s1"
    threading.Thread(target=tts.conn.loop.run_forever, daemon=True).start()

    async def edge_answer():
        # The first try breaks after two packets; the second must not repeat them
        for sent in (6 + EXTRA_SILENCE_FRAMES, 9 + EXTRA_SILENCE_FRAMES):
            yield sent, sent > 6 + EXTRA_SILENCE_FRAMES

    turns = edge_answer()

    class Socket:
        closed = False

        async def send_str(self, text):
            self.frames, self.ends = await turns.__anext__()

        async def __aiter__(self):
            header = b"\x00\x02ab"
            for i in range(self.frames):
                frame = celt if i < 9 else hybrid
                yield types.SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=header + block(0xA3, frame))
            if self.ends:
                yield types.SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data="Path:turn.end")

    async def connect():
        return Socket()

    tts._connect = connect
    tts._prefetch("Buongiorno")
    tts._emit_ready(wait=True)
    queued = []
    while not tts.tts_audio_queue.empty():
        queued.append(tts.tts_audio_queue.get_nowait()[1:3])
    assert queued == [(None, "Buongiorno")] + [(packet, None)] * 3
    tts.conn.loop.call_soon_threadsafe(tts.conn.loop.stop)


def test_sentences_end_at_a_full_stop_but_not_inside_numbers(stubs):
    from core.providers.tts.edge import TTSProvider

    tts = object.__new__(TTSProvider)
    tts.tts_text_buff, tts.processed_chars, sentences = [], 0, []
    answer = "Certo! Oggi ci sono 12.5 gradi. Alle 9:30 piove, poi migliora. Vuoi altro? Ciao"
    for i in range(0, len(answer), 7):  # as it arrives from the model
        tts.tts_text_buff.append(answer[i : i + 7])
        while sentence := tts._get_segment_text():
            sentences.append(sentence)
    assert sentences == ["Certo! Oggi ci sono 12.5 gradi", "Alle 9:30 piove, poi migliora"]
    assert answer[tts.processed_chars :] == " Vuoi altro? Ciao"  # too short to be spoken alone


def _model(name, seconds, fails=False):
    """A model that starts answering after some seconds; it notes the requests and the streams closed."""
    log = []

    class Stream(list):
        def close(self):
            log.append("closed")

    def create(**params):
        log.append(params)
        time.sleep(seconds)
        if fails:
            raise RuntimeError("503")
        return Stream([name])

    client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    return client, log


@pytest.mark.parametrize("seconds, fails, answers, waited", [
    (0.0, False, "main", 0.1),    # quick: the backup is not even asked
    (1.0, False, "backup", 0.4),  # slow: the backup takes over, and the late stream is closed
    (0.0, True, "backup", 0.1),   # an error: no wait at all
])
def test_backup_model_answers_when_the_main_one_does_not(stubs, monkeypatch, seconds, fails, answers, waited):
    from core.providers.llm.openai import openai as provider

    monkeypatch.setattr(provider, "BACKUP_AFTER", 0.2)
    llm = object.__new__(provider.LLMProvider)
    llm.base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm.client, main = _model("main", seconds, fails)
    llm.backup_client, backup = _model("backup", 0.0)
    llm.backup = {"api_key": "k", "model_name": "other", "params": {"reasoning_effort": "low"}}
    call = {"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}, "index": 0, "extra_content": {"google": {}}}
    start = time.time()
    assert list(llm._create({"model": "m", "messages": [{"role": "assistant", "tool_calls": [call]}]})) == [answers]
    assert time.time() - start < waited + 0.1
    # Gemini's own calls keep their signature, the backup's get the placeholder
    assert main[0]["messages"][0]["tool_calls"][0] == call
    signed = provider._signed_tool_calls(backup[0]["messages"] if backup else [])
    assert all(c["extra_content"]["google"]["thought_signature"] for m in signed for c in m["tool_calls"])
    if answers == "main":
        assert backup == []
    else:
        assert backup[0]["model"] == "other" and backup[0]["reasoning_effort"] == "low"
        assert set(backup[0]["messages"][0]["tool_calls"][0]) == {"id", "type", "function"}
    if seconds:
        time.sleep(seconds)
        assert main[-1] == "closed"


@pytest.mark.parametrize("first, second, asked, frames", [
    ("Che ore sono?", None, 1, 8),       # a question: over as soon as its text is ready
    ("Metti un po' di jazz.", None, 1, 17),  # otherwise it waits for the whole pause (1 s)
    (None, "Metti un po' di jazz.", 2, 17),  # the early request failed: one more try
    ("", None, 1, 17),                       # only a noise: no second request, no answer
    (None, None, 2, 17),                     # every model failed: it says so
])
def test_text_is_ready_when_the_sentence_ends(stubs, monkeypatch, first, second, asked, frames):
    import asyncio
    import importlib

    for name in ("core.handle.receiveAudioHandle", "core.providers.asr.base"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    heard = []

    async def start_to_chat(conn, text):
        heard.append(text)

    monkeypatch.setitem(sys.modules, "core.handle.receiveAudioHandle",
                        types.SimpleNamespace(startToChat=start_to_chat, handleAudioMessage=None))
    async def send_stt_message(conn, text):
        pass

    spoken = []
    monkeypatch.setitem(sys.modules, "core.handle.sendAudioHandle", types.SimpleNamespace(send_stt_message=send_stt_message))
    monkeypatch.setitem(sys.modules, "core.handle.intentHandler",
                        types.SimpleNamespace(speak_txt=lambda conn, text: spoken.append(text)))
    monkeypatch.setitem(sys.modules, "core.handle.reportHandle",
                        types.SimpleNamespace(enqueue_asr_report=lambda *a: None, enqueue_tts_report=None))
    base = importlib.import_module("core.providers.asr.base")
    answers, requests = [first, second], []

    class ASR(base.ASRProviderBase):
        interface_type = base.InterfaceType.NON_STREAM

        async def speech_to_text(self, *a):
            pass

        async def speech_to_text_wrapper(self, audio, session_id):
            requests.append(len(audio[0]))
            return answers[len(requests) - 1], None

    conn = types.SimpleNamespace(client_listen_mode="auto", asr_audio=[], client_have_voice=True, client_voice_stop=False,
                                 vad_silence_ms=0, early_text=None, config={"system_error_response": "Riprova."}, session_id="s", voiceprint_provider=None, asr=ASR())
    conn.reset_audio_states = lambda: conn.asr_audio.clear()

    async def talk():
        silent = 0
        for _ in range(20):
            await conn.asr.receive_audio(conn, b"\0" * 1920, True)
        while conn.asr_audio:
            silent += 1
            conn.vad_silence_ms = silent * 60
            conn.client_voice_stop = conn.client_voice_stop or conn.vad_silence_ms >= 1000
            await conn.asr.receive_audio(conn, b"\0" * 1920, False)
            await asyncio.to_thread(int)  # lets the request finish (conftest replaces asyncio.sleep)
        return silent

    assert asyncio.run(talk()) == frames
    assert heard == [t for t in [second or first] if t] and len(requests) == asked
    assert spoken == (["Riprova."] if first is None and second is None else [])


@pytest.mark.parametrize("working, offline, models", [
    ("whisper-a", False, ["whisper-a"]),
    ("whisper-b", False, ["whisper-a", "whisper-b"]),
    ("gemini", False, ["whisper-a", "whisper-b", "gemini"]),
    ("gemini", True, ["whisper-a", "gemini"]),  # no answer at all: the same server is not asked twice
    (None, False, ["whisper-a", "whisper-b", "gemini"]),
])
def test_out_of_quota_another_model_listens(stubs, monkeypatch, tmp_path, working, offline, models):
    import asyncio
    import requests
    from core.providers.asr import openai as provider

    asked = []

    def post(url, data=None, json=None, **_):
        model = (data or json)["model"]
        asked.append(model)
        if offline and data or working is None and json:
            raise requests.ReadTimeout("no answer")
        answer = {"text": "Che ore sono?"} if data else {"choices": [{"message": {"content": "Che ore sono?\n"}}]}
        return types.SimpleNamespace(status_code=200 if model == working else 429, text="limit",
                                     json=lambda: answer, raise_for_status=lambda: None)

    monkeypatch.setattr(provider.SESSION, "post", post)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")
    asr = provider.ASRProvider({"api_key": "k", "base_url": "u", "model_name": "whisper-a", "output_dir": str(tmp_path),
                                "backup_models": ["whisper-b"],
                                "chat_backup": {"url": "g", "api_key": "k", "model_name": "gemini", "prompt": "p"}}, True)
    text, _ = asyncio.run(asr.speech_to_text([], "s", types.SimpleNamespace(file_path=str(wav))))
    assert text == ("Che ore sono?" if working else None) and asked == models
