from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from alysis_code.agent.turn import core as turn_core
from alysis_code.agent.turn import repeated_outcomes
from alysis_code.agent_loop import ToolDef, create_session
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.sandbox_runner import HostShellRunner
from alysis_code.session_metrics import score_session_events
from alysis_code.session_store import read_session_events
from alysis_code.surface import ApprovalDecision
from alysis_code.surface.noop_surface import NoopSurface
from alysis_code.tools.availability import (
    _reset_tool_availability_for_tests,
    mark_available,
    mark_unavailable,
    register_tool_availability,
)


class _FakeClient:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self.model = "test-model"
        self.temperature = 0.2
        self._responses = responses
        self.calls = 0
        self.temperatures: list[float | None] = []

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
        on_text_delta=None,  # type: ignore[no-untyped-def]
        temperature: float | None = None,
    ) -> LLMResponse:
        _ = messages, tools, stream, on_text_delta
        self.temperatures.append(temperature)
        response = self._responses[self.calls]
        self.calls += 1
        return response


def test_run_turn_blocks_repeated_identical_failed_tool_calls(tmp_path: Path) -> None:
    cfg = AppConfig(model="test-model", routing_mode="code_only")
    sessions_dir = tmp_path / "sessions"
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=8,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="retry-guard",
    )

    responses = [
        LLMResponse(
            content="",
            tool_calls=[ToolCall(id="tc1", name="fs_read", arguments={"path": "missing.txt"})],
            raw={},
        ),
        LLMResponse(
            content="",
            tool_calls=[ToolCall(id="tc2", name="fs_read", arguments={"path": "missing.txt"})],
            raw={},
        ),
        LLMResponse(
            content="",
            tool_calls=[ToolCall(id="tc3", name="fs_read", arguments={"path": "missing.txt"})],
            raw={},
        ),
        LLMResponse(
            content="",
            tool_calls=[ToolCall(id="tc4", name="fs_read", arguments={"path": "missing.txt"})],
            raw={},
        ),
        LLMResponse(content="done", tool_calls=[], raw={}),
    ]
    fake_client = _FakeClient(responses)
    session.client = fake_client  # type: ignore[assignment]

    try:
        exit_code = session.run_turn("Read missing.txt.")
    finally:
        session.close()

    assert exit_code == 0
    assert fake_client.calls == 5
    assert all(temperature is None for temperature in fake_client.temperatures)

    events = list(read_session_events(sessions_dir / "retry-guard.jsonl"))
    tool_results = [
        event.get("payload", {}).get("result", {})
        for event in events
        if event.get("type") == "tool_result"
    ]
    assert len(tool_results) == 4
    assert "missing.txt" in str(tool_results[0].get("error", ""))
    assert "missing.txt" in str(tool_results[1].get("error", ""))
    assert "Blocked repeated tool call" in str(tool_results[2].get("error", ""))
    assert "Blocked repeated tool call" in str(tool_results[3].get("error", ""))

    warnings = [
        event
        for event in events
        if event.get("type") == "warning"
        and event.get("payload", {}).get("warning") == "repeated_tool_failure_guard"
    ]
    assert warnings


def test_a_failed_call_can_be_repeated_after_a_file_was_changed(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=12,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="retry-after-change",
    )
    target = "σημειώσεις.txt"
    steps = [
        ("fs_read", {"path": target}),
        ("fs_read", {"path": target}),
        ("fs_write", {"path": target, "content": "έτοιμο\n"}),
        ("fs_read", {"path": target}),
    ]
    session.client = _FakeClient(  # type: ignore[assignment]
        [
            LLMResponse(
                content="", tool_calls=[ToolCall(id=f"tc{n}", name=name, arguments=args)], raw={}
            )
            for n, (name, args) in enumerate(steps)
        ]
        + [LLMResponse(content="done", tool_calls=[], raw={}) for _ in range(6)]
    )
    try:
        session.run_turn("Create the notes and read them.")
    finally:
        session.close()
    results = [
        event["payload"]["result"]
        for event in read_session_events(sessions_dir / "retry-after-change.jsonl")
        if event.get("type") == "tool_result"
    ]
    assert [bool(result.get("error")) for result in results[:4]] == [True, True, False, False]
    assert "έτοιμο" in str(results[3])


def test_repeated_scope_refusal_preserves_structured_recovery_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exercise the scoped-access route without changing the host platform.
    monkeypatch.setattr("alysis_code.agent.tools_assembly.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr("alysis_code.agent.scoped_access.asks_for_folders", lambda: True)
    cfg = AppConfig(model="test-model", routing_mode="code_only")
    sessions_dir = tmp_path / "sessions"
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=8,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="retry-path-escape",
    )

    escaped_path = str(Path.home() / "scope-refusal-output.txt")
    repeated_call = {"path": escaped_path, "content": "#!/bin/sh\n"}
    responses = [
        LLMResponse(
            content="",
            tool_calls=[ToolCall(id=f"tc{index}", name="fs_write", arguments=repeated_call)],
            raw={},
        )
        for index in range(1, 5)
    ]
    responses.append(
        LLMResponse(
            content="blocked: filesystem writes are workspace-scoped. category: policy",
            tool_calls=[],
            raw={},
        )
    )
    fake_client = _FakeClient(responses)
    session.client = fake_client  # type: ignore[assignment]

    try:
        exit_code = session.run_turn(f"Write the requested output at {escaped_path}.")
    finally:
        session.close()

    assert exit_code == 0
    events = list(read_session_events(sessions_dir / "retry-path-escape.jsonl"))
    tool_results = [
        event.get("payload", {}).get("result", {})
        for event in events
        if event.get("type") == "tool_result"
    ]
    assert len(tool_results) == 4
    # External paths now enter scoped-access admission. This file would require
    # a whole-home grant and is refused before any file tool dispatch.
    assert tool_results[0]["error_code"] == "scoped_file_access_refused"
    assert tool_results[0]["dispatch_state"] == "not_dispatched"
    assert tool_results[0]["retryable"] is False

    repeated_result = tool_results[2]
    assert repeated_result["error_code"] == "repeated_tool_failure_guard"
    assert repeated_result["previous_error_code"] == "scoped_file_access_refused"
    assert "Do not retry the same blocked tool call" in repeated_result["guidance"]
    assert any(
        action["action"] == "ask_or_explain_boundary"
        for action in repeated_result["suggested_next_actions"]
    )

    warnings = [
        event
        for event in events
        if event.get("type") == "warning"
        and event.get("payload", {}).get("warning") == "repeated_tool_failure_guard"
    ]
    assert warnings
    assert warnings[0]["payload"]["previous_error_code"] == "scoped_file_access_refused"


def test_run_turn_returns_tool_result_when_tool_arguments_are_invalid_json(
    tmp_path: Path,
) -> None:
    cfg = AppConfig(model="test-model", routing_mode="code_only")
    sessions_dir = tmp_path / "sessions"
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=5,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="invalid-json-retry",
    )

    responses = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCall(
                    id="tc1",
                    name="fs_read",
                    arguments={"_raw_arguments": '{"path":"missing.txt"'},
                )
            ],
            raw={},
        ),
        LLMResponse(
            content="",
            tool_calls=[ToolCall(id="tc2", name="fs_read", arguments={"path": "missing.txt"})],
            raw={},
        ),
        LLMResponse(content="done", tool_calls=[], raw={}),
    ]
    fake_client = _FakeClient(responses)
    session.client = fake_client  # type: ignore[assignment]

    try:
        exit_code = session.run_turn("Read missing.txt.")
    finally:
        session.close()

    assert exit_code == 0
    assert fake_client.calls == 3
    assert all(temperature is None for temperature in fake_client.temperatures)

    events = list(read_session_events(sessions_dir / "invalid-json-retry.jsonl"))
    recoveries = [
        event.get("payload", {})
        for event in events
        if event.get("type") == "invalid_tool_json_recovered"
    ]
    assert recoveries == [{"tool": "fs_read", "tool_call_id": "tc1", "step": 1}]

    retries = [
        event
        for event in events
        if event.get("type") == "warning"
        and event.get("payload", {}).get("warning") == "adaptive_temperature_retry"
    ]
    assert retries == []

    tool_results = [
        event.get("payload", {}) for event in events if event.get("type") == "tool_result"
    ]
    assert len(tool_results) == 2
    invalid_json_result = tool_results[0].get("result", {})
    assert invalid_json_result == {
        "error": "tool call arguments were not valid JSON",
        "error_code": "invalid_tool_arguments_json",
        "guidance": "Re-issue the call with a valid JSON object for arguments.",
    }
    assert "missing.txt" in str(tool_results[1].get("result", {}).get("error", ""))


def test_run_turn_preserves_unicode_in_tool_result_message(tmp_path: Path) -> None:
    cfg = AppConfig(model="test-model", routing_mode="code_only")
    sessions_dir = tmp_path / "sessions"
    (tmp_path / "greek.txt").write_text("καλημέρα\n", encoding="utf-8")
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=3,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="unicode-tool-result",
    )

    responses = [
        LLMResponse(
            content="",
            tool_calls=[ToolCall(id="tc1", name="fs_read", arguments={"path": "greek.txt"})],
            raw={},
        ),
        LLMResponse(content="done", tool_calls=[], raw={}),
    ]
    fake_client = _FakeClient(responses)
    session.client = fake_client  # type: ignore[assignment]

    try:
        exit_code = session.run_turn("Read greek.txt.")
    finally:
        session.close()

    assert exit_code == 0
    events = list(read_session_events(sessions_dir / "unicode-tool-result.jsonl"))
    tool_result_events = [
        event.get("payload", {}) for event in events if event.get("type") == "tool_result"
    ]
    assert tool_result_events
    content = str(tool_result_events[0].get("content") or "")
    assert "καλημέρα" in content
    assert "\\u03" not in content


def test_run_turn_returns_optional_unavailable_tool_result_without_error(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _reset_tool_availability_for_tests()
    caplog.set_level("INFO", logger="alysis_code.tools.availability")
    reason = "module not importable: fake_optional_dependency"
    register_tool_availability("fake_optional_tool", optional=True)
    mark_unavailable("fake_optional_tool", reason)

    cfg = AppConfig(model="test-model", routing_mode="code_only")
    sessions_dir = tmp_path / "sessions"
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=3,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="optional-unavailable",
    )
    session.client = _FakeClient(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="tc1",
                        name="fake_optional_tool",
                        arguments={"value": "ignored"},
                    )
                ],
                raw={},
            ),
            LLMResponse(content="done", tool_calls=[], raw={}),
        ]
    )  # type: ignore[assignment]

    try:
        exit_code = session.run_turn("Call the fake optional tool.")
    finally:
        session.close()
        _reset_tool_availability_for_tests()

    assert exit_code == 0
    events = list(read_session_events(sessions_dir / "optional-unavailable.jsonl"))
    tool_results = [
        event.get("payload", {}).get("result", {})
        for event in events
        if event.get("type") == "tool_result"
        and event.get("payload", {}).get("name") == "fake_optional_tool"
    ]
    assert tool_results == [
        {"status": "tool_unavailable", "tool": "fake_optional_tool", "reason": reason}
    ]
    assert "error" not in tool_results[0]
    assert score_session_events(events)["tool_errors"] == 0
    assert [
        event
        for event in events
        if event.get("type") == "warning"
        and event.get("payload", {}).get("warning") == "repeated_tool_failure_guard"
    ] == []
    assert (
        len(
            [
                record
                for record in caplog.records
                if "optional_tool_unavailable" in record.getMessage()
                and "fake_optional_tool" in record.getMessage()
            ]
        )
        == 1
    )


def test_run_turn_optional_tool_becomes_unavailable_mid_session(tmp_path: Path) -> None:
    _reset_tool_availability_for_tests()
    reason = "module not importable: fake_optional_dependency"
    register_tool_availability("fake_optional_tool", optional=True)
    mark_available("fake_optional_tool")
    call_count = 0

    def _run_fake_optional_tool(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_count
        _ = args
        call_count += 1
        mark_unavailable("fake_optional_tool", reason)
        return {"ok": True}

    cfg = AppConfig(model="test-model", routing_mode="code_only")
    sessions_dir = tmp_path / "sessions"
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=4,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="optional-mid-session",
    )
    fake_tool = ToolDef(
        name="fake_optional_tool",
        description="Fake optional tool for availability policy tests.",
        parameters={"type": "object", "properties": {}, "required": []},
        run=_run_fake_optional_tool,
    )
    session.tools[fake_tool.name] = fake_tool
    session.tool_list.append(fake_tool.as_openai_tool())
    session.client = _FakeClient(
        [
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="tc1", name="fake_optional_tool", arguments={})],
                raw={},
            ),
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="tc2", name="fake_optional_tool", arguments={})],
                raw={},
            ),
            LLMResponse(content="done", tool_calls=[], raw={}),
        ]
    )  # type: ignore[assignment]

    try:
        exit_code = session.run_turn("Call the fake optional tool twice.")
    finally:
        session.close()
        _reset_tool_availability_for_tests()

    assert exit_code == 0
    assert call_count == 1
    events = list(read_session_events(sessions_dir / "optional-mid-session.jsonl"))
    tool_results = [
        event.get("payload", {}).get("result", {})
        for event in events
        if event.get("type") == "tool_result"
        and event.get("payload", {}).get("name") == "fake_optional_tool"
    ]
    assert tool_results == [
        {"ok": True},
        {"status": "tool_unavailable", "tool": "fake_optional_tool", "reason": reason},
    ]
    assert "error" not in tool_results[1]
    assert score_session_events(events)["tool_errors"] == 0


@pytest.mark.parametrize("message", ["Διάβασε το αρχείο.", "Read the file."])
def test_a_turn_without_a_step_limit_stops_repeating_a_blocked_call(
    tmp_path: Path, message: str
) -> None:
    from alysis_code.agent.turn.core import MAX_BLOCKED_STEPS_IN_A_ROW

    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=None,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="blocked-loop",
    )

    class _Stuck:
        model = "test-model"
        calls = 0

        def chat(self, *, messages, tools, stream=False, on_text_delta=None, **_):
            if not tools:
                return LLMResponse(content="Δεν υπάρχει το αρχείο.", tool_calls=[], raw={})
            type(self).calls += 1
            assert self.calls < 40, "the turn never stopped"
            call = ToolCall(id=f"tc{self.calls}", name="fs_read", arguments={"path": "missing.txt"})
            return LLMResponse(content="", tool_calls=[call], raw={})

    session.client = _Stuck()  # type: ignore[assignment]
    try:
        exit_code = session.run_turn(message)
    finally:
        session.close()
    assert exit_code == 1
    # Two real failures, then the blocked repeats.
    assert _Stuck.calls == 2 + MAX_BLOCKED_STEPS_IN_A_ROW
    finals = [
        event["payload"]["content"]
        for event in read_session_events(tmp_path / "sessions" / "blocked-loop.jsonl")
        if event.get("type") == "final"
    ]
    assert finals == ["Δεν υπάρχει το αρχείο."]


@pytest.mark.parametrize("recovers", [False, True])
def test_a_turn_stops_when_the_model_only_writes_damaged_calls(
    tmp_path: Path, recovers: bool
) -> None:
    from alysis_code.agent.turn.core import MAX_BLOCKED_STEPS_IN_A_ROW

    (tmp_path / "σημειώσεις.txt").write_text("καλημέρα", encoding="utf-8")
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=None,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="damaged-calls",
    )

    class _Damaged:
        model = "test-model"
        calls = 0

        def chat(self, *, messages, tools, stream=False, on_text_delta=None, **_):
            if not tools:
                return LLMResponse(content="Δεν ολοκληρώθηκε.", tool_calls=[], raw={})
            type(self).calls += 1
            assert self.calls < 40, "the turn never stopped"
            if recovers and self.calls == 30:
                return LLMResponse(content="Έτοιμο.", tool_calls=[], raw={})
            arguments: dict[str, Any] = {"path": "σημειώσεις.txt"}
            # A model that gets a call right now and then is still working.
            if not recovers or self.calls % 5:
                arguments = {"_raw_arguments": f'{{"path": "part {self.calls}'}
            call = ToolCall(id=f"tc{self.calls}", name="fs_read", arguments=arguments)
            return LLMResponse(content="", tool_calls=[call], raw={})

    session.client = _Damaged()  # type: ignore[assignment]
    try:
        exit_code = session.run_turn("Διάβασε τις σημειώσεις.")
    finally:
        session.close()
    if recovers:
        assert (exit_code, _Damaged.calls) == (0, 30)
    else:
        assert exit_code == 1
        assert _Damaged.calls == 2 + MAX_BLOCKED_STEPS_IN_A_ROW


def _run_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[tuple[str, dict[str, Any]]], ends
) -> tuple[int, list[float], list[dict[str, Any]], list[str]]:
    """Play these calls in a turn without a step limit, the last one again and again. Gives the
    exit code, the limits of the commands that really started, the results and the replies."""
    import alysis_code.agent_loop as agent_loop_mod
    from alysis_code.tools.shell import ShellError

    started: list[float] = []

    def _shell(
        *, root: Path, cmd: str, cwd: str | None = None, runner=None, timeout_s: float = 0.0
    ) -> dict[str, Any]:
        _ = root, cwd, runner
        started.append(timeout_s)
        if ends(started):
            return {"cmd": cmd, "exit_code": 0, "stdout": "", "stderr": ""}
        payload = {"error": "Command timed out", "timed_out": True, "cmd": cmd}
        raise ShellError("Command timed out", result_payload=payload)

    class _Allows(NoopSurface):
        def request_approval(self, request: Any) -> ApprovalDecision:
            return ApprovalDecision(request.kind == "shell_run")

    monkeypatch.setattr(agent_loop_mod, "shell_run", _shell)
    session = create_session(
        cfg=AppConfig(
            model="test-model",
            routing_mode="code_only",
            extra_fields={"shell_sandbox": {"mode": "off"}},
        ),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=None,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="time-outs",
        surface=_Allows(),
    )
    session.shell_runner = HostShellRunner()

    class _Model:
        model = "test-model"
        asked = 0

        def chat(self, *, messages, tools, stream=False, on_text_delta=None, **_):
            if not tools:
                return LLMResponse(content="Ο διακομιστής δεν ξεκίνησε.", tool_calls=[], raw={})
            index, self.asked = self.asked, self.asked + 1
            assert index < 40, "the turn never stopped"
            name, arguments = calls[min(index, len(calls) - 1)]
            if name == "reply":
                return LLMResponse(content="Έτοιμο.", tool_calls=[], raw={})
            call = ToolCall(id=f"tc{index}", name=name, arguments=arguments)
            return LLMResponse(content="", tool_calls=[call], raw={})

    session.client = _Model()  # type: ignore[assignment]
    try:
        exit_code = session.run_turn("Ξεκίνα τον διακομιστή.")
    finally:
        session.close()
    events = list(read_session_events(tmp_path / "sessions" / "time-outs.jsonl"))
    results = [
        e["payload"]["result"]
        for e in events
        if e.get("type") == "tool_result" and e["payload"]["name"] == "shell_run"
    ]
    finals = [e["payload"]["content"] for e in events if e.get("type") == "final"]
    return exit_code, started, results, finals


def _command(limit: float | None = None, cmd: str = "python διακομιστής.py") -> tuple[str, dict]:
    return "shell_run", {"cmd": cmd, **({} if limit is None else {"timeout_s": limit})}


def test_a_command_that_never_ends_is_not_started_over_and_over_with_other_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = [_command(limit) for limit in (None, 5, 5, 60, 600, 600, 30)]
    exit_code, started, results, finals = _run_commands(
        tmp_path, monkeypatch, calls, lambda _started: False
    )
    # Two time-outs, and the longer limit once: it could have been enough.
    assert started == [60, 5, 600]
    assert results[2]["error_code"] == "repeated_time_out"
    assert "shell_background" in results[2]["error"]
    assert exit_code == 1 and finals == ["Ο διακομιστής δεν ξεκίνησε."]


@pytest.mark.parametrize(
    "between",
    [("fs_write", {"path": "σημείωση.txt", "content": "διορθώθηκε\n"}), _command(600), None],
    ids=["a-file-changed", "it-ended-with-a-longer-limit", "another-command"],
)
def test_a_command_that_may_end_now_is_started_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, between: Any
) -> None:
    last = _command(60) if between else _command(60, "python έλεγχος.py")
    calls = [_command(60), _command(5), *([between] if between else []), last, ("reply", {})]
    exit_code, started, results, _finals = _run_commands(
        tmp_path, monkeypatch, calls, lambda started: len(started) > 2
    )
    assert exit_code == 0 and started[-1] == 60 and len(started) == len(results)
    assert not any(result.get("error_code") for result in results)


def test_an_answer_from_the_person_lets_a_timed_out_command_run_again() -> None:
    from alysis_code.agent.turn.timed_out_commands import TimedOutCommands

    commands = TimedOutCommands()
    name, arguments = _command(600, "pytest δοκιμές/βάση")
    for _ in range(2):
        commands.note(name, arguments, {"timed_out": True})
    commands.note("request_user_input", {}, {"status": "pending"})
    assert commands.refusal(name, arguments) is not None
    commands.note("wait_user_input", {}, {"status": "answered", "answers": [{"text": "τώρα ναι"}]})
    assert commands.refusal(name, arguments) is None


def _going_round(
    tmp_path: Path,
    steps: Any,
    message: str,
    *,
    most: int = 80,
    monkeypatch: Any = None,
    seconds: float = 0.0,
) -> tuple[int, Any]:
    """A turn without a step limit whose model takes the steps that ``steps(n)`` gives.

    With ``monkeypatch``, the turn gets a clock of its own, on which each call takes
    ``seconds``, however slow the computer is."""
    passed = [0.0]
    if monkeypatch is not None:
        monkeypatch.setattr(turn_core, "perf_counter", lambda: passed[0])
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=None,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="going-round",
    )
    ran: list[tuple[str, dict[str, Any]]] = []
    for name in ("fs_read", "shell_run", "fs_write"):
        tool = session.tools[name]
        run = tool.run

        def _counted(arguments: dict[str, Any], name: str = name, run: Any = run) -> Any:
            ran.append((name, dict(arguments)))
            passed[0] += seconds
            return run(arguments)

        session.tools[name] = replace(tool, run=_counted)

    class _Model:
        model = "test-model"
        calls = 0
        told: list[dict[str, Any]] = []

        def chat(self, *, messages, tools, stream=False, on_text_delta=None, **_):
            type(self).told = messages
            if not tools:
                return LLMResponse(content="Δεν προχώρησα άλλο.", tool_calls=[], raw={})
            type(self).calls += 1
            assert self.calls <= most, "the turn never stopped"
            step = steps(self.calls)
            if step is None:
                return LLMResponse(content="Έτοιμο.", tool_calls=[], raw={})
            calls = [
                ToolCall(id=f"tc{self.calls}-{index}", name=name, arguments=arguments)
                for index, (name, arguments) in enumerate(step)
            ]
            return LLMResponse(content="", tool_calls=calls, raw={})

    session.client = _Model()  # type: ignore[assignment]
    try:
        exit_code = session.run_turn(message)
    finally:
        session.close()
    return exit_code, SimpleNamespace(ran=ran, calls=_Model.calls, told=_Model.told)


_READ = ("fs_read", {"path": "σημειώσεις.txt"})
_LIST = ("shell_run", {"cmd": "ls"})


def _finals(tmp_path: Path) -> list[str]:
    return [
        event["payload"]["content"]
        for event in read_session_events(tmp_path / "sessions" / "going-round.jsonl")
        if event.get("type") == "final"
    ]


@pytest.mark.parametrize(
    ("message", "looks", "seconds", "look"),
    [
        # A build or an upload that something else finishes, asked for again and again.
        ("Πες μου όταν ανέβει", 40, 0.1, ("shell_run", {"cmd": "cat κατάσταση.txt"})),
        ("Tell me when it is uploaded", 40, 6.0, ("shell_run", {"cmd": "cat κατάσταση.txt"})),
        ("上传完成后告诉我", 40, 0.1, ("fs_read", {"path": "κατάσταση.txt"})),
    ],
    ids=["quick", "slow", "file"],
)
def test_a_turn_that_watches_something_goes_on_until_it_is_done(
    tmp_path: Path, monkeypatch: Any, message: str, looks: int, seconds: float, look: Any
) -> None:
    if seconds >= repeated_outcomes.SLOW_ROUND_SECONDS:
        # Looks that take their time go on past the limit for quick ones.
        monkeypatch.setattr(repeated_outcomes, "MAX_QUICK_ROUNDS_WITHOUT_NEWS", 20)
    state = tmp_path / "κατάσταση.txt"
    # Plain letters: how a shell reads others from a file differs, and isn't the point here.
    state.write_text("uploading", encoding="utf-8")

    def steps(n: int) -> Any:
        if n == looks:
            state.write_text("uploaded", encoding="utf-8")
        return [look] if n <= looks else None

    exit_code, turn = _going_round(
        tmp_path, steps, message, most=looks + 1, monkeypatch=monkeypatch, seconds=seconds
    )
    assert exit_code == 0
    assert turn.ran == [look] * looks
    results = [str(message["content"]) for message in turn.told if message.get("role") == "tool"]
    assert "uploaded" in results[-1] and "repeated_step" not in results[-1]
    assert _finals(tmp_path) == ["Έτοιμο."]


@pytest.mark.parametrize(
    ("message", "loop"),
    [
        ("Διάβασε τις σημειώσεις", [[_READ]]),
        ("Read the notes", [[_LIST]]),
        ("读一下笔记", [[_READ], [_LIST]]),
        ("Lies die Notizen", [[_READ, _LIST]]),
        (
            "Escribe las notas",
            [
                [("fs_write", {"path": "a.txt", "content": "uno"})],
                [("shell_run", {"cmd": "cat a.txt"})],
                [("fs_write", {"path": "a.txt", "content": "dos"})],
                [("shell_run", {"cmd": "cat a.txt; echo"})],
            ],
        ),
    ],
)
@pytest.mark.parametrize("seconds", [0.0, 7.0], ids=["quick", "slow-pc"])
def test_a_turn_that_never_leaves_a_loop_ends(
    tmp_path: Path, monkeypatch: Any, message: str, loop: Any, seconds: float
) -> None:
    # The real limits are far away; how far is checked in test_repeated_outcomes.py.
    monkeypatch.setattr(repeated_outcomes, "MAX_QUICK_ROUNDS_WITHOUT_NEWS", 10)
    monkeypatch.setattr(repeated_outcomes, "MAX_SLOW_ROUNDS_WITHOUT_NEWS", 15)
    limit = 15 if seconds else 10
    (tmp_path / "σημειώσεις.txt").write_text("καλημέρα", encoding="utf-8")
    exit_code, turn = _going_round(
        tmp_path,
        lambda n: loop[(n - 1) % len(loop)],
        message,
        monkeypatch=monkeypatch,
        seconds=seconds,
    )
    assert exit_code == 1
    # The second round may still tell something new, such as that a file was there already.
    assert limit < turn.calls <= limit + 2 * len(loop)
    assert len(turn.ran) == sum(len(loop[n % len(loop)]) for n in range(turn.calls))
    assert _finals(tmp_path) == ["Δεν προχώρησα άλλο."]


def test_the_model_is_told_that_a_step_only_repeats(tmp_path: Path) -> None:
    look = ("shell_run", {"cmd": "echo 'καλημέρα'"})

    def steps(n: int) -> Any:
        if n == 6:
            return [("shell_run", {"cmd": "echo βήμα"})]
        return [look] if n < 8 else None

    exit_code, turn = _going_round(tmp_path, steps, "Διάβασε τις σημειώσεις")
    assert exit_code == 0
    results = [str(message["content"]) for message in turn.told if message.get("role") == "tool"]
    told = ["take a different step" in result for result in results]
    # Something new in between, and the next look is no repeat.
    assert told in (
        [False, False, True, True, True, False, False],
        [False, False, False, True, True, False, False],
    )
    # The result itself is still there.
    assert "καλημέρα" in results[4]
