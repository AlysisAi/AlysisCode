"""The line that says a result is open: English in the reply, or as data for a host that shows it."""

from __future__ import annotations

import itertools
import json
import sys

import pytest

from alysis_code.ide.health import capabilities_payload
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.run_outcome import (
    CHECK_NOTES,
    OUTCOME_NOTES,
    TaskOutcome,
    outcome_note_payload,
    task_outcome_notice,
)
from alysis_code.surface import ApprovalDecision
from tests.test_ide_interrupted_chats import CHAT, _Model, engines  # noqa: F401

REPLY = "Έτοιμο, 完成了."
LONG_PATH = (
    "C:/Users/Ελένη/Έγγραφα/Αναφορές/2026/Τέταρτο τρίμηνο/Προσχέδια/Οικονομικά/τελική αναφορά.docx"
)
PROBLEMS = (
    "verification_failed",
    "acceptance_criteria_failed",
    "connector_links_unverified",
    "acceptance_criteria_unverified",
    "verification_incomplete",
    "no_material_edits",
)


def _records():
    for outcome in TaskOutcome:
        yield {"outcome": outcome, "verified_success": outcome == TaskOutcome.VERIFIED_SUCCESS}
    for size in range(len(PROBLEMS) + 1):
        for problems in itertools.combinations(PROBLEMS, size):
            for observed, passing in itertools.product((0, 1, 7), (0, 2)):
                yield {
                    "outcome": TaskOutcome.COMPLETED_UNVERIFIED,
                    "problems": list(problems),
                    "observed_passing_checks": passing,
                    "verification_failures": {"observed_count": observed, "required_count": 0},
                }


def _open_records():
    for record in _records():
        yield record
        yield {**record, "not_shown": ["C:/Αρχεία/πίνακας.docx", "報告.pdf"]}
        yield {**record, "change_untested": True}
        failures = record.get("verification_failures") or {}
        yield {**record, "verification_failures": {**failures, "nothing_to_verify": True}}


def test_a_note_that_names_what_is_open_replaces_the_general_one() -> None:
    record = {
        "outcome": TaskOutcome.COMPLETED_UNVERIFIED,
        "problems": ["expectations_unaddressed"],
        "not_shown": ["C:/Αρχεία/πίνακας.docx", "  報告.pdf\n", LONG_PATH],
    }
    for passing in (0, 2):  # "Not verified …" and "Observed checks passed …"
        assert task_outcome_notice({**record, "observed_passing_checks": passing}) == (
            "\n\nNot confirmed in this turn, although the request asks for it: "
            "“C:/Αρχεία/πίνακας.docx”; “報告.pdf”; “C:/Users/Ελένη/Έγγραφα/Ανα…αρτο τρίμηνο/Προσχέδια/Οικονομικά/τελική αναφορά.docx”."
        )
    # A failed check is another thing to know, so both are said.
    failed = {**record, "problems": ["verification_failed", "expectations_unaddressed"]}
    assert [n["note"] for n in outcome_note_payload(failed)] == ["checks_failed", "not_shown"]
    # Nothing to name: the general line stays.
    assert [n["note"] for n in outcome_note_payload({**record, "not_shown": [" "]})] == [
        "unconfirmed"
    ]


def test_a_note_that_names_the_unrun_tests_replaces_the_general_one() -> None:
    record = {
        "outcome": TaskOutcome.COMPLETED_UNVERIFIED,
        "problems": ["blast_radius_unverified"],
    }
    beside = [{"note": "nearby_tests_not_run", "count": 2}]
    assert [n["note"] for n in outcome_note_payload(record)] == ["unconfirmed"]
    assert outcome_note_payload(record, beside=beside) == []
    assert task_outcome_notice(record, beside=beside) == ""
    untested = {
        **record,
        "problems": ["verification_not_attempted", "blast_radius_unverified"],
        "change_untested": True,
    }
    assert [n["note"] for n in outcome_note_payload(untested)] == ["change_untested"]
    assert [n["note"] for n in outcome_note_payload(untested, beside=beside)] == ["change_untested"]
    del untested["change_untested"]
    assert outcome_note_payload(untested, beside=beside) == []
    # Another note doesn't say it, and another open problem isn't said by it.
    passed = [{"note": "nearby_tests_passed", "count": 2}]
    assert outcome_note_payload(record, beside=passed) == [{"note": "unconfirmed"}]
    more = {**record, "problems": ["blast_radius_unverified", "acceptance_criteria_unverified"]}
    assert outcome_note_payload(more, beside=beside) == [{"note": "unconfirmed"}]
    failed = {**record, "problems": ["blast_radius_unverified", "verification_failed"]}
    assert [n["note"] for n in outcome_note_payload(failed, beside=beside)] == ["checks_failed"]


def test_an_owls_reply_carries_no_english_line_about_what_only_its_request_implies() -> None:
    record = {
        "outcome": TaskOutcome.COMPLETED_UNVERIFIED,
        "problems": ["acceptance_criteria_unverified"],
    }
    for passing in (0, 2):
        for extra in ({}, {"not_shown": ["=SUM(B2:B5)", "報告.pdf"]}):
            shown = {**record, **extra, "observed_passing_checks": passing}
            assert task_outcome_notice(shown)
            assert task_outcome_notice(shown, owl=True) == ""
    failed = {**record, "problems": ["verification_failed"], "not_shown": ["報告.pdf"]}
    assert "failed" in task_outcome_notice(failed, owl=True)
    assert "報告" not in task_outcome_notice(failed, owl=True)


def test_a_host_gets_every_note_the_reply_would_have_carried() -> None:
    seen = set()
    for record in _open_records():
        notes = outcome_note_payload(record)
        assert bool(notes) == bool(task_outcome_notice(record)), record
        for note in notes:
            line = OUTCOME_NOTES[note["note"]]
            assert ("count" in note) == ("{count}" in line)
            assert ("items" in note) == ("{items}" in line)
            if note.get("count") != 1:
                items = "; ".join(f"“{item}”" for item in note.get("items", ()))
                assert line.format(**{**note, "items": items}) in task_outcome_notice(record)
            seen.add(note["note"])
    assert seen == set(OUTCOME_NOTES)


def _finished(engines, monkeypatch, **options):  # noqa: F811
    record = {
        "outcome": TaskOutcome.COMPLETED_UNVERIFIED,
        "verified_success": False,
        "problems": ["verification_failed", "connector_links_unverified"],
        "verification_failures": {"observed_count": 3, "required_count": 0},
    }
    model = _Model(REPLY)

    def write_first(**_kwargs):
        if len(model.requests) > 1:
            return None
        call = ToolCall("w", "fs_write", {"path": "ok.py", "content": "assert False\n"})
        return LLMResponse(content="", tool_calls=[call], raw={})

    model.during = write_first
    engine = engines(model)
    engine.create(yes=True, **options)
    session = engine.bridge._sessions[CHAT].agent_session
    monkeypatch.setattr(session, "_record_task_outcome", lambda **_: record)
    engine.settled(engine.send("Γράψε το ok.py και έλεγξέ το"))
    log = next(engine.logs.rglob("*.jsonl")).read_text(encoding="utf-8")
    return record, [json.loads(line) for line in log.splitlines()]


@pytest.mark.parametrize(
    "named, by_host",
    [
        (list(OUTCOME_NOTES), True),
        (None, False),
        # An app that is older than one of the notes: the reply keeps both.
        (["observed_checks_failed"], False),
    ],
    ids=["shows-them", "says-nothing", "knows-one"],
)
def test_the_reply_carries_the_line_unless_the_host_shows_it(
    engines,  # noqa: F811
    monkeypatch,
    named,
    by_host,
) -> None:
    options = {} if named is None else {"outcome_notes": named}
    record, saved = _finished(engines, monkeypatch, **options)
    for kind in ("assistant_message", "final"):
        payload = [line["payload"] for line in saved if line["type"] == kind][-1]
        if by_host:
            assert payload["content"] == REPLY
            assert payload["outcome_notes"] == [
                {"note": "observed_checks_failed", "count": 3},
                {"note": "links_unchecked"},
            ]
        else:
            assert payload["content"] == REPLY + task_outcome_notice(record)
            assert "outcome_notes" not in payload


def _checks_run(engines, *steps: ToolCall, request: str):  # noqa: F811
    model = _Model(REPLY)

    def work_first(**_kwargs):
        step = len(model.requests) - 1
        return (
            LLMResponse(content="", tool_calls=[steps[step]], raw={}) if step < len(steps) else None
        )

    model.during = work_first
    engine = engines(model)
    folder = engine.workspace / "checks"
    folder.mkdir()
    (folder / "άθροισμα.py").write_text("print('σωστό')\n", encoding="utf-8")
    (folder / "τιμή.py").write_text(
        "open('checks/τιμή.log', 'a').write('x')\nprint('λάθος')\nraise SystemExit(3)\n",
        encoding="utf-8",
    )
    engine.create(yes=True, outcome_notes=list(OUTCOME_NOTES))
    surface = engine.bridge._sessions[CHAT].agent_session.surface
    surface.request_approval = lambda _request: ApprovalDecision(True)
    engine.settled(engine.send(request))
    log = next(engine.logs.rglob("*.jsonl")).read_text(encoding="utf-8")
    saved = [json.loads(line) for line in log.splitlines()]
    return [line["payload"] for line in saved if line["type"] == "final"][-1]


def _check(number: int, name: str) -> ToolCall:
    return ToolCall(f"c{number}", "shell_run", {"cmd": f"python3 checks/{name}.py"})


@pytest.mark.skipif(sys.platform == "win32", reason="the checks run with python3")
def test_a_request_only_to_run_checks_leaves_nothing_unverified(engines) -> None:  # noqa: F811
    """One check is meant to fail and writes a log. The reply is about that, and changed nothing."""
    final = _checks_run(
        engines,
        _check(1, "άθροισμα"),
        _check(2, "τιμή"),
        request="Τρέξε τους δύο ελέγχους και πες μου τι βγάζουν",
    )
    assert final["outcome_notes"] == [{"note": "checks_run_failed", "count": 1}]
    assert final["task_outcome"]["verified_success"] is False


@pytest.mark.skipif(sys.platform == "win32", reason="the checks run with python3")
def test_a_check_that_fails_after_a_change_stays_open(engines) -> None:  # noqa: F811
    change = {"op": "replace_exact", "target": "σωστό", "replacement": "εντάξει"}
    edit = {"path": "checks/άθροισμα.py", "edits": [change]}
    final = _checks_run(
        engines,
        ToolCall("r", "fs_read", {"path": "checks/άθροισμα.py"}),
        ToolCall("e", "fs_edit", edit),
        _check(2, "τιμή"),
        request="Άλλαξε το μήνυμα και τρέξε τον έλεγχο της τιμής",
    )
    assert "checks_run_failed" not in str(final["outcome_notes"])
    assert {"note": "observed_checks_failed", "count": 1} in final["outcome_notes"]


@pytest.mark.parametrize("value", ["checks_failed", [1], [""], {"checks_failed": True}])
def test_names_that_are_not_names_are_refused(engines, value) -> None:  # noqa: F811
    engine = engines(_Model())
    reply = engine.ask(
        "session.create",
        session_id=CHAT,
        workspace=str(engine.workspace),
        session_dir=str(engine.logs),
        outcome_notes=value,
    )
    assert not reply["ok"] and reply["error"]["code"] == "invalid_field"


def test_the_engine_says_which_notes_it_knows() -> None:
    feature = capabilities_payload()["features"]["outcome_notes"]
    assert feature["notes"] == [*OUTCOME_NOTES, *CHECK_NOTES]
    assert feature["opt_in"] == "session.create.outcome_notes"


@pytest.mark.parametrize("named", [["no_files_changed"], list(OUTCOME_NOTES), None])
@pytest.mark.parametrize("tried", [True, False], ids=["a-step-failed", "no-file-step"])
def test_a_reply_after_file_steps_that_changed_nothing_says_so(
    engines,  # noqa: F811
    named,
    tried,
) -> None:
    model = _Model(REPLY)

    def edit_first(**_kwargs):
        if len(model.requests) > 1 or not tried:
            return None
        edit = {"path": "λίστα.txt", "old_string": "ψωμί", "new_string": "γάλα"}
        return LLMResponse(content="", tool_calls=[ToolCall("e", "fs_edit", edit)], raw={})

    model.during = edit_first
    engine = engines(model)
    engine.create(yes=True, **({} if named is None else {"outcome_notes": named}))
    engine.settled(engine.send("Γράψε γάλα αντί για ψωμί στο λίστα.txt"))
    log = next(engine.logs.rglob("*.jsonl")).read_text(encoding="utf-8")
    saved = [json.loads(line) for line in log.splitlines()]
    final = [line["payload"] for line in saved if line["type"] == "final"][-1]
    by_host = [
        note for note in final.get("outcome_notes", []) if note["note"] == "no_files_changed"
    ]
    assert by_host == (
        [{"note": "no_files_changed", "count": 0}]
        if tried and named == ["no_files_changed"]
        else []
    )
    assert final["content"].count("No files were changed.") == (1 if tried and not by_host else 0)
