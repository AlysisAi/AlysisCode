"""A command that ran reports its exit code and output; only a command that did not finish fails."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass

import pytest
from test_shell_wait import _python_cmd, _shell_join
from test_subagent_mode_parity import ScriptedClient

from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.sandbox_runner import HostShellRunner
from alysis_code.surface import ApprovalDecision

pytestmark = pytest.mark.usefixtures("approved_local_checks")


@dataclass(frozen=True)
class _ShellProgramMissingRunner(HostShellRunner):
    """A host whose shell program is gone: the operating system cannot start the command."""

    def run(self, *, root, cwd, cmd, timeout_s, cancel_check=None):
        return subprocess.run(
            cmd,
            shell=True,
            executable=str(root / "no-such-shell"),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )


def _run(tmp_path, tool, arguments, prepare=None, runner=None):
    """Run one tool call in a turn; return what the model and the host received."""
    call = ToolCall(id="cmd", name=tool, arguments=arguments)
    final = LLMResponse(content="Observed.", tool_calls=[], raw={})
    client = ScriptedClient([LLMResponse(content="", tool_calls=[call], raw={}), *[final] * 5])
    emitted = []
    surface = ProtocolEventSurface(
        context=EventContext(session_id="facts"),
        emit=emitted.append,
        semantic_activity_events=True,
        approval_handler=lambda request, _: ApprovalDecision(request.kind == "shell_run"),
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
        shell_runner_override=runner,
    )
    try:
        if prepare is not None:
            prepare(session, arguments)
        session.run_turn("Run the command and say what it showed.")
    finally:
        session.close()
    result = json.loads(
        next(m["content"] for m in client.requests[1] if m.get("tool_call_id") == "cmd")
    )
    completion = next(e["payload"] for e in emitted if e["type"] == "tool_call_completed")
    rows = [
        e["payload"]
        for e in emitted
        if e["type"] == "activity_update" and e["payload"]["activity_id"] == "cmd"
    ]
    return result, completion, rows


def _assert_exited(result, completion, rows, code):
    # The model gets the code and the output, with no verdict added.
    assert result["exit_code"] == code
    assert result["command_outcome"] == "exited"
    assert "error" not in result
    # The host gets a completed call and typed fields to word itself.
    assert completion["success"] is True
    started, terminal = rows[0], rows[-1]
    assert terminal["status"] == "succeeded"
    assert terminal["metadata"]["exit_code"] == code
    assert terminal["metadata"]["command_outcome"] == "exited"
    assert terminal["summary"] == started["summary"]


def _assert_tool_failed(result, completion, rows):
    assert completion["success"] is False
    assert rows[-1]["status"] == "failed"
    assert "exit_code" not in result and "command_outcome" not in result
    assert "exit_code" not in rows[-1]["metadata"]


@pytest.mark.skipif(os.name == "nt" or shutil.which("grep") is None, reason="needs grep")
def test_grep_without_a_match_reports_exit_code_one(tmp_path):
    (tmp_path / "notes.txt").write_text("Καλημέρα\nGuten Morgen\n", encoding="utf-8")

    result, completion, rows = _run(tmp_path, "shell_run", {"cmd": "grep -n 'Καληνύχτα' notes.txt"})

    _assert_exited(result, completion, rows, 1)
    assert result["stdout"] == ""


@pytest.mark.skipif(os.name == "nt" or shutil.which("diff") is None, reason="needs diff")
def test_diff_with_differences_reports_them_and_exit_code_one(tmp_path):
    (tmp_path / "before.txt").write_text("Status: offen\n", encoding="utf-8")
    (tmp_path / "after.txt").write_text("Status: überfällig\n", encoding="utf-8")

    result, completion, rows = _run(tmp_path, "shell_run", {"cmd": "diff before.txt after.txt"})

    _assert_exited(result, completion, rows, 1)
    assert "< Status: offen" in result["stdout"]
    assert "> Status: überfällig" in result["stdout"]


def test_failing_test_run_reports_its_exit_code_and_output(tmp_path):
    (tmp_path / "test_total.py").write_text(
        "import unittest\n\n\n"
        "class Total(unittest.TestCase):\n"
        "    def test_sum(self):\n"
        "        self.assertEqual(sum([1, 2]), 4)\n",
        encoding="utf-8",
    )
    cmd = _shell_join([sys.executable, "-m", "unittest", "test_total"])

    result, completion, rows = _run(tmp_path, "shell_run", {"cmd": cmd})

    _assert_exited(result, completion, rows, 1)
    assert "AssertionError: 3 != 4" in result["stderr"]


def test_timed_out_command_fails_without_an_exit_code(tmp_path):
    cmd = _python_cmd("import time; time.sleep(30)")

    result, completion, rows = _run(tmp_path, "shell_run", {"cmd": cmd, "timeout_s": 1})

    _assert_tool_failed(result, completion, rows)
    assert result["timed_out"] is True


@pytest.mark.parametrize("cause", ["shell-program-missing", "directory-missing"])
def test_command_that_cannot_start_fails_without_an_exit_code(tmp_path, cause):
    arguments = {"cmd": _python_cmd("print('never runs')")}
    runner = None
    if cause == "shell-program-missing":
        runner = _ShellProgramMissingRunner()
    else:
        arguments["cwd"] = "missing-folder"

    result, completion, rows = _run(tmp_path, "shell_run", arguments, runner=runner)

    _assert_tool_failed(result, completion, rows)
    assert result["error"]
    assert "never runs" not in json.dumps(result)


def test_killed_process_is_stopped_not_exited(tmp_path):
    def start(session, arguments):
        arguments["process_id"] = session.terminal_manager.start(
            cmd=_python_cmd("import time; time.sleep(60)"), cwd=tmp_path, root=tmp_path
        )

    result, completion, rows = _run(tmp_path, "shell_kill", {}, prepare=start)

    # The kill did what was asked; the process is reported as stopped, with its raw code.
    assert result["status"] == "killed"
    assert result["command_outcome"] == "stopped"
    assert type(result["exit_code"]) is int
    assert completion["success"] is True
    assert rows[-1]["status"] == "succeeded"
    assert rows[-1]["metadata"]["command_outcome"] == "stopped"
    assert rows[-1]["metadata"]["exit_code"] == result["exit_code"]


@pytest.mark.skipif(os.name == "nt" or shutil.which("grep") is None, reason="needs grep")
@pytest.mark.parametrize("found", [True, False], ids=["exit-0", "exit-1"])
def test_repeated_identical_observation_is_unchanged_whatever_its_exit_code(tmp_path, found):
    from test_agent_loop_one_shot_follow_through import _failed_edit_response, _ScriptedClient

    from alysis_code.session_store import read_session_events

    (tmp_path / "notes.txt").write_text("Καλημέρα\n", encoding="utf-8")
    word = "Καλημέρα" if found else "Καληνύχτα"
    steps = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCall(
                    id=f"obs-{step}",
                    name="shell_run",
                    arguments={"cmd": f"grep -n '{word}' notes.txt"},
                )
            ],
            raw={},
        )
        for step in range(8)
    ]
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=14,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="repeated-observation",
    )
    session.client = _ScriptedClient(
        [_failed_edit_response(), *steps, LLMResponse(content="Done.", tool_calls=[], raw={})]
    )
    try:
        session.run_turn("Change the greeting after checking the notes.")
    finally:
        session.close()

    events = list(read_session_events(tmp_path / "sessions" / "repeated-observation.jsonl"))
    codes = {
        event["payload"]["result"]["exit_code"]
        for event in events
        if event["type"] == "tool_result" and event["payload"]["name"] == "shell_run"
    }
    assert codes == {0 if found else 1}
    advisories = [
        event["payload"]
        for event in events
        if event["type"] == "controller_intervention"
        and event["payload"].get("detail") == "root_shell_unchanged_observation_recovery"
    ]
    assert [advisory["step"] for advisory in advisories] == [7]
