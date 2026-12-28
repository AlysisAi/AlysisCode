"""How the columns of a table share its width, for Word files, slides and PDFs alike."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence


def share_width(
    natural: Sequence[float], minimum: Sequence[float], capacity: float, total: int
) -> list[int]:
    """Whole column widths that add up to ``total`` and follow what the columns hold.

    ``natural`` is the width each column takes with its text on one line, ``minimum`` the width of
    its longest word, both in the unit of ``capacity``, the table's width. ``total`` is that width
    in the unit of the result.
    """
    if sum(natural) <= capacity:
        weights = list(natural)
    elif sum(minimum) >= capacity:
        # Not every longest word fits: the short ones stay whole, and the longest ones break.
        weights = _shortest_first(minimum, [0.0] * len(minimum), capacity)
    else:
        # Short columns (numbers, dates, owners, checkboxes) keep their text on one line, shortest
        # first, while the columns after them can still have their longest word; the longest text
        # wraps.
        weights = _shortest_first(natural, minimum, capacity)
    widths = [int(total * weight / sum(weights)) for weight in weights]
    widths[-1] += total - sum(widths)
    return widths


def _shortest_first(
    wanted: Sequence[float], least: Sequence[float], capacity: float
) -> list[float]:
    """Give every column its ``least``, then share the rest until each has what it ``wanted``."""
    widths = list(least)
    spare = capacity - sum(least)
    order = sorted(range(len(wanted)), key=lambda column: wanted[column])
    for position, column in enumerate(order):
        extra = min(wanted[column] - least[column], spare / (len(order) - position))
        widths[column] += extra
        spare -= extra
    widths[order[-1]] += spare
    return widths


# How much wider than the average a short word can be: "Summe" in bold.
_WIDE_WORD = 1.25


def display_width(text: str) -> int:
    """How much of a line text takes: wide East Asian characters count twice, combining marks not at all."""
    return sum(
        0
        if unicodedata.combining(char)
        else 2
        if unicodedata.east_asian_width(char) in ("W", "F")
        else 1
        for char in text
    )


def column_widths(rows: list[list[str]], total: int, character: float) -> list[int]:
    """Column widths that follow the content, as Word's AutoFit does.

    Each column keeps room for its longest word (up to 20 characters), also with wide letters or in
    bold; short columns keep their
    text on one line, and the longest text takes the rest and wraps. A table whose text fits on one
    line per cell keeps its columns in proportion to that text. ``character`` is the
    width of an average one, in the unit of ``total``.
    """
    padding = 2.5  # the cell's left and right margins (0.08 inch each), in characters
    natural: list[float] = []
    minimum: list[float] = []
    for index in range(len(rows[0])):
        lines = [line for row in rows for line in (row[index].splitlines() or [""])]
        words = [word for line in lines for word in line.split()]
        word = min(max([display_width(word) for word in words] + [1]) * _WIDE_WORD, 20)
        minimum.append(word + padding)
        natural.append(max([display_width(line) for line in lines] + [word]) + padding)
    return share_width(natural, minimum, total / character, total)
