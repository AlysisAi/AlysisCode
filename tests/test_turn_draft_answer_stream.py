"""An answer the turn goes on past is closed before the next response streams.

When a check sends the model back for another look after it answered, the answer it already
streamed is a finished message: the next response starts a message of its own instead of writing
on after it, so a host never shows the two run together.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from _check_claims import reads_answers

from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.llm.openai_compat import LLMResponse
from alysis_code.llm.types import ToolCall


class _Terminals:
    """One background process still running, so the finished answer gets an optional review."""

    def list(self) -> tuple[SimpleNamespace, ...]:
        return (SimpleNamespace(status="running"),)

    def ask_all_to_stop(self) -> None:
        pass

    def shutdown_all(self) -> None:
        pass


def _run(tmp_path: Path, answers: list[str], *, streamed: bool) -> list[tuple[str, str]]:
    events: list[dict] = []
    surface = ProtocolEventSurface(
        context=EventContext(session_id="session", job_id="job"), emit=events.append
    )
    responses = iter(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="w", name="fs_write", arguments={"path": "a.txt", "content": "42\n"}
                    )
                ],
                raw={},
            ),
            *(LLMResponse(content=answer, tool_calls=[], raw={}) for answer in answers),
        ]
    )

    @reads_answers()
    class Client:
        model = "test-model"
        temperature = 0.2

        def chat(self, **kwargs):
            response = next(responses)
            if streamed and response.content:
                for start in range(0, len(response.content), 7):
                    kwargs["on_text_delta"](response.content[start : start + 7])
            return response

    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only", stream=streamed),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=8,
        no_log=True,
        api_key_override="fixture",
        one_shot_execution=True,
        enable_chat_turn_step_budget=True,
        verification_enabled=False,
        surface=surface,
    )
    session.terminal_manager = _Terminals()  # type: ignore[assignment]
    session.client = Client()
    try:
        assert session.run_turn("Create a.txt containing 42 and tell me what it holds.") == 0
    finally:
        session.close()
    messages: list[tuple[str, str]] = []
    for event in events:
        if event["type"] == "message_delta" and messages and messages[-1][0] == "streaming":
            messages[-1] = ("streaming", messages[-1][1] + event["payload"]["text"])
        elif event["type"] == "message_delta":
            messages.append(("streaming", event["payload"]["text"]))
        elif event["type"] == "message_end":
            messages.append(("end", event["payload"]["text"]))
    return messages


@pytest.mark.parametrize(
    "answers",
    [
        ["a.txt holds 42.", "a.txt holds 42."],
        ["Το a.txt γράφει 42.", "Έλεγξα ξανά: το a.txt γράφει 42."],
    ],
    ids=["same-answer-again", "changed-answer"],
)
def test_a_streamed_answer_is_closed_before_the_review_streams(
    tmp_path: Path, answers: list[str]
) -> None:
    messages = _run(tmp_path, answers, streamed=True)
    first, second = answers
    assert messages[:2] == [("streaming", first), ("end", first)]
    assert messages[2] == ("streaming", second)
    assert messages[3][0] == "end" and messages[3][1].startswith(second)
    # Nothing streamed after the first answer before it was closed.
    assert not any(text.startswith(first + first[:3]) for _, text in messages)


def test_an_answer_that_never_streamed_stays_unshown_until_the_final_one(tmp_path: Path) -> None:
    messages = _run(tmp_path, ["Draft: a.txt holds 42.", "a.txt holds 42."], streamed=False)
    assert all("Draft" not in text for _, text in messages)
    assert messages[-1][1].startswith("a.txt holds 42.")
