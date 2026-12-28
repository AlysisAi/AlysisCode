"""The sheets of an attached Excel file as the lists an owl reads and adds up."""

from __future__ import annotations

import re
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..owls_artifacts import OutputError

WORKBOOK_SUFFIXES = (".xlsx", ".xlsm")
WORKBOOK_BYTES = 10 * 1024 * 1024
_UNPACKED_BYTES = 256 * 1024 * 1024
_MAX_CELLS = 1_000_000
_MAX_COLUMNS = 256
NOT_CALCULATED = "(not calculated)"
#: The same for a cell that adds up cells of its own column.
SUM_NOT_CALCULATED = "(sum, not calculated)"
_SUM = re.compile(r"=(?:SUM\(|SUBTOTAL\(\d+,)\$?([A-Z]+)\$?\d+:\$?([A-Z]+)\$?\d+\)")
_JOINED = re.compile(rb'mergeCell [^>]*?ref="([A-Z]+)(\d+):[A-Z]+(\d+)"')
_CURRENCY = re.compile(r"\[\$([^\]\-]+)|([€$£¥₺₴₹])")


@dataclass
class SheetLines:
    lines: list[list[str]]
    other_sheets: list[str]
    #: The currency each column shows, by its place, which the numbers themselves don't say.
    currencies: dict[int, str]


def sheet_lines(path: Path, wanted: object = None) -> SheetLines:
    """The filled lines of one sheet: the one with the wanted name, or the first with a list."""
    from openpyxl import load_workbook

    opened: list[Any] = []
    try:
        with zipfile.ZipFile(path) as archive:
            parts = archive.infolist()
            if sum(part.file_size for part in parts) > _UNPACKED_BYTES:
                raise OutputError("This Excel file is too large for this tool.")
            formulas = any(
                part.filename.startswith("xl/worksheets/") and _holds_formula(archive, part)
                for part in parts
            )
        for values in (True, False) if formulas else (True,):
            opened.append(load_workbook(path, read_only=True, data_only=values, keep_links=False))
        names = [sheet.title for sheet in opened[0].worksheets if sheet.sheet_state == "visible"]
        if wanted is not None:
            chosen = [name for name in names if name.casefold() == str(wanted).casefold()]
            if not chosen:
                raise OutputError(
                    f"There is no sheet {wanted!r}. The sheets are: {', '.join(names)}."
                )
        else:
            chosen = names
        for name in chosen:
            joined = _joined_downwards(path, opened[0][name])
            lines, currencies = _lines([book[name] for book in opened], joined)
            if len(lines) > 1 or name == chosen[-1]:
                return SheetLines(lines, [other for other in names if other != name], currencies)
        raise OutputError("This Excel file shows no sheet.")
    except OutputError:
        raise
    except Exception as exc:  # A damaged file fails in many ways inside openpyxl.
        raise OutputError(
            "This Excel file can't be opened. It may be damaged or have a password."
        ) from exc
    finally:
        for book in opened:
            book.close()


def _holds_formula(archive: zipfile.ZipFile, part: zipfile.ZipInfo) -> bool:
    with archive.open(part) as content:
        end = b""
        while block := content.read(1 << 20):
            if re.search(rb"<f[ >/]", end + block):
                return True
            end = block[-3:]
    return False


def _joined_downwards(path: Path, sheet: Any) -> dict[tuple[int, int], int]:
    """The last row of each cell that was joined with cells below it, by its row and place."""
    from openpyxl.utils import column_index_from_string

    joined = {}
    with zipfile.ZipFile(path) as archive, archive.open(sheet._worksheet_path) as content:
        end = b""
        while block := content.read(1 << 20):
            for column, first, last in _JOINED.findall(end + block):
                if int(last) > int(first):
                    joined[int(first), column_index_from_string(column.decode()) - 1] = int(last)
            end = block[-200:]
    return joined


def _lines(
    sheets: list[Any], joined: dict[tuple[int, int], int]
) -> tuple[list[list[str]], dict[int, str]]:
    lines: list[list[str]] = []
    going: dict[int, tuple[int, str]] = {}
    currencies: dict[int, str] = {}
    room = _MAX_CELLS
    for number, row in enumerate(_rows(sheets), start=1):
        cells = []
        for at, (cell, formula) in enumerate(row):
            value = cell.value
            if value is None and formula is not None and formula.data_type == "f":
                # Files written by programs hold no results until Excel has opened them.
                summed = _SUM.fullmatch(str(formula.value))
                own = summed and summed[1] == summed[2] == formula.column_letter
                cells.append(SUM_NOT_CALCULATED if own else NOT_CALCULATED)
                continue
            cells.append(_written(value))
            # A joined name stands for each of its rows, a joined amount only once.
            if (number, at) in joined and isinstance(value, (str, date)):
                going[at] = (joined[number, at], cells[-1])
            if at not in currencies and type(value) in (int, float) and len(lines) < 100:
                if mark := _CURRENCY.search(cell.number_format or ""):
                    currencies[at] = (mark[1] or mark[2]).strip()
        while cells and not cells[-1].strip():
            cells.pop()
        if len(cells) > _MAX_COLUMNS:
            raise OutputError("This sheet has too many columns for this tool.")
        if cells:
            for at, (last, name) in going.items():
                if number <= last and at < len(cells) and not cells[at].strip():
                    cells[at] = name
            lines.append(cells)
            room -= len(cells)
            if room < 0:
                raise OutputError("This sheet is too large for this tool.")
    return lines, currencies


def _rows(sheets: list[Any]) -> Iterable[list[tuple[Any, Any]]]:
    for sheet in sheets:
        # Some programs write a wrong size of the sheet, and rows beyond it would be left out.
        sheet.reset_dimensions()
    shown = sheets[0].iter_rows()
    if len(sheets) == 1:
        for row in shown:
            yield [(cell, None) for cell in row]
        return
    for row, written in zip(shown, sheets[1].iter_rows(), strict=False):
        yield list(zip(row, written, strict=False))


def _written(value: object) -> str:
    """A cell as an export would write it, so that a number or a date can be read in one way."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).upper()
    if isinstance(value, float):
        text = format(Decimal(repr(round(value, 10))).normalize(), "f")
        # 1.234 alone could be read as 1234.
        return f"{text}0" if re.fullmatch(r"-?\d+\.\d{3}", text) else text
    if isinstance(value, timedelta):
        minutes, seconds = divmod(abs(round(value.total_seconds())), 60)
        sign = "-" if value < timedelta() else ""
        return f"{sign}{minutes // 60}:{minutes % 60:02}" + (f":{seconds:02}" if seconds else "")
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time() else value.isoformat(" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    return str(value)
