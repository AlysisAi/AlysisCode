from __future__ import annotations

from datetime import date

import pytest

from scripts.release.audit_locked_dependencies import (
    LockedDependencyAuditError,
    validate_audit_report,
)


def _report(*, vulnerabilities: list[object], adverse: list[object]) -> dict[str, object]:
    return {
        "schema": {"version": "preview"},
        "summary": {
            "audited_packages": 10,
            "vulnerabilities": len(vulnerabilities),
            "adverse_statuses": len(adverse),
        },
        "vulnerabilities": vulnerabilities,
        "adverse_statuses": adverse,
    }


def test_allows_only_reviewed_socksio_archival_status() -> None:
    report = _report(
        vulnerabilities=[],
        adverse=[{"name": "socksio", "status": "archived", "reason": None}],
    )

    assert validate_audit_report(report, today=date(2026, 10, 31)) == (("socksio", "archived"),)


def test_rejects_expired_socksio_archival_waiver() -> None:
    report = _report(
        vulnerabilities=[],
        adverse=[{"name": "socksio", "status": "archived", "reason": None}],
    )

    with pytest.raises(LockedDependencyAuditError, match="re-review"):
        validate_audit_report(report, today=date(2026, 11, 1))


@pytest.mark.parametrize(
    "report",
    [
        _report(vulnerabilities=[{"id": "CVE-TEST", "display_id": "CVE-TEST"}], adverse=[]),
        _report(vulnerabilities=[], adverse=[{"name": "other", "status": "archived"}]),
        _report(vulnerabilities=[], adverse=[{"name": "socksio", "status": "deprecated"}]),
        {"summary": {}, "vulnerabilities": [], "adverse_statuses": "invalid"},
    ],
)
def test_rejects_vulnerabilities_unapproved_statuses_and_schema_drift(
    report: dict[str, object],
) -> None:
    with pytest.raises(LockedDependencyAuditError):
        validate_audit_report(report)


def test_rejects_inconsistent_summary() -> None:
    report = _report(vulnerabilities=[], adverse=[])
    summary = report["summary"]
    assert isinstance(summary, dict)
    summary["adverse_statuses"] = 1

    with pytest.raises(LockedDependencyAuditError, match="inconsistent"):
        validate_audit_report(report)


def _pillow_finding(
    *, advisory: str = "GHSA-rr9w-vmjp-9cg9", version: str = "13.0.0"
) -> dict[str, object]:
    return {
        "dependency": {"name": "pillow", "version": version},
        "id": advisory,
        "display_id": advisory,
        "aliases": ["CVE-2026-137940"],
    }


def test_allows_only_the_reviewed_pillow_advisory_on_the_locked_version() -> None:
    report = _report(vulnerabilities=[_pillow_finding()], adverse=[])

    assert validate_audit_report(report, today=date(2027, 1, 31)) == (
        ("pillow", "GHSA-rr9w-vmjp-9cg9"),
    )


def test_rejects_the_pillow_waiver_after_its_review_date() -> None:
    report = _report(vulnerabilities=[_pillow_finding()], adverse=[])

    with pytest.raises(LockedDependencyAuditError, match="re-review"):
        validate_audit_report(report, today=date(2027, 2, 1))


@pytest.mark.parametrize(
    "finding",
    [
        _pillow_finding(version="13.0.1"),
        _pillow_finding(advisory="GHSA-0000-0000-0000"),
        {"id": "GHSA-rr9w-vmjp-9cg9", "display_id": "GHSA-rr9w-vmjp-9cg9"},
        {"dependency": {"name": "pillow-simd", "version": "13.0.0"}, "id": "GHSA-rr9w-vmjp-9cg9"},
    ],
)
def test_the_pillow_waiver_covers_no_other_advisory_package_or_version(
    finding: dict[str, object],
) -> None:
    report = _report(vulnerabilities=[finding], adverse=[])

    with pytest.raises(LockedDependencyAuditError, match="known vulnerabilities"):
        validate_audit_report(report, today=date(2027, 1, 1))


def test_a_waived_finding_does_not_hide_another() -> None:
    other = {"dependency": {"name": "urllib3", "version": "2.8.0"}, "id": "GHSA-TEST"}
    report = _report(vulnerabilities=[_pillow_finding(), other], adverse=[])

    with pytest.raises(LockedDependencyAuditError, match="GHSA-TEST"):
        validate_audit_report(report, today=date(2027, 1, 1))


def test_rejects_inconsistent_vulnerability_summary() -> None:
    report = _report(vulnerabilities=[_pillow_finding()], adverse=[])
    summary = report["summary"]
    assert isinstance(summary, dict)
    summary["vulnerabilities"] = 0

    with pytest.raises(LockedDependencyAuditError, match="inconsistent"):
        validate_audit_report(report, today=date(2027, 1, 1))
