"""Radio streaming stops at once, and reply sentences are synthesized ahead, in order."""

import asyncio
import json
import socket
import sys
import threading
import time
import types
from pathlib import Path

import aiohttp
import pytest
import yaml


class _Logger:
    def bind(self, **kwargs):
        return self

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.fixture
def stubs(monkeypatch):
    for name, attrs in {
        "opuslib_next": {},
        "core.utils.opus_encoder_utils": {"OpusEncoderUtils": None},
        "config.logger": {"setup_logging": lambda *a, **k: _Logger()},
        "core.handle.sendAudioHandle": {"sendAudioMessage": None},
    }.items():
        monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(**attrs))
    for name in ("core.utils.util", "core.providers.tts.base"):
        monkeypatch.delitem(sys.modules, name, raising=False)


def _conn():
    return types.SimpleNamespace(mark=lambda step: None, client_abort=False, stop_event=threading.Event(),
                                 sentence_id="s1", reminder_id=None, sample_rate=16000)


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


def test_sentences_are_synthesized_ahead_and_spoken_in_order(stubs):
    from core.providers.tts import base

    class SlowTTS(base.TTSProviderBase):
        _get_segment_text = None

        def _make_audio(self, text, put):
            time.sleep(0.4)
            put(text.encode())

    tts = SlowTTS()
    tts.conn = _conn()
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
    from core.providers.tts.edge import EXTRA_SILENCE_FRAMES, FIRST_SILENCE_FRAMES, TTSProvider, WebmReader, join_frames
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
    tts = TTSProvider({"voice": "it-IT-DiegoNeural"})
    tts.conn = _conn()
    tts.conn.loop = asyncio.new_event_loop()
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
            for i in range(-FIRST_SILENCE_FRAMES, self.frames):
                frame = celt if 0 <= i < 9 else hybrid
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


def test_edge_connections_unused_for_long_are_not_tried(stubs):
    from core.providers.tts.edge import IDLE_S, TTSProvider

    tts, now = TTSProvider({"voice": "it-IT-DiegoNeural"}), time.monotonic()
    fresh, old, shut = (types.SimpleNamespace(closed=closed) for closed in (False, False, True))
    tts._idle = [(old, now - IDLE_S - 1), (shut, now), (fresh, now)]  # the old one looks open: Edge has left it
    assert tts._usable() == [(fresh, now)]


@pytest.fixture
def watch(monkeypatch):
    from core import watch

    monkeypatch.setattr(watch, "_failures", {})
    monkeypatch.setattr(watch, "unread", {})
    monkeypatch.setattr(watch, "_known", {})
    return watch


@pytest.mark.parametrize("sentences, reminder, heard, failures", [
    (["Prima.", "Seconda."], None, ["La voce non funziona", b"sorry"], 1),  # nothing could be spoken: the recorded sentence
    (["Bene.", "Seconda."], None, ["Bene.", b"ok"], 0),                     # part of it was heard: no apology in the middle
    (["Prima."], "s1", [], 1),  # a reminder: with any voice the board would take it as said, and not try again
    (["**"], None, [], None),   # nothing to say is not a failure
])
def test_when_the_voice_service_fails_nexus_says_so(stubs, watch, sentences, reminder, heard, failures):
    from core.providers.tts.base import TTSProviderBase
    from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO

    class Voice(TTSProviderBase):
        _get_segment_text = lambda self: self.tts_text_buff.pop(0) if self.tts_text_buff else None
        _speak_the_rest = lambda self: None
        apology = lambda self: [b"sorry"]

        def _make_audio(self, text, put):
            if text != "Bene.":
                raise ConnectionError
            put(b"ok")

    tts = Voice()
    tts.conn = _conn()
    tts.conn.reminder_id = reminder
    for kind, text in ((SentenceType.FIRST, None), *((SentenceType.MIDDLE, s) for s in sentences), (SentenceType.LAST, None)):
        tts.tts_text_queue.put(TTSMessageDTO(sentence_id="s1", sentence_type=kind, content_detail=text,
                                             content_type=ContentType.TEXT if text else ContentType.ACTION))
    threading.Thread(target=tts.tts_text_priority_thread, daemon=True).start()
    got = []
    while not got or got[-1][0] != SentenceType.LAST:
        got.append(tts.tts_audio_queue.get(timeout=5))
    tts.conn.stop_event.set()
    assert [text or audio for kind, audio, text, _ in got[:-1]] == heard
    assert watch._failures.get("voice") == failures


def test_the_apology_comes_before_the_board_gives_up(stubs):
    from core.providers.tts import base

    class Voice(base.TTSProviderBase):
        _get_segment_text = None

        def _make_audio(self, text, put):
            put(b"ok")

    tts, spoken = Voice(), []
    tts.conn, tts._mute, tts._started = _conn(), True, time.monotonic() - base.SYNTH_MAX_S - 1
    tts._synthesize("Quarta frase.", spoken.append, "s1")  # the first three have waited 20 s each for nothing
    assert not spoken
    tts._speaking = object()  # but if something was heard the answer goes on
    tts._synthesize("Quarta frase.", spoken.append, "s1")
    assert spoken == [b"ok"]


def test_the_recorded_apology_can_be_played(stubs, monkeypatch):
    from core.providers.tts.edge import TTSProvider
    from core.utils.audioRateController import packet_ms

    monkeypatch.chdir(Path(__file__).parent.parent)
    assert 4000 < sum(map(packet_ms, TTSProvider({"voice": "it-IT-DiegoNeural"}).apology())) < 8000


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

    return create, log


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


@pytest.mark.parametrize("hangs, answers", [(1, ["second"]), (2, None)])
def test_a_model_that_hangs_is_asked_again_when_the_backup_refuses(stubs, monkeypatch, hangs, answers):
    from core.providers.llm.openai import openai as provider

    monkeypatch.setattr(provider, "BACKUP_AFTER", 0.1)
    asked = []

    def main(**params):
        asked.append(params)
        if len(asked) <= hangs:
            time.sleep(0.6)
            raise RuntimeError("timed out")
        return ["second"]

    llm = object.__new__(provider.LLMProvider)
    llm.base_url, llm.client = "https://generativelanguage.googleapis.com/v1beta/openai/", main
    llm.backup_client, backup = _model("backup", 0.0, fails=True)
    llm.backup = {"api_key": "k", "model_name": "other"}
    start = time.time()
    if answers:
        assert llm._create({"model": "m", "messages": []}) == answers
        assert time.time() - start < 0.4  # not the time the first one hangs
    else:
        with pytest.raises(RuntimeError, match="timed out"):
            llm._create({"model": "m", "messages": []})
    assert len(asked) == 2 and len(backup) == 1


@pytest.fixture
def no_model_gone(monkeypatch):
    from core import models

    monkeypatch.setattr(models, "_gone", {})
    monkeypatch.setattr(models, "_locked", set())
    return models


@pytest.mark.parametrize("status, text, asked", [
    (404, "models/a is no longer available", ["a", "b", "b"]),
    (429, "Quota exceeded, limit: 0, model: a", ["a", "b", "b"]),     # not on the free plan
    (400, "The model `a` has been decommissioned", ["a", "b", "b"]),  # Groq
    (429, "Rate limit reached: Limit 100, Used 100", ["a", "a"]),     # only for today: the backup's turn
    (503, "overloaded", ["a", "a"]),
])
def test_a_model_switched_off_gives_way_to_the_next(stubs, no_model_gone, status, text, asked):
    from core.providers.llm.openai import openai as provider

    requests = []

    def client(**params):
        requests.append(params)
        if params["model"] == "a":
            raise no_model_gone.Refused(status, text)
        return [params["model"]]

    llm = object.__new__(provider.LLMProvider)
    llm.base_url, llm.client, llm.backup, llm.next_models = "https://generativelanguage.googleapis.com/", client, {}, ["b"]
    for _ in range(2):  # the second question goes straight to the one that works
        if "b" in asked:
            assert llm._create({"model": "a", "messages": [], "temperature": 0.7}) == ["b"]
        else:
            with pytest.raises(RuntimeError):
                llm._create({"model": "a", "messages": [], "temperature": 0.7})
    assert [r["model"] for r in requests] == asked
    assert all(("temperature" in r) == (r["model"] == "a") for r in requests)
    assert no_model_gone.missing() == (["a"] if "b" in asked else [])


def test_the_model_answers_over_one_connection(stubs, monkeypatch):
    import http.server
    import httpx
    import socketserver
    from core import http_client, quota
    from core.providers.llm.openai import openai as provider

    call = {"index": 0, "id": "1", "function": {"name": "f", "arguments": "{}"}, "extra_content": {"google": {"thought_signature": "x"}}}
    pieces = [{"choices": [{"delta": {"content": "Sono le"}}]}, {"choices": [{"delta": {"tool_calls": [call]}}]},
              {"choices": []}, {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 2}}]
    connections, asked = set(), []

    class Service(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            connections.add(self.client_address)
            asked.append((self.path, self.headers["Authorization"], json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            refused = len(asked) == 3
            body = b'{"error": "too many"}' if refused else b": hello\n\n" + b"".join(
                b"data: " + json.dumps(p).encode() + b"\n\n" for p in pieces) + b"data: [DONE]\n\n"
            self.send_response(429 if refused else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Service)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(quota, "_seen", {})
    client = httpx.Client(event_hooks=http_client.CLIENT.event_hooks)
    # Without conftest's send, which refuses the network
    client.send = lambda request, stream: client._send_handling_auth(request, httpx.Auth(), False, [])
    monkeypatch.setattr(provider, "CLIENT", client)
    llm = provider.LLMProvider({"model_name": "m", "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1/",
                                "api_key": "k", "temperature": 0.7, "max_tokens": 300, "timeout": 5})
    question = [{"role": "user", "content": "Che ore sono?"}, {"role": "assistant"}]
    tools = [{"type": "function"}]
    assert list(llm.response_with_functions("s", question, tools)) == [("Sono le", None), (None, [call])]
    assert "".join(llm.response("s", question)) == "Sono le"
    with pytest.raises(RuntimeError, match="429.*too many"):
        list(llm.response("s", question))
    server.shutdown()
    server.server_close()
    path, key, body = asked[0]
    assert (path, key) == ("/v1/chat/completions", "Bearer k") and len(connections) == 1
    assert (body["model"], body["temperature"], body["max_tokens"], body["stream"], body["tools"]) == ("m", 0.7, 300, True, tools)
    assert body["messages"][1]["content"] == "" and "tools" not in asked[1][2]
    assert quota._seen["m"]["count"] == 3 and quota._seen["m"]["refused"]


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
    base = importlib.import_module("core.providers.asr.base")
    answers, requests = [first, second], []

    class ASR(base.ASRProviderBase):
        async def speech_to_text(self, wav):
            requests.append(wav)
            return answers[len(requests) - 1]

    async def send(message):
        events.append(json.loads(message)["event"])

    events = []
    conn = types.SimpleNamespace(client_listen_mode="auto", asr_audio=[], client_have_voice=True, client_voice_stop=False,
                                 vad_silence_ms=0, early_text=None, config={"system_error_response": "Riprova."}, session_id="s", asr=ASR(),
                                 aborts=0, websocket=types.SimpleNamespace(send=send), logger=_Logger())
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
    assert events == ["thinking"] + ["nothing"] * (first == "")


@pytest.mark.parametrize("working, offline, models", [
    ("whisper-a", False, ["whisper-a"]),
    ("whisper-b", False, ["whisper-a", "whisper-b"]),
    ("gemini", False, ["whisper-a", "whisper-b", "gemini"]),
    ("gemini", True, ["whisper-a", "gemini"]),  # no answer at all: the same server is not asked twice
    (None, False, ["whisper-a", "whisper-b", "gemini"]),
])
def test_out_of_quota_another_model_listens(stubs, monkeypatch, working, offline, models):
    import asyncio
    import httpx
    from core.providers.asr import openai as provider

    asked = []

    def post(url, data=None, json=None, **_):
        model = (data or json)["model"]
        asked.append(model)
        if offline and data or working is None and json:
            raise httpx.ReadTimeout("no answer")
        answer = {"text": "Che ore sono?"} if data else {"choices": [{"message": {"content": "Che ore sono?\n"}}]}
        return types.SimpleNamespace(status_code=200 if model == working else 429, text="limit", headers={},
                                     json=lambda: answer, raise_for_status=lambda: None)

    monkeypatch.setattr(provider.CLIENT, "post", post)
    asr = provider.ASRProvider({"api_key": "k", "base_url": "u", "model_name": "whisper-a",
                                "backup_models": ["whisper-b"],
                                "chat_backup": {"url": "g", "api_key": "k", "model_name": "gemini", "prompt": "p"}})
    text = asyncio.run(asr.speech_to_text(b"RIFF"))
    assert text == ("Che ore sono?" if working else None) and asked == models


def test_listening_models_switched_off(stubs, no_model_gone, monkeypatch):
    from core.providers.asr import openai as provider

    asked = []

    def post(url, data=None, json=None, **_):
        model = (data or json)["model"]
        asked.append(model)
        answer = {"choices": [{"message": {"content": "Ciao"}}]}
        return types.SimpleNamespace(status_code=200 if model == "new" else 404, text="gone", headers={},
                                     json=lambda: answer, raise_for_status=lambda: None)

    monkeypatch.setattr(provider.CLIENT, "post", post)
    asr = provider.ASRProvider({"api_key": "k", "base_url": "u", "model_name": "whisper", "chat_backup": {
        "url": "g", "api_key": "k", "model_name": "old", "next_models": ["new"], "prompt": "p"}})
    assert [asyncio.run(asr.speech_to_text(b"RIFF")) for _ in range(2)] == ["Ciao", "Ciao"]
    assert asked == ["whisper", "old", "new", "whisper", "new"]


def test_a_model_is_missing_until_it_answers(no_model_gone, monkeypatch):
    models = no_model_gone
    assert models.gone("a", 404, "") and not models.gone("b", 401, "") and not models.gone("gemini-c", 400, "API key expired.")
    assert not models.gone("d", 400, "bad request") and not models.gone("e", 429, "Rate limit reached")
    assert models.order(["a", "b"]) == ["b", "a"] and sorted(models.locked()) == ["Google", "Groq"]
    later = time.time() + models.AGAIN_S + 1
    monkeypatch.setattr(models.time, "time", lambda: later)
    # Asked again, but for the maker still missing: or it would seem solved every night
    assert models.order(["a", "b"]) == ["a", "b"] and models.missing() == ["a"]
    models.answered("a")  # the key is the same for all the models of a service
    assert models.missing() == [] and models.locked() == ["Google"]


def test_the_end_of_a_model_is_announced(no_model_gone, watch, monkeypatch):
    from datetime import date, timedelta

    google = """<tr>\n<th>\n\nModel\n\n</th>\n</tr>
<tr>\n<td>\n\n`gemini-x-lite`\n\n</td>\n<td>\n\nMay 7, 2026\n\n</td>\n<td>\n\nMay 7, 2027\n\n</td>\n<td>\n\n`gemini-y`\n\n</td>\n</tr>
<tr>\n<td>\n\n`gemini-y`\n\n</td>\n<td>\n\nJuly 21, 2026\n\n</td>\n<td>\n\nNo shutdown date announced\n\n</td>\n<td></td>\n</tr>"""
    groq = "| Deprecated Model | Shutdown Date | New |\n| --- | --- | --- |\n| whisper-old | 08/16/26 | whisper-new |\n"
    assert watch.end_dates(google) == {"gemini-x-lite": date(2027, 5, 7)}
    assert watch.end_dates(groq) == {"whisper-old": date(2026, 8, 16)} and watch.end_dates("<html>moved") == {}

    async def page(url):
        if "groq" in url:
            raise OSError
        return google.replace("May 7, 2027", f"{date.today() + timedelta(days=ends):%B %d, %Y}")

    async def days():
        return left

    config = {"selected_module": {"LLM": "L"}, "LLM": {"L": {"model_name": "gemini-x-lite", "base_url": "https://googleapis.com", "next_models": ["m"]}}}
    monkeypatch.setattr(watch, "_page", page)
    monkeypatch.setattr(watch.console_settings, "token_days_left", days)
    found = {}
    # The page of Groq is a problem from the third time it cannot be read
    for left, ends, wrong in ((None, 61, set()), (300, 60, {"modelli-in-scadenza"}), (20, 61, {"pagine-dei-modelli", "chiavi"}),
                              (0, -3, {"modelli-in-scadenza", "pagine-dei-modelli", "chiavi"})):
        found = asyncio.run(watch.look(config))
        assert {check for check, text in found.items() if text} == {f"nexus-{check}" for check in wrong}
    assert "scaduto" in found["nexus-chiavi"][0] and "gemini-x-lite" in found["nexus-modelli-in-scadenza"][0]
    ends, page_text = 60, google  # one page not read, one silence of GitHub: the problems are still there
    google = ""

    async def silent():
        raise OSError

    monkeypatch.setattr(watch.console_settings, "token_days_left", silent)
    again = asyncio.run(watch.look(config))
    assert again["nexus-chiavi"] == found["nexus-chiavi"] and again["nexus-modelli-in-scadenza"] == found["nexus-modelli-in-scadenza"]
    monkeypatch.setattr(watch.console_settings, "token_days_left", days)
    google = page_text
    no_model_gone.gone("m", 404, ""), no_model_gone.gone("only-tried", 404, "")
    for times, wrong in ((2, []), (1, [watch.SAY["voice"]])):  # not at the first failure
        for _ in range(times):
            watch.tell("voice", works=False)
        found = asyncio.run(watch.look(config))
        assert found["nexus-non-funziona"] == wrong and " m " in found["nexus-modelli-spenti"][0]
        assert len(found["nexus-modelli-spenti"]) == 1
    watch.tell("voice", works=True)
    assert asyncio.run(watch.look(config))["nexus-non-funziona"] == []

    sent = {}

    class Session:
        def __init__(self, **_): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_): pass

        def post(self, url, data):
            sent[url] = data.decode()
            answer = Session()
            answer.status = 201 if "create=1" in url else 404  # a check that has never been needed
            return answer

    monkeypatch.setattr(watch.aiohttp, "ClientSession", Session)
    asyncio.run(watch.signal("KEY", config))
    assert sent["https://hc-ping.com/KEY/nexus-acceso?create=1"] == ""
    assert " m " in sent["https://hc-ping.com/KEY/nexus-modelli-spenti/fail?create=1"]
    assert sent["https://hc-ping.com/KEY/nexus-non-funziona"] == "" and len(sent) == 6


def test_the_board_says_its_own_confirmation(stubs):
    from core.providers.tools.device_mcp import mcp_executor
    from plugins_func.register import Action

    said = []

    async def ready():
        return True

    async def call(conn, client, name, args):
        conn.sentence_id = "s2"  # interrupted meanwhile: it must not be spoken in the next answer
        return '{"action": "RECORD", "response": "Volume a 55."}'

    conn = _conn()
    conn.mcp_client = types.SimpleNamespace(is_ready=ready)
    conn.tts = types.SimpleNamespace(tts_one_sentence=lambda *a, **k: said.append((k["content_detail"], k["sentence_id"])))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mcp_executor, "call_mcp_tool", call)
        result = asyncio.run(mcp_executor.DeviceMCPExecutor(conn).execute(conn, "self_audio_speaker_set_volume", {"change": 10}))
    assert said == [("Volume a 55.", "s1")]
    assert (result.action, result.result, result.response) == (Action.RECORD, "Volume a 55.", "Volume a 55.")


# ---- A whole conversation, from the recognized question to the audio, with a scripted model and voice

class _Model:
    """Each answer is a list of steps: text, a dict with a tool call, an event to wait for, an error."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def response_with_functions(self, session_id, dialogue, functions=None):
        self.asked.append(dialogue)
        for step in self.answers.pop(0):
            if isinstance(step, threading.Event):
                step.wait(5)
            elif isinstance(step, Exception):
                raise step
            elif isinstance(step, dict):
                yield None, [{"index": 0, "id": "call-1", "function": step}]
            else:
                yield step, None


@pytest.fixture
def conversation(monkeypatch):
    """run(model, scenario, ...) starts a connection without a network and gives what the board received."""
    monkeypatch.setattr(asyncio, "sleep", asyncio.tasks.sleep)  # conftest's does not wait
    monkeypatch.setitem(sys.modules, "core.providers.tools.unified_tool_handler", types.SimpleNamespace(UnifiedToolHandler=None))
    monkeypatch.setitem(sys.modules, "plugins_func.loadplugins", types.SimpleNamespace(auto_import_modules=lambda package: None))
    for name in [n for n in sys.modules if n.startswith(("core.handle", "core.connection", "core.providers.tts.base"))]:
        monkeypatch.delitem(sys.modules, name)
    import importlib

    connection = importlib.import_module("core.connection")
    base = importlib.import_module("core.providers.tts.base")

    class Voice(base.TTSProviderBase):
        def _make_audio(self, text, put):
            put(b"\x18" + text[:1].encode("latin-1"))  # one packet of 60 ms with the first letter

        def _get_segment_text(self):
            return None  # the text is spoken when it is complete

    def run(model, scenario, tool=None, memories=None):
        async def main():
            conn = connection.ConnectionHandler.__new__(connection.ConnectionHandler)
            received = []

            async def send(message):
                received.append(json.loads(message) if isinstance(message, str) else message[1:].decode("latin-1"))

            async def call(conn, data):
                return await tool(conn, data)

            vars(conn).update(
                loop=asyncio.get_running_loop(), executor=connection.ThreadPoolExecutor(5), stop_event=threading.Event(),
                logger=_Logger(), config={"system_error_response": "Riprova."}, session_id="s", sample_rate=24000,
                websocket=types.SimpleNamespace(send=send), dialogue=connection.Dialogue(), llm=model, memory=None,
                board=memories and types.SimpleNamespace(memory_prompt=lambda: memories), client_abort=False, aborts=0,
                client_is_speaking=False, client_listen_mode="auto",
                sentence_id=None, intent_type="function_call",
                features={"emoji": False},
                close_after_chat=False,
                cmd_exit=[], called=False, last_activity_time=0, headers={}, question_time=0, marks={},
                func_handler=types.SimpleNamespace(get_functions=lambda: [], handle_llm_function_call=call),
            )
            conn.dialogue.put(connection.Message(role="system", content="Sei Nexus.\n<memory>\n</memory>"))
            conn.tts = Voice()
            await conn.tts.open_audio_channels(conn)

            async def until(done):
                for _ in range(500):
                    if done():
                        return
                    await asyncio.sleep(0.01)
                raise AssertionError(f"never happened, received: {received}")

            conn.until, conn.received = until, received
            try:
                await scenario(conn)
            finally:
                conn.stop_event.set()
                conn.executor.shutdown(wait=False)
            return conn

        return asyncio.run(main())

    return run


def _ask(conn, text):
    from core.handle.receiveAudioHandle import startToChat

    return startToChat(conn, text)


def _stops(conn):
    return [m for m in conn.received if isinstance(m, dict) and m.get("state") == "stop"]


def _said(conn):
    return "".join(m for m in conn.received if isinstance(m, str))


def test_a_question_after_an_interruption_gets_its_answer(conversation):
    slow = threading.Event()

    async def scenario(conn):
        from core.handle.abortHandle import handleAbortMessage

        await _ask(conn, "Prima?")
        await conn.until(lambda: len(model.asked) == 1)
        await handleAbortMessage(conn)
        await _ask(conn, "Seconda?")
        await conn.until(lambda: len(_stops(conn)) == 2)  # the interruption's and the answer's
        slow.set()  # the model goes on with the first answer: too late
        await asyncio.sleep(0.3)

    model = _Model(["Uno.", slow, "Vecchio."], ["Buono."])
    conn = conversation(model, scenario)
    assert _said(conn) == "B" and len(_stops(conn)) == 2
    assert [m.content for m in conn.dialogue.dialogue[1:]] == ["Prima?", "Seconda?", "Buono."]


def test_a_silent_connection_is_closed_with_everything_it_holds(conversation):
    async def scenario(conn):
        closed = []

        async def close():
            closed.append(conn.executor)  # by then the threads are free: it can wait for the board 10 s

        conn.websocket.close = close
        conn.vad, conn.device_id, conn.timeout_seconds, conn.last_activity_time = None, None, 1, 1.0
        executor = conn.executor
        conn.timeout_task = asyncio.create_task(conn._check_timeout())
        await conn.timeout_task
        assert closed == [None] and conn.stop_event.is_set()
        conn.executor = executor  # for the fixture

    conversation(_Model(), scenario)


def test_the_radio_opens_only_addresses_of_the_web(conversation, monkeypatch):
    async def scenario(conn):
        from core.providers.tts import base

        opened = []
        monkeypatch.setattr(base, "OpusEncoderUtils", lambda *a, **k: "encoder")
        monkeypatch.setattr(base, "stream_url_to_opus", lambda conn, url, *a: opened.append((url, a[1], a[3])))
        conn.sentence_id = "s1"
        for url in ("file:///proc/self/environ", "data/console.yaml", "https://radio.example/stream"):
            conn.tts.tts_text_queue.put(base.TTSMessageDTO("s1", base.SentenceType.MIDDLE, base.ContentType.FILE, content_file=url))
        await conn.until(lambda: opened)
        assert opened == [("https://radio.example/stream", "encoder", 24000)]
        await conn.until(lambda: [m["on"] for m in conn.received if m.get("event") == "music"] == [True, False])

    conversation(_Model(), scenario)


def test_an_interruption_before_the_model_is_asked(conversation):
    async def scenario(conn):
        conn.sentence_id = "newer"
        conn.chat("Vecchia?", "older")  # the abort came while the question waited for its thread
        assert conn.sentence_id == "newer"
        await _ask(conn, "Nuova?")
        await conn.until(lambda: _stops(conn))

    assert _said(conversation(_Model(["Vecchio."], ["Nuovo."]), scenario)) == "N"


@pytest.mark.parametrize("answer", [[RuntimeError("no network")], ["Allora", RuntimeError("cut")]])
def test_a_model_that_fails_still_ends_the_answer(conversation, answer):
    async def scenario(conn):
        await _ask(conn, "Che ore sono?")
        await conn.until(lambda: _stops(conn))

    assert _said(conversation(_Model(answer), scenario))  # something was said, then "stop"


def test_a_late_tool_does_not_speak_in_the_next_answer(conversation):
    from plugins_func.register import Action, ActionResponse

    started = []

    async def tool(conn, data):
        started.append(data["name"])
        await asyncio.sleep(0.3)
        return ActionResponse(Action.RESPONSE, "ok", "Vecchio strumento.")

    async def scenario(conn):
        from core.handle.abortHandle import handleAbortMessage

        await _ask(conn, "Metti la radio")
        await conn.until(lambda: started)
        await handleAbortMessage(conn)
        await _ask(conn, "Che ore sono?")
        await conn.until(lambda: len(_stops(conn)) == 2)
        await asyncio.sleep(0.4)

    conn = conversation(_Model([{"name": "play_radio", "arguments": "{}"}], ["Le tre."]), scenario, tool)
    assert _said(conn) == "L"
    assert [m.content for m in conn.dialogue.dialogue[1:]] == ["Metti la radio", "Che ore sono?", "Le tre."]


def test_called_after_two_quiet_minutes_it_listens(conversation):
    """The channel is still open: the silence before the call is not a reason to say goodbye."""
    async def scenario(conn):
        from core.handle.receiveAudioHandle import no_voice_close_connect
        from core.handle.textHandler.listenMessageHandler import ListenTextMessageHandler

        conn.last_activity_time, conn.loudest = (time.time() - 130) * 1000, 0
        conn.reset_audio_states = lambda: None
        await ListenTextMessageHandler().handle(conn, {"state": "start", "mode": "auto"})
        await no_voice_close_connect(conn, False)
        await asyncio.sleep(0.05)

    assert conversation(_Model(["Ciao."]), scenario).received == []


@pytest.mark.parametrize("words", ["Basta.", "Basta così!", "Stop", "Spegniti.", "Fermati."])
def test_a_spoken_exit_ends_the_answer_before_it_closes(conversation, words):
    """The board takes a channel closed after "start" and before "stop" for a server that has died."""
    async def scenario(conn):
        settings = Path(__file__).parent.parent / "data" / ".config.yaml"
        conn.cmd_exit = yaml.safe_load(settings.read_text(encoding="utf-8"))["exit_commands"]

        async def close():
            conn.received.append("closed")

        conn.close = close
        await _ask(conn, words)

    received = conversation(_Model(), scenario).received
    assert [m if isinstance(m, str) else m.get("state", m["type"]) for m in received] == ["stt", "start", "stop", "closed"]


@pytest.mark.parametrize("words, ends", [
    ("Ehi, basta! Non è possibile che dica sempre queste cose. Smettila", True), ("Nexus, basta, grazie.", True),
    ("Stai zitto!", True), ("Pasta.", False), ("Basta, metti la radio", False), ("Quanto sale basta nella pasta?", False),
    ("Basta sale?", False), ("Grazie, ciao", False), ("", False)])
def test_what_ends_a_conversation_at_once(stubs, words, ends):
    from core.handle.intentHandler import is_exit
    settings = Path(__file__).parent.parent / "data" / ".config.yaml"
    assert is_exit(words, yaml.safe_load(settings.read_text(encoding="utf-8"))["exit_commands"]) is ends


@pytest.mark.parametrize("message, words, ends", [
    ({"type": "listen", "state": "detect", "text": "nexus"}, "Pasta.", True),
    ({"type": "abort", "reason": "wake_word_detected"}, "Pasta!", True),
    ({"type": "listen", "state": "detect", "text": "nexus"}, "Come si cuoce la pasta?", False),
    ({"type": "abort"}, "Pasta.", False)])
def test_pasta_means_basta_only_right_after_the_wake_word(conversation, message, words, ends):
    async def scenario(conn):
        from core.handle.intentHandler import check_direct_exit
        from core.handle.textHandler.abortMessageHandler import AbortTextMessageHandler
        from core.handle.textHandler.listenMessageHandler import ListenTextMessageHandler

        async def close():
            pass

        conn.close, conn.reset_audio_states = close, lambda: None
        conn.config = {**conn.config, "wakeup_words": ["nexus"], "enable_greeting": False}
        await (AbortTextMessageHandler if message["type"] == "abort" else ListenTextMessageHandler)().handle(conn, message)
        assert await check_direct_exit(conn, words) is ends
        assert not await check_direct_exit(conn, "Pasta.")  # by now it can be the answer to a question

    conversation(_Model(), scenario)


@pytest.mark.parametrize("words, noise", [
    ("Grazie.", True), (" Grazie a tutti!", True), ("Grazie per la visione.", True),
    ("Sottotitoli creati dalla comunità Amara.org", True), ("No, grazie", False), ("Sì, grazie.", False),
    ("Grazie, che ore sono?", False), ("Come si dice grazie in greco?", False)])
def test_what_whisper_hears_in_a_silent_room_is_no_question(stubs, words, noise):
    from core.providers.asr.base import NOISE
    assert bool(NOISE.fullmatch(words)) is noise


class _KeptLog(_Logger):
    """What reaches the log at its normal level."""

    def __init__(self):
        self.lines = ""

    def __getattr__(self, name):
        def write(message="", *a, **k):
            if name != "debug":
                self.lines += f"{message}\n"
        return write


def test_what_is_said_stays_out_of_the_log(conversation):
    log = _KeptLog()

    async def scenario(conn):
        conn.logger = log
        await _ask(conn, "Ricordati che mi chiamo Anna")
        await conn.until(lambda: _stops(conn))

    assert _said(conversation(_Model(["Ciao Anna."]), scenario)) == "C"
    assert log.lines and "Anna" not in log.lines


def test_what_a_tool_is_asked_stays_out_of_the_log(stubs, monkeypatch):
    from core.providers.tools import unified_tool_manager
    from core.providers.tools.device_mcp import mcp_handler

    log, name, tool = _KeptLog(), "self.reminder.add", "self_reminder_add"
    monkeypatch.setattr(mcp_handler, "logger", log)
    monkeypatch.setattr(unified_tool_manager, "setup_logging", lambda: log)

    async def run():
        client = mcp_handler.MCPClient()
        client.name_mapping[tool], client.tools[tool] = name, {}
        await client.set_ready(True)

        async def send(message):
            call = json.loads(message)["payload"]
            assert call["params"] == {"name": name, "arguments": {"label": "visita"}}
            await client.resolve_call_result(call["id"], {"content": [{"type": "text", "text": "visita: fatto"}]})

        conn = types.SimpleNamespace(features={"mcp": True}, websocket=types.SimpleNamespace(send=send), logger=log)

        async def execute(conn, tool, arguments):
            return await mcp_handler.call_mcp_tool(conn, client, tool, json.dumps(arguments))

        manager = unified_tool_manager.ToolManager(conn)
        manager.executors["board"] = types.SimpleNamespace(execute=execute)
        monkeypatch.setattr(manager, "get_tool_type", lambda tool: "board")
        assert await manager.execute_tool(tool, {"label": "visita"}) == "visita: fatto"

    asyncio.run(run())
    assert name in log.lines and tool in log.lines and "visita" not in log.lines


def test_cut_arguments_go_back_to_the_model_with_the_memories(conversation):
    async def scenario(conn):
        await _ask(conn, "Ricorda che mi chiamo Anna")
        await conn.until(lambda: _stops(conn))

    model = _Model([{"name": "self_memory_add", "arguments": '{"text": "Si ch'}], ["Riprovo."])
    conn = conversation(model, scenario, memories="[4] Ama i \\1 backslash")
    assert _said(conn) == "R" and len(model.asked) == 2
    assert all("[4] Ama i \\1 backslash" in dialogue[0]["content"] for dialogue in model.asked)
    call, result = model.asked[1][-2:]
    assert call["tool_calls"][0]["function"]["arguments"] == "{}" and "incomplete" in result["content"]


def test_a_reminder_is_spoken_and_can_be_put_off(conversation):
    log = _KeptLog()

    async def scenario(conn):
        from core.handle.textHandle import handleTextMessage

        conn.logger, voice, conn.tts = log, conn.tts, None  # just connected: the voice is not ready yet
        await handleTextMessage(conn, json.dumps({"type": "nexus", "event": "reminder", "id": 1, "text": "chiamare  la mamma"}))
        await asyncio.sleep(0.15)
        conn.tts = voice
        await conn.until(lambda: _stops(conn))
        await _ask(conn, "Ricordamelo tra dieci minuti")
        await conn.until(lambda: len(_stops(conn)) == 2)

    model = _Model(["Va bene."])
    conn = conversation(model, scenario)
    spoken = [m.get("state") for m in conn.received if isinstance(m, dict)]
    assert spoken[:3] == ["start", "sentence_start", "stop"] and _said(conn) == "PV"
    note, said, question = [m["content"] for m in model.asked[0][1:]]
    assert "self_reminder_add" in note and said == "Promemoria: chiamare la mamma."
    assert question.endswith("] Ricordamelo tra dieci minuti")  # the present time is beside it
    assert log.lines and "mamma" not in log.lines


def test_a_reminder_gives_way_to_a_question(conversation):
    async def scenario(conn):
        from core.handle.nexusEvents import handle_event

        voice, conn.tts = conn.tts, None
        await handle_event(conn, {"event": "reminder", "text": "la spesa"})
        await asyncio.sleep(0.05)
        conn.tts = voice
        await _ask(conn, "Che ore sono?")
        await conn.until(lambda: _stops(conn))
        await conn.reminder_task

    assert _said(conversation(_Model(["Le tre."]), scenario)) == "L"


def test_a_voice_in_trouble_frees_its_thread(stubs):
    from core.providers.tts.base import TTSProviderBase

    class Voice(TTSProviderBase):
        _get_segment_text = None

        def _make_audio(self, text, put):
            tries.append(text)
            self.conn.sentence_id = "s2"  # interrupted during the first try
            raise ConnectionError

    tries, tts = [], Voice()
    tts.conn = _conn()
    tts._synthesize("Ciao", None, "s1")
    assert tries == ["Ciao"]


def test_the_voice_changes_during_a_conversation(stubs):
    from core.providers.tts.edge import TTSProvider

    tts = TTSProvider({"voice": "it-IT-IsabellaNeural", "rate": 10})
    assert (tts._settings.voice, tts._settings.rate, tts._settings.pitch) == (
        "Microsoft Server Speech Text to Speech Voice (it-IT, IsabellaNeural)", "+10%", "+0Hz")
    tts.set_voice(voice="it-IT-DiegoNeural", pitch=-8, rate=-8)
    assert "Diego" in tts._settings.voice and (tts._settings.rate, tts._settings.pitch) == ("-8%", "-8Hz")
