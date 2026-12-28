"""Concise verification messages; execution and durable evidence retain full results."""

from __future__ import annotations

from typing import Any

from .verification_evidence import NO_VERIFICATION_SIGNAL, VerificationEvidenceCategory


def _without_host_records(row: dict[str, Any]) -> dict[str, Any]:
    """Leave out what only the host uses: its fingerprints, timings, and how it filed a command.

    A command that is no check says so four times over; without them its result is mostly its
    output. The reason stays wherever a check was attempted or didn't count.
    """
    projected = dict(row)
    projected.pop("verification_execution_scope", None)
    projected.pop("dispatch_overhead_seconds", None)
    if projected.get("verification_working_directory") == ".":
        del projected["verification_working_directory"]
    if projected.get("verification_evidence_supplemental_only") is False:
        del projected["verification_evidence_supplemental_only"]
    if (
        projected.get("verification_evidence_category")
        == VerificationEvidenceCategory.NOT_VERIFICATION.value
    ):
        for key in (
            "verification_evidence_category",
            "verification_evidence_allowed",
            "evidence_verdict",
        ):
            projected.pop(key, None)
        if projected.get("verification_evidence_reason") == NO_VERIFICATION_SIGNAL:
            del projected["verification_evidence_reason"]
    checkpoint = projected.get("verified_checkpoint")
    best = checkpoint.get("best") if isinstance(checkpoint, dict) else None
    if isinstance(best, dict):
        # The archive and its digests are for the host to restore.
        projected["verified_checkpoint"] = {
            **{key: value for key, value in checkpoint.items() if key != "best"},
            **{
                key: best[key]
                for key in ("objective_value", "omitted_paths")
                if best.get(key) not in (None, [])
            },
        }
    return projected


# Said only when there is something to say.
_SAYS_NOTHING_WHEN_EMPTY = (
    "artifact_path",
    "failed_commands",
    "failure_category",
    "fallback_count",
    "fallback_details",
    "fallback_used",
    "output_truncated",
    "skipped_count",
    "verification_best_effort",
    "verification_evidence_covered_commands",
)
# Where the host keeps the whole output. The model reads it by its locator.
_STORAGE_FIELDS = ("artifact_location", "artifact_readable_via_fs", "artifact_saved")
_VERDICT_FIELDS = (
    "verification_evidence_allowed",
    "verification_evidence_category",
    "verification_evidence_reason",
)


def _without_empty(row: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in row.items()
        if key not in _SAYS_NOTHING_WHEN_EMPTY or value not in (None, False, 0, "", [])
    }


def _said_by_its_command(record: dict[str, Any], commands: list[dict[str, Any]]) -> bool:
    """Whether the verdict of ``record`` stands with the command it is about."""
    if record.get("supplemental_only") or record.get("working_directory") not in (None, "", "."):
        return False
    return any(
        row.get("command") == record.get("normalized_command")
        and row.get("verification_evidence_reason") == record.get("reason")
        and row.get("verification_evidence_category") == record.get("evidence_category")
        and row.get("verification_evidence_allowed") == record.get("allowed_to_satisfy_contract")
        and (row.get("verification_evidence_covered_commands") or [])
        == (record.get("covered_verification_commands") or [])
        for row in commands
        if record.get("reason") is not None
    )


def verification_result_for_model(result: dict[str, Any]) -> dict[str, Any]:
    """Omit parser internals and exact duplicates, without summarizing check output.

    This is a presentation boundary after the runtime has consumed the complete
    result. Unknown fields, failures, provenance, scope, mutation data and artifact
    handles are preserved, and each verdict is said once. The full result is retained in the
    tool-result event; only its model-facing content uses this representation.
    """
    commands = result.get("command_results")
    if not isinstance(commands, list) or not all(isinstance(row, dict) for row in commands):
        return result

    projected = _without_empty(_without_host_records(result))
    if "artifact_locator" in result:
        for key in _STORAGE_FIELDS:
            projected.pop(key, None)
        if all(row.get("output_truncated") is False for row in commands):
            projected.pop("full_output", None)
    projected_commands = []
    for row in commands:
        compact = _without_empty(_without_host_records(row))
        if row.get("output_truncated") is False:
            compact.pop("output_chars", None)
        if all(key in row and row[key] == result.get(key) for key in _VERDICT_FIELDS):
            for key in _VERDICT_FIELDS:
                compact.pop(key, None)
        compact.pop("host_test_report", None)
        if "command" in row and row.get("effective_command") == row["command"]:
            compact.pop("effective_command", None)
        projected_commands.append(compact)
    projected["command_results"] = projected_commands
    if commands and result.get("commands") == [row.get("command") for row in commands]:
        projected.pop("commands", None)

    specs = result.get("verification_command_specs")
    if isinstance(specs, list) and all(isinstance(spec, dict) for spec in specs):
        projected_specs = []
        for spec in specs:
            compact = dict(spec)
            # The command, provenance, requirement, working directory and
            # validation remain visible. IDs and parser representations are
            # consumed by the host and need not recur in conversation history.
            for key in ("command_id", "execution_mode", "timeout_policy", "argv"):
                compact.pop(key, None)
            if "original_text" in spec and spec.get("display_text") == spec["original_text"]:
                compact.pop("display_text", None)
            projected_specs.append(compact)
        projected["verification_command_specs"] = projected_specs

    evidence = result.get("verification_evidence_records")
    if isinstance(evidence, list) and all(isinstance(row, dict) for row in evidence):
        projected_evidence = []
        for row in evidence:
            if _said_by_its_command(row, commands):
                continue
            compact = dict(row)
            matched = row.get("matched_command")
            if matched is not None and row.get("covered_verification_commands") == [matched]:
                compact.pop("matched_command", None)
            projected_evidence.append(compact)
        projected.pop("verification_evidence_records", None)
        if projected_evidence:
            projected["verification_evidence_records"] = projected_evidence

    return projected if projected != result else result


def shell_result_for_model(result: dict[str, Any], command: Any) -> dict[str, Any]:
    """Omit the command from its own result: the model has just written it.

    A script passed as the command was repeated up to three times, before the output. That took
    the room of a shortened result, so the error of a long command was never seen.
    """
    projected = _without_host_records(result)
    if result.get("effective_cmd") == result.get("cmd"):
        projected.pop("effective_cmd", None)
    if result.get("cmd") == command:
        projected.pop("cmd", None)
        # The statuses follow the order of the command's own stages.
        projected.pop("pipeline_stages", None)
    return projected
