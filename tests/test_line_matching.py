"""Comparing the lines of two texts gives the same kind of answer as difflib, only never slowly."""

from __future__ import annotations

import difflib
import json
import random
import time

import pytest

from alysis_code import line_matching
from alysis_code.edit_discipline import changed_line_fraction
from alysis_code.line_matching import LineMatcher, unified_diff


def _made_new(matcher: LineMatcher) -> list[str]:
    lines: list[str] = []
    for tag, i, j, k, m in matcher.get_opcodes():
        lines += matcher.a[i:j] if tag == "equal" else matcher.b[k:m]
    return lines


@pytest.mark.parametrize("most", [1, 20, line_matching._MOST_PAIRS])
def test_the_changes_lead_from_one_text_to_the_other(monkeypatch, most) -> None:
    monkeypatch.setattr(line_matching, "_MOST_PAIRS", most)
    monkeypatch.setattr(line_matching, "_MOST_PAIRS_OF_TEXTS", most)
    chance = random.Random(most)
    for _ in range(800):
        old = chance.choices("αβγδ日本ab", k=chance.randint(0, 40))
        new = list(old)
        for _ in range(chance.randint(0, 8)):
            place = chance.randint(0, len(new))
            new[place : place + chance.randint(0, 3)] = chance.choices("αb語x", k=2)
        assert _made_new(LineMatcher(old, new)) == new


def test_a_diff_reads_like_the_one_of_difflib() -> None:
    old = [f"γραμμή {number}\n" for number in range(60)]
    for new in (
        old,
        [],
        old[:-1],
        ["neu\n", *old],
        [*old[:20], "νέο\n", *old[21:50], *old[52:]],
        [*old[:59], "ohne Ende"],
    ):
        assert unified_diff(old, new, before="a/x", after="b/x") == list(
            difflib.unified_diff(old, new, "a/x", "b/x")
        )
        assert unified_diff([], new, before="a", after="b") == list(
            difflib.unified_diff([], new, "a", "b")
        )


def test_two_moved_halves_of_a_table_are_told_like_difflib_does() -> None:
    chance = random.Random(3)
    rows = [f"Köln;{chance.randint(1, 40)}\n" for _ in range(3_000)]
    old, new = rows, rows[1_500:] + rows[:1_500]
    exact = difflib.SequenceMatcher(None, old, new, autojunk=False)
    assert LineMatcher(old, new).get_opcodes() == exact.get_opcodes()


def _entries(count: int, key: str = "ok") -> str:
    entries = [{"name": f"Müller {n % 700}", "tags": ["a", "β"], key: True} for n in range(count)]
    return json.dumps(entries, indent=1, ensure_ascii=False)


def test_long_files_with_lines_that_come_back_are_compared_at_once() -> None:
    old = _entries(5000)
    rows = [f"{number};Müller\n" for number in range(30_000)]
    third = [row if number % 3 else f"{row};neu\n" for number, row in enumerate(rows)]
    started = time.monotonic()
    assert changed_line_fraction(old, _entries(100)) > 0.95
    assert changed_line_fraction(old, _entries(5000, "aktiv")) == pytest.approx(1 / 8, abs=0.001)
    assert changed_line_fraction(old, old) == 0
    assert changed_line_fraction("".join(rows), "".join(rows[::-1])) > 0.9
    shared = LineMatcher(rows, third).get_matching_blocks()
    assert sum(block.size for block in shared) == 20_000
    # The first of these alone took half a minute before.
    assert time.monotonic() - started < 10
