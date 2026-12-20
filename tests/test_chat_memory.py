"""The device's chat survives reconnections for an hour (core/chat_history.py)."""

from core import chat_history
from core.utils.dialogue import Dialogue, Message


def _talk(dialogue, *texts):
    dialogue.dialogue += [Message(role="system", content="prompt"),
                          Message(role="user", content="esempio", is_temporary=True)]
    dialogue.dialogue += [Message(role="user" if i % 2 == 0 else "assistant", content=t)
                          for i, t in enumerate(texts)]


def _contents(dialogue):
    return [m.content for m in dialogue.dialogue]


def test_chat_carries_on_until_an_hour_of_silence(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(chat_history.time, "time", lambda: now[0])
    monkeypatch.setattr(chat_history, "_chats", {})

    first = Dialogue()
    assert chat_history.restore_dialogue("dev", "Sei Socrate.", first) == 0
    _talk(first, "Chi sei?", "Sono Socrate.")

    # Reconnection before the server noticed the old connection closed
    second = Dialogue()
    chat_history.restore_dialogue("dev", "Sei Socrate.", second)
    assert _contents(second) == ["Chi sei?", "Sono Socrate."]
    chat_history.save_dialogue("dev", "Sei Socrate.", first)  # late close: must not take over

    third = Dialogue()
    chat_history.restore_dialogue("dev", "Sei Platone.", third)
    assert third.dialogue == []  # new personality, new chat

    chat_history.save_dialogue("dev", "Sei Platone.", third)
    now[0] += chat_history.CHAT_IDLE_RESET_S
    fourth = Dialogue()
    chat_history.restore_dialogue("dev", "Sei Platone.", fourth)
    assert fourth.dialogue == []
