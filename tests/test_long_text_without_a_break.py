"""A long text without a space or with thousands of empty lines is read in no time."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from alysis_code.agent.acceptance_contract import _RESOURCE_LOCATOR_RE, build_acceptance_contract
from alysis_code.agent.prompt_context import extract_user_visible_instruction
from alysis_code.agent.sensitive_output import requested_result_summary_text
from alysis_code.verification_failure_summary import summarize_verification_failure
from alysis_code.verify_gate import _NODE_ZERO_TESTS_RE

LONG = 60_000


def _quick(read, text):
    started = time.monotonic()
    result = read(text)
    # Reading again from every character takes minutes at this length.
    assert time.monotonic() - started < 10
    return result


@pytest.mark.parametrize("piece", ["ก", "漢", "a(", "a.b", "http://a.bc/d?", "\n"])
def test_a_persons_message(tmp_path, piece: str) -> None:
    text = (piece * LONG)[:LONG]
    _quick(lambda value: build_acceptance_contract(root=tmp_path, instruction=value), text)
    _quick(extract_user_visible_instruction, text)


@pytest.mark.parametrize("piece", ["x", ".", "_", "a.b", "a/", "-", "é."])
def test_a_failed_checks_output(tmp_path, piece: str) -> None:
    def read(text):
        return summarize_verification_failure(
            root=tmp_path, command="npm test", effective_command="npm test", output=text
        )

    summary = _quick(read, (piece * LONG)[:LONG] + "\n    at run (src/größe/app.test.ts:12:7)\n")
    assert summary is not None


def test_thousands_of_empty_lines() -> None:
    text = "Fertig." + "\n" * LONG
    _quick(lambda value: requested_result_summary_text(SimpleNamespace(content=value), ()), text)
    assert _quick(_NODE_ZERO_TESTS_RE.search, "\n" * LONG + "  # tests 0\n")


def test_addresses_are_still_told_from_paths() -> None:
    text = "Κλωνοποίησε git@example.org:ομάδα/έργο.git και https://example.org/a.py, μετά το b.py"
    found = [match.group() for match in _RESOURCE_LOCATOR_RE.finditer(text)]
    assert found == ["git@example.org:ομάδα/έργο.git", "https://example.org/a.py,"]


@pytest.mark.parametrize("before", ["", "  ", "Hier:\n", "```json\n", "```\n\n  "])
def test_raw_app_data_in_an_answer_is_still_hidden(before: str) -> None:
    answer = requested_result_summary_text(SimpleNamespace(content=before + '{"a": 1}'), ())
    assert answer is not None and answer.startswith("App details are private")
