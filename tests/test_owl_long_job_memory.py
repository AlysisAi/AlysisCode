"""A long job whose chat is shortened in the middle: what is asked to be kept of the steps."""

from __future__ import annotations

import json
from contextlib import closing

from alysis_code.llm.types import LLMResponse
from tests.test_acp_session_load import _Engine
from tests.test_acp_session_load import workspace as workspace
from tests.test_owl_file_receipts import ANSWER, _ask, _open, _Owl

EMPTY = dict.fromkeys(
    ("constraints", "decisions", "work_done", "open_threads", "next_steps"), []
) | {"goal": ""}


class _LongJob(_Owl):
    """Writes one file a step. Asked to shorten the chat, it keeps nothing, and is recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.shortenings: list[str] = []
        self.requests: list[list[dict]] = []

    def chat(self, *, messages, **kwargs):
        asked = f"{messages[0].get('content')}\n{messages[-1].get('content')}"
        if "work_done" in asked and "STRICT JSON" in asked:
            self.shortenings.append(asked)
            return LLMResponse(content=json.dumps(EMPTY), tool_calls=[], raw={})
        self.requests.append(messages)
        return super().chat(messages=messages, **kwargs)


def test_a_shortened_job_is_asked_to_keep_files_made_and_steps_that_took_effect(
    workspace, monkeypatch
):
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")
    monkeypatch.setenv("ALYSIS_CONTEXT_WINDOW", "24000")
    monkeypatch.setenv("ALYSIS_MAX_OUTPUT_TOKENS", "2000")
    owl = _LongJob()
    letter = "Dear guest\n" + "see you on the day " * 150
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [
            ("fs_write", {"path": f"letters/letter-{n:02}.txt", "content": letter})
            for n in range(8)
        ]
        events = _ask(engine, sid, "job")
    assert events[-1]["summary"] == ANSWER
    assert owl.shortenings, "The chat was never shortened, so this proves nothing."
    last = json.dumps(owl.requests[-1], ensure_ascii=False)
    # The person's own words stay; the first files are gone from the chat itself, so only
    # what the shortening keeps can tell where they are.
    assert "Τακτοποίησε τα." in last and "letter-00.txt" not in last
    for asked in owl.shortenings:
        assert "each file made or changed with its path" in asked
        assert "sent, paid, booked, deleted or shared" in asked and "not done twice" in asked
        assert "each answer the person gave" in asked
