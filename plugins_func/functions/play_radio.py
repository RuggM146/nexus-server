"""Internet radio: any station of Radio Browser (community directory, free, no key)."""

import asyncio

import httpx
from core.providers.tts.dto.dto import TTSMessageDTO, SentenceType, ContentType
from plugins_func.functions._shared import MAX_S, web_client
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

PLAY_RADIO_DESC = {
    "type": "function",
    "function": {
        "name": "play_radio",
        "description": (
            "Accende una radio via internet, italiana o del mondo: \"metti Radio Deejay\", "
            "\"accendi la radio\". Suoni per rilassarsi o dormire (pioggia, mare, rumore bianco) solo se non hai self_sleep_play. "
            "Si ferma premendo il tasto centrale della scheda."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "station": {
                    "type": "string",
                    "description": "Nome della radio o del suono, per esempio Radio Deejay. Vuoto se l'utente non lo dice",
                }
            },
            "required": [],
        },
    },
}

# Mirrors of the same directory: the next one is tried when one is down
RADIO_BROWSER = (
    "https://de1.api.radio-browser.info",
    "https://nl1.api.radio-browser.info",
    "https://fi1.api.radio-browser.info",
)
# Relaxing sounds, by the word that asks for them: the directory only has them under these names
SOUNDS = {
    "pioggia": ("la pioggia", "Nature Radio Rain"),
    "mare": ("il mare", "24/7 Seawaves Radio"),
    "rumore bianco": ("il rumore bianco", "White Noise Radio"),
}


def pick_station(name, stations):
    """The station called exactly so, else one whose name starts so, else the most voted."""
    wanted = name.lower().strip()
    for match in (lambda s: s == wanted, lambda s: s.startswith(wanted)):
        for station in stations:
            if match(station["name"].lower().strip()):
                return station
    return stations[0] if stations else None


async def find_station(name):
    """(station name, stream URL), Italian stations first; None if nothing matches."""
    async with web_client(timeout=2) as client:  # short: a silent mirror must leave time for the next
        for base in RADIO_BROWSER:
            try:
                for country in ("IT", None):
                    params = {"name": name, "order": "votes", "reverse": "true",
                              "limit": 10, "hidebroken": "true"}
                    if country:
                        params["countrycode"] = country
                    stations = (await client.get(f"{base}/json/stations/search", params=params)).json()
                    if stations:
                        best = pick_station(name, stations)
                        return best["name"].strip(), best["url_resolved"] or best["url"]
                return None
            except (httpx.HTTPError, ValueError):
                if base == RADIO_BROWSER[-1]:
                    raise


def play_stream(conn, text, url, sentence_id):
    """Says the text, then plays the URL until it ends or the user interrupts. sentence_id: the one of
    the request, read before the search, or a radio found late would play in the next answer."""
    conn.tts.store_tts_text(sentence_id, text)
    conn.tts.tts_text_queue.put(TTSMessageDTO(
        sentence_id=sentence_id, sentence_type=SentenceType.MIDDLE,
        content_type=ContentType.TEXT, content_detail=text))
    # A URL as the "file": the TTS thread streams it (stream_url_to_opus in core/utils/util.py)
    conn.tts.tts_text_queue.put(TTSMessageDTO(
        sentence_id=sentence_id, sentence_type=SentenceType.MIDDLE,
        content_type=ContentType.FILE, content_file=url))


@register_function("play_radio", PLAY_RADIO_DESC, ToolType.SYSTEM_CTL)
async def play_radio(conn: "ConnectionHandler", station: str = None):
    sentence_id = conn.sentence_id
    station = station or conn.config.get("plugins", {}).get("play_radio", {}).get("default_station", "RTL 102.5")
    # "suoni del mare", but not "Radio Mare"
    said, station = next((sound for word, sound in SOUNDS.items()
                          if word in station.lower() and "radio" not in station.lower()), (None, station))
    try:
        found = await asyncio.wait_for(find_station(station), MAX_S)
    except Exception as e:
        conn.logger.bind(tag=__name__).error(f"Radio Browser, {station}: {e!r}")
        return ActionResponse(Action.RESPONSE, "Elenco delle radio non raggiungibile",
                              "In questo momento non riesco a cercare le radio.")
    if not found:
        return ActionResponse(Action.RESPONSE, "Radio non trovata", f"Non trovo la radio {station}.")
    name, url = found
    text = f"Ecco {said or name}."
    play_stream(conn, text, url, sentence_id)
    return ActionResponse(Action.RECORD, f"In onda {name}; si ferma con il tasto centrale", text)
