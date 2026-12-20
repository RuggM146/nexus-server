import time
from collections import deque
from datetime import datetime
from typing import List, Dict

_history = deque(maxlen=50)

def record_chat_message(role: str, content: str):
    if not content or not isinstance(content, str):
        return
    clean_content = content.strip()
    if not clean_content:
        return
    _history.append({
        "role": role,
        "content": clean_content,
        "time": datetime.now().strftime("%H:%M:%S")
    })

def get_chat_history() -> List[Dict[str, str]]:
    return list(_history)


# The device closes its channel after ~2 minutes of silence and every reconnection starts a
# new Dialogue: keep each device's conversation so the next wake word carries on from it.
CHAT_IDLE_RESET_S = 60 * 60  # after an hour without talking, start a fresh chat
CHAT_MAX_MESSAGES = 60
# device_id -> (persona prompt, its latest Dialogue, time of its last open or close). The
# Dialogue may still be live: a reconnection can open before the server sees the old close.
_chats = {}


def _chat_messages(dialogue):
    return [m for m in dialogue.dialogue if m.role != "system" and not m.is_temporary]


def restore_dialogue(device_id, persona, dialogue):
    """At connect: copy the device's recent chat into this Dialogue, which becomes the latest."""
    if not device_id:
        return 0
    restored = []
    saved = _chats.get(device_id)
    # A new personality starts a new chat: Platone should not inherit Socrate's replies
    if saved and saved[0] == persona and time.time() - saved[2] < CHAT_IDLE_RESET_S:
        restored = _chat_messages(saved[1])[-CHAT_MAX_MESSAGES:]
        dialogue.dialogue.extend(restored)
    _chats[device_id] = (persona, dialogue, time.time())
    return len(restored)


def save_dialogue(device_id, persona, dialogue):
    """At close: the hour of silence counts from now (unless a newer connection took over)."""
    saved = _chats.get(device_id)
    if saved and saved[1] is dialogue:
        _chats[device_id] = (persona, dialogue, time.time())
    return len(_chat_messages(dialogue))
