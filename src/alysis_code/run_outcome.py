from __future__ import annotations

import re
from collections.abc import Iterable
from enum import StrEnum
from typing import Any

SUCCESS_EXIT_CODE = 0
AGENT_FAILURE_EXIT_CODE = 1
# EX_TEMPFAIL on Unix. Keep the numeric value explicit so it is stable on Windows too.
INFRASTRUCTURE_FAILURE_EXIT_CODE = 75


class RunOutcome(StrEnum):
    SUCCESS = "success"
    FAIL = "fail"
    INFRA_FAIL = "infra_fail"


class TaskOutcome(StrEnum):
    """Evidence-based task result, independent of the process exit convention."""

    VERIFIED_SUCCESS = "verified_success"
    COMPLETED_UNVERIFIED = "completed_unverified"
    INCOMPLETE = "incomplete"
    BLOCKED = "blocked"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    PROVIDER_FAILURE = "provider_failure"
    CANCELLED = "cancelled"


def task_outcome_record(
    *,
    exit_code: int | None,
    reason: str,
    task_id: str = "",
    state: dict[str, Any] | None = None,
    terminal: bool = True,
) -> dict[str, Any]:
    """Classify host state; model claims and exit zero are never verification."""
    state = state or {}
    certificate = state.get("completion_certificate") or {}
    problems = list(certificate.get("problems") or [])
    missing = list(state.get("missing_verification_commands") or [])
    # A repository command can remain available without applying to this turn.
    # Only the host certificate's explicit applicability decision can exclude
    # missing/stale inferred coverage; observed failures still count below.
    verification_expected = state.get("verification_expected") is not False
    failed = list(state.get("failed_verification_commands") or [])
    controller = state.get("completion_gate_controller") or {}
    snapshot = controller.get("last_snapshot_payload") or {}
    blocked = bool(snapshot.get("accepted_blocker"))
    contract = state.get("acceptance_contract") or {}
    if contract.get("baseline_available") is False:
        problems.append("acceptance_baseline_unavailable")
    hard = [
        item
        for item in contract.get("criteria", [])
        if isinstance(item, dict)
        and item.get("enforcement") == "HARD"
        and item.get("required")
        and item.get("required_for_finalization")
    ]
    unresolved = [
        item.get("id") or item.get("criterion_id")
        for item in hard
        if item.get("status") != "PASSED"
    ]
    if verification_expected and missing and "verification_incomplete" not in problems:
        problems.append("verification_incomplete")
    unresolved_failures = state.get("unresolved_observed_verification_failures", 0)
    if type(unresolved_failures) is not int or unresolved_failures < 0:
        problems.append("verification_evidence_unavailable")
    observed_failure = type(unresolved_failures) is int and unresolved_failures > 0
    if (failed or observed_failure) and "verification_failed" not in problems:
        problems.append("verification_failed")
    verification_failures: dict[str, Any] = {}
    if failed or observed_failure:
        verification_failures = {
            "required_count": len(failed),
            "observed_count": unresolved_failures if observed_failure else 0,
        }
        if from_before := state.get("observed_failures_from_before"):
            verification_failures["from_before_count"] = from_before
        if missing_programs := state.get("observed_programs_missing"):
            verification_failures["program_missing_count"] = missing_programs
        if observed_failure and state.get("nothing_to_verify") is True:
            verification_failures["nothing_to_verify"] = True
        call_id = state.get("last_observed_verification_failure_tool_call_id")
        if observed_failure and isinstance(call_id, str) and call_id:
            verification_failures["last_observed_tool_call_id"] = call_id
    if unresolved and "acceptance_criteria_unverified" not in problems:
        problems.append("acceptance_criteria_unverified")
    if verification_expected and state.get("verification_coverage_stale"):
        problems.append("verification_stale")
    connector_links = state.get("connector_link_evidence") or {}
    if connector_links.get("unchecked_links"):
        problems.append("connector_links_unverified")
    if (
        not hard
        and state.get("accepted_verification_evidence")
        and not state.get("material_edit_count")
    ):
        # A passing baseline proves the check ran, not that an otherwise
        # unbound request was delivered. Prior turns' edit generations do not
        # prove this request was implemented. Read-only tasks qualify through
        # explicit hard criteria; do not infer a mutation request from prose.
        problems.append("no_material_edits")
    sufficient = certificate.get("status") == "SUFFICIENT" and bool(
        hard or state.get("accepted_verification_evidence")
    )
    outcome = TaskOutcome.COMPLETED_UNVERIFIED
    if not terminal:
        outcome = TaskOutcome.INCOMPLETE
    elif reason in {"deadline_exhausted", "run_budget_exhausted", "budget_cancelled"}:
        outcome = TaskOutcome.DEADLINE_EXCEEDED
    elif reason in {"cancelled", "cancelled_by_user", "keyboard_interrupt"}:
        outcome = TaskOutcome.CANCELLED
    elif reason in {"provider_failure", "provider_failure_salvaged", "provider_unavailable"}:
        outcome = TaskOutcome.PROVIDER_FAILURE
    elif blocked or reason in {
        "blocked",
        "approval_declined",
        "prompt_blocked",
    }:
        outcome = TaskOutcome.BLOCKED
    elif exit_code != 0 or reason in {
        "max_steps_exhausted",
        "max_steps_exceeded",
        "output_token_limit",
        "empty_response_anomaly_retry_exhausted",
        "empty_response_stall_salvaged",
        "root_subagent_semantic_repetition_backstop",
        "repeated_blocked_call_backstop",
        "subagent_repetition_backstop",
    }:
        outcome = TaskOutcome.INCOMPLETE
    elif not problems and sufficient:
        outcome = TaskOutcome.VERIFIED_SUCCESS
    return {
        "schema_version": 1,
        "terminal": terminal,
        "outcome": outcome.value,
        "verified_success": outcome == TaskOutcome.VERIFIED_SUCCESS,
        # Everything verified but whether each link in the reply was opened: the reply holds,
        # and says which of its links it couldn't confirm (task_outcome_notice).
        "verified_except_links": outcome == TaskOutcome.COMPLETED_UNVERIFIED
        and sufficient
        and set(problems) == {"connector_links_unverified"},
        "task_id": task_id,
        "acceptance_revision": str(contract.get("acceptance_revision") or ""),
        "generation": state.get("verification_relevant_edit_generation", 0),
        "exit_code": exit_code,
        "reason": reason,
        "problems": list(dict.fromkeys(problems)),
        "verification_failures": verification_failures,
        "unresolved_criterion_ids": unresolved,
        "material_paths": sorted(
            set(state.get("touched_repo_paths") or []).union(
                state.get("touched_external_paths") or []
            )
        ),
        "completion_certificate": certificate,
        "connector_link_evidence": connector_links,
        "artifact_checks": list(state.get("artifact_checks") or []),
        "observed_passing_checks": sum(
            isinstance(item, dict)
            and item.get("real_execution") is True
            and item.get("observed_exit_code") == 0
            and item.get("observed_output") is True
            and item.get("generation", 0) == state.get("verification_relevant_edit_generation", 0)
            and item.get("evidence_category") not in {"COMMAND_EXECUTION", "NOT_VERIFICATION"}
            for item in (
                state.get("executed_verification_evidence")
                or state.get("accepted_verification_evidence")
                or []
            )
        ),
    }


# The lines a reply ends with when its result is open, by what they say. A host that shows them in
# the person's language gets the names (``outcome_note_payload``) instead of the English line.
OUTCOME_NOTES = {
    "cancelled": "Task cancelled; completion was not confirmed.",
    "deadline_exceeded": "The run limit was reached; task completion was not confirmed.",
    "provider_failure": "The model service failed; task completion was not confirmed.",
    "blocked": "The task is blocked; completion was not confirmed.",
    "incomplete": "The task is incomplete.",
    "checks_failed": "Not verified: required or observed checks failed.",
    "observed_checks_failed": "The result is unverified. {count} observed checks failed and remain unresolved.",
    # The turn changed nothing, so the failure is what a check found, not an open point of its work.
    "checks_run_failed": "{count} checks that were run failed.",
    "links_unchecked": "Link availability has not been verified.",
    "other_checks_open": "Required checks also failed or could not be confirmed.",
    "requirements_open": "Observed checks passed; complete task requirements remain unconfirmed.",
    "unconfirmed": "Not verified: some task requirements or checks remain unconfirmed.",
    # What exactly is open, when the engine knows it. These take the place of the general lines
    # that only say that something is.
    "not_shown": "Not confirmed in this turn, although the request asks for it: {items}.",
    "change_untested": (
        "Not verified: no test passed after the last change to the code, so the change has not "
        "been confirmed by the relevant tests."
    ),
}
_SOMETHING_IS_OPEN = frozenset({"other_checks_open", "requirements_open", "unconfirmed"})
# These notes about the tests around a change say all there is to say where no other problem is
# open than that tests didn't run.
_NAMES_UNRUN_TESTS = frozenset({"nearby_tests_not_run", "nearby_tests_unreadable"})
_ONLY_TESTS_UNRUN = frozenset(
    {"blast_radius_unverified", "verification_not_attempted", "no_material_edits"}
)
_MAX_NOTE_ITEMS = 10
_MAX_NOTE_ITEM_CHARS = 80
_ONE_CHECK = {
    "observed_checks_failed": (
        "The result is unverified. One observed check failed and remains unresolved."
    ),
    "checks_run_failed": "One check that was run failed.",
}


# What a turn's files and the tests around a change showed, said below the reply: the line for one
# and the line for any other number. ``items`` are names of tests. A host that names such a note gets
# it as data.
CHECK_NOTES = {
    # A file step was tried and no file is different. The count is always 0.
    "no_files_changed": ("No files were changed.",) * 2,
    "nearby_tests_ok": (
        "The tests closest to the change were run again ({count} test file): none that passed "
        "before fails now.",
        "The tests closest to the change were run again ({count} test files): none that passed "
        "before fails now.",
    ),
    "nearby_tests_passed": (
        "The tests closest to the change passed ({count} test file).",
        "The tests closest to the change passed ({count} test files).",
    ),
    "nearby_tests_not_run": (
        "The tests closest to the change were not run after it ({count} test file), so it is not "
        "known whether something else broke.",
        "The tests closest to the change were not run after it ({count} test files), so it is not "
        "known whether something else broke.",
    ),
    "nearby_tests_unreadable": (
        "The tests closest to the change were run ({count} test file), but their output does not "
        "show which of them passed.",
        "The tests closest to the change were run ({count} test files), but their output does not "
        "show which of them passed.",
    ),
    "nearby_tests_left_out": (
        "{count} more test file near the change was not run, to keep the check short.",
        "{count} more test files near the change were not run, to keep the check short.",
    ),
    "tests_broken": (
        "A test that passed before the change now fails: {items}.",
        "{count} tests that passed before the change now fail: {items}.",
    ),
    "tests_cause_unknown": (
        "A test fails after the change: {items}. There is no run from before the change to compare "
        "with, so it is not known whether the change caused this.",
        "{count} tests fail after the change: {items}. There is no run from before the change to "
        "compare with, so it is not known whether the change caused this.",
    ),
    "tests_failed_before": (
        "A test failed before the change too: {items}.",
        "{count} tests failed before the change too: {items}.",
    ),
    "tests_failed_at_start": (
        "A test already failed when this request began: {items}. An earlier change in this chat "
        "may be the cause.",
        "{count} tests already failed when this request began: {items}. An earlier change in this "
        "chat may be the cause.",
    ),
    "own_tests_failing": (
        "A test written for this task fails: {items}.",
        "{count} tests written for this task fail: {items}.",
    ),
}
_MAX_TEST_NAME_CHARS = 160


def check_notes(found: Iterable[tuple[str, int | Iterable[str]]]) -> list[dict[str, Any]]:
    """Notes from what each check found, a number or the names of tests. Two checks that found the
    same thing make one note, and a test the change is known to have broken is not also one whose
    cause is unknown."""
    counts: dict[str, int] = {}
    named: dict[str, list[str]] = {}
    for note, value in found:
        if isinstance(value, int):
            counts[note] = max(value, counts.get(note, 0))
        else:
            ids = [str(item).strip() for item in value]
            named[note] = list(dict.fromkeys([*named.get(note, []), *filter(None, ids)]))
    broken = named.get("tests_broken", [])
    if "tests_cause_unknown" in named:
        named["tests_cause_unknown"] = [
            item for item in named["tests_cause_unknown"] if item not in broken
        ]
    notes: list[dict[str, Any]] = []
    for note in CHECK_NOTES:
        if ids := named.get(note):
            items = open_requests(ids, max_chars=_MAX_TEST_NAME_CHARS)
            notes.append({"note": note, "count": len(ids), "items": items})
        elif note in counts:
            notes.append({"note": note, "count": counts[note]})
    return notes


def check_note_line(note: dict[str, Any]) -> str:
    """What a check note says, in English."""
    count, items = note["count"], note.get("items", ())
    names = ", ".join("`" + item.replace("`", "'") + "`" for item in items)
    if items and count > len(items):
        names += ", …"
    one, several = CHECK_NOTES[note["note"]]
    return (one if count == 1 else several).format(count=count, items=names)


def open_requests(texts: Iterable[str], *, max_chars: int = _MAX_NOTE_ITEM_CHARS) -> list[str]:
    """The words of a request that a note quotes, short enough for one line."""
    quoted = []
    for text in texts:
        clean = " ".join(str(text).split())
        if len(clean) > max_chars:
            # The middle goes: a sentence is known by its start and a path by its file name.
            start = max_chars // 3
            end = max_chars - start - 1
            clean = f"{clean[:start].rstrip()}…{clean[-end:].lstrip()}"
        if clean:
            quoted.append(clean)
    return list(dict.fromkeys(quoted))[:_MAX_NOTE_ITEMS]


def _outcome_notes(
    record: dict[str, Any], *, owl: bool, beside: Iterable[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    notes = [
        {"note": name, **({"count": count} if count is not None else {})}
        for name, count in _general_notes(record, owl=owl)
    ]
    known: list[dict[str, Any]] = []
    if not record.get("verified_success"):
        if items := open_requests(record.get("not_shown") or []):
            known.append({"note": "not_shown", "items": items})
        if record.get("change_untested") and {"note": "change_untested"} not in notes:
            known.append({"note": "change_untested"})
    unrun = _NAMES_UNRUN_TESTS.intersection(note["note"] for note in beside)
    only_unrun = bool(unrun) and set(record.get("problems") or ()) <= _ONLY_TESTS_UNRUN
    if known or only_unrun:
        notes = [note for note in notes if note["note"] not in _SOMETHING_IS_OPEN]
    notes = [*notes, *known]
    if owl:
        # Read from the request's wording, these say what no step proved, not what went wrong. An
        # owl's reply has its own checks for that (owl_outcome_check.py). A failed check stays.
        notes = [note for note in notes if note["note"] not in {*_SOMETHING_IS_OPEN, "not_shown"}]
    return notes


def _note_line(note: dict[str, Any]) -> str:
    if note.get("count") == 1:
        return _ONE_CHECK[note["note"]]
    items = "; ".join(f"“{item}”" for item in note.get("items", ()))
    return OUTCOME_NOTES[note["note"]].format(count=note.get("count"), items=items)


def _general_notes(record: dict[str, Any], *, owl: bool) -> list[tuple[str, int | None]]:
    if record.get("verified_success"):
        return []
    outcome = str(record.get("outcome") or "")
    if outcome in {
        TaskOutcome.CANCELLED,
        TaskOutcome.DEADLINE_EXCEEDED,
        TaskOutcome.PROVIDER_FAILURE,
        TaskOutcome.BLOCKED,
        TaskOutcome.INCOMPLETE,
    }:
        return [(outcome, None)]
    problems = record.get("problems") or []
    if owl:
        # An owl's reply carries no note about its links: the links it gives stand as it gives
        # them. The outcome record still lists the ones no step of the turn opened.
        problems = [problem for problem in problems if problem != "connector_links_unverified"]
    # No edits alone is an accounting limitation, not an unmet requirement:
    # inspection and validation tasks can intentionally leave every file alone.
    # Keep the record unchanged; explicit missing/failed requirements still warn.
    if not problems or set(problems) == {"no_material_edits"}:
        return []
    links: list[tuple[str, int | None]] = (
        [("links_unchecked", None)] if "connector_links_unverified" in problems else []
    )
    # A passing check never cancels contradictory evidence from another check.
    failure_problems = set(problems).intersection(
        {
            "verification_failed",
            "acceptance_criteria_failed",
            "regressions_detected",
            "unattributed_failures",
            "repro_failing_after_fix",
            "blast_radius_regressions",
        }
    )
    if failure_problems:
        failures = record.get("verification_failures")
        if failure_problems == {"verification_failed"} and isinstance(failures, dict):
            observed = failures.get("observed_count")
            if type(observed) is int and observed > 0 and failures.get("required_count") == 0:
                # A check in which only tests fail that failed before the change has its own line,
                # with their names. The record stays unverified.
                observed -= failures.get("from_before_count", 0)
                # A check whose program isn't there didn't fail. It leaves the change untested,
                # unless another check passed.
                missing_programs = failures.get("program_missing_count", 0)
                if observed > missing_programs:
                    note = (
                        "checks_run_failed"
                        if failures.get("nothing_to_verify")
                        else "observed_checks_failed"
                    )
                    return [(note, observed - missing_programs), *links]
                if missing_programs and record.get("material_paths"):
                    if not record.get("observed_passing_checks"):
                        return [("change_untested", None), *links]
                return links
        return [("checks_failed", None), *links]
    if links:
        others = [problem for problem in problems if problem != "connector_links_unverified"]
        return [*links, ("other_checks_open", None)] if others else links
    if record.get("observed_passing_checks", 0) > 0 and not set(problems).intersection(
        {"verification_failed", "verification_incomplete", "verification_stale"}
    ):
        return [("requirements_open", None)]
    return [("unconfirmed", None)]


def task_outcome_notice(
    record: dict[str, Any], *, owl: bool = False, beside: Iterable[dict[str, Any]] = ()
) -> str:
    """Surface a concrete host concern, not the absence of formal certification.

    COMPLETED_UNVERIFIED is conservative accounting, not evidence that no check
    ran or that a requested Git/file operation failed. Keep that classification
    in the structured outcome without attaching a blanket negative to the reply.
    Never promote an uncertified result to VERIFIED_SUCCESS to remove a notice.
    ``beside`` are the check notes shown with it: what they name isn't said twice.
    """
    lines = [_note_line(note) for note in _outcome_notes(record, owl=owl, beside=beside)]
    return "\n\n" + " ".join(lines) if lines else ""


def outcome_note_payload(
    record: dict[str, Any], *, beside: Iterable[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    """What ``task_outcome_notice`` says, for a host that says it itself."""
    return _outcome_notes(record, owl=False, beside=beside)


def task_outcome_fields(
    record: Any, *, exit_code: int | None = None, reason: str = "completed"
) -> dict[str, Any]:
    """Project a host verdict across adapters without inferring proof from exit zero."""
    valid = (
        isinstance(record, dict)
        and record.get("schema_version") == 1
        and record.get("terminal") is True
        and record.get("outcome") in {item.value for item in TaskOutcome}
    )
    outcome = dict(record) if valid else task_outcome_record(exit_code=exit_code, reason=reason)
    verified = (
        outcome.get("outcome") == TaskOutcome.VERIFIED_SUCCESS
        and outcome.get("verified_success") is True
    )
    outcome["verified_success"] = verified
    return {"task_outcome": outcome, "verified_success": verified}


def run_outcome_for_exit_code(exit_code: int | None) -> RunOutcome:
    if exit_code == SUCCESS_EXIT_CODE:
        return RunOutcome.SUCCESS
    if exit_code == INFRASTRUCTURE_FAILURE_EXIT_CODE:
        return RunOutcome.INFRA_FAIL
    return RunOutcome.FAIL


def extract_process_exit_code(error: Any) -> int | None:
    """Recover a child-process exit code from common runner exceptions."""

    for attr_name in ("exit_code", "returncode", "return_code", "code"):
        value = _coerce_exit_code(getattr(error, attr_name, None))
        if value is not None:
            return value

    message = str(error or "")
    for pattern in (
        r"\bexit(?:\s+(?:code|status))?\s*[=:]?\s*(-?\d+)\b",
        r"\bexited\s+with\s+(?:code|status)\s+(-?\d+)\b",
        r"\breturn(?:code| code)\s*[=:]?\s*(-?\d+)\b",
    ):
        match = re.search(pattern, message, re.IGNORECASE)
        if match is not None:
            return _coerce_exit_code(match.group(1))
    return None


def run_outcome_metadata(exit_code: int | None) -> dict[str, int | str | None]:
    return {
        "alysis_exit_code": exit_code,
        "alysis_outcome": run_outcome_for_exit_code(exit_code).value,
    }


def _coerce_exit_code(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
