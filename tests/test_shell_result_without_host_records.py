"""What a command returns to the model is its output, not the host's own records of it."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from alysis_code import agent_loop
from alysis_code.agent.verification_result import (
    shell_result_for_model,
    verification_result_for_model,
)
from alysis_code.config import AppConfig
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.runtime_kind import RuntimeKind

HOST_RECORDS = ("verification_execution_scope", "dispatch_overhead_seconds")


def _result(category: str, reason: str, verdict: str, **more: Any) -> dict[str, Any]:
    return {
        "exit_code": 0,
        "stdout": "Σύνολο: 42\n",
        "stderr": "",
        "verification_execution_scope": "f" * 64,
        "verification_working_directory": ".",
        "verification_evidence_category": category,
        "verification_evidence_reason": reason,
        "verification_evidence_allowed": category == "REPO_NATIVE",
        "verification_evidence_supplemental_only": False,
        "evidence_verdict": verdict,
        "dispatch_overhead_seconds": 0.1,
        **more,
    }


def test_a_command_that_is_no_check_returns_its_output_alone() -> None:
    result = _result("NOT_VERIFICATION", "no_verification_signal", "not_verification")
    before = copy.deepcopy(result)
    assert shell_result_for_model(result, "ls") == {
        "exit_code": 0,
        "stdout": "Σύνολο: 42\n",
        "stderr": "",
    }
    assert result == before


def test_a_check_keeps_its_verdict_and_why_it_counts() -> None:
    shown = shell_result_for_model(_result("REPO_NATIVE", "repo_native_command", "pass"), "pytest")
    assert shown["evidence_verdict"] == "pass"
    assert shown["verification_evidence_allowed"] is True
    assert shown["verification_evidence_category"] == "REPO_NATIVE"
    assert shown["verification_evidence_reason"] == "repo_native_command"
    assert not set(HOST_RECORDS) & set(shown)


def test_the_reason_stays_when_a_check_did_not_count() -> None:
    shown = shell_result_for_model(
        _result("NOT_VERIFICATION", "disallowed_shell_control_flow", "not_verification"),
        "pytest | tail",
    )
    assert shown["verification_evidence_reason"] == "disallowed_shell_control_flow"


def test_what_differs_from_the_usual_stays() -> None:
    shown = shell_result_for_model(
        _result(
            "REPO_NATIVE",
            "repo_native_command",
            "pass",
            verification_working_directory="υποέργο",
            verification_evidence_supplemental_only=True,
            verification_note="look",
            new_future_field=1,
        ),
        "pytest",
    )
    assert shown["verification_working_directory"] == "υποέργο"
    assert shown["verification_evidence_supplemental_only"] is True
    assert shown["verification_note"] == "look"
    assert shown["new_future_field"] == 1


@pytest.mark.parametrize("value", [0.0, 3.5, None])
def test_a_saved_checkpoint_is_named_without_its_archive(value: float | None) -> None:
    checkpoint = {
        "status": "verified_checkpoint_preserved",
        "best": {
            "archive": "a.zip",
            "archive_sha256": "0" * 64,
            "manifest_handle": "artifact:1",
            "objective_value": value,
            "omitted_paths": ["μεγάλο.bin"],
        },
    }
    result = {"command_results": [{"command": "c", **dict.fromkeys(HOST_RECORDS, 1)}]}
    shown = verification_result_for_model({**result, "verified_checkpoint": checkpoint})
    expected: dict[str, Any] = {
        "status": "verified_checkpoint_preserved",
        "omitted_paths": ["μεγάλο.bin"],
    }
    if value is not None:
        expected["objective_value"] = value
    assert shown["verified_checkpoint"] == expected
    assert shown["command_results"] == [{"command": "c"}]
    assert "best" in checkpoint


class _RunsOneCommand:
    model = "test-model"
    temperature = 0.2

    def __init__(self) -> None:
        self.shown: dict[str, Any] = {}

    def chat(self, *, messages: list[dict[str, Any]], **_kwargs: Any) -> LLMResponse:
        last = messages[-1]
        for message in reversed(messages):
            if message.get("role") == "tool":
                last = message
                break
        if last.get("role") != "tool":
            call = ToolCall("one", "shell_run", {"cmd": "echo καλημέρα"})
            return LLMResponse(content="", tool_calls=[call], raw={})
        self.shown = json.loads(last["content"])
        return LLMResponse(content="Έγινε.", tool_calls=[], raw={})


def test_the_whole_record_stays_in_the_log(tmp_path: Path) -> None:
    root = tmp_path / "έργο"
    root.mkdir()
    session = agent_loop.create_session(
        cfg=AppConfig(
            model="test-model", routing_mode="code_only", stream=False, skills_enabled=False
        ),
        root=root,
        mode="auto",
        yes=True,
        max_steps=4,
        no_log=False,
        api_key_override="offline-test-placeholder",
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="records",
        enable_compaction=False,
    )
    client = _RunsOneCommand()
    session.client = client  # type: ignore[assignment]
    try:
        session.run_turn("Τρέξε echo καλημέρα.")
        stored = next(
            event["payload"]["result"]
            for event in session.store.events_snapshot()
            if event["type"] == "tool_result" and event["payload"]["name"] == "shell_run"
        )
    finally:
        session.close()
    assert "καλημέρα" in client.shown["stdout"]
    assert not any(key.startswith("verification_") for key in client.shown)
    assert "evidence_verdict" not in client.shown
    for key in (*HOST_RECORDS, "verification_evidence_reason", "evidence_verdict"):
        assert key in stored
