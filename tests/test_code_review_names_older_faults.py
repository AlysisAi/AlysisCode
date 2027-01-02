"""A review names a serious fault that was there before, in code that the change moves or rewrites."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from alysis_code.code_review import (
    ChatReviewerClient,
    CodeReviewEngine,
    CodeReviewResult,
    ReviewRequest,
)
from alysis_code.llm.types import LLMResponse, UsageContract

NOTE = "This was there before the change."


class Reviewer:
    """Reports ``found`` as (title, severity, older), and weighs it as in ``weighed``."""

    base_url = "https://example.test"
    model = "test-model"
    supports_forced_tool_choice = False
    usage_contract = UsageContract()

    def __init__(
        self,
        found: list[tuple[str, str, object]],
        weighed: dict[str, dict[str, Any]] | None = None,
        verdict: str = "request_changes",
        tools: bool = True,
    ) -> None:
        self.found, self.weighed, self.verdict = found, weighed or {}, verdict
        self.supports_tool_calling = tools

    def chat(self, **kwargs: Any) -> LLMResponse:
        said = str(kwargs["messages"][-1]["content"])
        answer: dict[str, Any]
        if "Now decide each finding" in said:
            checks = [
                {"number": number, "reason": "Read.", "outcome": "holds"}
                | self.weighed.get(title, {})
                for number, (title, _, _) in enumerate(self.found, start=1)
            ]
            answer = {"overview": "Checked.", "checks": checks}
        elif "Now report the problems" in said or not self.supports_tool_calling:
            findings = [
                {
                    "severity": severity,
                    "title": title,
                    "explanation": "Η τιμή χάνεται.",
                    "path": "ταμείο.py",
                    "line_start": 1,
                    "line_end": 1,
                    "evidence": "The moved line.",
                    "suggested_fix": "Keep it.",
                    "confidence": "high",
                }
                | ({} if older is None else {"older": older})
                for title, severity, older in self.found
            ]
            answer = {"verdict": self.verdict, "overview": "Reported.", "findings": findings}
        else:
            return LLMResponse("Noted.", [], {})
        return LLMResponse(json.dumps(answer), [], {})


def _review(tmp_path: Path, reviewer: Reviewer) -> CodeReviewResult:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "ταμείο.py").write_text("total = 1\n", encoding="utf-8")
    engine = CodeReviewEngine(tmp_path, ChatReviewerClient(reviewer))  # type: ignore[arg-type]
    return engine.review(ReviewRequest.working_tree())


@pytest.mark.parametrize("tools", [True, False])
@pytest.mark.parametrize("verdict", ["request_changes", "comment", "approve"])
def test_a_serious_older_fault_is_named_and_asks_for_nothing(
    tmp_path: Path, tools: bool, verdict: str
) -> None:
    result = _review(tmp_path, Reviewer([("Old", "critical", True)], None, verdict, tools))
    (finding,) = result.findings
    assert finding.older and finding.to_dict()["older"] is True
    assert finding.explanation == f"{NOTE}\n\nΗ τιμή χάνεται."
    assert result.summary.verdict == "comment"


@pytest.mark.parametrize("tools", [True, False])
def test_a_small_older_fault_is_left_out(tmp_path: Path, tools: bool) -> None:
    found = [("Old", "medium", True), ("New", "medium", False)]
    result = _review(tmp_path, Reviewer(found, tools=tools))
    assert [finding.title for finding in result.findings] == ["New"]
    assert result.summary.finding_counts["medium"] == 1
    assert result.summary.verdict == "request_changes"


def test_the_new_faults_come_before_the_older_ones_of_their_weight(tmp_path: Path) -> None:
    found = [("Old", "high", True), ("Small", "low", False), ("New", "high", False)]
    result = _review(tmp_path, Reviewer(found))
    assert [finding.title for finding in result.findings] == ["New", "Old", "Small"]
    assert [NOTE in finding.explanation for finding in result.findings] == [False, True, False]
    assert result.summary.verdict == "request_changes"


def test_the_check_decides_whether_a_fault_is_older(tmp_path: Path) -> None:
    found = [("Was new", "high", False), ("Was old", "high", True), ("Shrunk", "high", True)]
    weighed = {
        "Was new": {"older": True},
        "Was old": {"older": False},
        "Shrunk": {"severity": "low"},
    }
    result = _review(tmp_path, Reviewer(found, weighed))
    assert [(finding.title, finding.older) for finding in result.findings] == [
        ("Was old", False),
        ("Was new", True),
    ]


@pytest.mark.parametrize("older", [None, "yes"])
def test_a_fault_counts_as_new_unless_it_is_said_to_be_older(tmp_path: Path, older: object) -> None:
    result = _review(tmp_path, Reviewer([("x", "medium", older)], {"x": {"older": older}}))
    (finding,) = result.findings
    assert not finding.older and result.summary.verdict == "request_changes"
