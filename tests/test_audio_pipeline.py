"""Radio streaming stops at once, and reply sentences are synthesized ahead, in order."""

import socket
import sys
import threading
import time
import types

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
