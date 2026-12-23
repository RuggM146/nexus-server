"""The assistant's tools, without network: what they make of the answers of each service, and of its silence."""

import asyncio
import importlib
import queue
import sys
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest


class _Log(list):
    """A logger that remembers what it was told."""

    def bind(self, **kwargs):
        return self

    def error(self, message):
        self.append(message)

    warning = info = debug = error


def _conn():
    return types.SimpleNamespace(config={}, logger=_Log(), sentence_id="s1", tts=types.SimpleNamespace(
        store_tts_text=lambda sentence_id, text: None, tts_text_queue=queue.Queue()))


def _played(conn):
    """What the tool sent to the voice: the sentences and the audio addresses."""
    messages = conn.tts.tts_text_queue
    return [m.content_file or m.content_detail for m in (messages.get() for _ in range(messages.qsize()))]


def _serve(monkeypatch, answers, online=None):
    """A fake web: answers go from a piece of the address to the body, or to (status, body).
    It stays silent until `online`, if given, is set. Returns the addresses asked."""
    asked = []

    async def send(self, request, **kwargs):
        asked.append(str(request.url))
        if online:
            await asyncio.get_running_loop().run_in_executor(None, online.wait, 5)
        answer = next(answer for piece, answer in answers.items() if piece in str(request.url))
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        return httpx.Response(status, request=request, **{"content" if isinstance(body, bytes) else "json": body})

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return asked


@pytest.fixture
def plugins(monkeypatch):
    class _Logger:
        def bind(self, **kwargs):
            return self

        def __getattr__(self, name):
            return lambda *a, **k: None

    monkeypatch.setitem(sys.modules, "config.logger", types.SimpleNamespace(setup_logging=lambda *a, **k: _Logger()))
    from plugins_func.functions import get_news, play_radio

    return play_radio, get_news


def test_radio_prefers_the_exact_name(plugins):
    play_radio, _ = plugins
    stations = [{"name": "RTL 102.5 Best"}, {"name": "RTL 102.5 "}, {"name": "Radio Zeta"}]
    assert play_radio.pick_station("rtl 102.5", stations)["name"] == "RTL 102.5 "
    assert play_radio.pick_station("radio z", stations)["name"] == "Radio Zeta"
    assert play_radio.pick_station("deejay", stations)["name"] == "RTL 102.5 Best"  # most voted
    assert play_radio.pick_station("deejay", []) is None


def test_news_headlines(plugins):
    _, get_news = plugins
    rss = """<?xml version="1.0"?><rss><channel>
      <item><title>Primo</title><description>&lt;p&gt;Il riassunto&lt;/p&gt;</description></item>
      <item><title>Secondo</title></item></channel></rss>""".encode()
    assert get_news.headlines(rss) == ["- Primo: Il riassunto", "- Secondo"]


def test_radio_finds_relaxing_sounds(plugins, monkeypatch):
    play_radio, _ = plugins
    asked = _serve(monkeypatch, {"radio-browser": [{"name": "Nature Radio Rain", "url_resolved": "https://rain.example"}]})
    conn = _conn()
    asyncio.run(play_radio.play_radio(conn, "suono della pioggia"))
    assert "name=Nature+Radio+Rain" in asked[0]
    assert _played(conn) == ["Ecco la pioggia.", "https://rain.example"]
    asyncio.run(play_radio.play_radio(conn, "Radio Mare"))  # a station, not the sound of the sea
    assert "name=Radio+Mare" in asked[1]


def _met_norway():
    """Three days in Rome from today: 48 hours, four blocks of six, and a last step without a sky."""
    midnight = datetime.now(ZoneInfo("Europe/Rome")).replace(hour=0, minute=0, second=0, microsecond=0)

    def step(hour, **sky):
        return {"time": f"{(midnight + timedelta(hours=hour)).astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                "data": {"instant": {"details": {"air_temperature": hour % 24, "relative_humidity": 80.4,
                                                 "wind_speed": 2.0}}, **sky}}

    def sky(symbol, rain=0.0):
        return {"summary": {"symbol_code": symbol}, "details": {"precipitation_amount": rain}}

    hours = [step(h, next_1_hours=sky("cloudy")) for h in range(48)]
    hours[34] = step(34, next_1_hours=sky("lightrainshowers_day", 0.4))  # tomorrow at ten
    return {"properties": {"timeseries": [
        *hours, *(step(h, next_6_hours=sky("clearsky_night")) for h in range(48, 72, 6)), step(72)]}}


def test_weather_when_open_meteo_refuses(plugins, monkeypatch):
    from plugins_func.functions import get_weather

    log, conn = _Log(), _conn()
    monkeypatch.setattr(get_weather, "logger", log)
    asked = _serve(monkeypatch, {
        "open-meteo.com": (429, {"error": True, "reason": "Daily API request limit exceeded"}),
        "nominatim": [{"name": "Palermo", "lat": "38.11", "lon": "13.35",
                       "address": {"state": "Sicilia", "country": "Italia", "country_code": "it"}}],
        "api.met.no": _met_norway(),
    })
    report = asyncio.run(get_weather.get_weather(conn, "Palermo")).result
    days = [datetime.now(ZoneInfo("Europe/Rome")).date() + timedelta(days=i) for i in range(3)]
    assert report.splitlines() == [
        "Località: Palermo, Sicilia, Italia",
        "Adesso: coperto, 0 gradi, umidità 80%, vento 7 km/h",
        "Prossimi giorni:",
        f"oggi {days[0]}: coperto, min 0 max 23 gradi, pioggia 0 mm",
        f"domani {days[1]}: rovesci deboli, min 0 max 23 gradi, pioggia 0.4 mm",
        f"{get_weather.DAYS[days[2].weekday()]} {days[2]}: sereno, min 0 max 18 gradi, pioggia 0 mm",
    ]
    assert "Daily API request limit exceeded" in log[-1]

    before = len(asked)
    assert asyncio.run(get_weather.get_weather(conn, " palermo")).result == report
    assert len(asked) == before  # from memory
    get_weather.cache_manager.clear(get_weather.CacheType.WEATHER)
    asyncio.run(get_weather.get_weather(conn, "Palermo"))
    assert not [url for url in asked[before:] if "geocoding" in url or "nominatim" in url]  # still knows where it is


def test_a_connection_never_waits_for_the_weather(plugins, monkeypatch, tmp_path):
    from core.utils.prompt_manager import PromptManager
    from plugins_func.functions import get_weather

    online = threading.Event()
    _serve(monkeypatch, {
        "geocoding": {"results": [{"name": "Genova", "country": "Italia", "latitude": 44.4, "longitude": 8.9,
                                   "timezone": "Europe/Rome"}]},
        "forecast": {
            "current": {"weather_code": 0, "temperature_2m": 11.2, "apparent_temperature": 9.8,
                        "relative_humidity_2m": 60, "wind_speed_10m": 12.4},
            "daily": {"time": ["2026-12-21", "2026-12-22"], "weather_code": [0, 3], "temperature_2m_min": [6.1, 5.9],
                      "temperature_2m_max": [12.0, 13.5], "precipitation_probability_max": [0, 53]}},
    }, online)
    template = tmp_path / "prompt.txt"
    template.write_text("{{local_address}}: {{weather_info}}", encoding="utf-8")
    manager = PromptManager({"prompt_template": str(template),
                             "plugins": {"get_weather": {"default_location": "Genova"}}}, _Log())
    monkeypatch.setattr(manager, "_get_current_time_info", lambda: ("", "", ""))  # it needs cnlunar
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()

    def prompt():
        start = time.time()
        manager.update_context_info(types.SimpleNamespace(loop=loop), "10.0.0.1")
        text = manager.build_enhanced_prompt("", "board", "10.0.0.1")
        assert time.time() - start < 1
        return text

    assert "call get_weather" in prompt()  # the service has not answered yet
    online.set()
    for _ in range(500):
        if get_weather.cached_report("Genova"):
            break
        time.sleep(0.01)
    assert "domani 2026-12-22: coperto, min 6 max 14 gradi, pioggia 53%" in prompt()
    loop.call_soon_threadsafe(loop.stop)


def test_podcast_plays_the_newest_episode_or_the_one_named(plugins, monkeypatch):
    from plugins_func.functions import play_podcast

    feed = """<?xml version="1.0"?><rss><channel><title>Storie</title>
      <item><title>Avviso senza audio</title><pubDate>Mon, 20 Jul 2020 10:00:00 +0000</pubDate></item>
      <item><title>#12 Il mare</title><pubDate>Sun, 19 Jul 2020 10:00:00 -0000</pubDate>
        <enclosure url="https://cdn.example/12.mp3" type="audio/mpeg"/></item>
      <item><title>#11 La città d'inverno</title><pubDate>Wed, 01 Jul 2020 10:00:00 GMT</pubDate>
        <enclosure url="https://cdn.example/11.mp3" type="audio/mpeg"/></item></channel></rss>""".encode()
    _serve(monkeypatch, {"itunes": {"results": [{"collectionName": "Senza feed"},
                                                {"collectionName": "Storie", "feedUrl": "https://feed.example/rss"}]},
                         "feed.example": feed})
    conn = _conn()
    newest = ["Ecco la puntata del 19 luglio 2020: 12 Il mare.", "https://cdn.example/12.mp3"]
    asyncio.run(play_podcast.play_podcast(conn, "Storie"))
    assert _played(conn) == newest
    asyncio.run(play_podcast.play_podcast(conn, "Storie", "l'ultima puntata"))
    assert _played(conn) == newest
    asyncio.run(play_podcast.play_podcast(conn, "Storie", "la puntata sulla città d'inverno"))
    assert _played(conn) == ["Ecco la puntata del primo luglio 2020: 11 La città d'inverno.", "https://cdn.example/11.mp3"]
    answer = asyncio.run(play_podcast.play_podcast(conn, "Storie", "vulcani"))
    assert answer.result == "Non trovo la puntata «vulcani» del podcast Storie." and _played(conn) == []


def _match(when, home, away, goals=("0", "0"), kind="STATUS_FULL_TIME", state="post", winner=None, **more):
    return {"date": when, "competitions": [{
        "status": {"displayClock": "67'", "type": {"name": kind, "state": state,
                                                   "completed": state == "post" and kind != "STATUS_POSTPONED"}},
        "competitors": [{"homeAway": side, "team": {"displayName": team}, "score": score, "winner": team == winner}
                        for side, team, score in (("away", away, goals[1]), ("home", home, goals[0]))]}], **more}


def test_football_matches_of_a_team(plugins, monkeypatch):
    from plugins_func.functions import get_football

    league = {"league": {"abbreviation": "Serie A"}}
    asked = _serve(monkeypatch, {
        "search": {"items": [{"id": "1", "displayName": "Roma", "defaultLeagueSlug": "uefa.wchampions"},
                             {"id": "2", "displayName": "Romania", "defaultLeagueSlug": "uefa.nations"},
                             {"id": "104", "displayName": "AS Roma", "defaultLeagueSlug": "ita.1"}]},
        "fixture=true": {"events": [
            _match("2020-07-25T19:45Z", "Torino", "AS Roma", state="pre", kind="STATUS_SCHEDULED", **league),
            _match("2020-01-31T17:00Z", "AS Roma", "Parma", state="pre", kind="STATUS_SCHEDULED", **league)]},
        "schedule": {"events": [
            _match("2020-01-19T14:00Z", "AS Roma", "Genoa", ({"displayValue": "3"}, {"displayValue": "1"}), **league),
            _match("2020-01-22T14:00Z", "Lecce", "AS Roma", kind="STATUS_POSTPONED", **league),
            _match("2020-01-26T17:00Z", "Lazio", "AS Roma", ("1", "1"), state="in", kind="STATUS_SECOND_HALF", **league)]},
    })
    women, men = ({"displayName": "Germany", "defaultLeagueSlug": f"uefa.{kind}nations"} for kind in ("w.", ""))
    assert get_football.pick_team("Germany", [women, men]) is men
    report = asyncio.run(get_football.get_football(_conn(), "Roma")).result
    assert "/teams/104/schedule" in asked[1]
    assert report.splitlines() == [
        "AS Roma",
        "Ultime partite:",
        "domenica 19 gennaio 2020: AS Roma - Genoa 3-1 (Serie A)",
        "mercoledì 22 gennaio 2020: Lecce - AS Roma (Serie A), rinviata o sospesa",
        "domenica 26 gennaio 2020: Lazio - AS Roma 1-1 (Serie A), in corso, 67'",
        "Prossime partite:",
        "venerdì 31 gennaio 2020, ore 18:00: AS Roma - Parma (Serie A)",
        "sabato 25 luglio 2020, ore 21:45: Torino - AS Roma (Serie A)",
    ]


def test_football_table_between_two_seasons(plugins, monkeypatch):
    from plugins_func.functions import get_football

    def row(team, rank, points):
        return {"team": {"displayName": team}, "stats": [{"name": "rank", "value": rank}, {"name": "points", "value": points}]}

    _serve(monkeypatch, {
        "standings": {"children": [{"name": "Group A", "standings": {"entries": [
            row("Spain", 2.0, 4.0), row("Norway", 1.0, 9.0)]}}]},
        "dates=": {"events": []},
        "scoreboard": {"events": [
            _match("2020-07-19T19:00Z", "Spain", "Norway", ("1", "1"), "STATUS_FINAL_PEN", winner="Norway"),
            _match("2020-07-15T19:00Z", "Spain", "Italy", ("2", "1"), "STATUS_FINAL_AET")]},
    })
    assert asyncio.run(get_football.get_football(_conn(), competition="Mondiali")).result.splitlines() == [
        "Mondiali",
        "Classifica (posto, squadra, punti):",
        "Group A: 1 Norway 9, 2 Spain 4",
        "Ultime partite:",
        "mercoledì 15 luglio 2020: Spain - Italy 2-1, dopo i supplementari",
        "domenica 19 luglio 2020: Spain - Norway 1-1, ai rigori vince Norway",
        "Prossime partite:",
        "nessuna in programma a breve",
    ]


def test_currency(plugins, monkeypatch):
    from plugins_func.functions import convert_currency

    asked = _serve(monkeypatch, {"frankfurter": {"amount": 50.0, "base": "USD", "date": "2020-12-21",
                                                 "rates": {"EUR": 46.698}}})
    answer = asyncio.run(convert_currency.convert_currency(_conn(), 50, "usd", ""))
    assert "amount=50&base=USD&symbols=EUR" in asked[0]
    assert answer.result == "50 USD = 46.698 EUR (cambio BCE del 21 dicembre 2020)"


@pytest.mark.parametrize("silent", [False, True], ids=["refused", "silent"])
@pytest.mark.parametrize("tool, arguments", [
    ("get_weather", {"location": "Torino"}), ("play_radio", {"station": "deejay"}), ("get_news", {}),
    ("play_podcast", {"podcast": "Storie"}), ("get_football", {"team": "Roma"}), ("get_football", {}),
    ("convert_currency", {"amount": 50, "from_currency": "USD"}),
])
def test_every_tool_answers_when_the_web_does_not(plugins, monkeypatch, tool, arguments, silent):
    module, conn = importlib.import_module(f"plugins_func.functions.{tool}"), _conn()
    if tool == "get_weather":
        monkeypatch.setattr(module, "logger", conn.logger)
    if silent:  # else conftest.py refuses every connection
        async def send(self, request, **kwargs):
            await asyncio.Event().wait()
        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        monkeypatch.setattr(module, "MAX_S", 0.05)

    answer = asyncio.run(asyncio.wait_for(getattr(module, tool)(conn, **arguments), 5))
    assert (answer.response or answer.result).endswith(".")
    assert ("TimeoutError" if silent else "ConnectError") in conn.logger[-1]
    assert _played(conn) == []


def test_a_radio_found_late_belongs_to_the_old_request(plugins, monkeypatch):
    radio, _ = plugins
    conn = _conn()

    async def find_station(name):
        conn.sentence_id = "s2"  # the user interrupted and asked something else
        return "Radio Deejay", "http://radio/deejay"

    monkeypatch.setattr(radio, "find_station", find_station)
    asyncio.run(radio.play_radio(conn, "deejay"))
    messages = conn.tts.tts_text_queue
    assert {messages.get().sentence_id for _ in range(messages.qsize())} == {"s1"}  # the voice drops them


def test_every_game_gives_its_rules_and_draws_the_secret(plugins):
    from plugins_func.functions import gioca

    for name in [*gioca.GAMES, "a_caso", "scacchi"]:
        answer = gioca.gioca(name)
        assert answer.action.name == "REQLLM" and answer.result.startswith("Gioco: ") and answer.response is None
    assert len({gioca.gioca("indovina_il_numero").result for _ in range(40)}) > 5
    assert set(gioca.GIOCA_DESC["function"]["parameters"]["properties"]["tipo"]["enum"]) == {*gioca.GAMES, "a_caso"}


def test_change_of_character_in_the_conversation(plugins, monkeypatch):
    from core import characters, chat_history
    from core.utils.dialogue import Dialogue, Message
    from plugins_func.functions.cambia_personaggio import cambia_personaggio

    monkeypatch.setattr(chat_history, "_chats", {})
    monkeypatch.setattr(chat_history, "_archive", chat_history.deque(maxlen=5))
    base, socrate = characters.find("base"), characters.find("socrate")
    shared = {"prompt": base["prompt"], "selected_module": {"TTS": "Edge"}, "TTS": {"Edge": {"voice": base["voice"]}},
              "character_voices": {"socrate": {"voice": "it-IT-ElsaNeural", "pitch": 2, "rate": 0}}}
    sent, voices, saved = [], [], []

    async def send(message):
        sent.append(message)

    async def save_now():
        saved.append(shared["prompt"])

    conn = _conn()
    conn.config, conn.device_id, conn.dialogue = {"prompt": base["prompt"]}, "dev", Dialogue()
    conn.websocket = types.SimpleNamespace(send=send)
    conn.server = types.SimpleNamespace(config=shared, save_now=save_now, become=lambda text: characters.become(shared, text))
    conn.tts.set_voice = lambda **voice: voices.append(voice)
    conn._init_prompt_enhancement = lambda: conn.dialogue.update_system_message(conn.config["prompt"])
    chat_history.restore_dialogue("dev", base["prompt"], conn.dialogue)
    conn.dialogue.dialogue += [Message(role=r, content=c) for r, c in (
        ("system", base["prompt"]), ("user", "Ciao"), ("assistant", "Ciao!"), ("user", "Fammi parlare con Socrate"))]

    async def change(name):
        answer = await cambia_personaggio(conn, name)
        await asyncio.wait([conn.saving]) if hasattr(conn, "saving") else None
        return answer

    assert asyncio.run(change("dante")).action.name == "REQLLM" and not sent
    answer = asyncio.run(change("socrate"))
    assert answer.response == socrate["hello"]
    assert [(m.role, m.content) for m in conn.dialogue.dialogue] == [
        ("system", socrate["prompt"]), ("user", "Fammi parlare con Socrate")]
    assert voices == [{"voice": "it-IT-ElsaNeural", "pitch": 2, "rate": 0}]  # the one the user chose for him
    assert '"color": [255, 140, 0]' in sent[0] and saved == [shared["prompt"]] == [socrate["prompt"]]
    assert [c["persona"] for c in chat_history.list_chats()] == [socrate["prompt"][:80], base["prompt"]]
    # The next connection goes on with the same chat
    after = Dialogue()
    assert chat_history.restore_dialogue("dev", socrate["prompt"], after) == 1


def test_yes_to_the_question_after_the_alarm(plugins, monkeypatch):
    from core import chat_history
    from core.handle.nexusEvents import ALARM_QUESTION, handle_event
    from core.utils.dialogue import Dialogue
    from plugins_func.functions import get_weather

    monkeypatch.setattr(chat_history, "_history", chat_history.deque(maxlen=50))
    asked = []

    async def weather_report(city):
        asked.append(city)

    monkeypatch.setattr(get_weather, "weather_report", weather_report)
    conn = _conn()
    conn.dialogue, conn.config = Dialogue(), {"plugins": {"get_weather": {"default_location": "Milano"}}}

    async def run():
        await handle_event(conn, {"type": "nexus", "event": "altro"})
        assert not conn.dialogue.dialogue
        await handle_event(conn, {"type": "nexus", "event": "alarm_asked", "morning": True})
        await conn.weather_task

    asyncio.run(run())
    note, question = conn.dialogue.dialogue
    assert (note.role, question.role, question.content) == ("user", "assistant", ALARM_QUESTION)
    assert "get_weather" in note.content and "get_news" in note.content and asked == ["Milano"]
    # The panel shows the question, not the note for the model
    assert [m["content"] for m in chat_history.get_chat_history()] == [ALARM_QUESTION]
    assert [m["content"] for m in chat_history._transcript(conn.dialogue)] == [ALARM_QUESTION]


def test_the_first_start_asks_the_name(plugins, monkeypatch):
    from core import chat_history
    from core.handle.nexusEvents import FIRST_QUESTION, handle_event
    from core.utils.dialogue import Dialogue

    monkeypatch.setattr(chat_history, "_history", chat_history.deque(maxlen=50))
    conn = _conn()
    conn.dialogue, conn.config = Dialogue(), {"nexus_device": {"wake_word": "ehi socrate"}}
    asyncio.run(handle_event(conn, {"type": "nexus", "event": "first_start"}))
    note, question = conn.dialogue.dialogue
    assert question.content == FIRST_QUESTION == "Eccomi, sono collegato! Come ti chiami?"
    assert all(text in note.content for text in ("self_memory_add", "ehi socrate", "K2"))
    assert [m["content"] for m in chat_history.get_chat_history()] == [FIRST_QUESTION]
