"""Turn-local observations for the session log. No policy consumes these records."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterable
from pathlib import Path
from time import monotonic
from typing import Any

from ..artifact_checks import SUPPORTED_FORMATS, matches_current_bytes
from ..logging_redaction import redact_log_text
from ..verification_command_analysis import verification_commands_apply_to_paths
from .finish_facts import _parse_problem
from .turn.snapshot import _snapshot_workspace_for_command_mutation_detection

_LOG = logging.getLogger(__name__)
_LIMIT = 50
_BUDGET = 0.9


def _names(values: Iterable[str]) -> list[str]:
    return [redact_log_text(value)[:512] for value in sorted(set(values))[:_LIMIT]]


class FinishEvidence:
    """One instance per root turn. All inputs are host facts.

    The integration supplies one effect per executed command in verify_run,
    and flags untracked mutations using the tool's declared capabilities.
    A missing entry or exhausted snapshot budget leaves ordering unknown.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.entry = self.last_check = None
        self.named = None
        self.projects = set()
        self.people = set()
        self.paths = set()
        self.checks = []
        self.other_commands_count = 0
        self.before = {}
        self.changed = self.uncertain = False
        self.first_change_seen = False
        self.tracking = False
        # A single turn budget bounds repeated check-time probes as well as finish.
        self.spent = 0.0
        self.finish_ms = None

    def _capture(self, *, finish=False):
        started = monotonic()
        try:
            # Reserve half the budget for the final comparison. A caller with
            # a complete post-tool snapshot need not spend any check-time budget.
            available = (_BUDGET if finish else _BUDGET / 2) - self.spent
            if available <= 0:
                raise TimeoutError
            return _snapshot_workspace_for_command_mutation_detection(
                self.root, deadline=started + available
            )
        except (OSError, subprocess.SubprocessError, TimeoutError):
            _LOG.warning("Finish evidence snapshot unavailable")
            return None
        finally:
            duration = monotonic() - started
            self.spent += duration
            if finish:
                self.finish_ms = round(duration * 1000, 2)

    def note_turn_entry(
        self,
        written_request_paths: Iterable[str],
        *,
        active_workdir_relpath: str = ".",
        project_checks: Iterable[str] = (),
        person_checks: Iterable[str] = (),
        tracking: bool = True,
    ) -> None:
        try:
            self.named = list(written_request_paths) if active_workdir_relpath == "." else None
            self.projects.update(project_checks)
            self.people.update(person_checks)
            self.tracking = tracking
            if tracking:
                self.entry = self._capture()
        except Exception:
            self.tracking = False
            _LOG.warning("Finish evidence entry unavailable")

    def note_tool_effect(
        self,
        *,
        tool_name: str,
        command: str = "",
        status: str,
        exit_code: int | None = None,
        real_execution: bool = False,
        tool_call_id: str = "",
        touched_paths: Iterable[str] = (),
        counted_as_check: bool = False,
        post_tool_snapshot: dict[str, str] | None = None,
        mutating_without_paths: bool = False,
        project_checks: Iterable[str] = (),
        person_checks: Iterable[str] = (),
    ) -> None:
        try:
            self.projects.update(project_checks)
            self.people.update(person_checks)
            touched_paths = tuple(touched_paths or ())
            self.paths.update(touched_paths)
            self.changed |= bool(touched_paths)
            self.uncertain |= mutating_without_paths
            self.first_change_seen |= self.changed or self.uncertain
            source = (
                "project"
                if command in self.projects
                else "person"
                if command in self.people
                else "agent"
            )
            if not command or real_execution is not True or type(exit_code) is not int:
                return
            if tool_name != "verify_run" and not (tool_name == "shell_run" and source != "agent"):
                if tool_name == "shell_run":
                    self.other_commands_count += 1
                return
            # Failed real executions are checks even when the gate did not
            # increment its successful/accepted attempt count.
            current = None
            if self.tracking:
                current = (
                    dict(post_tool_snapshot) if post_tool_snapshot is not None else self._capture()
                )
            if self.entry is None or current is None or self.uncertain:
                self.before.setdefault(command, "unknown")
            if (
                not self.first_change_seen
                and not self.changed
                and not self.uncertain
                and current is not None
                and current == self.entry
            ):
                self.before[command] = 0 if exit_code == 0 else "nonzero"
            if current is None or current != self.entry:
                self.first_change_seen = True
            if current is None or self.last_check != current or self.changed or self.uncertain:
                for row in self.checks:
                    row["after_last_change"] = False
            self.last_check = current
            self.changed = False
            self.uncertain = mutating_without_paths
            self.checks.append(
                dict(command=command, source=source, exit_code=exit_code, after_last_change=True)
            )
        except Exception:
            self.tracking = False
            _LOG.warning("Finish evidence tool observation unavailable")

    def _local(self, name):
        path = self.root / name
        if (
            Path(name).is_absolute()
            or ".." in Path(name).parts
            or not path.resolve().is_relative_to(self.root.resolve())
        ):
            raise ValueError
        return path

    def _file_fact(self, name, predicate):
        try:
            return predicate(self._local(name))
        except (ValueError, OSError, RuntimeError):
            return False

    def close(
        self,
        *,
        finish,
        artifact_checks: Iterable[dict[str, Any]] = (),
        created_paths=(),
        touched_paths=(),
        persistent_services=(),
        processes=(),
        child_runs=(),
        process_started_alive=False,
        project_applies=False,
    ):
        try:
            final = self._capture(finish=True) if self.tracking else None
            return self._record(
                final,
                finish,
                artifact_checks,
                set(created_paths),
                set(touched_paths),
                persistent_services,
                processes,
                child_runs,
                process_started_alive,
                project_applies,
            )
        except Exception:
            _LOG.warning("Finish evidence final observation unavailable")
            return {
                "files": {
                    key: {"count": 0, "paths": []} for key in ("changed", "created", "deleted")
                },
                "checks": [],
                "declared_checks_not_run_after_last_change": [],
                "artifact_checks": [],
                "still_running": {"persistent_services": [], "processes": [], "child_runs": []},
                "finish_facts": {"missing_named_paths": None, "unparseable_created_files": []},
                "finish": finish,
                "other_commands_count": self.other_commands_count,
                "evidence": "not_checked",
                "observation_failed": True,
                "changed_after_last_check": "unknown",
                "ignored_paths_seen": False,
                "snapshot_ms": self.finish_ms,
                "snapshot_skipped": True,
            }

    def _record(
        self,
        final,
        finish,
        reports,
        created,
        touched,
        services,
        processes,
        children,
        alive,
        applies,
    ):
        touched.update(self.paths)
        observed_paths = touched | created
        deleted = set()
        if self.entry is not None and final is not None:
            created.update(final.keys() - self.entry.keys())
            deleted.update(self.entry.keys() - final.keys())
            touched.update(k for k in self.entry.keys() & final.keys() if self.entry[k] != final[k])
        modified = touched - created - deleted
        files = {}
        for key, names in (("changed", modified), ("created", created), ("deleted", deleted)):
            files[key] = {"count": len(names), "paths": _names(names)}
        freshness = "unknown" if self.checks else None
        if (
            self.checks
            and final is not None
            and self.entry is not None
            and self.last_check is not None
        ):
            if not self.uncertain and not alive:
                freshness = "yes" if self.changed or final != self.last_check else "no"
        rows = []
        latest = {}
        for check in self.checks:
            command = check["command"]
            after = check["after_last_change"] and freshness == "no"
            if after:
                latest[command] = check
            rows.append(
                {
                    **check,
                    "command": redact_log_text(command)[:512],
                    "after_last_change": after,
                    "before_first_change_exit": self.before.get(command),
                }
            )
        artifacts = []
        artifact_pass = False
        incomplete_artifacts = False
        for report in reports:
            if not isinstance(report, dict):
                incomplete_artifacts = True
                continue
            path = report.get("path")
            digest = report.get("documentSha256")
            items = report.get("items")
            if (
                not isinstance(path, str)
                or not path
                or not isinstance(digest, str)
                or len(digest) != 64
                or any(char not in "0123456789abcdef" for char in digest)
                or not isinstance(items, list)
                or not items
                or not all(
                    isinstance(i, dict)
                    and isinstance(i.get("id"), str)
                    and i.get("status") in ("passed", "failed", "not_checked")
                    for i in items
                )
            ):
                incomplete_artifacts = True
                continue
            matches = matches_current_bytes(self.root, path, digest)
            failed = [i["id"] for i in items if i.get("status") == "failed"]
            artifact_pass |= (
                matches
                and bool(items)
                and not failed
                and any(i.get("status") == "passed" for i in items)
            )
            artifacts.append(
                {
                    "path": _names([report["path"]])[0],
                    "matches_current_bytes": matches,
                    "failed_items": _names(failed),
                }
            )
        changed_paths = created | modified | deleted
        applicable_check = (
            applies
            or verification_commands_apply_to_paths(changed_paths, self.projects)
            or any(
                Path(p).suffix.lower().lstrip(".") in SUPPORTED_FORMATS for p in created | modified
            )
        )
        missing = (
            None
            if self.named is None
            else _names(p for p in self.named if self._file_fact(p, lambda path: not path.exists()))
        )
        complete = (
            self.entry is not None
            and final is not None
            and not self.uncertain
            and not alive
            and freshness not in {"unknown", "yes"}
            and changed_paths <= observed_paths
            and missing == []
            and not incomplete_artifacts
        )
        declared = self.people | self.projects
        if any(r["exit_code"] != 0 for r in latest.values()):
            evidence = "check_failed"
        elif any(c in declared and r["exit_code"] == 0 for c, r in latest.items()):
            evidence = "verified"
        elif artifact_pass or any(
            r["source"] == "agent" and r["exit_code"] == 0 for r in latest.values()
        ):
            evidence = "self_checked"
        elif complete and not applicable_check and not self.people and not artifacts:
            evidence = "nothing_to_check"
        else:
            evidence = "not_checked"
        return {
            "finish": finish,
            "files": files,
            "checks": rows[-_LIMIT:],
            "other_commands_count": self.other_commands_count,
            "declared_checks_not_run_after_last_change": _names(declared - latest.keys()),
            "artifact_checks": artifacts[-_LIMIT:],
            "still_running": {
                "persistent_services": _names(services),
                "processes": _names(processes),
                "child_runs": _names(children),
            },
            "finish_facts": {
                "missing_named_paths": missing,
                "unparseable_created_files": _names(
                    p for p in created if self._file_fact(p, _parse_problem)
                ),
            },
            "changed_after_last_check": freshness,
            "ignored_paths_seen": False,
            "evidence": evidence,
            "snapshot_ms": self.finish_ms,
            "snapshot_skipped": final is None,
        }
