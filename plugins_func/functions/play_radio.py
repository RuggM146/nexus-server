"""Internet radio: any station of Radio Browser (community directory, free, no key)."""

import httpx
from core.providers.tts.dto.dto import TTSMessageDTO, SentenceType, ContentType
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

PLAY_RADIO_DESC = {
    "type": "function",
    "function": {
        "name": "play_radio",
        "description": (
            "Accende una radio via internet: \"metti Radio Deejay\", \"accendi la radio\", "
            "\"metti RTL 102.5\". Conosce le radio italiane e del mondo. "
            "Si ferma premendo il tasto centrale della scheda."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "station": {
                    "type": "string",
                    "description": "Nome della radio, per esempio Radio Deejay. Vuoto se l'utente non lo dice",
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
HEADERS = {"User-Agent": "NexusVoiceAssistant/1.0"}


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
    async with httpx.AsyncClient(timeout=8, headers=HEADERS) as client:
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
                continue
    return None


@register_function("play_radio", PLAY_RADIO_DESC, ToolType.SYSTEM_CTL)
async def play_radio(conn: "ConnectionHandler", station: str = None):
    station = station or conn.config.get("plugins", {}).get("play_radio", {}).get("default_station", "RTL 102.5")
    found = await find_station(station)
    if not found:
        return ActionResponse(Action.RESPONSE, "Radio non trovata", f"Non trovo la radio {station}.")
    name, url = found
    text = f"Ecco {name}."
    conn.tts.store_tts_text(conn.sentence_id, text)
    conn.tts.tts_text_queue.put(TTSMessageDTO(
        sentence_id=conn.sentence_id, sentence_type=SentenceType.MIDDLE,
        content_type=ContentType.TEXT, content_detail=text))
    # A URL as the "file": the TTS thread streams it until the user interrupts (core/utils/util.py)
    conn.tts.tts_text_queue.put(TTSMessageDTO(
        sentence_id=conn.sentence_id, sentence_type=SentenceType.MIDDLE,
        content_type=ContentType.FILE, content_file=url))
    return ActionResponse(Action.RECORD, f"In onda {name}; si ferma con il tasto centrale", text)
