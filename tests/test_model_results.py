"""What the model reads of a listing, a search and a file; the full results stay with the host."""

import json
from pathlib import Path

import pytest

from alysis_code.agent.model_results import result_for_model
from alysis_code.tools.fs import fs_list, fs_read
from alysis_code.tools.search import search_rg


def test_a_search_shows_its_matches_and_what_was_cut(tmp_path: Path) -> None:
    (tmp_path / "πρακτικά.txt").write_text("α\nΗ αίθουσα κοστίζει 48.000\nβ\n", encoding="utf-8")
    result = search_rg(root=tmp_path, pattern="αίθουσα")
    shown = result_for_model("search_rg", result, {"pattern": "αίθουσα"})
    assert shown == {"matches": result["matches"], "truncated": False}

    cut = {**result, "truncated": True, "per_file_truncated": True}
    shown = result_for_model("search_rg", cut, {})
    assert shown["returned_matches"] == 1
    assert shown["truncated"] is shown["per_file_truncated"] is True


def test_a_search_without_matches_says_how_it_was_done(tmp_path: Path) -> None:
    (tmp_path / "メモ.txt").write_text("会議\n", encoding="utf-8")
    result = search_rg(root=tmp_path, pattern="予算")
    shown = result_for_model("search_rg", result, {})
    assert shown["matches"] == []
    assert {"pattern", "literal", "case_sensitive", "include_hidden"} <= shown.keys()
    assert "backend" not in shown


@pytest.mark.parametrize("key", ["timed_out", "error", "something_new"])
def test_what_is_unknown_here_stays(key: str) -> None:
    result = {"matches": [{"path": "ñ.txt"}], "truncated": False, key: "x"}
    for tool in ("search_rg", "fs_read", "fs_list", "own_tool"):
        assert result_for_model(tool, result, {})[key] == "x"
    assert result_for_model("search_rg", {"error": "geht nicht"}, {}) == {"error": "geht nicht"}


def test_a_file_is_read_without_the_hosts_receipt(tmp_path: Path) -> None:
    (tmp_path / "größe.csv").write_text("Köln;1\n" * 50, encoding="utf-8")
    whole = {**fs_read(root=tmp_path, path="größe.csv"), "read_receipt_id": "8d46a1"}
    shown = result_for_model("fs_read", whole, {})
    assert shown["content"] == whole["content"]
    assert not {"read_receipt_id", "bytes_read", "max_bytes"} & shown.keys()
    part = fs_read(root=tmp_path, path="größe.csv", max_bytes=100)
    assert part["truncated"] is True
    assert result_for_model("fs_read", part, {}) == part


def test_the_files_of_a_long_listing_come_after_its_notes(tmp_path: Path) -> None:
    (tmp_path / "build").mkdir()
    for name in ("σχέδιο.txt", *(f"build/{number}.txt" for number in range(21))):
        (tmp_path / name).write_text("x", encoding="utf-8")
    text = json.dumps(result_for_model("fs_list", fs_list(root=tmp_path), {}))
    assert 0 < text.index("folders_not_opened") < text.index("entries")


def _checked(command: str, **changes) -> dict:
    row = {
        "command": command,
        "exit_code": 0,
        "ok": True,
        "output_preview": "3 passed",
        "output_chars": 8,
        "output_truncated": False,
        "fallback_used": False,
        "verification_evidence_allowed": True,
        "verification_evidence_category": "REPO_NATIVE",
        "verification_evidence_reason": "repo_native_command",
        "verification_evidence_covered_commands": [],
    }
    return {**row, **changes}


def _record(row: dict) -> dict:
    return {
        "normalized_command": row["command"],
        "evidence_verdict": "pass" if row["ok"] else "fail",
        "evidence_category": row["verification_evidence_category"],
        "reason": row["verification_evidence_reason"],
        "allowed_to_satisfy_contract": row["verification_evidence_allowed"],
        "covered_verification_commands": row["verification_evidence_covered_commands"],
        "supplemental_only": False,
    }


def _verified(rows: list[dict], **changes) -> dict:
    return {
        "command_results": rows,
        "all_passed": all(row["ok"] for row in rows),
        "failed_commands": [row["command"] for row in rows if not row["ok"]],
        "fallback_details": [],
        "artifact_locator": "session_artifacts/verify/1.txt",
        "artifact_saved": True,
        "full_output": "read it with session_artifact_read",
        "verification_evidence_allowed": True,
        "verification_evidence_category": "REPO_NATIVE",
        "verification_evidence_reason": "repo_native_command",
        "verification_evidence_records": [_record(row) for row in rows],
        **changes,
    }


def test_a_check_says_each_thing_once() -> None:
    result = _verified([_checked("pytest tests/test_καλάθι.py")])
    assert result_for_model("verify_run", result, {}) == {
        "command_results": [
            {
                "command": "pytest tests/test_καλάθι.py",
                "exit_code": 0,
                "ok": True,
                "output_preview": "3 passed",
            }
        ],
        "all_passed": True,
        "artifact_locator": "session_artifacts/verify/1.txt",
        "verification_evidence_allowed": True,
        "verification_evidence_category": "REPO_NATIVE",
        "verification_evidence_reason": "repo_native_command",
    }


def test_a_check_with_another_verdict_keeps_it() -> None:
    failed = _checked(
        "rake prüfung",
        exit_code=1,
        ok=False,
        output_truncated=True,
        output_chars=9000,
        verification_evidence_allowed=False,
        verification_evidence_reason="failed",
    )
    result = _verified([_checked("pytest"), failed])
    shown = result_for_model("verify_run", result, {})
    assert shown["failed_commands"] == ["rake prüfung"]
    assert shown["full_output"]
    [passed, other] = shown["command_results"]
    assert "verification_evidence_reason" not in passed
    assert other["verification_evidence_reason"] == "failed"
    assert other["verification_evidence_allowed"] is False
    assert other["output_chars"] == 9000


@pytest.mark.parametrize(
    "difference",
    [
        {"reason": "another"},
        {"covered_verification_commands": ["make test"]},
        {"supplemental_only": True},
        {"working_directory": "υποέργο"},
        {"normalized_command": "other"},
    ],
)
def test_a_record_that_says_more_than_its_command_stays(difference: dict) -> None:
    row = _checked("pytest")
    record = {**_record(row), **difference}
    shown = result_for_model(
        "verify_run", _verified([row], verification_evidence_records=[record]), {}
    )
    assert shown["verification_evidence_records"] == [record]
