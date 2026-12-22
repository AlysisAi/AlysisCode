"""A reply answers in the language of the person's latest message, not of the chat so far.

Two places let the chat's earlier language win. A forced summary is a tool-less call over the
bare transcript, and its closing instruction said nothing about the language: an owl denied an
action answered an English request in the chat's earlier Greek. And the context a host adds to a
message (the time, recalled lines of the chat, notes) reached the model after the person's
message, so the latest "user" message the model read was that context: an owl asked in English
what was in its Library answered in Greek.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from alysis_code.agent.owl_source_content import owl_source
from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.surface.noop_surface import NoopSurface

LANGUAGE_RULE = "in the language of the person's latest message"


class _RecordingClient:
    model = "test-model"
    temperature = 0.2

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = responses
        self.requests: list[tuple[list[dict[str, Any]], Any]] = []

    def chat(self, *, messages, tools=None, **_options):  # type: ignore[no-untyped-def]
        self.requests.append(([dict(message) for message in messages], tools))
        return self._responses[len(self.requests) - 1]


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return ""


def test_every_forced_summary_is_told_to_answer_in_the_latest_messages_language(
    tmp_path: Path,
) -> None:
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=5,
        no_log=True,
        api_key_override="override-key",
        surface=NoopSurface(),
    )
    session.messages.extend(
        [
            {"role": "user", "content": "Bitte prüfe die Tests im Ordner tests."},
            {"role": "assistant", "content": "Die Tests laufen jetzt."},
            {"role": "user", "content": "Now fix the failing one."},
        ]
    )
    client = _RecordingClient([LLMResponse(content="Stopped.", tool_calls=[], raw={})])
    session.client = client  # type: ignore[assignment]
    try:
        session._emit_forced_final_summary_before_termination(
            reason="step_budget_exhausted",
            termination_cause="the step limit was reached",
            max_steps=5,
        )
    finally:
        session.close()

    messages, tools = client.requests[0]
    assert tools is None
    assert messages[-1]["role"] == "system"
    assert "the step limit was reached" in messages[-1]["content"]
    assert LANGUAGE_RULE in messages[-1]["content"]


def test_the_persons_message_stays_the_latest_user_message_when_the_app_adds_context(
    tmp_path: Path,
) -> None:
    """An ordinary reply: the app's added context (the time, recalled lines of the chat, notes)
    goes beside the person's message, before it, on every step, so the model answers the
    person's own words in their language rather than the context's."""

    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only").for_owl(),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=5,
        no_log=True,
        api_key_override="override-key",
        surface=NoopSurface(),
    )
    session.owl_turn_updates = True
    session.messages.append(
        {
            "role": "user",
            "content": owl_source(
                "Earlier conversation", "Τι υπάρχει στη Βιβλιοθήκη σου;\n\nΕίναι άδεια."
            ),
            "_owl_source": {"history": []},
        }
    )
    (tmp_path / "notes.txt").write_text("hello\n", encoding="utf-8")
    recalled = owl_source("Conversation context", "Η βιβλιοθήκη μου είναι άδεια προς το παρόν.")
    request_text = "What's in your Library?"
    client = _RecordingClient(
        [
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="tc1", name="fs_read", arguments={"path": "notes.txt"})],
                raw={},
            ),
            LLMResponse(content="One file: notes.txt.", tool_calls=[], raw={}),
        ]
    )
    session.client = client  # type: ignore[assignment]
    try:
        session.run_turn(request_text, ephemeral_user_messages=[recalled])
    finally:
        session.close()

    assert len(client.requests) == 2
    for messages, _tools in client.requests:
        users = [m for m in messages if m.get("role") == "user"]
        assert _text(users[-1]) == request_text
        assert recalled in _text(users[-2])


def test_every_update_an_owl_is_asked_for_uses_the_latest_messages_language() -> None:
    """The opening note, a finding and a milestone are written before the reply, while the chat
    and the recalled lines in front of the message may be in another language: each request for
    one says which language, the same one the reply follows."""
    from alysis_code.agent.owl_messages import GUIDANCE
    from alysis_code.bots.reply_style import PROGRESS_NOTE_GUIDANCE, TurnUpdates

    now = [0.0]
    updates = TurnUpdates(watched=True, started_at=0.0, clock=lambda: now[0])
    asked: dict[str, str] = {}
    ack = updates.reminder(0)
    assert ack is not None
    asked["ack"] = ack
    updates.take("Opening the screen settings.", 0)
    now[0] = TurnUpdates.PLAN_AFTER_SECONDS
    plan = updates.reminder(1)
    assert plan is not None
    asked["plan"] = plan
    updates.take("Found it.", 1)
    now[0] += TurnUpdates.QUIET_SECONDS
    milestone = updates.reminder(1 + TurnUpdates.STEPS_BETWEEN_MILESTONES)
    assert milestone is not None
    asked["milestone"] = milestone

    assert len(set(asked.values())) == 3
    for text in (*asked.values(), PROGRESS_NOTE_GUIDANCE, " ".join(GUIDANCE.split())):
        assert LANGUAGE_RULE in text
