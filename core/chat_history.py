import time
from collections import deque
from datetime import datetime
from typing import List, Dict

_history = deque(maxlen=50)

def record_chat_message(role: str, content: str):
    if not content or not isinstance(content, str):
        return
    clean_content = content.strip()
    if not clean_content or clean_content.startswith("[System]"):  # a note for the model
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
        while restored and restored[0].role != "user":
            restored.pop(0)  # the model refuses a tool's answer without its call
        dialogue.dialogue.extend(restored)
    elif saved:
        _archive_chat(device_id, saved[0], saved[1], saved[2])
    _chats[device_id] = (persona, dialogue, time.time())
    return len(restored)


def save_dialogue(device_id, persona, dialogue):
    """At close: the hour of silence counts from now (unless a newer connection took over)."""
    saved = _chats.get(device_id)
    if saved and saved[1] is dialogue:
        _chats[device_id] = (persona, dialogue, time.time())
    return len(_chat_messages(dialogue))


# Finished chats, newest last, for the console's "Conversazioni" tab. Memory only: lost at
# every deploy or restart, like the live chats above.
CHAT_ARCHIVE_MAX = 30
_archive = deque(maxlen=CHAT_ARCHIVE_MAX)


def _transcript(dialogue):
    return [{"role": m.role, "content": m.content} for m in _chat_messages(dialogue)
            if m.role in ("user", "assistant") and isinstance(m.content, str) and m.content
            and not m.content.startswith("[System]")]


def _archive_chat(device_id, persona, dialogue, ended):
    messages = _transcript(dialogue)
    if messages:
        _archive.append({"device_id": device_id, "persona": (persona or "")[:80],
                         "ended": datetime.fromtimestamp(ended).strftime("%d/%m %H:%M"),
                         "messages": messages})


def start_new_chat(device_id, persona, dialogue):
    """Voice command "nuova conversazione": archive this chat and forget it."""
    _archive_chat(device_id, persona, dialogue, time.time())
    dialogue.dialogue[:] = [m for m in dialogue.dialogue if m.role == "system" or m.is_temporary]


def forget_chats():
    """"Prepara il regalo": who receives Nexus must not find what its old owner said."""
    for chats in (_history, _chats, _archive):
        chats.clear()


def list_chats():
    """Ongoing chats first, then the archive, newest first."""
    ongoing = [{"device_id": d, "persona": (p or "")[:80], "ended": None, "messages": _transcript(dlg)}
               for d, (p, dlg, _) in _chats.items()]
    return [c for c in ongoing if c["messages"]] + list(reversed(_archive))
