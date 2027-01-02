"""Changing the same words wherever a document has them: a name, a price, a year."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from difflib import SequenceMatcher
from itertools import accumulate, pairwise

from ..unicode_text import ALIKE_CHARACTERS, words_as_stored

#: This many words that stay between two changed places make them two changes.
_WORDS_BETWEEN_CHANGES = 3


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


def changed_words(old: str, new: str) -> list[tuple[int, int, str]]:
    """The stretches of the old text that change, each with its new words. Writing only these
    leaves the looks, links and notes in the rest alone, and records no more than what changed."""

    def words(text: str) -> list[str]:
        parts = [""]
        for char in text:
            # Letters, marks and digits make a word; anything else stands alone.
            joins = unicodedata.category(char)[0] in "LMN"
            if joins and unicodedata.category(parts[-1][-1:] or " ")[0] in "LMN":
                parts[-1] += char
            else:
                parts.append(char)
        return parts[1:]

    before, after = words(old), words(new)
    blocks = SequenceMatcher(None, before, after).get_matching_blocks()
    kept = [
        (a, b, size)
        for a, b, size in blocks
        # A few words alike in the middle of new ones are no reason to part the change in two.
        if not size
        or (a == 0 and b == 0)
        or (a + size == len(before) and b + size == len(after))
        or len("".join(before[a : a + size]).split()) >= _WORDS_BETWEEN_CHANGES
    ]
    changes = []
    old_at = new_at = 0
    for a, b, size in kept:
        if a > old_at or b > new_at:
            first, last, new_first, new_last = old_at, a, new_at, b
            if first == last:
                # Words are only added. They take the look of the word before them, or of the next.
                while first and not "".join(before[first:last]).strip():
                    first, new_first = first - 1, new_first - 1
                while last < len(before) and not "".join(before[first:last]).strip():
                    last, new_last = last + 1, new_last + 1
            changes.append((first, last, new_first, new_last))
        old_at, new_at = a + size, b + size
    places = [0, *accumulate(len(word) for word in before)]
    return [
        (places[first], places[last], "".join(after[new_first:new_last]))
        for first, last, new_first, new_last in changes
    ]


def places_to_write(
    line: str, changes: Iterable[tuple[str, str]]
) -> tuple[list[tuple[int, int, str]], list[tuple[int, int]]]:
    """The stretches of a line that ``changes`` (find, replace) write, each with its new words, and
    how often each change was made and how often its words were only part of a longer one."""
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
    written = [
        (start + first, start + last, new)
        for start, end, words in spans
        for first, last, new in changed_words(line[start:end], words)
    ]
    return written, counts


def written_over(
    pieces: list[tuple[str, bool]], stretches: list[tuple[int, int, str]]
) -> list[str]:
    """The pieces of one line, a run of letters in one look each, with new words in ``stretches``.

    A piece marked False can't be written into. New words take the look of the first old one."""
    line = "".join(text for text, _ in pieces)
    texts = [text for text, _ in pieces]
    for start, end, words in reversed(stretches):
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
    return texts


def new_pieces(
    pieces: list[tuple[str, bool]], changes: Iterable[tuple[str, str]]
) -> tuple[list[str], list[tuple[int, int]]]:
    """The pieces of one line after ``changes``, and how often each change was made."""
    written, counts = places_to_write("".join(text for text, _ in pieces), changes)
    return written_over(pieces, written), counts
