"""The extra messages between Nexus and this server, {"type": "nexus", "event": ...}: what the
lights must show, and what the board begins by itself: the question after an alarm, a reminder
that is due, its first start in the hands of who received it."""

import asyncio
import json
import uuid
from typing import TYPE_CHECKING

from core import characters
from core.utils.dialogue import Message

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

ALARM_QUESTION = "Vuoi sapere che ore sono, il meteo e le notizie?"
# A history must begin with the user, so this comes before the question
ALARM_NOTE = (
    "[System] {alarm} has just rung and you asked the question below aloud. If the user says yes: call "
    "get_weather and get_news together, then in a few sentences say the time, whose birthday or what date to "
    "remember is today if the memory has one, today's weather and the two or three main news. With the weather "
    "give one short piece of advice only if today's forecast calls for it: the umbrella if rain is likely (50% or "
    "more, or a few mm), a coat if the maximum is under 10 degrees, water to drink if it is over 30. If one of "
    "the two tools fails say so in a few words and give the rest. If they want only one of the things give that "
    "one; if they say no, wish them well in a few words, with today's date to remember if there is one."
)
REMINDER_NOTE = (
    "[System] It is the time of a reminder that the user asked for: you say it aloud below. If they want it "
    "again later (\"tra dieci minuti\"), call self_reminder_add with the same text and the new time. If they "
    "say thanks, or that it is done, a few words are enough."
)
FIRST_QUESTION = "Eccomi, sono collegato! Come ti chiami?"
FIRST_NOTE = (
    "[System] You are a gift and this is your first start: the person you talk with has never met you, and "
    "you asked the question below aloud. When they say their name call self_memory_add with \"Si chiama\" and the "
    "name; then greet them by name and explain in three short sentences what you can do: they call you by saying "
    "\"{wake_word}\"; they can ask you for alarms, reminders, music, the weather, the news, a game or anything "
    "they are curious about; the key in the middle, K2, stops everything. If they do not want to say their name "
    "store nothing and explain all the same."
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
    event = message.get("event")
    if event == "alarm_asked":
        alarm = "The morning alarm" if message.get("morning") else "An alarm"
        _asked(conn, ALARM_NOTE.format(alarm=alarm), ALARM_QUESTION)
        # Kept for half an hour: it is ready when the answer needs it
        from plugins_func.functions.get_weather import weather_report

        city = conn.config.get("plugins", {}).get("get_weather", {}).get("default_location") or "Roma"
        conn.weather_task = asyncio.create_task(weather_report(city))
    elif event == "first_start":
        wake_word = (conn.config.get("nexus_device") or {}).get("wake_word") or "nexus"
        _asked(conn, FIRST_NOTE.format(wake_word=wake_word), FIRST_QUESTION)
    elif event == "reminder" and (text := " ".join(str(message.get("text") or "").split())):
        # Apart: it waits for the voice, and the messages of the board must go on being read
        conn.reminder_task = asyncio.create_task(_say_reminder(conn, text))


def _asked(conn: "ConnectionHandler", note: str, question: str):
    """What the board has just asked with its own voice: the answer needs it in the dialogue."""
    conn.dialogue.put(Message(role="user", content=note))
    conn.dialogue.put(Message(role="assistant", content=question))


async def _say_reminder(conn: "ConnectionHandler", text: str):
    from core.handle.intentHandler import speak_txt
    from core.handle.sendAudioHandle import send_tts_message

    sentence_id = conn.sentence_id = conn.reminder_id = uuid.uuid4().hex
    conn.client_abort = False
    for _ in range(100):  # 10 s: the board has just connected, its voice may not be ready yet
        if conn.tts:
            break
        await asyncio.sleep(0.1)
    if not conn.tts or conn.sentence_id != sentence_id:  # or the user has begun to talk
        return
    conn.dialogue.put(Message(role="user", content=REMINDER_NOTE))
    await send_tts_message(conn, "start")
    conn.client_is_speaking = True
    speak_txt(conn, f"Promemoria: {text}" + ("" if text.endswith((".", "!", "?")) else "."))
