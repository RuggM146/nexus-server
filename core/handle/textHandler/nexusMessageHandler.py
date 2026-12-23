from typing import Any, Dict

from core.handle.nexusEvents import handle_event
from core.handle.textMessageHandler import TextMessageHandler
from core.handle.textMessageType import TextMessageType


class NexusTextMessageHandler(TextMessageHandler):
    """What the board tells about itself (core/handle/nexusEvents.py)"""

    @property
    def message_type(self) -> TextMessageType:
        return TextMessageType.NEXUS

    async def handle(self, conn, msg_json: Dict[str, Any]) -> None:
        await handle_event(conn, msg_json)
