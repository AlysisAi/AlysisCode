"""Which columns of a table hold numbers, so that they line up at their last digit."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence

# Digits in one block or in groups of three (a point, comma, space or apostrophe between them),
# with decimals; a sign, a percent sign or a currency may stand on either side. Dates, versions,
# phone numbers and codes don't have this shape.
_NUMBER = re.compile(
    r"\(?[+\-−–±]?(?:\d{1,3}(?:([.,' ’])\d{3})(?:\1\d{3})*|\d+)(?:[.,]\d+)?[%‰]?\)?"
)


def is_number(text: str) -> bool:
    """Whether a cell's text is one amount, such as 1.234,50 €, -4.2 % or USD 12."""
    kept = "".join(
        " " if unicodedata.category(char) == "Zs" else char
        for char in text.strip()
        if unicodedata.category(char) != "Sc"
    )
    kept = re.sub(r"^[A-Z]{3} (?=[\d+\-−–(])|(?<=[\d)]) ?[A-Z]{3}$", "", kept.strip())
    kept = re.sub(r"(?<=[+\-−–(]) | (?=[%‰)])", "", kept.strip())
    return bool(_NUMBER.fullmatch(kept))


def number_columns(body: Iterable[Sequence[str]]) -> set[int]:
    """The columns (from 0) whose filled cells are all numbers, from the rows below the heading."""
    filled: set[int] = set()
    other: set[int] = set()
    for row in body:
        for column, text in enumerate(row):
            if text := text.strip():
                if text in {"-", "–", "—"}:
                    continue  # A gap.
                (filled if is_number(text) else other).add(column)
    return filled - other
