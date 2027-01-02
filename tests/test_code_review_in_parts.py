"""A long change is reviewed in parts, each short enough for the model that reads it."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from alysis_code.code_review import (
    ChatReviewerClient,
    CodeReviewEngine,
    ReviewLimits,
    ReviewRequest,
)
from alysis_code.code_review_parts import byte_size, halves, parts
from alysis_code.llm.types import LLMError, LLMResponse, ToolCall, UsageContract

TOO_LONG = [
    'LLM error 400: {"error":{"message":"On this plan this model accepts up to 100,000 input '
    'tokens.","type":"context_length_exceeded","code":"context_length_exceeded"}}',
    "prompt is too long: 212000 tokens > 200000 maximum",
]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "read.txt").write_text(("λέξη " * 40 + "\n") * 100, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "start")
    for name in "abcd":
        (root / f"{name}.py").write_text(f"{name} = 'τιμή'\n" * 200, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "more")
    return root


class Reader:
    """Reports one problem in each file whose diff it was given, if the request fits."""

    base_url = "https://example.test"
    model = "a-model"
    supports_tool_calling = True
    supports_forced_tool_choice = False
    usage_contract = UsageContract()

    def __init__(self, *, most: int = 10**9, refusal: str = TOO_LONG[0], reads: bool = False):
        self.most, self.refusal, self.reads = most, refusal, reads
        self.refused = 0
        self.sent: list[list[dict[str, Any]]] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        messages = kwargs["messages"]
        if sum(len(str(m["content"]).encode()) for m in messages) > self.most:
            self.refused += 1
            raise LLMError(self.refusal)
        self.sent.append([dict(m) for m in messages])
        said = str(messages[-1]["content"])
        if self.reads and messages[-1]["role"] == "user" and "read the code that the patch" in said:
            return LLMResponse(
                "", [ToolCall(id="c", name="read_file", arguments={"path": "read.txt"})], {}
            )
        if "Now decide each finding" in said:
            count = len(re.findall(r'"number": \d+', str(messages)))
            outcomes = [
                {"number": n, "outcome": "holds", "reason": "r"} for n in range(1, count + 1)
            ]
            return LLMResponse(json.dumps({"overview": "Checked.", "checks": outcomes}), [], {})
        if "Now report the problems" in said:
            files = dict.fromkeys(re.findall(r"### commit: (\S+)", str(messages[1]["content"])))
            findings = [_finding(path) for path in files]
            answer = {"verdict": "request_changes", "overview": "Σύνοψη.", "findings": findings}
            return LLMResponse(json.dumps(answer), [], {})
        return LLMResponse("Noted.", [], {})


def _finding(path: str) -> dict[str, Any]:
    return {
        "severity": "low",
        "title": f"Problem in {path}",
        "explanation": "It fails.",
        "path": path,
        "line_start": 1,
        "line_end": 1,
        "evidence": "e",
        "suggested_fix": "f",
        "confidence": "high",
    }


def _review(repo: Path, model: Reader, **limits: int):
    engine = CodeReviewEngine(repo, ChatReviewerClient(model), limits=ReviewLimits(**limits))
    return engine.review(ReviewRequest.commit("HEAD"))


def _patches(model: Reader) -> list[str]:
    return list(dict.fromkeys(str(messages[1]["content"]) for messages in model.sent))


def test_a_long_change_is_reviewed_in_parts(repo: Path) -> None:
    model = Reader()
    result = _review(repo, model, max_part_bytes=8_000)

    assert [f.path for f in result.findings] == ["a.py", "b.py", "c.py", "d.py"]
    assert result.summary.verdict == "request_changes"
    assert result.summary.reviewed_file_count == 4
    assert not result.summary.warnings
    patches = _patches(model)
    assert len(patches) == 2
    assert "### commit: a.py" in patches[0] and "### commit: c.py" not in patches[0]
    # Each part says which files the others hold, so that the model can read them.
    assert '["c.py", "d.py"]' in patches[0]
    assert '["a.py", "b.py"]' in patches[1]
    # A later part hears what is reported already, so that nobody reads the same problem twice.
    asked = [
        str(messages[-1]["content"])
        for messages in model.sent
        if "Now report the problems" in str(messages[-1]["content"])
    ]
    assert "Problem in a.py" not in asked[0]
    assert "Problem in a.py" in asked[1] and "Problem in b.py" in asked[1]


def test_a_short_change_stays_whole(repo: Path) -> None:
    model = Reader()
    _review(repo, model)
    assert len(_patches(model)) == 1
    assert "one part of it" not in _patches(model)[0]


@pytest.mark.parametrize("refusal", TOO_LONG)
def test_a_part_the_model_refuses_as_too_long_is_divided(repo: Path, refusal: str) -> None:
    # Room for the instructions and about half of the change.
    model = Reader(most=15_000, refusal=refusal)
    result = _review(repo, model)

    assert {f.path for f in result.findings} == {"a.py", "b.py", "c.py", "d.py"}
    assert not result.summary.truncated
    # What was learned from the first refusals holds for the parts after them.
    assert 1 <= model.refused <= 2


def test_a_model_that_refuses_everything_ends_the_review(repo: Path) -> None:
    with pytest.raises(LLMError, match="accepts up to"):
        _review(repo, Reader(most=10))


def test_what_was_read_makes_room_when_the_conversation_gets_too_long(repo: Path) -> None:
    fits = Reader(reads=True)
    _review(repo, fits)
    read = next(m for m in fits.sent[1] if m["role"] == "tool")
    assert "λέξη" in read["content"]

    model = Reader(most=30_000, reads=True)
    result = _review(repo, model)

    # The change stays whole, and only what was looked up is dropped.
    assert len(result.findings) == 4
    assert len(_patches(model)) == 1
    assert (
        "read as much as fits" in next(m for m in model.sent[1] if m["role"] == "tool")["content"]
    )
    assert not result.summary.warnings


def test_parts_that_were_reviewed_stay_when_a_later_one_fails(repo: Path) -> None:
    class Breaks(Reader):
        def chat(self, **kwargs: Any) -> LLMResponse:
            if "### commit: c.py" in str(kwargs["messages"][1]["content"]):
                raise LLMError("LLM error 500: overloaded")
            return super().chat(**kwargs)

    result = _review(repo, Breaks(), max_part_bytes=8_000)

    assert [f.path for f in result.findings] == ["a.py", "b.py"]
    assert result.summary.truncated
    assert "part_of_the_change_not_reviewed" in result.summary.warnings
    assert result.diff.included_files == ("a.py", "b.py")
    assert {o.path: o.reason for o in result.diff.omitted_files} == {
        "c.py": "review_failed",
        "d.py": "review_failed",
    }


def test_both_halves_of_a_file_keep_their_line_numbers() -> None:
    header = "### commit: a.py\ndiff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
    old = [f" line {n}" for n in range(10, 40)]
    lines = [f"@@ -10,30 +20,60 @@ def f():\n{chr(10).join(old)}"]
    lines += [f"+νέα {n}" for n in range(50, 80)]
    first, second = halves([("a.py", header + "\n".join(lines))])

    assert second[0][1].startswith(header + "@@ -")
    start = re.search(r"@@ -(\d+) \+(\d+) @@\n(.*)", second[0][1])
    assert start is not None
    shown = start[3]
    if shown.startswith(" line "):
        assert int(start[1]) == int(shown.split()[1])
        assert int(start[2]) == int(start[1]) + 10
    else:
        assert int(start[1]) == 40
        assert int(start[2]) == int(shown.split()[1])
    rest = second[0][1].split("@@\n", 1)[1]
    assert first[0][1] + "\n" + rest == header + "\n".join(lines)


def test_parts_keep_order_and_size() -> None:
    whole = [(f"{n}.txt", "é" * n) for n in range(1, 60)]
    divided = parts(whole, 500)
    assert [segment for part in divided for segment in part] == whole
    assert all(byte_size(part) <= 500 for part in divided)
