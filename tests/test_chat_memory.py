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


def test_a_long_chat_restarts_from_a_question(monkeypatch):
    monkeypatch.setattr(chat_history, "_chats", {})
    first, second = Dialogue(), Dialogue()
    chat_history.restore_dialogue("dev", "Sei Socrate.", first)
    first.dialogue += [Message(role=r, content=r) for r in ("user", "assistant", "tool", "assistant") * 20]
    first.dialogue += [Message(role="user", content="ciao"), Message(role="assistant", content="ciao")]
    assert chat_history.restore_dialogue("dev", "Sei Socrate.", second) == len(second.dialogue) == 58
    assert second.dialogue[0].role == "user"  # not a tool's answer without its call


def test_finished_chats_are_archived(monkeypatch):
    monkeypatch.setattr(chat_history, "_chats", {})
    monkeypatch.setattr(chat_history, "_archive", chat_history.deque(maxlen=5))

    first = Dialogue()
    chat_history.restore_dialogue("dev", "Sei Socrate.", first)
    _talk(first, "Chi sei?", "Sono Socrate.")
    chat_history.start_new_chat("dev", "Sei Socrate.", first)  # "nuova conversazione"
    assert [m.role for m in first.dialogue] == ["system", "user"]  # prompt and few-shot stay
    _talk(first, "Ciao", "Salve")

    second = Dialogue()
    chat_history.restore_dialogue("dev", "Sei Platone.", second)  # new persona closes the chat
    chats = chat_history.list_chats()
    assert [[m["content"] for m in c["messages"]] for c in chats] == [
        ["Ciao", "Salve"], ["Chi sei?", "Sono Socrate."]]
    assert all(c["ended"] for c in chats)


def test_the_present_time_stands_beside_the_question_only():
    dialogue = Dialogue()
    dialogue.put(Message(role="system", content="Now: {{current_time}}"))
    _talk(dialogue, "Che ore sono?", "Sono le tredici e ventotto.")
    dialogue.put(Message(role="user", content="E adesso?"))
    now = dialogue.get_llm_dialogue()[0]["content"].removeprefix("Now: ")
    asked = [m["content"] for m in dialogue.get_llm_dialogue() if m["role"] == "user"]
    assert asked == ["esempio", "Che ore sono?", f"[{now}] E adesso?"]
    assert dialogue.dialogue[-1].content == "E adesso?"  # not in the chat that is kept
