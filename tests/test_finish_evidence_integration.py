"""Finish evidence wired into the turn: the entry call, the call after each tool, and the
snapshot the shell tool takes after a command."""

from __future__ import annotations

import io
import shlex
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from rich.console import Console
from test_agent_loop_event_emission import _make_session, _RecordingEventSurface, _ScriptedClient
from test_approval_review import _Surface
from test_verify_tool import _store

from alysis_code.agent import finish_evidence as finish_evidence_module
from alysis_code.agent.finish_evidence import FinishEvidence
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.agent.turn.snapshot import _run_with_command_mutation_detection
from alysis_code.agent_loop import ToolDef
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.sandbox_runner import HostShellRunner


@pytest.fixture(autouse=True)
def _snapshot_budget_independent_of_machine_speed(monkeypatch):
    # The turn stops observing the workspace when its snapshots take too long, and then records
    # that it does not know. These tests check what it records when it could observe, so git may
    # take as long as it needs on a busy machine; test_finish_evidence.py covers a spent budget.
    monkeypatch.setattr(finish_evidence_module, "_BUDGET", 60.0)


WRITE = "python -c \"open('notes.txt', 'w').write('done')\""


def _shell_tool(root: Path, session_holder: list) -> ToolDef:
    """A shell_run that runs the command for real, the way the shell tool tracks it."""

    def run(arguments):
        argv = shlex.split(arguments["cmd"])
        if argv[0] == "python":
            argv[0] = sys.executable

        def operation():
            completed = subprocess.run(argv, cwd=root, capture_output=True, text=True)
            return {"exit_code": completed.returncode, "output": completed.stdout[-200:]}

        def sink(snapshot):
            session_holder[0].post_command_snapshots["latest"] = (root, snapshot)

        result, touched = _run_with_command_mutation_detection(
            root=root, enabled=True, operation=operation, post_snapshot_sink=sink
        )
        return {**result, "touched_repo_paths": touched}

    return ToolDef(
        name="shell_run",
        description="run a command",
        parameters={
            "type": "object",
            "properties": {"cmd": {"type": "string"}},
            "required": ["cmd"],
        },
        run=run,
    )


def _turn(tmp_path, instruction, commands):
    responses = [
        LLMResponse(
            content="",
            tool_calls=[ToolCall(id=f"call-{n}", name="shell_run", arguments={"cmd": cmd})],
            raw={},
        )
        for n, cmd in enumerate(commands)
    ]
    responses.append(LLMResponse(content="Done.", tool_calls=[], raw={}))
    holder: list = []
    session = _make_session(
        root=tmp_path,
        client=_ScriptedClient(responses),
        surface=_RecordingEventSurface(),
        tool=_shell_tool(tmp_path, holder),
    )
    holder.append(session)
    with closing(session):
        session.run_turn(instruction)
    records = [
        event["payload"]
        for event in session.store.events_snapshot()
        if event["type"] == "finish_evidence"
    ]
    assert len(records) == 1
    return records[0]


@pytest.mark.parametrize(
    ("check", "evidence"),
    [
        ("python -m json.tool notes.txt", "check_failed"),
        ("python -m json.tool data.json", "verified"),
    ],
)
def test_a_check_the_person_wrote_is_declared_and_judged_after_the_last_change(
    tmp_path, check, evidence
):
    (tmp_path / "data.json").write_text('{"ok": true}')
    # The same request in another language: the code span is what declares the check.
    for instruction in (
        f"Write notes.txt, then run `{check}`.",
        f"Γράψε το notes.txt και μετά τρέξε `{check}`.",
    ):
        (tmp_path / "notes.txt").unlink(missing_ok=True)
        record = _turn(tmp_path, instruction, [WRITE, check])
        assert record["snapshot_skipped"] is False
        assert record["files"]["created"]["paths"] == ["notes.txt"]
        assert record["other_commands_count"] == 1
        assert [(row["source"], row["after_last_change"]) for row in record["checks"]] == [
            ("person", True)
        ]
        assert record["changed_after_last_check"] == "no"
        assert record["evidence"] == evidence


def test_a_turn_that_changes_nothing_has_nothing_to_check(tmp_path):
    record = _turn(tmp_path, "Say hello.", [])
    assert record["snapshot_skipped"] is False
    assert record["files"]["created"]["count"] == 0
    assert record["changed_after_last_check"] is None
    assert record["evidence"] == "nothing_to_check"


def test_a_change_after_the_last_check_is_seen(tmp_path):
    (tmp_path / "data.json").write_text('{"ok": true}')
    check = "python -m json.tool data.json"
    record = _turn(tmp_path, f"Run `{check}`, then write notes.txt.", [check, WRITE])
    assert record["changed_after_last_check"] == "yes"
    assert record["checks"][0]["after_last_change"] is False
    assert record["evidence"] == "not_checked"


def test_checks_use_the_shell_tools_snapshot_not_the_turn_budget(tmp_path, monkeypatch):
    (tmp_path / "data.json").write_text('{"ok": true}')
    check = "python -m json.tool data.json"
    own_snapshots = []
    real_capture = FinishEvidence._capture

    def counted(self, *, finish=False):
        own_snapshots.append("finish" if finish else "entry or check")
        return real_capture(self, finish=finish)

    monkeypatch.setattr(FinishEvidence, "_capture", counted)
    record = _turn(
        tmp_path, f"Write notes.txt and run `{check}` three times.", [WRITE] + [check] * 3
    )
    assert own_snapshots == ["entry or check", "finish"]
    assert record["evidence"] == "verified"


def test_the_shell_tool_hands_its_post_command_snapshot_to_the_session(tmp_path):
    seen = []
    tools = build_tools(
        root=tmp_path,
        console=Console(file=io.StringIO()),
        store=_store(tmp_path),
        surface=_Surface(allow=True),
        mode="auto",
        yes=True,
        non_interactive=False,
        one_shot_execution=True,
        shell_runner=HostShellRunner(),
        post_command_snapshot_sink=lambda *args: seen.append(args),
    )
    command = f"{shlex.quote(sys.executable)} -c \"open('a.txt', 'w').write('x')\""
    assert tools["shell_run"].run({"cmd": command})["exit_code"] == 0
    assert len(seen) == 1
    root, snapshot = seen[0]
    assert Path(root) == tmp_path
    assert "a.txt" in snapshot
