import json

import pytest
from test_shell_wait import _python_cmd
from test_subagent_mode_parity import ScriptedClient

from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.surface import ApprovalDecision, NestedSubagentSurface
from alysis_code.surface.noop_surface import NoopSurface


class RecordingSurface(NoopSurface):
    def __init__(self):
        self.completions = []
        self.ends = []

    def emit_tool_call_completed(self, call_id, success, result_preview, **kwargs):
        self.completions.append((success, result_preview))

    def on_tool_end(self, event):
        self.ends.append(event)


@pytest.mark.parametrize("tool", ["shell_kill", "shell_wait", "shell_output"])
@pytest.mark.parametrize("requested_stop", [True, False], ids=["stopped", "exited"])
def test_background_terminal_outcome(tmp_path, approved_local_checks, tool, requested_stop):
    args = {}
    call = ToolCall(id="terminal", name=tool, arguments=args)
    final = LLMResponse(content="Observed.", tool_calls=[], raw={})
    client = ScriptedClient([LLMResponse(content="", tool_calls=[call], raw={}), *[final] * 5])
    emitted = []
    surface = ProtocolEventSurface(
        context=EventContext(session_id="test"),
        emit=emitted.append,
        semantic_activity_events=True,
    )
    session = create_session(
        cfg=AppConfig(
            model="test-model",
            routing_mode="code_only",
            extra_fields={"shell_sandbox": {"mode": "off"}},
        ),
        root=tmp_path,
        mode="fullaccess",
        yes=True,
        max_steps=5,
        no_log=False,
        client_override=client,
        surface=surface,
        session_log_dir_override=tmp_path / "logs",
    )
    try:
        manager = session.terminal_manager
        cmd = _python_cmd(
            "import time; time.sleep(60)" if requested_stop else "raise SystemExit(7)"
        )
        process_id = manager.start(cmd=cmd, cwd=tmp_path, root=tmp_path)
        args["process_id"] = process_id
        if requested_stop and tool != "shell_kill":
            manager.kill(process_id)
        if not requested_stop:
            snapshot, _ = manager.wait_for_output(process_id, until="process_exited", timeout_s=10)
            assert snapshot.status == "exited"
        if tool == "shell_wait":
            args.update(until="process_exited", wait_seconds=1)
        session.run_turn("Report the terminal process outcome.")
        snapshot = manager.read(process_id)
    finally:
        session.close()

    result = json.loads(next(m["content"] for m in client.requests[1] if m.get("tool_call_id")))
    assert result["status"] == snapshot.status == ("killed" if requested_stop else "exited")
    assert result["exit_code"] == snapshot.exit_code
    assert type(snapshot.exit_code) is int and snapshot.exit_code != 0
    assert result["command_outcome"] == ("stopped" if requested_stop else "exited")
    completion = next(e["payload"] for e in emitted if e["type"] == "tool_call_completed")
    assert completion["success"] is True
    terminal = [
        e["payload"]
        for e in emitted
        if e["type"] == "activity_update" and e["payload"]["activity_id"] == "terminal"
    ][-1]
    assert terminal["status"] == "succeeded"
    assert terminal["metadata"]["exit_code"] == snapshot.exit_code


@pytest.mark.usefixtures("approved_local_checks")
@pytest.mark.parametrize("delivery", ["legacy", "bridge", "nested"])
@pytest.mark.parametrize(
    ("code", "operation"),
    [(code, "shell_run") for code in (0, 1, 7, 137, None)]
    + [(7, "shell_wait"), (7, "shell_kill")]
    + [("stop", tool) for tool in ("shell_kill", "shell_wait", "shell_output")],
)
def test_command_outcome_in_model_and_surface(tmp_path, code, operation, delivery):
    stopped = code == "stop"
    success_expected = code is not None
    background = operation != "shell_run"
    cmd = _python_cmd(
        f"print('Επιτυχία'); raise SystemExit({code})"
        if code is not None and not stopped
        else "import time; time.sleep(10)"
    )
    args = {} if background else {"cmd": cmd, "timeout_s": 1 if code is None else 10}
    call = ToolCall(id="cmd", name=operation, arguments=args)
    final = LLMResponse(content="Observed the result.", tool_calls=[], raw={})
    client = ScriptedClient([LLMResponse(content="", tool_calls=[call], raw={}), *[final] * 5])
    emitted = []
    surface = (
        ProtocolEventSurface(
            context=EventContext(session_id="test"),
            emit=emitted.append,
            semantic_activity_events=True,
            approval_handler=lambda request, _: ApprovalDecision(request.kind == "shell_run"),
        )
        if delivery != "legacy"
        else RecordingSurface()
    )
    activity_id = "cmd"
    if delivery == "nested":
        surface = NestedSubagentSurface(
            surface, subagent_name="worker", subagent_mode="explore", subagent_run_id="r1"
        )
        activity_id = "subagent:worker:r1:cmd"
    session = create_session(
        cfg=AppConfig(
            model="test-model",
            routing_mode="code_only",
            extra_fields={"shell_sandbox": {"mode": "off"}},
        ),
        root=tmp_path,
        mode="fullaccess",
        yes=True,
        max_steps=5,
        no_log=False,
        client_override=client,
        surface=surface,
        session_log_dir_override=tmp_path / "logs",
    )
    try:
        if background:
            process_id = session.terminal_manager.start(cmd=cmd, cwd=tmp_path, root=tmp_path)
            args.update(process_id=process_id)
            if stopped and operation != "shell_kill":
                session.terminal_manager.kill(process_id)
            if operation == "shell_wait":
                args.update(until="process_exited", wait_seconds=10)
            elif operation == "shell_kill" and not stopped:
                snapshot, _ = session.terminal_manager.wait_for_output(
                    process_id, until="process_exited", timeout_s=10
                )
                assert snapshot.status == "exited"
        session.run_turn("Run the supplied command and report its exit status.")
        if stopped:
            raw_exit = session.terminal_manager.read(process_id).exit_code
    finally:
        session.close()
    if delivery != "legacy":
        completion = next(e["payload"] for e in emitted if e["type"] == "tool_call_completed")
        rows = [
            e["payload"]
            for e in emitted
            if e["type"] == "activity_update" and e["payload"]["activity_id"] == activity_id
        ]
        terminal = rows[-1]
        if delivery == "nested":
            assert completion["call_id"] == activity_id
            assert completion["worker_id"] == "worker"
            assert completion["role"] == "explore"
        assert terminal["status"] == ("succeeded" if success_expected else "failed")
        success, preview = completion["success"], completion["result_preview"]
        metadata = terminal["metadata"]
        if code and not stopped:
            assert terminal["summary"] == rows[0]["summary"]
    else:
        success, preview = surface.completions[0]
        end = surface.ends[0]
        assert end.status == ("done" if success_expected else "failed")
        metadata = end.meta
    assert success is success_expected
    result = json.loads(
        next(m["content"] for m in client.requests[1] if m.get("tool_call_id") == "cmd")
    )
    if stopped:
        assert result["status"] == "killed"
        assert result["command_outcome"] == metadata["command_outcome"] == "stopped"
        assert type(result["exit_code"]) is int
        assert result["exit_code"] == raw_exit
        assert metadata["exit_code"] == result["exit_code"]
    elif code is None:
        assert result["timed_out"] is True
    else:
        assert result["exit_code"] == code
        output = (
            "".join(line["text"] for line in result["lines"]) if background else result["stdout"]
        )
        assert "Επιτυχία" in output
        assert metadata["exit_code"] == code
        assert f'"exit_code": {code}' in preview
        assert result["command_outcome"] == "exited"


def test_same_failing_command_runs_after_each_edit(tmp_path, approved_local_checks, monkeypatch):
    monkeypatch.setattr("alysis_code.token_budget._token_encoder", lambda: None)
    (tmp_path / "value.txt").write_text("0")
    (tmp_path / "check.py").write_text(
        "from pathlib import Path\n"
        "value = Path('value.txt').read_text()\n"
        "with Path('executions.txt').open('a') as log:\n"
        "    print(value, file=log)\n"
        "assert value == '3', value\n"
    )
    cmd = _python_cmd("import runpy; runpy.run_path('check.py')")
    calls = []
    for attempt in range(3):
        if attempt:
            calls.append(
                ToolCall(
                    id=f"edit-{attempt}",
                    name="fs_write",
                    arguments={"path": "value.txt", "content": str(attempt)},
                )
            )
        calls.append(ToolCall(id=f"test-{attempt}", name="shell_run", arguments={"cmd": cmd}))

    final = LLMResponse(content="The check failed on all three runs.", tool_calls=[], raw={})
    client = ScriptedClient(
        [LLMResponse(content="", tool_calls=[call], raw={}) for call in calls] + [final] * 5
    )
    surface = RecordingSurface()
    session = create_session(
        cfg=AppConfig(
            model="test-model",
            routing_mode="code_only",
            extra_fields={"shell_sandbox": {"mode": "off"}},
        ),
        root=tmp_path,
        mode="fullaccess",
        yes=True,
        max_steps=10,
        no_log=False,
        client_override=client,
        surface=surface,
        session_log_dir_override=tmp_path / "logs",
    )
    try:
        session.run_turn("Run check.py initially and after each of two edits to value.txt.")
    finally:
        session.close()

    assert (tmp_path / "executions.txt").read_text().splitlines() == ["0", "1", "2"]
    results = {
        msg["tool_call_id"]: json.loads(msg["content"])
        for msg in client.requests[-1]
        if msg.get("tool_call_id")
    }
    for attempt in range(3):
        result = results[f"test-{attempt}"]
        assert result["command_outcome"] == "exited"
        assert type(result["exit_code"]) is int and result["exit_code"] == 1
    assert [(end.tool_call_id, end.status) for end in surface.ends] == [
        (call.id, "done") for call in calls
    ]


def test_native_git_observation_keeps_failed_exit():
    from alysis_code.tools.shell import command_outcome

    result = {
        "execution_backend": "contained-native-git-readonly",
        "git_observation": {"kind": "local-config-key-unset"},
    }
    assert command_outcome(result) == "exited"
