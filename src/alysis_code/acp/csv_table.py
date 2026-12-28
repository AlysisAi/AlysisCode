"""Find the table in a CSV as banks, shops and Excel export it.

Such files often start with lines about the account or the period, end every line with a
separator, repeat a heading or leave one empty. Only what would put a value under the wrong
heading is refused."""

from __future__ import annotations

import csv
import io
import re
from collections import Counter
from dataclasses import dataclass, field

from ..owls_artifacts import OutputError

_SEPARATORS = ";\t,|"
_DATE = re.compile(r"\d{1,4}([-/.])\d{1,2}\1\d{1,4}")
# With cents, because whole numbers may be headings: years, weeks.
_AMOUNT = re.compile(r"[+\-−]?\s*\d[\d.,'’\s]*[.,]\d\d(?:\s*[^\W\d_]{1,3}|\s*[^\w\s])?")


@dataclass
class CsvTable:
    headings: list[str]
    rows: list[list[str]]
    #: The lines before the headings, such as an account's name and balance.
    above: list[list[str]] = field(default_factory=list)
    #: How many rows end before the last column.
    short: int = 0
    #: Whether the first line is a row like the others, so that the columns are only numbered.
    unnamed: bool = False
    #: Where in the lines each column stood.
    places: list[int] = field(default_factory=list)


def csv_table(text: str) -> CsvTable:
    lines = _lines(text)
    if not lines:
        raise OutputError("The CSV is unreadable. Please attach a new export.")
    return table_in(lines)


def table_in(lines: list[list[str]]) -> CsvTable:
    """The table in lines of which each holds something."""
    usual = _usual([_filled(line) for line in lines])
    start = _headings_at(lines, usual)
    headings, rows = lines[start], lines[start + 1 :]
    if unnamed := _is_row(headings, rows):
        headings, rows = [""] * len(headings), lines[start:]
    width = max(_filled(lines[start]), usual)
    for at, row in enumerate(rows, start=1):
        if _filled(row) > width:
            raise OutputError(
                f"Row {at} of the list has {_filled(row)} cells and the others at most {width}, so "
                f"its values may stand under the wrong headings: {', '.join(row)[:200]!r}. "
                "Ask for an export in which texts with a separator inside stand in quotes."
            )
    headings, *rows = ([*line, *[""] * (width - len(line))][:width] for line in [headings, *rows])
    used = [at for at in range(width) if any(row[at].strip() for row in [headings, *rows])]
    return CsvTable(
        _distinct([headings[at] for at in used]),
        [[row[at] for at in used] for row in rows],
        [line[: _filled(line)] for line in lines[:start]],
        sum(len(line) < min(len(lines[start]), width) for line in lines[start + 1 :]),
        unnamed,
        used,
    )


def _headings_at(lines: list[list[str]], usual: int) -> int:
    """The first line as wide as the table, or the one before it when one heading is missing."""
    start = next(at for at, line in enumerate(lines) if _filled(line) >= usual)
    if not start or _filled(lines[start - 1]) < 2:
        return start
    if any(map(_starts_as_number, lines[start])):
        return start - 1
    # Without numbers, words below words could be either.
    words_only = not any(_starts_as_number(cell) for line in lines for cell in line)
    return start - (words_only and start == 1 and _filled(lines[0]) == usual - 1)


def _is_row(first: list[str], rows: list[list[str]]) -> bool:
    """Whether the first line holds a date or an amount where every other line holds one too."""
    return bool(rows) and any(
        (kind := next((kind for kind in (_DATE, _AMOUNT) if kind.fullmatch(cell.strip())), None))
        and all(at < len(row) and kind.fullmatch(row[at].strip()) for row in rows)
        for at, cell in enumerate(first)
    )


def _lines(text: str) -> list[list[str]]:
    """The lines that hold anything, cut into cells."""
    first, _, rest = text.partition("\n")
    # Excel's own first line to name the separator.
    if (named := first.strip().strip('"')).lower().startswith("sep=") and len(named) == 5:
        return _cut(rest, named[4])
    readings = [_cut(text, mark) for mark in _SEPARATORS]

    def fitting(lines: list[list[str]]) -> tuple[float, int]:
        """Which part of the lines is cut into the same number of cells, and into how many."""
        widths = [len(line) for line in lines]
        usual = _usual(widths) if widths else 1
        fit = widths.count(usual)
        if usual == 1 or fit == 1 < len(lines):
            return 0, 0
        return fit / len(lines), usual

    best = max(readings, key=fitting)
    if fitting(best) > (0, 0):
        return best
    # A list of one column, unless the file is broken for the separator it has.
    whole = [lines for lines in readings if lines and max(map(len, lines)) == 1]
    return whole[0] if whole and all(readings) else []


def _cut(text: str, separator: str) -> list[list[str]]:
    try:
        lines = list(csv.reader(io.StringIO(text, newline=""), delimiter=separator, strict=True))
    except (csv.Error, ValueError):
        return []
    return [line for line in lines if _filled(line)]


def _filled(line: list[str]) -> int:
    """How far a line goes, without the empty cells at its end."""
    return max((at for at, cell in enumerate(line, start=1) if cell.strip()), default=0)


def _usual(widths: list[int]) -> int:
    counts = Counter(widths)
    return max(counts, key=lambda width: (width * counts[width], width))


def _starts_as_number(cell: str) -> bool:
    return cell.strip().lstrip("+-−").strip()[:1].isdigit()


def _distinct(headings: list[str]) -> list[str]:
    names: list[str] = []
    for at, heading in enumerate(headings, start=1):
        name = base = " ".join(heading.split()) or f"#{at}"
        count = 1
        while name in names:
            count += 1
            name = f"{base} ({count})"
        names.append(name)
    return names
