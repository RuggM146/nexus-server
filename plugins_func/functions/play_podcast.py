"""Podcasts: Apple's directory finds the show, its RSS feed the episode (free, no key)."""

import asyncio
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import mktime_tz, parsedate_tz

from plugins_func.functions._shared import MAX_S, italian_date, web_client
from plugins_func.functions.play_radio import play_stream
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

PLAY_PODCAST_DESC = {
    "type": "function",
    "function": {
        "name": "play_podcast",
        "description": "Fa ascoltare un podcast: \"metti l'ultima puntata del podcast Indagini\".",
        "parameters": {
            "type": "object",
            "properties": {
                "podcast": {"type": "string", "description": "Titolo del podcast o nome di chi lo fa"},
                "episode": {
                    "type": "string",
                    "description": "Titolo o argomento della puntata, solo se l'utente lo dice",
                },
            },
            "required": ["podcast"],
        },
    },
}

# Said to ask for an episode, not to name it: "l'ultima puntata", "la puntata 224"
NOT_A_TITLE = {"l", "la", "ultima", "ultimo", "puntata", "episodio"}


def _words(text):
    return set(re.findall(r"\w+", text.lower()))


def read_episodes(parser, wanted):
    """The episodes with audio among those read so far, as (share of the wanted words in the
    title, time, title, audio URL); with no wanted words the share is 1."""
    for _, item in parser.read_events():
        if item.tag != "item":
            continue
        audio, when = item.find("enclosure"), parsedate_tz(item.findtext("pubDate") or "")
        # Many titles begin with "#224": the voice would read the sign aloud
        title = (item.findtext("title") or "").replace("#", "").strip()
        if (audio is not None and when and audio.get("type", "audio").startswith("audio")
                and audio.get("url", "").startswith("http")):
            # Long words weigh more: "la nascita di Roma" is not "la guerra di Crimea"
            share = sum(map(len, wanted & _words(title))) / sum(map(len, wanted)) if wanted else 1
            yield share, mktime_tz(when), title, audio.get("url")
        item.clear()


async def find_episode(podcast, title=""):
    """The newest episode of a podcast, or the one closest to the title; None if there is none."""
    wanted = _words(title) - NOT_A_TITLE
    async with web_client() as client:
        found = (await client.get("https://itunes.apple.com/search", params={
            "term": podcast, "country": "IT", "media": "podcast", "limit": 5})).raise_for_status().json()
        feed = next((show["feedUrl"] for show in found["results"] if show.get("feedUrl")), None)
        if not feed:
            return None
        best, parser = None, ET.XMLPullParser(["end"])
        async with client.stream("GET", feed) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                parser.feed(chunk)
                for episode in read_episodes(parser, wanted):
                    # Feeds go from the newest back, and some weigh megabytes: enough read
                    if best and best[0] == 1 and episode[1] < best[1]:
                        return best
                    if episode[0] > 0.5:
                        best = max(best or episode, episode)
        return best


@register_function("play_podcast", PLAY_PODCAST_DESC, ToolType.SYSTEM_CTL)
async def play_podcast(conn: "ConnectionHandler", podcast: str, episode: str = ""):
    sentence_id = conn.sentence_id
    try:
        found = await asyncio.wait_for(find_episode(podcast, episode or ""), MAX_S)
    except Exception as e:
        conn.logger.bind(tag=__name__).error(f"Podcast {podcast}: {e!r}")
        return ActionResponse(Action.REQLLM, "I podcast non sono raggiungibili in questo momento.", None)
    if not found:
        wanted = f"la puntata «{episode}» del" if episode else "il"
        return ActionResponse(Action.REQLLM, f"Non trovo {wanted} podcast {podcast}.", None)
    _, when, title, url = found
    text = f"Ecco la puntata del {italian_date(datetime.fromtimestamp(when))}: {title}."
    play_stream(conn, text, url, sentence_id)
    return ActionResponse(Action.RECORD, f"In onda {title}; si ferma con il tasto centrale", text)
