"""Italian news: the ANSA RSS feeds (free, no key)."""

import asyncio
import re
import xml.etree.ElementTree as ET

from plugins_func.functions._shared import MAX_S, web_client
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

ANSA = "https://www.ansa.it/sito/"
FEEDS = {
    "principali": "ansait_rss.xml",
    "mondo": "notizie/mondo/mondo_rss.xml",
    "politica": "notizie/politica/politica_rss.xml",
    "economia": "notizie/economia/economia_rss.xml",
    "cronaca": "notizie/cronaca/cronaca_rss.xml",
    "sport": "notizie/sport/sport_rss.xml",
    "tecnologia": "notizie/tecnologia/tecnologia_rss.xml",
    "cultura": "notizie/cultura/cultura_rss.xml",
}

GET_NEWS_DESC = {
    "type": "function",
    "function": {
        "name": "get_news",
        "description": "Ultime notizie dall'ANSA: \"che notizie ci sono?\", \"novità dello sport\".",
        "parameters": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": list(FEEDS),
                    "description": "Argomento; principali se l'utente non lo dice",
                }
            },
            "required": [],
        },
    },
}


def headlines(rss: bytes, count=6):
    """Title and summary of the first items of an RSS feed."""
    lines = []
    for item in ET.fromstring(rss).findall(".//item")[:count]:
        summary = re.sub(r"<[^>]+>", "", item.findtext("description") or "").strip()
        lines.append(f"- {item.findtext('title', '').strip()}" + (f": {summary[:200]}" if summary else ""))
    return lines


@register_function("get_news", GET_NEWS_DESC, ToolType.SYSTEM_CTL)
async def get_news(conn: "ConnectionHandler", category: str = "principali"):
    category = category if category in FEEDS else "principali"
    try:
        async with web_client() as client:
            response = await asyncio.wait_for(client.get(ANSA + FEEDS[category]), MAX_S)
            response.raise_for_status()
        lines = headlines(response.content)
    except Exception as e:
        conn.logger.bind(tag=__name__).error(f"ANSA {category}: {e!r}")
        return ActionResponse(Action.REQLLM, "Le notizie non sono raggiungibili in questo momento.", None)
    return ActionResponse(
        Action.REQLLM,
        f"Notizie ANSA, {category} (riassumile a voce, in poche frasi):\n" + "\n".join(lines),
        None,
    )
