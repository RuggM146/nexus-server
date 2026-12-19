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
_saved_chats = {}  # device_id -> (persona prompt, messages, time of the last save)


def save_dialogue(device_id, persona, dialogue):
    messages = [m for m in dialogue.dialogue if m.role != "system" and not m.is_temporary]
    if device_id and messages:
        _saved_chats[device_id] = (persona, messages[-CHAT_MAX_MESSAGES:], time.time())
    return len(messages)


def restore_dialogue(device_id, persona, dialogue):
    saved = _saved_chats.get(device_id)
    # A new personality starts a new chat: Platone should not inherit Socrate's replies
    if saved and saved[0] == persona and time.time() - saved[2] < CHAT_IDLE_RESET_S:
        dialogue.dialogue.extend(saved[1])
        return len(saved[1])
    return 0
