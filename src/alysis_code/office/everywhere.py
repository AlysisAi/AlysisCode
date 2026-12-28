"""Changing the same words wherever a document has them: a name, a price, a year."""

from __future__ import annotations

import re
from collections.abc import Iterable
from itertools import pairwise

from ..unicode_text import ALIKE_CHARACTERS, words_as_stored


def _spelled_with_spaces(char: str) -> bool:
    """A digit, or a letter of an alphabet with capitals. Others, such as Chinese or Thai, write
    words without spaces between them, or add short words to them."""
    return char.isdigit() or char.lower() != char.upper()


def _as_seen(find: str) -> str:
    """A pattern for ``find`` whose plain spaces, quotes and dashes stand for the ones that look
    alike. A special one means itself, and a sign without any word is meant exactly."""
    only_signs = not any(char.isalnum() for char in find)
    return "".join(
        f"[{re.escape(char + ALIKE_CHARACTERS[char])}]"
        if char in ALIKE_CHARACTERS and (char == " " or not only_signs)
        else re.escape(char)
        for char in find
    )


def places_as_seen(text: str, find: str) -> list[int]:
    """Where ``find`` stands: exactly if it does anywhere, or else as a person sees it."""
    exact = [match.start() for match in re.finditer(re.escape(find), text)]
    return exact or [match.start() for match in re.finditer(_as_seen(find), text)]


def whole_matches(text: str, find: str) -> tuple[list[int], int]:
    """Where ``find`` stands as words or figures of its own, and how often it is only a part of a
    longer one: "art" in "part", 240 in 1.240 (but not 2026 in 24.12.2026: no separator stands
    before four figures). Spaces, quotes and dashes that look the same count as the same: Word
    puts curly quotes in by itself, and a price often has a space that keeps its line together."""
    starts_short = re.match(r"\d{1,3}(?!\d)", find) is not None
    found, inside = [], 0
    for match in re.finditer(_as_seen(find), text):
        start, end = match.span()
        before, after = text[max(0, start - 2) : start], text[end : end + 2]
        if (
            (before and all(map(_spelled_with_spaces, (before[-1], find[0]))))
            or (after and all(map(_spelled_with_spaces, (find[-1], after[0]))))
            or (starts_short and re.search(r"\d[.,'\u2019]$", before))
            or (find[-1].isdigit() and re.match(r"[.,'\u2019]\d", after))
        ):
            inside += 1
        else:
            found.append(start)
    return found, inside


def new_pieces(
    pieces: list[tuple[str, bool]], changes: Iterable[tuple[str, str]]
) -> tuple[list[str], list[tuple[int, int]]]:
    """The pieces of one line, a run of letters in one look each, after ``changes`` (find, replace),
    with how often each change was made and how often its words were only part of a longer one.

    A piece marked False can't be written into. New words take the look of the first old one."""
    line = "".join(text for text, _ in pieces)
    spans, counts = [], []
    for find, replacement in changes:
        found, inside = whole_matches(line, find)
        for start in found:
            end = start + len(find)
            spans.append((start, end, words_as_stored(find, line[start:end], replacement)))
        counts.append((len(found), inside))
    spans.sort(key=lambda span: span[:2])
    for (_, end, _), (start, _, _) in pairwise(spans):
        if start < end:
            raise ValueError(f"Two edits change the same words of {line[:80]!r}; give one edit")
    texts = [text for text, _ in pieces]
    for start, end, words in reversed(spans):
        at = 0
        for index, (text, writable) in enumerate(pieces):
            first, last = max(start - at, 0), min(end - at, len(text))
            at += len(text)
            if first >= last:
                continue
            if not writable:
                raise ValueError(f"{line[start:end]!r} is in a field here, which can't be edited")
            texts[index] = texts[index][:first] + words + texts[index][last:]
            words = ""
    return texts, counts
