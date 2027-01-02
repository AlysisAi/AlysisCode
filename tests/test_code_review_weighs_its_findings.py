"""A review weighs each finding again when it checks it, and puts the serious ones first."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from alysis_code.code_review import (
    ChatReviewerClient,
    CodeReviewEngine,
    CodeReviewResult,
    ReviewLimits,
    ReviewRequest,
)
from alysis_code.llm.types import LLMResponse, UsageContract
from alysis_code.review_service import ReviewController

FILES = ("price.py", "shop/καλάθι.py")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name in FILES:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("total = 1\n" * 40, encoding="utf-8")
    return tmp_path


class Reviewer:
    """Reports ``found`` (title and severity, by file), and weighs them as in ``weighed``."""

    base_url = "https://example.test"
    model = "test-model"
    supports_tool_calling = True
    supports_forced_tool_choice = False
    usage_contract = UsageContract()

    def __init__(
        self,
        found: dict[str, list[tuple[str, str]]],
        weighed: dict[str, tuple[str, str | None]],
        verdict: str = "request_changes",
        corrected: dict[str, Any] | None = None,
        confidence: str = "high",
    ) -> None:
        self.found, self.weighed, self.verdict = found, weighed, verdict
        self.corrected = corrected or {}
        self.confidence = confidence
        self.asked: list[str] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        messages = kwargs["messages"]
        said = str(messages[-1]["content"])
        self.asked.append(said)
        here = [
            (path, title, severity)
            for path in self.found
            if f"+++ b/{path}" in str(messages[1]["content"])
            for title, severity in self.found[path]
        ]
        answer: dict[str, Any]
        if "Now report the problems" in said:
            answer = {"verdict": self.verdict, "overview": "First look.", "findings": []}
            for path, title, severity in here:
                answer["findings"].append(
                    {
                        "severity": severity,
                        "title": title,
                        "explanation": "Αποτυγχάνει όταν λείπει η τιμή.",
                        "path": path,
                        "line_start": 1,
                        "line_end": 1,
                        "evidence": "The added line.",
                        "suggested_fix": "Give it a default.",
                        "confidence": self.confidence,
                    }
                )
        elif "Now decide each finding" in said:
            answer = {"overview": "Checked.", "checks": []}
            for number, (_, title, _) in enumerate(here, start=1):
                outcome, severity = self.weighed[title]
                check = {"number": number, "reason": "Read.", "outcome": outcome}
                check |= {"severity": severity} if severity else {}
                answer["checks"].append(check | self.corrected)
        else:
            return LLMResponse("Noted.", [], {})
        return LLMResponse(json.dumps(answer), [], {})


def _review(repo: Path, reviewer: Reviewer, **limits: int) -> CodeReviewResult:
    engine = CodeReviewEngine(
        repo,
        ChatReviewerClient(reviewer),  # type: ignore[arg-type]
        limits=ReviewLimits(**limits),
    )
    return engine.review(ReviewRequest.working_tree())


def _shown(result: CodeReviewResult) -> list[tuple[str, str]]:
    return [(finding.title, finding.severity) for finding in result.findings]


def test_the_check_decides_how_serious_a_finding_is(repo: Path) -> None:
    reviewer = Reviewer(
        {"price.py": [("Σχόλιο", "high"), ("Crash", "medium"), ("Guess", "critical")]},
        {"Σχόλιο": ("holds", "low"), "Crash": ("holds", "critical"), "Guess": ("wrong", "high")},
    )
    result = _review(repo, reviewer)
    assert _shown(result) == [("Crash", "critical"), ("Σχόλιο", "low")]
    assert result.summary.finding_counts == {"critical": 1, "high": 0, "low": 1, "medium": 0}
    assert result.summary.overview == "Checked."
    assert [finding.title for finding in result.disproved] == ["Guess"]


@pytest.mark.parametrize(
    ("corrected", "shown"),
    [
        (
            {
                "title": "Το κουπόνι αγνοείται",
                "explanation": "The page still opens, but the coupon is ignored.",
                "suggested_fix": "Close the block.",
            },
            (
                "Το κουπόνι αγνοείται",
                "The page still opens, but the coupon is ignored.",
                "Close the block.",
            ),
        ),
        ({"title": None, "explanation": None}, ("Syntax error", "Read.", "Give it a default.")),
        (
            {"explanation": 'It logs password = "hunter2".'},
            ("Syntax error", 'It logs password = "<redacted>".', "Give it a default."),
        ),
    ],
)
def test_a_real_mistake_with_a_wrong_description_is_corrected_not_dropped(
    repo: Path, corrected: dict[str, Any], shown: tuple[str, ...]
) -> None:
    reviewer = Reviewer(
        {"price.py": [("Syntax error", "critical")]},
        {"Syntax error": ("corrected", "medium")},
        corrected=corrected,
    )
    result = _review(repo, reviewer)
    (finding,) = result.findings
    assert (finding.title, finding.explanation, finding.suggested_fix) == shown
    assert (finding.severity, finding.confidence, finding.path) == ("medium", "high", "price.py")
    assert not result.disproved


def test_the_serious_findings_of_all_parts_come_first(repo: Path) -> None:
    reviewer = Reviewer(
        {
            "price.py": [("a", "low"), ("b", "high")],
            "shop/καλάθι.py": [("c", "medium"), ("d", "critical"), ("e", "high")],
        },
        {
            "a": ("holds", "low"),
            "b": ("holds", "high"),
            "c": ("holds", "medium"),
            "d": ("holds", "critical"),
            "e": ("holds", "high"),
        },
    )
    result = _review(repo, reviewer, max_part_bytes=900)
    assert sum("Now report the problems" in said for said in reviewer.asked) == 2
    assert [finding.title for finding in result.findings] == ["d", "b", "e", "c", "a"]


@pytest.mark.parametrize(
    ("reported", "weighed", "before", "after"),
    [
        ("high", "low", "request_changes", "comment"),
        ("high", "medium", "request_changes", "request_changes"),
        ("medium", "high", "approve", "comment"),
        ("low", "low", "approve", "approve"),
    ],
)
def test_the_verdict_fits_what_the_findings_weigh(
    repo: Path, reported: str, weighed: str, before: str, after: str
) -> None:
    reviewer = Reviewer({"price.py": [("x", reported)]}, {"x": ("holds", weighed)}, before)
    assert _review(repo, reviewer).summary.verdict == after


@pytest.mark.parametrize("outcome", ["holds", "corrected"])
def test_a_confirmed_finding_counts_however_unsure_its_reporter_was(
    repo: Path, outcome: str
) -> None:
    reviewer = Reviewer(
        {"price.py": [("x", "high")]}, {"x": (outcome, "critical")}, confidence="low"
    )
    result = _review(repo, reviewer)
    assert [finding.confidence for finding in result.findings] == ["medium"]
    assert result.summary.verdict == "request_changes"


def test_an_unproven_finding_stays_and_says_what_is_open(repo: Path) -> None:
    reviewer = Reviewer(
        {"price.py": [("Unsure", "high"), ("Sure", "high"), ("Small", "low")]},
        {"Unsure": ("unproven", "high"), "Sure": ("holds", "high"), "Small": ("unproven", None)},
    )
    result = _review(repo, reviewer)
    assert _shown(result) == [("Sure", "high"), ("Unsure", "high"), ("Small", "low")]
    assert [finding.confidence for finding in result.findings] == ["high", "low", "low"]
    unsure = result.findings[1].explanation
    assert unsure == "Αποτυγχάνει όταν λείπει η τιμή.\n\nNot confirmed: Read."
    assert result.summary.verdict == "request_changes" and not result.disproved


def test_nobody_has_to_change_code_for_an_unproven_finding(repo: Path) -> None:
    reviewer = Reviewer({"price.py": [("x", "critical")]}, {"x": ("unproven", "critical")})
    assert _review(repo, reviewer).summary.verdict == "comment"


@pytest.mark.parametrize("severity", [None, "urgent"])
def test_a_check_without_a_usable_severity_leaves_the_reported_one(
    repo: Path, severity: str | None
) -> None:
    reviewer = Reviewer(
        {"price.py": [("x", "high"), ("y", "low")]},
        {"x": ("holds", severity), "y": ("wrong", severity)},
    )
    result = _review(repo, reviewer)
    assert _shown(result) == [("x", "high")]
    assert "findings_not_checked" not in result.summary.warnings


@pytest.mark.parametrize("tools", [True, False])
def test_every_way_to_report_says_what_the_severities_mean(repo: Path, tools: bool) -> None:
    system: list[str] = []

    class Watched(Reviewer):
        def chat(self, **kwargs: Any) -> LLMResponse:
            system.append(str(kwargs["messages"][0]["content"]))
            if not tools:
                return LLMResponse('{"verdict":"approve","overview":"x","findings":[]}', [], {})
            return super().chat(**kwargs)

    reviewer = Watched({"price.py": [("x", "high")]}, {"x": ("holds", "high")})
    reviewer.supports_tool_calling = tools
    _review(repo, reviewer)
    rule = "the program does nothing wrong"
    if not tools:
        assert rule in system[0]
        return
    asked = [said for said in reviewer.asked if rule in said]
    assert ["Now report" in said for said in asked] == [True, False]


def test_the_result_says_how_many_findings_are_minor(repo: Path) -> None:
    reviewer = Reviewer(
        {"price.py": [("x", "high"), ("y", "medium")]},
        {"x": ("holds", "high"), "y": ("holds", "low")},
    )

    async def status() -> str:
        engine = CodeReviewEngine(repo, ChatReviewerClient(reviewer))  # type: ignore[arg-type]
        controller = ReviewController(lambda token: engine, on_change=lambda: None)
        await controller.start(ReviewRequest.working_tree())
        return controller.status

    assert asyncio.run(status()) == "Review complete: 2 findings (1 minor). Checked."
