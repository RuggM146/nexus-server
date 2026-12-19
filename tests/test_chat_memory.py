"""The device's chat survives reconnections for an hour (core/chat_history.py)."""

from core import chat_history
from core.utils.dialogue import Dialogue, Message


def _old_chat():
    d = Dialogue()
    d.dialogue += [
        Message(role="system", content="prompt"),
        Message(role="user", content="esempio", is_temporary=True),
        Message(role="user", content="Chi sei?"),
        Message(role="assistant", content="Sono Socrate."),
    ]
    return d


def test_chat_carries_on_until_an_hour_of_silence(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(chat_history.time, "time", lambda: now[0])
    chat_history.save_dialogue("dev", "Sei Socrate.", _old_chat())

    same = Dialogue()
    chat_history.restore_dialogue("dev", "Sei Socrate.", same)
    assert [m.content for m in same.dialogue] == ["Chi sei?", "Sono Socrate."]

    other_persona = Dialogue()
    chat_history.restore_dialogue("dev", "Sei Platone.", other_persona)
    assert other_persona.dialogue == []

    now[0] += chat_history.CHAT_IDLE_RESET_S
    too_late = Dialogue()
    chat_history.restore_dialogue("dev", "Sei Socrate.", too_late)
    assert too_late.dialogue == []
