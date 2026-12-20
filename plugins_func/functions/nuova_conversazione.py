from plugins_func.register import register_function, ToolType, ActionResponse, Action
from core.chat_history import start_new_chat
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

NUOVA_CONVERSAZIONE_DESC = {
    "type": "function",
    "function": {
        "name": "nuova_conversazione",
        "description": (
            "Chiamala quando l'utente vuole ricominciare da capo: \"nuova conversazione\", "
            "\"nuova chat\", \"ricominciamo\", \"dimentica quello che ci siamo detti\". "
            "La conversazione attuale viene archiviata e dimenticata."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}


@register_function("nuova_conversazione", NUOVA_CONVERSAZIONE_DESC, ToolType.SYSTEM_CTL)
def nuova_conversazione(conn: "ConnectionHandler"):
    start_new_chat(conn.device_id, conn.config.get("prompt"), conn.dialogue)
    return ActionResponse(Action.RESPONSE, "Conversazione archiviata", "Va bene, ricominciamo da capo.")
