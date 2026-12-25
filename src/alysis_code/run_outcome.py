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
_MAX_NOTE_ITEMS = 10
_MAX_NOTE_ITEM_CHARS = 80
_ONE_CHECK_FAILED = "The result is unverified. One observed check failed and remains unresolved."


def open_requests(texts: Iterable[str]) -> list[str]:
    """The words of a request that a note quotes, short enough for one line."""
    quoted = []
    for text in texts:
        clean = " ".join(str(text).split())
        if len(clean) > _MAX_NOTE_ITEM_CHARS:
            # The middle goes: a sentence is known by its start and a path by its file name.
            start = _MAX_NOTE_ITEM_CHARS // 3
            end = _MAX_NOTE_ITEM_CHARS - start - 1
            clean = f"{clean[:start].rstrip()}…{clean[-end:].lstrip()}"
        if clean:
            quoted.append(clean)
    return list(dict.fromkeys(quoted))[:_MAX_NOTE_ITEMS]


def _outcome_notes(record: dict[str, Any], *, owl: bool) -> list[dict[str, Any]]:
    notes = [
        {"note": name, **({"count": count} if count is not None else {})}
        for name, count in _general_notes(record, owl=owl)
    ]
    known: list[dict[str, Any]] = []
    if not record.get("verified_success"):
        if items := open_requests(record.get("not_shown") or []):
            known.append({"note": "not_shown", "items": items})
        if record.get("change_untested"):
            known.append({"note": "change_untested"})
    if known:
        notes = [note for note in notes if note["note"] not in _SOMETHING_IS_OPEN]
    return [*notes, *known]


def _note_line(note: dict[str, Any]) -> str:
    if note.get("count") == 1:
        return _ONE_CHECK_FAILED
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
                return [("observed_checks_failed", observed), *links]
        return [("checks_failed", None), *links]
    if links:
        others = [problem for problem in problems if problem != "connector_links_unverified"]
        return [*links, ("other_checks_open", None)] if others else links
    if record.get("observed_passing_checks", 0) > 0 and not set(problems).intersection(
        {"verification_failed", "verification_incomplete", "verification_stale"}
    ):
        return [("requirements_open", None)]
    return [("unconfirmed", None)]


def task_outcome_notice(record: dict[str, Any], *, owl: bool = False) -> str:
    """Surface a concrete host concern, not the absence of formal certification.

    COMPLETED_UNVERIFIED is conservative accounting, not evidence that no check
    ran or that a requested Git/file operation failed. Keep that classification
    in the structured outcome without attaching a blanket negative to the reply.
    Never promote an uncertified result to VERIFIED_SUCCESS to remove a notice.
    """
    lines = [_note_line(note) for note in _outcome_notes(record, owl=owl)]
    return "\n\n" + " ".join(lines) if lines else ""


def outcome_note_payload(record: dict[str, Any]) -> list[dict[str, Any]]:
    """What ``task_outcome_notice`` says, for a host that says it itself."""
    return _outcome_notes(record, owl=False)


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
