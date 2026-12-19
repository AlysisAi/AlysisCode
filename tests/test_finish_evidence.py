import hashlib
import json
import subprocess
import sys
from contextlib import closing

import pytest
from test_agent_loop_event_emission import (
    LLMResponse,
    _make_session,
    _RecordingEventSurface,
    _ScriptedClient,
)

from alysis_code.agent import finish_evidence as finish_evidence_module
from alysis_code.agent.finish_evidence import FinishEvidence
from alysis_code.artifact_checks import ArtifactChecks
from alysis_code.cli_impl.commands.chat_resume_helpers import (
    _build_chat_resume_context_message,
    _load_chat_resume_messages,
)


@pytest.fixture(autouse=True)
def _snapshot_budget_independent_of_machine_speed(monkeypatch):
    # Each snapshot runs git, whose speed depends on how busy the machine is. These tests check what
    # the evidence says, so the budget is set far beyond any real snapshot; the budget tests below
    # spend it explicitly instead of relying on how long git took.
    monkeypatch.setattr(finish_evidence_module, "_BUDGET", 60.0)


def _budget():
    return finish_evidence_module._BUDGET


@pytest.fixture
def recorder(tmp_path):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    (tmp_path / ".gitignore").write_text("ignored/\n")
    r = FinishEvidence(tmp_path)
    r.note_turn_entry(["missing.json"], project_checks=["make test"], person_checks=["make lint"])
    return r


def check(r, command="make test", code=0, tool="shell_run"):
    r.note_tool_effect(
        tool_name=tool,
        command=command,
        exit_code=code,
        status="ok",
        real_execution=True,
        tool_call_id="call",
        counted_as_check=True,
    )


def finish(r, **kwargs):
    return r.close(finish={"status": "completed"}, **kwargs)


def test_post_change_exits_and_sources(recorder):
    check(recorder, code=1)
    (recorder.root / "a").write_text("hello")
    recorder.note_tool_effect(tool_name="fs_write", status="ok", touched_paths=["a"])
    check(recorder, command="grep missing a", code=1)
    check(recorder)
    check(recorder, "make lint", code=3)
    record = finish(recorder)
    assert record["evidence"] == "check_failed"
    assert [c["source"] for c in record["checks"]] == ["project", "project", "person"]
    assert record["checks"][1]["before_first_change_exit"] == "nonzero"
    assert record["checks"][0]["after_last_change"] is False
    assert record["declared_checks_not_run_after_last_change"] == []
    assert record["files"]["created"] == {"count": 1, "paths": ["a"]}
    assert record["finish_facts"]["missing_named_paths"] == ["missing.json"]
    check(recorder, "make lint")
    assert finish(recorder)["evidence"] == "verified"


@pytest.mark.parametrize("ignored", [True, False])
def test_edits_after_check(recorder, ignored):
    target = recorder.root / ("ignored/file" if ignored else "file")
    target.parent.mkdir(exist_ok=True)
    target.write_text("old")
    check(recorder)
    if ignored:
        target.write_text("new")
        recorder.note_tool_effect(tool_name="fs_write", status="ok", touched_paths=["ignored/file"])
    else:
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('new')",
                str(target),
            ],
            check=True,
        )
    record = finish(recorder, project_applies=True)
    assert record["changed_after_last_check"] == "yes"
    assert record["ignored_paths_seen"] is False
    assert record["evidence"] == "not_checked"


def test_unknown_and_unrelated_commands(recorder):
    check(recorder, "grep absent", 1)
    record = finish(recorder)
    assert not record["checks"]
    assert record["other_commands_count"] == 1
    check(recorder)
    recorder.note_tool_effect(tool_name="connector", status="ok", mutating_without_paths=True)
    assert finish(recorder)["changed_after_last_check"] == "unknown"
    check(recorder)
    assert finish(recorder, process_started_alive=True)["changed_after_last_check"] == "unknown"


def test_chosen_check_and_output_independence(recorder):
    # The child emits the supplied bytes verbatim, including invalid UTF-8.
    # All three invocations have an identical command and actual exit status.
    argv = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
    records = []
    for output in [b"ok", b"\xff\xfe", "Σφάλμα".encode()]:
        run = FinishEvidence(recorder.root)
        run.note_turn_entry([])
        result = subprocess.run(argv, input=output, capture_output=True, check=True)
        assert result.stdout == output
        check(run, subprocess.list2cmdline(argv), result.returncode, "verify_run")
        record = finish(run)
        assert record.pop("snapshot_ms") is not None
        records.append(record)
    assert records[0]["evidence"] == "self_checked"
    assert records[0] == records[1] == records[2]


def test_current_xlsx(recorder):
    from openpyxl import Workbook

    path = recorder.root / "table.xlsx"
    book = Workbook()
    book.save(path)
    actual = ArtifactChecks(recorder.root).check("table.xlsx")
    assert actual["documentSha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert not [item for item in actual["items"] if item["status"] == "failed"]
    first = finish(recorder, artifact_checks=[actual])
    assert first["artifact_checks"][0]["matches_current_bytes"]
    assert first["evidence"] == "self_checked"
    book.active["A1"] = "updated"
    book.save(path)
    second = finish(recorder, artifact_checks=[actual])
    assert not second["artifact_checks"][0]["matches_current_bytes"]
    assert second["evidence"] == "not_checked"


def test_nested_and_budget(recorder):
    recorder.note_turn_entry([], active_workdir_relpath="nested")
    check(recorder)
    recorder.spent = _budget()
    record = finish(recorder)
    assert record["finish_facts"]["missing_named_paths"] is None
    assert record["snapshot_skipped"] and record["snapshot_ms"] is not None
    assert record["changed_after_last_check"] == "unknown"


def test_fake_model_turns_and_child(tmp_path):
    client = _ScriptedClient([LLMResponse(content=".", tool_calls=[], raw={}) for _ in range(3)])
    with closing(
        _make_session(root=tmp_path, client=client, surface=_RecordingEventSurface())
    ) as session:
        for request in ("Say hello", "Πες γεια", "Say hello"):
            session.run_turn(request)
        records = [
            e["payload"] for e in session.store.events_snapshot() if e["type"] == "finish_evidence"
        ]
        # snapshot_ms is a measured time; every other field must be the same.
        same = [{k: v for k, v in r.items() if k != "snapshot_ms"} for r in records]
        assert len(records) == 3 and same[0] == same[1] == same[2]
    with closing(
        _make_session(
            root=tmp_path,
            client=_ScriptedClient([LLMResponse(content=".", tool_calls=[], raw={})]),
            surface=_RecordingEventSurface(),
        )
    ) as child:
        child.subagent_depth = 1
        child.run_turn("Say hello")
        assert not any(e["type"] == "finish_evidence" for e in child.store.events_snapshot())


def test_resume_excludes_record(tmp_path):
    p = tmp_path / "session.jsonl"
    rows = [
        {"type": "user_message", "payload": {"content": "Hello"}},
        {
            "type": "finish_evidence",
            "payload": {"path": "private-marker", "warning": "private-marker"},
        },
    ]
    p.write_text("\n".join(map(json.dumps, rows)) + "\n")
    for result in (_load_chat_resume_messages(p), _build_chat_resume_context_message(p)):
        assert result
        assert "finish_evidence" not in str(result) and "private-marker" not in str(result)


def test_file_counts_before_cap_and_parse_fact(recorder):
    for i in range(54):
        (recorder.root / f"note-{i}.txt").touch()
    (recorder.root / "bad.json").write_text("{")
    record = finish(recorder)
    assert record["files"]["created"]["count"] == 55
    assert len(record["files"]["created"]["paths"]) == 50
    assert record["finish_facts"]["unparseable_created_files"] == ["bad.json"]


def test_failed_agent_check(recorder):
    recorder.note_tool_effect(
        tool_name="verify_run",
        command="custom-check",
        status="failed",
        exit_code=1,
        real_execution=True,
        counted_as_check=False,
    )
    record = recorder.close(finish={"status": "completed"})
    assert record["finish"]["status"] == "completed"
    assert record["evidence"] == "check_failed"


def test_non_git_work_folder(tmp_path):
    r = FinishEvidence(tmp_path)
    r.note_turn_entry([], project_checks=["pytest"])
    (tmp_path / "module.py").write_text("x=1")
    checked = finish(r)
    assert checked["files"]["created"]["paths"] == ["module.py"]
    assert checked["evidence"] == "not_checked"
    check(r, "pytest")
    assert finish(r)["evidence"] == "verified"


def test_unknown_requires_positive_proof(tmp_path):
    r = FinishEvidence(tmp_path)
    assert finish(r)["evidence"] == "not_checked"
    r.note_turn_entry([])
    result = finish(r)
    assert result["changed_after_last_check"] is None
    assert result["evidence"] == "nothing_to_check"
    r.note_tool_effect(tool_name="connector", status="ok", mutating_without_paths=True)
    assert finish(r)["evidence"] == "not_checked"


def test_malformed_report_preserves_checks(recorder):
    check(recorder)
    result = finish(recorder, artifact_checks=[{"path": "missing.xlsx"}])
    assert result["checks"][0]["exit_code"] == 0
    assert result["evidence"] == "verified"
    assert result["artifact_checks"] == []


def test_check_writing_report(recorder):
    (recorder.root / "coverage.xml").write_text("<report/>")
    recorder.note_tool_effect(
        tool_name="shell_run",
        command="make test",
        status="ok",
        exit_code=0,
        real_execution=True,
        touched_paths=["coverage.xml"],
    )
    assert finish(recorder)["evidence"] == "verified"


def test_many_checks_reuse_and_finish_reservation(recorder):
    from alysis_code.agent.turn.snapshot import _run_with_command_mutation_detection

    snapshots = []
    result, touched = _run_with_command_mutation_detection(
        root=recorder.root, enabled=True, operation=lambda: 42, post_snapshot_sink=snapshots.append
    )
    assert result == 42 and touched == []
    (post,) = snapshots
    # The check-time half of the budget is used up, so checks can only use the snapshots the tool
    # supplied; the finish still has its reserved share.
    recorder.spent = _budget() * 0.75
    for i in range(30):
        recorder.note_tool_effect(
            tool_name="verify_run",
            command="make test",
            status="ok",
            exit_code=0,
            real_execution=True,
            tool_call_id=str(i),
            post_tool_snapshot=post,
        )
    result = finish(recorder)
    assert result["evidence"] == "verified"
    assert len(result["checks"]) == 30
    assert result["snapshot_skipped"] is False


def test_ordinary_interrupt_retains_type_and_reason(tmp_path, monkeypatch):
    import alysis_code.agent.session as session_module

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt("private-marker")

    monkeypatch.setattr(session_module, "_run_turn", interrupt)
    session = _make_session(
        root=tmp_path, client=_ScriptedClient([]), surface=_RecordingEventSurface()
    )
    with closing(session), pytest.raises(KeyboardInterrupt):
        session.run_turn("unused")
    (record,) = (
        e["payload"] for e in session.store.events_snapshot() if e["type"] == "finish_evidence"
    )
    assert record["finish"]["reason"] == "cancelled_by_user"
    assert record["finish"]["exception_type"] == "KeyboardInterrupt"
    assert "private-marker" not in str(record)


def test_baseline_unknown_without_tracking(tmp_path):
    r = FinishEvidence(tmp_path)
    r.note_turn_entry([], tracking=False)
    check(r, "pytest", 1, "verify_run")
    record = finish(r)
    assert record["checks"][0]["before_first_change_exit"] == "unknown"
    assert record["evidence"] == "not_checked"


def test_project_applies_to_observed_changes_without_gate(tmp_path):
    r = FinishEvidence(tmp_path)
    r.note_turn_entry([], project_checks=["pytest"])
    (tmp_path / "code.py").write_text("pass")
    r.note_tool_effect(tool_name="fs_write", status="ok", touched_paths=["code.py"])
    assert finish(r)["evidence"] == "not_checked"


def test_reserved_finish_after_intermediate_budget_is_exhausted(recorder):
    recorder.spent = _budget() * 0.55
    check(recorder)
    assert recorder.last_check is None
    result = finish(recorder)
    assert not result["snapshot_skipped"]
    assert result["evidence"] == "not_checked"


def test_completed_status_with_failed_observed_check(tmp_path, monkeypatch):
    import alysis_code.agent.session as session_module

    def scripted_turn(session, *args, **kwargs):
        session._finish_evidence.note_turn_entry([])
        session._finish_evidence.note_tool_effect(
            tool_name="verify_run",
            command="my-check",
            status="failed",
            exit_code=2,
            real_execution=True,
        )
        session._record_task_outcome(exit_code=0, reason="completed")
        return 0

    monkeypatch.setattr(session_module, "_run_turn", scripted_turn)
    with closing(
        _make_session(root=tmp_path, client=_ScriptedClient([]), surface=_RecordingEventSurface())
    ) as session:
        assert session.run_turn("unused") == 0
        (record,) = (
            e["payload"] for e in session.store.events_snapshot() if e["type"] == "finish_evidence"
        )
    assert record["finish"] == {"status": "completed", "reason": "completed"}
    assert record["evidence"] == "check_failed"


def test_incomplete_observation_stays_not_checked(recorder):
    def broken_reports():
        raise OSError("private-marker")
        yield

    record = finish(recorder, artifact_checks=broken_reports())
    assert record["observation_failed"]
    assert record["evidence"] == "not_checked"
    assert "private-marker" not in str(record)
