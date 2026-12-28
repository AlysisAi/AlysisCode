"""Find given words in text however it is spelled: case, accents, line ends and hyphens."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator
from typing import NamedTuple

BLOCK = "\N{FULL BLOCK}"
# Marks that end a line inside a word, or draw nothing.
JOINTS = frozenset("\u00ad\u200b\u200c\u200d\u2060\ufeff\ufffe\x02")
_HYPHENS = frozenset("-\u2010\u2011")
_WORD = re.compile(r"\w+")


def _parts(char: str) -> str:
    """The letters and digits a character stands for, without case and accents."""
    if ord(char) < 128:
        return char.lower() if char.isalnum() else ""
    folded = unicodedata.normalize("NFKD", unicodedata.normalize("NFKD", char).casefold())
    return "".join(c for c in folded if c.isalnum())


def folded(text: str) -> str:
    return "".join(map(_parts, text))


def _runs_on(char: str) -> bool:
    """A letter of a script written without spaces, where a name has no edges."""
    return unicodedata.east_asian_width(char) in "WF" or "\u0e00" <= char <= "\u0fff"


def _from_right(char: str) -> bool:
    return unicodedata.bidirectional(char) in ("R", "AL")


class _Folded(NamedTuple):
    letters: str
    origin: list[int]
    # What stands between a letter and the one before it.
    gaps: list[str]


def _fold(chars: Iterable[str]) -> _Folded:
    letters: list[str] = []
    origin: list[int] = []
    gaps: list[str] = []
    gap = ""
    for index, char in enumerate(chars):
        parts = _parts(char)
        if not parts:
            if not unicodedata.combining(char[:1] or " "):
                gap += char
            continue
        for part in parts:
            letters.append(part)
            origin.append(index)
            gaps.append(gap)
            gap = ""
    return _Folded("".join(letters), origin, gaps)


class Words:
    """The words to look for."""

    def __init__(self, words: Iterable[str]) -> None:
        self.words = list(words)
        self._folds = []
        for word in self.words:
            fold = _fold(word)
            if not fold.letters:
                raise ValueError(f"{word!r} holds no letters or digits to look for.")
            self._folds.append(fold)
        self.tokens = {
            token for word in self.words for token in map(folded, _WORD.findall(word)) if token
        }

    def spans(self, chars: Iterable[str]) -> Iterator[tuple[int, int, int]]:
        """Which word, and the first and the last character of each place that holds it."""
        text = _fold(chars)
        for number, wanted in enumerate(self._folds):
            spellings = [wanted]
            if any(_from_right(char) for char in wanted.letters):
                # Some files hold such text in the order it is drawn, from the left.
                gaps = ["", *reversed(wanted.gaps[1:])]
                spellings.append(_Folded(wanted.letters[::-1], [], gaps))
            for spelling in spellings:
                at = text.letters.find(spelling.letters)
                while at >= 0:
                    end = at + len(spelling.letters)
                    if self._fits(text, at, end, spelling):
                        yield number, text.origin[at], text.origin[end - 1]
                    at = text.letters.find(spelling.letters, at + 1)

    @staticmethod
    def _fits(text: _Folded, at: int, end: int, wanted: _Folded) -> bool:
        def is_edge(place: int, letter: str) -> bool:
            if not 0 < place < len(text.letters) or _runs_on(letter):
                return True
            return bool(text.gaps[place]) and not set(text.gaps[place]) <= JOINTS

        if not (is_edge(at, text.letters[at]) and is_edge(end, text.letters[end - 1])):
            return False
        inner = range(1, end - at)
        # Letters set wide apart: "S o m m e r". Three digits in a row are more often a count.
        spaced = end - at > (3 if wanted.letters.isdigit() else 2) and all(
            text.gaps[at + n].isspace() for n in inner
        )
        for n in inner:
            gap = text.gaps[at + n]
            if not gap or wanted.gaps[n] or spaced:
                continue
            marks = set(gap) - JOINTS
            line_ends = bool(marks & {"\n", "\r"}) or bool(set(gap) & JOINTS)
            visible = {mark for mark in marks if not mark.isspace()}
            if visible <= _HYPHENS and line_ends and (visible or not marks):
                continue
            if set(gap) & JOINTS and not visible:
                continue
            if not visible and _runs_on(text.letters[at + n]):
                # A space means nothing here: short names are set apart to fill their column.
                continue
            return False
        return True

    def within(self, text: str) -> bool:
        return next(self.spans(text), None) is not None

    def without(self, text: str) -> str:
        """The text with a block for every character of the words."""
        chars = list(text)
        for _, first, last in self.spans(text):
            chars[first : last + 1] = BLOCK * (last + 1 - first)
        return "".join(chars)

    def similar(self, text: str) -> set[str]:
        """Words that may be another form of a wanted one: another case, a part of an address."""
        found = set()
        tokens = [token for token in self.tokens if len(token) >= 4 and not token.isdigit()]
        for word in set(_WORD.findall(text)):
            plain = folded(word)
            for token in tokens:
                stem = token[: max(4, len(token) - 2)]
                if token in plain or plain.startswith(stem):
                    found.add(word)
        return found
