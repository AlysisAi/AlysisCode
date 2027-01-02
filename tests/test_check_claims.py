from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from _check_claims import reads_answers

from alysis_code.agent.check_claims import (
    CheckClaimUnavailable,
    claim_of_an_unmade_check,
)
from alysis_code.agent.reply_check import Receipt
from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.execution_deadline import ExecutionDeadline
from alysis_code.llm.openai_compat import LLMResponse, ToolCall

_WRITE = ToolCall(
    id="w", name="fs_write", arguments={"path": "σύνοψη.txt", "content": "Σύνολο: 42\n"}
)
_READ = ToolCall(id="r", name="fs_read", arguments={"path": "σύνοψη.txt"})


def _answers(*replies: Any):
    queue, seen = list(replies), []

    def chat(messages):
        seen.append(messages)
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(content=reply)

    return chat, seen


def _steps() -> list[Receipt]:
    return [
        Receipt("fs_write", "1", '{"path": "α.txt"}', "ok"),
        Receipt("shell_run", "2", '{"cmd": "δοκιμή"}', '{"exit_code": 1}'),
    ]


def test_the_model_reads_the_answer_beside_every_step_and_its_result() -> None:
    chat, seen = _answers('```json\n{"unmade_check": true, "claim": "Έλεγξα\\nτο αρχείο."}\n```')
    assert claim_of_an_unmade_check(chat, "Έτοιμο. Έλεγξα το αρχείο.", _steps()) == (
        "Έλεγξα το αρχείο."
    )
    evidence = json.loads(seen[0][1]["content"])
    assert [(step["tool"], step["result"]) for step in evidence["steps"]] == [
        ("fs_write", "ok"),
        ("shell_run", '{"exit_code": 1}'),
    ]
    assert evidence["answer"] == "Έτοιμο. Έλεγξα το αρχείο."


def test_an_unusable_reading_is_asked_for_once_more() -> None:
    chat, seen = _answers("Nein.", '{"unmade_check": false, "claim": ""}')
    assert claim_of_an_unmade_check(chat, "Fertig.", _steps()) is None
    assert len(seen) == 2
    with pytest.raises(CheckClaimUnavailable):
        claim_of_an_unmade_check(_answers("?", "?")[0], "Fertig.", _steps())
    with pytest.raises(CheckClaimUnavailable):
        claim_of_an_unmade_check(_answers(RuntimeError("offline"))[0], "Fertig.", _steps())


timeouts: list[float] = []  # What each reading of an answer in the last run was given.


def _reads_back(evidence: dict[str, Any]) -> bool:
    """What the model decides in these runs: opening the file again is a check of it."""
    return any(step["tool"] == "fs_read" and "42" in step["result"] for step in evidence["steps"])


def _run(tmp_path: Path, script: list[Any], unmade_claim, **options: Any):
    responses = iter(script)

    def reading(evidence):
        timeouts.append(client.timeout_s)
        return unmade_claim(evidence)

    @reads_answers(reading)
    class Client:
        model = "test-model"
        temperature = 0.2
        timeout_s = 600.0

        def chat(self, **_: Any) -> LLMResponse:
            item = next(responses)
            if callable(item):
                item = item()
            if isinstance(item, str):
                return LLMResponse(content=item, tool_calls=[], raw={})
            return LLMResponse(content="", tool_calls=item, raw={})

    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=8,
        no_log=True,
        api_key_override="fixture",
        verification_enabled=False,
        **options,
    )
    session.client = client = Client()  # type: ignore[assignment]
    timeouts.clear()
    try:
        assert session.run_turn("Γράψε τη σύνοψη στο σύνοψη.txt.") == 0
        events = session.store.events_snapshot()
    finally:
        session.close()
    assert next(responses, None) is None
    blocked = [e for e in events if e["type"] == "execution_evidence_finalization_blocked"]
    final = [e["payload"]["content"] for e in events if e["type"] == "final"][-1]
    return blocked, final


@pytest.mark.parametrize(
    "claim",
    ["Το έλεγξα και είναι σωστό.", "Ich habe die Datei geprüft.", "I verified the file."],
)
def test_a_file_read_back_counts_as_checked_and_nothing_else_does(tmp_path, claim) -> None:
    def reading(evidence):
        return "" if _reads_back(evidence) else claim

    answer = f"σύνοψη.txt. {claim}"
    blocked, final = _run(tmp_path, [[_WRITE], [_READ], answer], reading, one_shot_execution=True)
    assert blocked == [] and answer in final

    (tmp_path / "σύνοψη.txt").unlink()
    blocked, final = _run(
        tmp_path, [[_WRITE], answer, [_READ], answer], reading, one_shot_execution=True
    )
    assert [event["payload"]["claim"] for event in blocked] == [claim]
    assert claim in blocked[0]["payload"]["message"]
    assert answer in final


class _Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def test_reading_the_answer_stays_within_the_runs_time_limit(tmp_path) -> None:
    """It kept the client's own ten minutes, and a finished answer could wait past the limit."""
    clock = _Clock()
    limit = ExecutionDeadline.from_duration(300.0, clock=clock)
    answer = "σύνοψη.txt. Το έλεγξα."
    script = [[_WRITE], [_READ], answer]
    options = {"one_shot_execution": True, "execution_deadline": limit}
    _run(tmp_path, script, lambda _evidence: "", **options)
    assert len(timeouts) == 1 and timeouts[0] < 300.0

    def too_slow(_evidence):
        clock.now += timeouts[-1]
        raise httpx.ReadTimeout("slow")

    blocked, final = _run(tmp_path, script, too_slow, **options)
    assert blocked == [] and answer in final and len(timeouts) == 1 and clock.now < 300.0


def test_an_answer_that_comes_near_the_end_of_the_limit_is_not_read(tmp_path) -> None:
    clock = _Clock()

    def late() -> str:
        clock.now = 299.5
        return "σύνοψη.txt. Το έλεγξα."

    def reading(_evidence):
        raise AssertionError("asked")

    limit = ExecutionDeadline.from_duration(300.0, clock=clock)
    blocked, final = _run(
        tmp_path, [[_WRITE], late], reading, one_shot_execution=True, execution_deadline=limit
    )
    assert blocked == [] and "Το έλεγξα." in final and timeouts == []


def test_a_chat_is_not_asked_about_its_answer(tmp_path) -> None:
    def reading(_evidence):
        raise AssertionError("asked")

    answer = "σύνοψη.txt. Το έλεγξα."
    blocked, final = _run(tmp_path, [[_WRITE], answer], reading)
    assert blocked == [] and answer in final
