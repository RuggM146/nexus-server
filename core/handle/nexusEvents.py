"""The extra messages between Nexus and this server, {"type": "nexus", "event": ...}: what the
lights must show, and the question that the board asks by itself after an alarm."""

import asyncio
import json
from typing import TYPE_CHECKING

from core import characters
from core.utils.dialogue import Message

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

ALARM_QUESTION = "Vuoi sapere che ore sono, il meteo e le notizie?"
# A history must begin with the user, so this comes before the question
ALARM_NOTE = (
    "[System] {alarm} has just rung and you asked the question below aloud. If the user says yes: call "
    "get_weather and get_news together, then in a few sentences say the time, today's weather and the two or "
    "three main news. If one of the two fails say so in a few words and give the rest. If they want only one "
    "of the things give that one; if they say no, wish them well in a few words."
)


async def send_event(conn: "ConnectionHandler", event: str, **more):
    """Firmware before 3.0 ignores these. A lost one must not cost the answer."""
    try:
        await conn.websocket.send(json.dumps({"type": "nexus", "event": event, **more}))
    except Exception as e:
        conn.logger.bind(tag=__name__).warning(f"Event {event} not sent: {e!r}")


async def send_colors(conn: "ConnectionHandler"):
    await send_event(conn, "color", **characters.colors(conn.config))


async def handle_event(conn: "ConnectionHandler", message: dict):
    if message.get("event") != "alarm_asked":
        return
    alarm = "The morning alarm" if message.get("morning") else "An alarm"
    conn.dialogue.put(Message(role="user", content=ALARM_NOTE.format(alarm=alarm)))
    conn.dialogue.put(Message(role="assistant", content=ALARM_QUESTION))
    # Kept for half an hour: it is ready when the answer needs it
    from plugins_func.functions.get_weather import weather_report

    city = conn.config.get("plugins", {}).get("get_weather", {}).get("default_location") or "Roma"
    conn.weather_task = asyncio.create_task(weather_report(city))
