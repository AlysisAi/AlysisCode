"""The writing direction of a text, from Unicode's own data, for files that must state it."""

from __future__ import annotations

import unicodedata


def right_to_left(text: str) -> bool | None:
    """Whether text starts in a right-to-left script; None when it has only digits and signs.

    The first letter with a direction decides, as in the Unicode bidirectional algorithm.
    """
    for char in text:
        direction = unicodedata.bidirectional(char)
        if direction in ("R", "AL"):
            return True
        if direction == "L":
            return False
    return None
