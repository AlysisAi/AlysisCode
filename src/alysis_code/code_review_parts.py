"""Divide a long change into parts that are reviewed one after the other.

A model overlooks more the longer the text is, and each model has its own limit for it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

# A path and its diff, which starts with a line that names the file.
Segment = tuple[str, str]

_HUNK = re.compile(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def byte_size(segments: Sequence[Segment]) -> int:
    """The bytes of the segments with a blank line between them."""
    return sum(_bytes(text) for _, text in segments) + 2 * max(0, len(segments) - 1)


def parts(segments: Sequence[Segment], most: int) -> list[list[Segment]]:
    """The segments in their order, in as few parts of at most ``most`` bytes, evenly filled."""
    short = [piece for segment in segments for piece in _short(segment, most)]
    fewest = _fill(short, most)
    even = byte_size(short) // max(1, len(fewest))
    for limit in range(even, most, max(1, most // 20)):
        filled = _fill(short, limit)
        if len(filled) <= len(fewest):
            return filled
    return fewest


def _short(segment: Segment, most: int) -> list[Segment]:
    divided = halves([segment]) if byte_size([segment]) > most else []
    if len(divided) < 2:
        return [segment]
    return [piece for half in divided for piece in _short(half[0], most)]


def _fill(segments: Sequence[Segment], limit: int) -> list[list[Segment]]:
    filled: list[list[Segment]] = []
    room = 0
    for segment in segments:
        needed = byte_size([segment])
        if filled and needed + 2 <= room:
            filled[-1].append(segment)
            room -= needed + 2
        else:
            filled.append([segment])
            room = limit - needed
    return filled


def halves(segments: Sequence[Segment]) -> list[list[Segment]]:
    """Two parts of about the same size; one if there is nothing left to divide."""
    if len(segments) == 1:
        path, text = segments[0]
        return [[(path, half)] for half in _halve(text)]
    middle, before, best = byte_size(segments) / 2, 0, (float("inf"), 1)
    for index, (_, text) in enumerate(segments[:-1], start=1):
        before += _bytes(text) + 2
        best = min(best, (abs(middle - before), index))
    return [list(segments[: best[1]]), list(segments[best[1] :])]


def _halve(diff: str) -> list[str]:
    """Divide the diff of one file between two lines; the second half keeps its line numbers."""
    lines = diff.split("\n")
    first = next((n for n, line in enumerate(lines) if _HUNK.match(line)), None)
    if first is None:
        return [diff]
    middle, before, old, new = _bytes(diff) / 2, 0, 0, 0
    for number, line in enumerate(lines):
        if number > first + 1 and before >= middle:
            head = [] if _HUNK.match(line) else [f"@@ -{old} +{new} @@"]
            return [
                "\n".join(lines[:number]),
                "\n".join([*lines[:first], *head, *lines[number:]]),
            ]
        before += _bytes(line) + 1
        if hunk := _HUNK.match(line):
            old, new = int(hunk[1]), int(hunk[2])
        elif number > first:
            old += line[:1] in ("-", " ", "")
            new += line[:1] in ("+", " ", "")
    return [diff]


def _bytes(text: str) -> int:
    return len(text.encode("utf-8", errors="replace"))
