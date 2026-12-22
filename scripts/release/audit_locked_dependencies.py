from __future__ import annotations

import json
import subprocess
from datetime import date, datetime, timezone
from typing import Any


class LockedDependencyAuditError(RuntimeError):
    """The frozen dependency set failed the release security policy."""


# socksio 1.0.0 is an archived but vulnerability-free transitive dependency of ddgs via
# httpx[socks]. It remains allowlisted only as an adverse maintenance status; any vulnerability,
# any additional adverse package, any status change, or passing the mandatory review date still
# blocks the release.
_ALLOWED_ADVERSE_STATUSES = {("socksio", "archived"): date(2026, 10, 31)}

# GHSA-rr9w-vmjp-9cg9 (CVE-2026-137940): Pillow's ImageMath integer divide and modulo crash on
# INT32_MIN / -1. It covers every Pillow release through 13.0.0, the newest when it was published
# on 2026-12-22, so no fixed version can be locked. Alysis Code and its locked dependencies never
# call ImageMath, so the crash cannot be reached through them. The waiver names the advisory and
# the exact locked package version; any other advisory, another version or passing the review
# date still blocks the release.
_REVIEWED_VULNERABILITIES = {("GHSA-rr9w-vmjp-9cg9", "pillow", "13.0.0"): date(2027, 1, 31)}


def validate_audit_report(
    payload: object,
    *,
    today: date | None = None,
) -> tuple[tuple[str, str], ...]:
    if not isinstance(payload, dict):
        raise LockedDependencyAuditError("uv audit did not return a JSON object.")
    vulnerabilities = payload.get("vulnerabilities")
    adverse_statuses = payload.get("adverse_statuses")
    summary = payload.get("summary")
    if (
        not isinstance(vulnerabilities, list)
        or not isinstance(adverse_statuses, list)
        or not isinstance(summary, dict)
    ):
        raise LockedDependencyAuditError("uv audit JSON schema is unsupported.")
    if summary.get("vulnerabilities") != len(vulnerabilities):
        raise LockedDependencyAuditError("uv audit vulnerability summary is inconsistent.")
    review_date = today or datetime.now(timezone.utc).date()
    waived: set[tuple[str, str]] = set()
    unreviewed: list[str] = []
    expired_waivers: list[tuple[str, str, str]] = []
    for item in vulnerabilities:
        identity = _vulnerability_identity(item)
        expiry = _REVIEWED_VULNERABILITIES.get(identity) if identity else None
        if identity is None or expiry is None:
            label = item.get("display_id") or item.get("id") if isinstance(item, dict) else None
            unreviewed.append(str(label or "unknown"))
        elif review_date > expiry:
            expired_waivers.append((identity[1], identity[0], expiry.isoformat()))
        else:
            waived.add((identity[1], identity[0]))
    if unreviewed:
        raise LockedDependencyAuditError(
            f"Frozen dependencies contain known vulnerabilities: {sorted(unreviewed)}"
        )
    if expired_waivers:
        raise LockedDependencyAuditError(
            f"Frozen dependency vulnerability waivers require re-review: {sorted(expired_waivers)}"
        )
    if len(waived) != len(vulnerabilities):
        raise LockedDependencyAuditError("uv audit returned duplicate vulnerabilities.")

    observed: set[tuple[str, str]] = set()
    for item in adverse_statuses:
        if not isinstance(item, dict):
            raise LockedDependencyAuditError("uv audit adverse status is malformed.")
        name = item.get("name")
        status = item.get("status")
        if not isinstance(name, str) or not isinstance(status, str):
            raise LockedDependencyAuditError("uv audit adverse status identity is malformed.")
        observed.add((name, status))
    if len(observed) != len(adverse_statuses):
        raise LockedDependencyAuditError("uv audit returned duplicate adverse statuses.")
    unexpected = observed - _ALLOWED_ADVERSE_STATUSES.keys()
    if unexpected:
        raise LockedDependencyAuditError(
            f"Frozen dependencies contain unapproved adverse statuses: {sorted(unexpected)}"
        )
    if summary.get("adverse_statuses") != len(observed):
        raise LockedDependencyAuditError("uv audit adverse-status summary is inconsistent.")
    expired = sorted(
        (name, status, expiry.isoformat())
        for (name, status), expiry in _ALLOWED_ADVERSE_STATUSES.items()
        if (name, status) in observed and review_date > expiry
    )
    if expired:
        raise LockedDependencyAuditError(
            f"Frozen dependency adverse-status waivers require re-review: {expired}"
        )
    return tuple(sorted(observed | waived))


def _vulnerability_identity(item: object) -> tuple[str, str, str] | None:
    """The advisory id and the exact package version one uv audit finding names."""
    if not isinstance(item, dict):
        return None
    dependency = item.get("dependency")
    if not isinstance(dependency, dict):
        return None
    advisory, name, version = item.get("id"), dependency.get("name"), dependency.get("version")
    if not all(isinstance(value, str) and value for value in (advisory, name, version)):
        return None
    return advisory, name, version


def audit_locked_dependencies() -> tuple[tuple[str, str], ...]:
    completed = subprocess.run(
        [
            "uv",
            "audit",
            "--locked",
            "--output-format",
            "json",
            "--preview-features",
            "audit-command",
            "--preview-features",
            "json-output",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode not in {0, 1}:
        raise LockedDependencyAuditError(
            f"uv audit failed before producing a report (exit {completed.returncode})."
        )
    try:
        payload: Any = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise LockedDependencyAuditError("uv audit did not produce valid JSON.") from exc
    return validate_audit_report(payload)


def main() -> int:
    allowlisted = audit_locked_dependencies()
    if allowlisted:
        print(
            "Dependency audit passed with the reviewed allowlist: "
            + ", ".join(f"{name} ({status})" for name, status in allowlisted)
        )
    else:
        print("Dependency audit passed with no vulnerabilities or adverse statuses.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
