"""Which looks inside a text are gone after other words were written over it.

New words take one look, that of the first words they replace. A bold figure or a link in the
middle of a sentence that is written anew goes without an error, so the edit has to say so.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable
from itertools import groupby
from operator import itemgetter

#: A look by the names a format edit uses, with only what is on: {"bold": True, "font_size": 14}.
#: What can't be told, such as a colour from a table's style, is None: nothing is said about it.
Look = dict[str, object]
_MAX_SHOWN = 20
_NOTE = (
    "The new words took one look, so these replaced words lost theirs (lost), or the new ones got "
    "a look that these didn't have (took_on). "
)
#: What to do about it where words inside a text can get a look of their own, and where not.
GIVE_BACK = (
    "If the look matters, give it back to the words that now say the same: with a format edit, or "
    "by replacing the original piece by piece. Otherwise tell the person which look is gone; don't "
    "say the formatting was kept."
)
ONLY_WHOLE_CELLS = (
    "Here a format counts for a whole cell, so a part of its text can't get it back: tell the "
    "person which look is gone; don't say the formatting was kept."
)


def _seen_in(name: str, look: Look, text: str) -> bool:
    """Whether this part of a look shows in the text: Word has a font for each group of scripts."""
    if not name.startswith("font") or name in ("font_size", "font_color"):
        return True
    east_asian = {unicodedata.east_asian_width(char) in "WF" for char in text if char.isalnum()}
    if name == "font_east_asian":
        return True in east_asian
    return "font_east_asian" not in look or east_asian != {True}


def _differs(name: str, one: Look, other: Look, text: str) -> bool:
    """Whether the two looks are known to differ in this, and the text shows it."""
    values = [look.get(name, False) for look in (one, other)]
    return None not in values and values[0] != values[1] and _seen_in(name, {**other, **one}, text)


def number(value: str | None) -> float | None:
    """A number as a file writes it. One that can't be read must never stop an edit."""
    found = re.fullmatch(r"\s*[+-]?\d+(\.\d+)?\s*", value or "", re.ASCII)
    return None if found is None else float(value)


def _has_words(text: str) -> bool:
    return any(unicodedata.category(char)[0] not in "PZC" for char in text)


def _shown(text: str) -> str:
    return text if len(text) <= 80 else text[:79] + "…"


def _stretches(pieces: Iterable[tuple[str, Look | None]]) -> list[tuple[str, Look | None]]:
    """The pieces, with neighbours of one look put together."""
    return [
        ("".join(text for text, _ in group), look)
        for look, group in groupby(pieces, key=itemgetter(1))
    ]


def standing_out(pieces: Iterable[tuple[str, Look | None]]) -> list[dict]:
    """The words that look different from most of their paragraph, each with what is different.

    Links are left out: a reader is told of them with their addresses."""
    stretches = [
        piece for piece in _stretches(pieces) if piece[1] is not None and _has_words(piece[0])
    ]
    size: dict[str, int] = {}
    for text, look in stretches:
        size[repr(look)] = size.get(repr(look), 0) + len(text)
    usual = next((look for _, look in stretches if size[repr(look)] == max(size.values())), {})
    found = []
    for text, look in stretches:
        if "link" in look:
            continue
        different = {
            name: look.get(name, False if usual.get(name) is True else "none")
            for name in {**usual, **look}
            if name != "link" and _differs(name, look, usual, text)
        }
        if different:
            found.append({"words": _shown(text.strip()), **different})
    more = len(found) - _MAX_SHOWN
    return found[:_MAX_SHOWN] + ([{"more": more}] if more > 0 else [])


def lost(
    pieces: Iterable[tuple[str, Look | None]],
    changes: Iterable[tuple[int, int, str]],
    *,
    chosen: Collection[str] = (),
    now: Look | None = None,
) -> list[dict]:
    """The replaced words that looked different from the ones written over them.

    ``pieces`` is the text as it was (without a look: what no edit writes into), ``changes`` are (start, end, new words) in it. ``chosen``
    names what the edit itself set. The new words look like the first piece, unless ``now`` says."""
    stretches = _stretches(pieces)
    found = []
    for start, end, words in changes:
        if not words.strip():
            continue  # Words that were only taken out left nothing in a wrong look.
        given, at = now, 0
        for text, look in stretches:
            first, last = max(start - at, 0), min(end - at, len(text))
            at += len(text)
            if first >= last or look is None:
                continue
            given = look if given is None else given
            gone = text[first:last].strip()
            if not _has_words(gone):
                continue
            before = {
                name: value
                for name, value in look.items()
                if name not in chosen and _differs(name, look, given, gone)
            }
            after = {
                name: value
                for name, value in given.items()
                if name not in chosen and name not in look and _differs(name, given, look, gone)
            }
            if before or after:
                found.append(
                    {
                        "words": _shown(gone),
                        **({"lost": before} if before else {}),
                        **({"took_on": after} if after else {}),
                    }
                )
    return found


def report(found: list[dict], advice: str = GIVE_BACK) -> dict:
    """What an edit's result says about them; nothing where every look was kept."""
    if not found:
        return {}
    more = len(found) - _MAX_SHOWN
    return {
        "looks_lost": {
            "places": found[:_MAX_SHOWN],
            **({"more_places": more} if more > 0 else {}),
            "note": _NOTE + advice,
        }
    }
