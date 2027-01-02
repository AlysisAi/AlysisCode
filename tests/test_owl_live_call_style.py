"""While the person is on a live voice call with an owl, its turn gets spoken-style rules; while
they run it at Full access, it is told not to stop and ask.

The host says so per prompt (_meta.alysis.owlCall, _meta.alysis.approvalLevel). The rules ride
with that turn only, after the conversation, so a call starting or ending, or a change of level,
leaves the start of the conversation as it was.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from alysis_code.agent_loop import create_session
from alysis_code.bots.owl_system import OwlProfile, owl_system_prompt
from alysis_code.bots.reply_style import OWL_FULL_ACCESS_NOTE, owl_call_note
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse

PROFILE = OwlProfile("juniper", "Juniper")


def _requests(
    tmp_path, owl_call: dict[str, Any] | None, message: str, *, full_access: bool = False
) -> list[list[dict]]:
    seen: list[list[dict]] = []
    tmp_path.mkdir(parents=True, exist_ok=True)
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only", stream=False).for_owl(),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=2,
        no_log=True,
        api_key_override="fixture",
        verification_enabled=False,
        trusted_system_prompt_override=owl_system_prompt(PROFILE),
    )

    def chat(**kwargs):
        seen.append([dict(item) for item in kwargs["messages"]])
        return LLMResponse(content="Αύριο θα βρέξει το πρωί.", tool_calls=[], raw={})

    try:
        session.client = SimpleNamespace(model="test-model", temperature=0.1, chat=chat)
        session.owl_profile = PROFILE
        session.reply_check_enabled = False
        session.owl_turn_updates = True
        session.owl_call = owl_call
        session.owl_full_access = full_access
        assert session.run_turn(message) == 0
    finally:
        session.close()
    return seen


def _system_texts(messages: list[dict]) -> list[str]:
    return [str(m.get("content")) for m in messages if m.get("role") in {"system", "developer"}]


@pytest.mark.parametrize(
    ("owl_call", "message"),
    [
        ({"room": False}, "Τι καιρό θα κάνει αύριο;"),
        ({"room": True}, "¿Qué tiempo hará mañana?"),
    ],
)
def test_a_turn_on_a_call_gets_spoken_rules_after_the_conversation(tmp_path, owl_call, message):
    on_call = _requests(tmp_path / "call", owl_call, message)[0]
    in_chat = _requests(tmp_path / "chat", None, message)[0]
    note = owl_call_note(room=owl_call["room"])

    assert note in _system_texts(on_call)
    assert note not in _system_texts(in_chat)
    # The start of the conversation is the same on and off a call.
    assert on_call[0] == in_chat[0]
    assert note not in str(on_call[0].get("content"))
    # It comes after the person's message, with this turn's other notes.
    person = max(i for i, m in enumerate(on_call) if m.get("role") == "user")
    assert any(
        m.get("content") == note
        for m in on_call[person:]
        if m.get("role") in {"system", "developer"}
    )


def test_the_spoken_rules_say_how_a_reply_read_aloud_differs_and_name_the_room():
    alone, room = owl_call_note(room=False), owl_call_note(room=True)
    for note in (alone, room):
        assert "read aloud" in note
        assert "no Markdown" in note
        assert "say it again" in note
    assert "other owls of this room" in room and "other owls" not in alone


def test_a_turn_at_full_access_is_told_not_to_stop_and_ask_after_the_conversation(tmp_path):
    message = "Κλείσε μου ένα τραπέζι για δύο απόψε."
    full = _requests(tmp_path / "full", None, message, full_access=True)[0]
    asks = _requests(tmp_path / "ask", None, message)[0]

    assert OWL_FULL_ACCESS_NOTE in _system_texts(full)
    assert OWL_FULL_ACCESS_NOTE not in _system_texts(asks)
    # A change of level leaves the start of the conversation as it was.
    assert full[0] == asks[0]
    person = max(i for i, m in enumerate(full) if m.get("role") == "user")
    assert any(
        m.get("content") == OWL_FULL_ACCESS_NOTE
        for m in full[person:]
        if m.get("role") in {"system", "developer"}
    )


def test_the_full_access_note_keeps_what_only_the_person_can_do_and_their_wish_to_be_asked():
    note = OWL_FULL_ACCESS_NOTE
    assert "do not ask them to confirm a step or to choose between options" in note
    assert "say in one line what you chose" in note
    assert "a sign-in, a payment, or a secret or account of theirs" in note
    assert "someone else's message" in note and "a code, money or access" in note
    assert "check with them first" in note and "wait for their answers" in note
