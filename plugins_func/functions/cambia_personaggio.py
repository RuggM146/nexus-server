"""Voice command "parla come Socrate": personality, voice and lights, now and from now on."""

import asyncio
from typing import TYPE_CHECKING

from core import characters
from core.chat_history import save_dialogue, start_new_chat
from core.handle.nexusEvents import send_colors
from plugins_func.register import register_function, ToolType, ActionResponse, Action

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

CAMBIA_PERSONAGGIO_DESC = {
    "type": "function",
    "function": {
        "name": "cambia_personaggio",
        "description": (
            "Cambia il personaggio che risponde (personalità, voce e luci) e comincia una conversazione nuova. "
            "Solo quando l'utente chiede di parlare con un altro personaggio o di cambiarlo: \"fammi parlare con "
            "Socrate\", \"diventa Jarvis\", \"torna normale\" (base). Non per una domanda su Socrate o Platone."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "personaggio": {"type": "string", "enum": [c["id"] for c in characters.CHARACTERS]},
            },
            "required": ["personaggio"],
        },
    },
}


@register_function("cambia_personaggio", CAMBIA_PERSONAGGIO_DESC, ToolType.SYSTEM_CTL)
async def cambia_personaggio(conn: "ConnectionHandler", personaggio: str):
    character = characters.find(personaggio.strip().lower())
    if not character:
        names = ", ".join(c["name"] for c in characters.CHARACTERS)
        return ActionResponse(Action.REQLLM, f"Personaggio sconosciuto. Ci sono: {names}.", None)

    # The old chat goes to the archive, or the new character would go on with the other's words
    question = next((m for m in reversed(conn.dialogue.dialogue) if m.role == "user"), None)
    start_new_chat(conn.device_id, conn.config.get("prompt"), conn.dialogue)
    if question:
        conn.dialogue.dialogue.append(question)  # the model wants a history that begins with the user

    conn.server.become(character["prompt"])  # for the next conversations; this one has its own copy
    conn.config["prompt"] = character["prompt"]
    conn.tts.set_voice(**characters.voice_of(conn.server.config, character))
    await asyncio.to_thread(conn._init_prompt_enhancement)
    save_dialogue(conn.device_id, character["prompt"], conn.dialogue)
    await send_colors(conn)
    conn.saving = asyncio.create_task(conn.server.save_now())  # GitHub takes seconds: the answer does not wait
    return ActionResponse(Action.RESPONSE, f"Ora sei {character['name']}", character["hello"])
