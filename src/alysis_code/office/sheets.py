"""Bounded XLSX authoring and conservative, copy-only editing.

The caller validates workspace paths and atomically publishes the staged output.
No formula is evaluated here. Inspection deliberately never reads cached results.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import math
import re
import sys
import unicodedata
import warnings
import zipfile
from collections.abc import Collection
from contextvars import ContextVar
from copy import copy
from datetime import date, datetime, time, timedelta
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from ..unicode_text import name_meant
from . import (
    SpreadsheetAuthoringError,
    cell_editing,
    cell_ranges,
    charts,
    list_growth,
    workbook_additions,
)
from .text_direction import right_to_left

MAX_SHEETS = 16
# Workbooks people have, such as one with a sheet for each day, hold more than those made here.
MAX_EXISTING_SHEETS = 255
# One sheet can bring a dozen parts along: its links, tables, charts, pictures and comments.
MAX_PARTS = 12 * MAX_EXISTING_SHEETS
MAX_CELLS = 50_000
MAX_ROWS = 10_000
MAX_COLUMNS = 256
MAX_TEXT = 2 * 1024 * 1024
MAX_ZIP_BYTES = 32 * 1024 * 1024
MAX_PREVIEW_CELLS = 1_000
MAX_PREVIEW_TEXT = 64 * 1024
MAX_CHANGE_EXAMPLES = 12
_WORKBOOK_CREATE_KEYS = frozenset({"sheets"})
_CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})\Z")
_COLOR = re.compile(r"#[0-9a-fA-F]{6}\Z")
_ISO_MOMENT = re.compile(
    r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?)?"
    r"|[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?)"
)
_BAD_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]|[\ud800-\udfff]")
_FORMAT_KEYS = {
    "bold",
    "italic",
    "font_color",
    "font_size",
    "fill",
    "number_format",
    "align",
    "wrap",
}
_PARTS = re.compile(
    r"(?:\[Content_Types\]\.xml|_rels/\.rels|docProps/(?:app|core)\.xml|"
    r"xl/(?:workbook|styles|sharedStrings)\.xml|xl/theme/theme[0-9]+\.xml|"
    r"xl/worksheets/sheet[0-9]+\.xml|xl/tables/table[0-9]+\.xml|"
    r"xl/_rels/workbook\.xml\.rels|xl/worksheets/_rels/sheet[0-9]+\.xml\.rels)\Z"
)
_UNSUPPORTED_ELEMENTS = {
    "extLst",
    "AlternateContent",
    "oleObjects",
    "controls",
    "legacyDrawing",
    "drawing",
    "customSheetViews",
    "customWorkbookViews",
    "pivotTableParts",
    "externalReferences",
    "dataValidations",
    "conditionalFormatting",
    "sheetProtection",
    "workbookProtection",
    "webPublishItems",
    "smartTags",
    "cellSmartTags",
    "scenarios",
    "richValue",
    "ignoredErrors",
    "phoneticPr",
    "rPh",
    "calcChain",
    "webPublishing",
    "fileSharing",
}
_ROOT_CHILDREN = {
    "workbook": {"fileVersion", "workbookPr", "bookViews", "sheets", "definedNames", "calcPr"},
    "worksheet": {
        "sheetPr",
        "dimension",
        "sheetViews",
        "sheetFormatPr",
        "cols",
        "sheetData",
        "sheetCalcPr",
        "autoFilter",
        "mergeCells",
        "hyperlinks",
        "printOptions",
        "pageMargins",
        "pageSetup",
        "headerFooter",
        "tableParts",
    },
    "table": {"autoFilter", "sortState", "tableColumns", "tableStyleInfo"},
}

GUIDE = {
    "create": "sheets: list of {name, rows OR rows_from, cells?, header_row?, column_widths?, row_heights?, merge_ranges?, freeze_panes?, tables?, charts?, page_setup?}",
    "rows_from": "{source: 'data.xlsx', cells: 'Sheet1!A1:F900'} in place of rows copies those cells of an existing workbook into the new sheet, from A1 on, with their dates and number formats (formulas as their saved results). Use it to total or analyse existing data: one sheet with rows_from, another with formulas such as SUMIFS over it. Do not copy rows into the spec by hand.",
    "cells": "Beside rows, a sheet takes cells: {'B2:D13': {formula: '=SUMIFS(Data!$C:$C,Data!$A:$A,$A2,Data!$B:$B,B$1)', format?}} fills that range from the formula for its first cell; relative references move along with each cell, $ keeps one fixed. A single cell works too. {'D1:D13': {format: {...}}} without a value or formula formats cells that rows or a formula fill. Give rows only the headers and labels then, and never write out the same formula for every row.",
    "cell": "JSON scalar is literal; {value: scalar, format?: {...}} or {formula: '=SUM(B2:B3)', format?: {...}}. For a real date or time that formulas can use, give ISO text (2026-03-31, 2026-03-31T14:30 or 14:30) in a cell with a date or time number_format, such as dd/mm/yyyy. Editing a cell that already holds a date takes ISO text too. Without such a format it stays text.",
    "format": "bold/italic/wrap booleans; font_size 6..72 points; font_color/fill #RRGGBB; number_format text; align left/center/right. On creation, a header with a custom fill gets contrasting text unless font_color is set. Long bold headings and table headers wrap within their available columns unless wrap is explicitly false.",
    "layout": "Optional merge_ranges: ['A1:D1'] spans a heading, note or formula across adjacent empty cells on one row, outside tables. Put its content and format in the leftmost cell. row_heights: {'1': 36} sets row height in points (1..409). For a meeting or decision, lead the first visible sheet with the most important supported finding in the reader's language, then its evidence and relevant exception or next action. Give that finding visual prominence; keep working data in a sortable grid.",
    "table": "{range: 'A1:B3', name: 'Revenue', style?: 'Table Style Medium 2'}; first row must be distinct literal text headers",
    "page_setup": "{orientation?: 'portrait'|'landscape', paper?: 'A4'|'Letter', fit_to_pages?: [width, height], print_area?: 'A1:J20'}; 0 means unlimited pages on that axis, 1..10 limits pages. Leave out paper for A4, as in new Word files and PDFs, or, in a workbook that prints on US sizes, for Letter. Give Letter only when the person asks for it or their own files use it; the language of a request says nothing about their paper. Wrap long notes and inspect rendered pages; scaling alone does not prove legibility.",
    "chart": {
        "shape": "A sheet's charts: [chart, ...]; each chart may add anchor: 'H2' (its top-left "
        "cell; by default charts sit beside the sheet's data). "
        + charts.SHAPE
        + " In a workbook, categories and every series' values may instead be cell ranges such "
        "as 'A2:A9' or \"'Other sheet'!B2:B9\" (one row or column; value cells hold numbers or "
        "formulas). Listed values are written beside the sheet's data and the chart refers to "
        "those cells. Unless page_setup sets fit_to_pages or print_area, a sheet with charts "
        "prints landscape (or its orientation), scaled to the page width, and no page cuts a "
        "chart.",
        "example": {
            "name": "Αιτήματα",
            "rows": [["Εβδομάδα", "Δίκτυο", "Email"], ["Εβδ. 1", 12, 5], ["Εβδ. 2", 9, 7]],
            "charts": [
                {
                    "chart": "line",
                    "title": "Αιτήματα ανά εβδομάδα",
                    "categories": "A2:A3",
                    "series": [
                        {"name": "Δίκτυο", "values": "B2:B3"},
                        {"name": "Email", "values": "C2:C3"},
                    ],
                }
            ],
        },
    },
    "edit": "{expected_source_sha256: inspect.source_sha256, changes: [{sheet, cell: 'B2', value OR formula, format?}]}. To change only formatting, supply format without value or formula. To lay out a note, include a separate change such as {sheet, merge_ranges: ['A5:D5'], row_heights: {'5': 34}} after setting the note's anchor. Its optional extend_print_area: 'A1:D5' expands an existing print area to encompass the note. Set the height needed for a wrapped merged note. For print settings on an existing sheet, add {sheet, page_setup: {orientation: 'landscape', fit_to_pages: [1, 1]}} with either or both fields. The print area is unchanged unless you also include extend_print_area in the same change to expand it. Inspect the render for legibility. When print_coverage identifies omitted rows that belong in the report, use {sheet, extend_printed_table: 'TableName'} as a change to include them in the table, filter and print area.",
    "fill": cell_ranges.GUIDE,
    "add": workbook_additions.GUIDE,
    "preserve_package_cells": "Only for a workbook whose ordinary edit was refused; leave profile out otherwise. Explicit edit spec: {profile: 'preserve_package_cells', expected_source_sha256: inspect.source_sha256, changes: [{sheet, cell, value OR formula}]}. Existing cells only. Preflight admits bounded local expression conditional formatting and empty workbookProtection, not active locks, macros, unsupported features or layout edits. Ordinary editable=false does not promise this narrower profile will pass. Unavailable calculation means cached results are cleared, not verified.",
    "revision": "When the reader asks what changed, put the source identifier and previous and new values beside the affected result on the first relevant sheet. Include the previous and new result and the difference in its own unit where meaningful. Use the edit receipt's revision_evidence to check saved values and recalculated effects. Never infer a previous value from a missing cache. Keep identifiers, units, formulas and unrelated rows intact.",
    "limits": {
        "sheets": MAX_SHEETS,
        "sheets_of_an_existing_workbook": MAX_EXISTING_SHEETS,
        "cells_and_bounding_area": MAX_CELLS,
        "rows": MAX_ROWS,
        "columns": MAX_COLUMNS,
        "text_bytes": MAX_TEXT,
        "inspection_preview_cells": MAX_PREVIEW_CELLS,
    },
    "formula_functions": "Function names are preserved; the installed calculation engine determines support. Writing a formula does not prove it calculates.",
    "opening_view": "When the workbook supports a decision, lead with the current recommendation, its criterion and the supporting numbers together on the first screen. After a revision, put the changed priority first in the comparison or label its ordering. Fit the important chart labels and conclusions within the opening viewport and first printed page.",
    "working_calculations": "For an editable report, identify each authoritative input in the original records. Connect the reported metrics directly to those cells, or use native row formulas for every intermediate flag, bucket, eligibility decision or conversion. A copied or manually classified helper severs that connection even when today's counts are correct. When revising a source record, change the authoritative input once and confirm each dependent result updates without separately editing its helpers. Keep source identifiers literal. If a takeaway states a changing rank or number, link it to the live results or clearly date it as a snapshot.",
    "decision_example": {
        "use": "When a reader must choose an option, show its current name in a prominent formula cell. On Review, A5:A7 holds eligible option names and B5:B7 their calculated numeric metrics. Place a label such as 'Current choice' above the formula in A2. This selects the lowest metric. For the highest, replace each MIN with MAX. Localize the tie and no-data messages. Keep a dated correction note separate from the current choice.",
        "cells": {
            "A2": {
                "formula": '=IF(COUNT(B5:B7)=0,"No eligible option",IF(COUNTIF(B5:B7,MIN(B5:B7))>1,"Multiple options tied",INDEX(A5:A7,MATCH(MIN(B5:B7),B5:B7,0))))',
            }
        },
    },
    "input_check": "Verify a representative authoritative input in a private copy when the report is meant to update. Include top-level input_check in the create/edit spec (or pass it to check_document or an inspect spec). Shape: {input:{sheet:'Inputs',cell:'B3',value:8},expect:[{sheet:'Summary',cell:'C2',before:15,after:20}]}. Supply a different literal input and the expected baseline and new values for 1..8 dependent formula cells. For a decision, choose a change that alters the recommendation and include its visible text cell alongside the supporting number. Derive expectations independently from the source. Numeric values are stored units (e.g. 0.5 for 50%). The calculator tests this case and preserves the delivered inputs; failed create/edit checks withhold the candidate. If unavailable, report the untested dependency.",
    "delivery_workflow": "Save a new workbook under its final name at once. To repair it after checking it, edit it in place with the same path as source and output, or create it again under the same name. No working copies, copying back or deleting of drafts is needed.",
    "limitations": [
        "Create and edit save the formulas' results in the workbook: with LibreOffice of all it knows, without it of everyday arithmetic, totals, averages, conditions, rounding and dates. The result names formulas left without one. Inspecting formulas alone does not verify cached results. No formulas with external workbook references.",
        "Formula references use local A1 ranges, including whole columns (B:B) and rows (1:1), and English functions; named/structured/array formulas are unsupported.",
        "In a workbook with charts, filters, conditional formats, validations, pivot tables or other features of its own program, cell values, formulas and formats can be changed and everything else is kept; in a protected sheet, only the contents of the cells left open for input can be changed. Layout changes and signed workbooks are refused. The macros of an .xlsm stay as they are and never run; one can't be created.",
        "Edits change cells, add cells beside or below the data, and add sheets and charts. They do not insert rows or columns between existing ones, rename sheets or rewrite existing formula references.",
        "Inspection returns bounded cell text previews, complete counts and an editability report; caches are not returned.",
    ],
}


def example_spec() -> dict:
    return {
        "sheets": [
            {
                "name": "Έσοδα",
                "header_row": True,
                "column_widths": [28, 18],
                "freeze_panes": "A2",
                "rows": [
                    ["Πελάτης", "Ποσό"],
                    ["Αθήνα", 120],
                    ["Θεσσαλονίκη", 80],
                    [
                        "Σύνολο",
                        {
                            "formula": "=SUM(B2:B3)",
                            "format": {"number_format": '#,##0.00 "€"', "bold": True},
                        },
                    ],
                ],
                "tables": [{"range": "A1:B3", "name": "Revenue"}],
            }
        ]
    }


def _object(value, allowed: set[str] | frozenset[str], where: str) -> dict:
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise ValueError(f"{where} must be an object")
    extra = set(value) - allowed
    if extra:
        raise ValueError(f"Unsupported {where} keys: {', '.join(sorted(extra))}")
    return value


def _text(value, where: str, limit: int = 32767) -> str:
    if not isinstance(value, str) or len(value) > limit or _BAD_TEXT.search(value):
        raise ValueError(f"{where} must be valid text of at most {limit} characters")
    return value


class WorkbookBeyondEditing(ValueError):
    """The workbook holds more cells than an edit admits. They can still be read."""


def _position(value: str) -> tuple[int, int]:
    if not isinstance(value, str) or not (match := _CELL.fullmatch(value)):
        raise ValueError("Cell references must use uppercase A1 notation")
    column = 0
    for char in match[1]:
        column = column * 26 + ord(char) - 64
    row = int(match[2])
    if row > MAX_ROWS or column > MAX_COLUMNS:
        raise WorkbookBeyondEditing(f"Cell exceeds {MAX_ROWS} rows / {MAX_COLUMNS} columns")
    return row, column


def _cell_name(row: int, column: int) -> str:
    from openpyxl.utils import get_column_letter

    return f"{get_column_letter(column)}{row}"


def _range(value: str) -> tuple[int, int, int, int]:
    if not isinstance(value, str) or len(value.split(":")) != 2:
        raise ValueError("Table range must use A1:B3 notation")
    first, last = value.split(":")
    r1, c1 = _position(first)
    r2, c2 = _position(last)
    if r2 <= r1 or c2 < c1 or (r2 - r1 + 1) * (c2 - c1 + 1) > MAX_CELLS:
        raise ValueError("Table requires a header, data rows and bounded increasing range")
    return r1, c1, r2, c2


# The numbers workbooks keep for paper sizes. A sheet with an orientation but no size prints on
# Letter, so a new one names its size: A4, as new Word files and PDFs do.
PAPERS = {"A4": 9, "Letter": 1}


def _page_setup(value, *, allow_print_area: bool) -> dict:
    keys = {"orientation", "paper", "fit_to_pages"}
    if allow_print_area:
        keys.add("print_area")
    page_setup = _object(value, keys, "page_setup")
    if "orientation" in page_setup and (
        not isinstance(page_setup["orientation"], str)
        or page_setup["orientation"] not in {"portrait", "landscape"}
    ):
        raise ValueError("page_setup.orientation must be portrait or landscape")
    if "paper" in page_setup and page_setup["paper"] not in list(PAPERS):
        raise ValueError(f"page_setup.paper must be {' or '.join(PAPERS)}")
    fit = page_setup.get("fit_to_pages")
    if "fit_to_pages" in page_setup and (
        not isinstance(fit, list)
        or len(fit) != 2
        or any(type(value) is not int or not 0 <= value <= 10 for value in fit)
    ):
        raise ValueError("page_setup.fit_to_pages must be [width, height] with integers 0..10")
    return page_setup


def _print_range(value: str) -> tuple[int, int, int, int]:
    if not isinstance(value, str) or len(value.split(":")) != 2:
        raise ValueError("Print area must use A1:B3 notation")
    first, last = value.split(":")
    r1, c1 = _position(first)
    r2, c2 = _position(last)
    if r2 < r1 or c2 < c1 or (r2 - r1 + 1) * (c2 - c1 + 1) > MAX_CELLS:
        raise ValueError("Print area must be a bounded increasing range")
    return r1, c1, r2, c2


def _is_local_print_area(element, workbook) -> bool:
    # Print areas and the rows repeated on every page are workbook-defined names, but are layout
    # metadata, not named formula operands. Admit only a bounded range on its owning sheet.
    titles = element.get("name") == "_xlnm.Print_Titles"
    if not titles and element.get("name") != "_xlnm.Print_Area":
        return False
    if set(element.attrib) != {"name", "localSheetId"}:
        return False
    try:
        index = int(element.get("localSheetId", ""))
        names = [sheet.get("name") for sheet in workbook.findall("{*}sheets/{*}sheet")]
        sheet, reference = (element.text or "").rsplit("!", 1)
        if sheet.startswith("'") and sheet.endswith("'"):
            sheet = sheet[1:-1].replace("''", "'")
        if not 0 <= index < len(names) or sheet != names[index]:
            return False
        if titles:
            return bool(re.fullmatch(r"\$?[1-9][0-9]*:\$?[1-9][0-9]*", reference))
        if not re.fullmatch(r"\$?[A-Z]+\$?[1-9][0-9]*:\$?[A-Z]+\$?[1-9][0-9]*", reference):
            return False
        _print_range(reference.replace("$", ""))
        return True
    except (ValueError, TypeError):
        return False


class UnsupportedFormula(ValueError):
    """A formula these tools can't take, which may be perfectly right in the workbook."""


def local_names(workbook, tables) -> set[str]:
    """The names formulas may use for cells of this workbook: its defined names and its tables.

    Takes the parsed workbook part and table parts. A name that leads outside the workbook, or
    that rests on such a name, is left out. Names are casefolded, as formulas ignore their case.
    """
    names = {
        name.casefold()
        for table in tables
        for name in (table.get("displayName"), table.get("name"))
        if name
    }
    open_names: dict[str, list[str]] = {}
    for item in workbook.iterfind("{*}definedNames/{*}definedName"):
        # One name can have a meaning for the workbook and another for a sheet; all must be local.
        open_names.setdefault((item.get("name") or "").casefold(), []).append(item.text or "")
    found = True
    while found:
        found = set()
        for name, meanings in open_names.items():
            try:
                for meaning in meanings:
                    _formula("=" + meaning, names)
            except ValueError:
                continue
            found.add(name)
        names |= found
        for name in found:
            del open_names[name]
    return names


def _formula(value: str, names: Collection[str] = ()) -> str:
    """Check a formula. names are the names the workbook gives its own cells, from local_names."""
    from openpyxl.formula import Tokenizer

    _text(value, "Formula", 8192)
    if not value.startswith("=") or value == "=":
        raise ValueError("Explicit formula must begin with = and contain an expression")
    # Validate local references structurally. Function support belongs to the
    # calculation engine, not an incomplete hand-maintained function whitelist.
    try:
        tokens = Tokenizer(value).items
    except Exception as exc:
        raise ValueError("Invalid formula syntax") from exc
    first = next((token for token in tokens if token.type != "WHITE-SPACE"), None)
    if first is None or first.type == "OPERATOR-INFIX":  # An arrow such as => is text.
        raise ValueError("Formula must begin with a value, a cell or a function")
    for token in tokens:
        if token.type == "ARRAY" or token.subtype == "ROW":
            raise UnsupportedFormula("Array formulas are unsupported")
        if token.type == "OPERAND" and token.subtype == "RANGE":
            ref = token.value
            if ref.split("[", 1)[0].casefold() in names:
                continue  # A name, or a table and the column taken from it: Table[Column].
            if any(char in ref for char in "[]|\\"):
                raise UnsupportedFormula(
                    f"Formula operand {token.value!r} refers to a table or to another workbook, "
                    "which is unsupported here. Name a table's cells by their range. To calculate "
                    "from another workbook, bring its rows into a sheet of this one with rows_from"
                )
            if "!" in ref:
                sheet, ref = ref.rsplit("!", 1)
                if sheet.startswith("'") and sheet.endswith("'"):
                    sheet = sheet[1:-1].replace("''", "'")
                _sheet_name(sheet)
                if ref.casefold() in names:
                    continue  # A name that belongs to one sheet.
            ends = ref.replace("$", "").upper().split(":")
            if len(ends) > 2:
                raise UnsupportedFormula("Unsupported formula range")
            if len(ends) == 2 and all(end.isascii() and end.isalpha() for end in ends):
                ends = [end + "1" for end in ends]  # Whole columns, such as B:B or A:D.
            elif len(ends) == 2 and all(end.isascii() and end.isdigit() for end in ends):
                ends = ["A" + end for end in ends]  # Whole rows, such as 1:1.
            for cell in ends:
                if not _CELL.fullmatch(cell):
                    raise UnsupportedFormula(
                        f"Formula operand {token.value!r} is not a cell reference or a name this "
                        "workbook gives its own cells. A sheet name with spaces or symbols needs single "
                        "quotes: 'Sheet name'!A1"
                    )
                _position(cell)
        if token.type == "OPERAND" and token.subtype == "ERROR":
            raise ValueError("Formula contains an Excel error reference")
    return value


def _stored_formula(value: str) -> str:
    """The formula as an XLSX file stores it.

    Functions newer than Excel 2007 are saved with a prefix that Excel hides (IFS is stored as
    _xlfn.IFS); without it Excel and LibreOffice both show #NAME?. A sheet name that reads as
    a number or as a cell (2026, Q1) only works in quotes.
    """
    from openpyxl.formula import Tokenizer
    from xlsxwriter.utility import quote_sheetname
    from xlsxwriter.worksheet import Worksheet

    tokens = Tokenizer(value)
    for token in tokens.items:
        if (
            token.type == "FUNC"
            and token.subtype == "OPEN"
            and not token.value.upper().startswith("_XLFN.")
        ):
            # XlsxWriter knows which functions need it. It gets one name at a time, so text
            # inside a string stays as written.
            token.value = Worksheet()._prepare_formula(token.value.upper(), True)
        elif token.type == "OPERAND" and token.subtype == "RANGE" and "!" in token.value:
            sheet, reference = token.value.rsplit("!", 1)
            token.value = f"{quote_sheetname(sheet)}!{reference}"
    return tokens.render()


def _format(value) -> dict:
    value = _object(value, _FORMAT_KEYS, "cell format")
    for key, item in value.items():
        if key in {"bold", "italic", "wrap"} and not isinstance(item, bool):
            raise ValueError(f"{key} must be boolean")
        if key in {"font_color", "fill"} and (
            not isinstance(item, str) or not _COLOR.fullmatch(item)
        ):
            raise ValueError(f"{key} must be a #RRGGBB color")
        if key == "number_format":
            _text(item, "number_format", 128)
        if key == "font_size" and (type(item) not in (int, float) or not 6 <= item <= 72):
            raise SpreadsheetAuthoringError(
                "spreadsheet_font_size_invalid", "font_size must be between 6 and 72 points"
            )
        if key == "align" and (
            not isinstance(item, str) or item not in {"left", "center", "right"}
        ):
            raise ValueError("align must be left, center or right")
    return value


def _only_format(entry) -> bool:
    return isinstance(entry, dict) and "format" in entry and not {"value", "formula"} & set(entry)


def _cell(value, names: Collection[str] = ()) -> tuple[object, bool, dict]:
    style = {}
    if isinstance(value, dict):
        _object(value, {"value", "formula", "format"}, "cell")
        # A copy: cells filled from one entry are fitted to their columns one by one.
        style = dict(_format(value.get("format", {})))
        if ("value" in value) == ("formula" in value):
            raise ValueError("Cell object requires exactly one of value or formula")
        if "formula" in value:
            return _stored_formula(_formula(value["formula"], names)), True, style
        value = value["value"]
    if isinstance(value, str):
        _text(value, "Cell value")
    elif value is not None and not isinstance(value, (int, float, bool)):
        raise ValueError("Cell value must be a JSON string, finite number, boolean or null")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            finite = math.isfinite(value)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError("Cell value must be a finite number")
        if isinstance(value, int) and abs(value) > 999_999_999_999_999:
            raise ValueError("Integers longer than 15 digits must be supplied as literal strings")
    return value, False, style


def _dated(value, number_format: str | None):
    """Return the date or time that ISO text stands for in a cell that displays dates.

    JSON has no dates, and inspection reports a stored date as ISO text. Kept as text, that
    would look right while every calculation that uses the cell ignored it.
    """
    from openpyxl.styles.numbers import is_date_format

    if (
        not isinstance(value, str)
        or not _ISO_MOMENT.fullmatch(value)
        or not is_date_format(number_format)
    ):
        return value
    try:
        if "-" not in value:
            return time.fromisoformat(value)
        moment = datetime.fromisoformat(value)
    except ValueError:
        return value
    # Excel counts a day that never existed before this one, so earlier dates are ambiguous.
    return moment if moment >= datetime(1900, 3, 1) else value


def _keeps_text(previous, number_format: str | None) -> bool:
    """Whether a cell already holds a date or time as text, so a new one is written the same way."""
    return isinstance(previous, str) and _dated(previous, number_format) != previous


def _serial(value, epoch=None):
    from openpyxl.utils.datetime import WINDOWS_EPOCH, to_excel

    if isinstance(value, (datetime, time)):
        return to_excel(value, epoch or WINDOWS_EPOCH)
    return value


def shown_moment(value, number_format: str, epoch):
    """A stored number as the date or time its cell shows, in the form new dates are given in."""
    from openpyxl.styles.numbers import is_date_format, is_timedelta_format
    from openpyxl.utils.datetime import from_excel

    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not is_date_format(number_format)
        or is_timedelta_format(number_format)
    ):
        return value
    try:
        return _json_value(from_excel(value, epoch))
    except (ValueError, OverflowError):
        return value


def _sheet_name(value: str) -> str:
    _text(value, "Sheet name", 31)
    if (
        not value
        or re.search(r"[\[\]:*?/\\]", value)
        or value.startswith("'")
        or value.endswith("'")
    ):
        raise ValueError("Invalid sheet name")
    if value.casefold() == "history":
        raise ValueError("History is a reserved sheet name")
    return value


def _bounded(cells: dict) -> tuple[int, int]:
    max_row = max((r for r, _ in cells), default=0)
    max_col = max((c for _, c in cells), default=0)
    if len(cells) > MAX_CELLS or max_row * max_col > MAX_CELLS:
        raise WorkbookBeyondEditing(f"Sheet bounding area exceeds {MAX_CELLS} cells")
    return max_row, max_col


def _heading_ranges(ranges) -> dict:
    if not isinstance(ranges, list) or len(ranges) > 128:
        raise ValueError("merge_ranges must be a list of at most 128 horizontal ranges")
    merges = {}
    for ref in ranges:
        row, first, last_row, last = _print_range(ref)
        if row != last_row or first >= last:
            raise ValueError("Each merge must span adjacent columns on one row")
        if any(r == row and c <= last and end >= first for (r, c), end in merges.items()):
            raise ValueError("A merge cannot overlap another merge")
        merges[row, first] = last
    return merges


def _column_widths(given) -> dict[int, float]:
    """Widths in characters by column: a list from column A on, or {'B': 24, 'D:F': 12}."""
    if isinstance(given, list):
        if len(given) > MAX_COLUMNS:
            raise ValueError(f"column_widths can name at most {MAX_COLUMNS} columns")
        spans = [(column, column, width) for column, width in enumerate(given, 1)]
    elif isinstance(given, dict):
        spans = []
        for columns, width in given.items():
            ends = columns.split(":") if isinstance(columns, str) else []
            try:
                first, last = _position(ends[0] + "1")[1], _position(ends[-1] + "1")[1]
            except (IndexError, ValueError):
                first, last = 1, 0
            if len(ends) > 2 or first > last:
                raise ValueError("column_widths names columns by letter, such as 'B' or 'D:F'")
            spans.append((first, last, width))
    else:
        raise ValueError("column_widths is a list from column A on, or {'B': 24, 'D:F': 12}")
    for _, _, width in spans:
        if isinstance(width, bool) or not isinstance(width, (int, float)) or not 1 <= width <= 100:
            raise ValueError("A column width is a number of characters from 1 to 100")
    return {column: width for first, last, width in spans for column in range(first, last + 1)}


def _row_heights(heights, max_row) -> dict:
    if not isinstance(heights, dict) or any(
        not isinstance(row, str)
        or not re.fullmatch(r"[1-9][0-9]{0,4}", row)
        or int(row) > max_row
        or type(height) not in (int, float)
        or not 1 <= height <= 409
        for row, height in heights.items()
    ):
        raise ValueError("row_heights maps existing 1-based rows to heights of 1..409 points")
    return {int(row): height for row, height in heights.items()}


def workbook_create_spec_contract() -> dict:
    return {
        "required_keys": sorted(_WORKBOOK_CREATE_KEYS),
        "optional_keys": ["input_check"],
        "additional_keys": False,
        "guidance": (
            "Save example-shaped JSON to the create_call.spec path. "
            "Put any title in a worksheet cell, not a top-level title property."
        ),
    }


def _sheet_chart(item, where: str) -> tuple[charts.Chart, tuple[int, int] | None]:
    """One checked chart of a sheet, and the cell it is to begin at."""
    if not isinstance(item, dict):
        raise ValueError(f"{where} must be an object")
    chart = charts.parse(
        {key: value for key, value in item.items() if key != "anchor"}, where, ranges=True
    )
    return chart, _position(item["anchor"]) if "anchor" in item else None


def _without_marks(text: str) -> str:
    """Without accents and vowel signs, which stand on a letter and are part of it."""
    return "".join(char for char in text if not unicodedata.category(char).startswith("M"))


def _same_content(one: tuple, other: tuple) -> bool:
    """Whether two cells hold the same value or formula. True and 1 are equal only in Python."""
    return one[:2] == other[:2] and isinstance(one[0], bool) == isinstance(other[0], bool)


def _two_contents(clashes: list) -> str:
    """All cells with two different contents at once, so that one more attempt is enough."""

    def short(value) -> str:
        text = json.dumps(value, ensure_ascii=False)
        return text if len(text) <= 40 else text[:39] + "…"

    named = [
        f"{_cell_name(row, column)} ({short(first)} and {short(second)})"
        for (row, column), first, second in clashes[:10]
    ]
    more = f" and {len(clashes) - len(named)} more" if len(clashes) > len(named) else ""
    return (
        f"These cells are given twice with different contents: {', '.join(named)}{more}. Give "
        "each its value once, in rows or in cells. An entry in cells with only a format is laid "
        "over the value in rows."
    )


def _create_spec(spec: dict, beside: Collection[str] = ()) -> list[dict]:
    """The checked sheets; `beside` names those that a workbook they go into already has."""
    _object(spec, _WORKBOOK_CREATE_KEYS, "workbook")
    sheets = spec.get("sheets")
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= MAX_SHEETS:
        raise ValueError(f"sheets must contain between 1 and {MAX_SHEETS} worksheets")
    result, names, table_names = [], {name.casefold() for name in beside}, set()
    total_area = total_text = chart_count = 0
    for sheet in sheets:
        _object(
            sheet,
            {
                "name",
                "rows",
                "cells",
                "header_row",
                "column_widths",
                "row_heights",
                "merge_ranges",
                "freeze_panes",
                "tables",
                "page_setup",
                "charts",
            },
            "sheet",
        )
        name = _sheet_name(sheet.get("name"))
        if name.casefold() in names:
            raise ValueError("Sheet names must be unique ignoring case")
        names.add(name.casefold())
        cells = {}
        rows = sheet.get("rows", [])
        if not isinstance(rows, list) or len(rows) > MAX_ROWS:
            raise ValueError(f"rows must be a list of at most {MAX_ROWS} rows")
        for r, row in enumerate(rows, 1):
            if not isinstance(row, list) or len(row) > MAX_COLUMNS:
                raise ValueError(f"Each row must contain at most {MAX_COLUMNS} cells")
            for c, value in enumerate(row, 1):
                cells[r, c] = _cell(value)
        extra = sheet.get("cells", {})
        if not isinstance(extra, dict) or len(extra) > MAX_CELLS:
            raise ValueError("cells must be a bounded A1-keyed object")
        clashes = []
        # A format alone is laid over what the cell holds, whichever of the two comes first.
        for ref, value in sorted(extra.items(), key=lambda item: _only_format(item[1])):
            for pos, entry in cell_ranges.filled(ref, value, _position, MAX_CELLS - len(cells)):
                if _only_format(entry):
                    held, formula, style = cells.get(pos, (None, False, {}))
                    cells[pos] = held, formula, {**style, **_format(entry["format"])}
                    continue
                held, given = cells.get(pos, (None, False, {})), _cell(entry)
                # An empty place in a row is where a filled column goes. The same content said twice
                # is one cell, the second time mostly for its format.
                if held[0] in (None, "") or _same_content(held, given):
                    cells[pos] = (*given[:2], {**held[2], **given[2]})
                else:
                    clashes.append((pos, held[0], given[0]))
        if clashes:
            raise ValueError(_two_contents(clashes))
        widths = _column_widths(sheet.get("column_widths", []))
        area = _bounded(cells)
        merges = _heading_ranges(sheet.get("merge_ranges", []))
        for (r1, c1), c2 in merges.items():
            value, formula, style = cells.get((r1, c1), (None, False, {}))
            if value is None:
                first = _cell_name(r1, c1)
                raise ValueError(
                    f"The merge {first}:{_cell_name(r1, c2)} has no content in {first}. "
                    "Put its text there, or leave the merge out"
                )
            for column in range(c1 + 1, c2 + 1):
                covered, _, look = cells.pop((r1, column), (None, False, {}))
                # The merged cell has one look, the leftmost cell's. A format given to the whole
                # range is given to it too, so nothing but content could be hidden.
                style = {**look, **style}
                if covered not in (None, ""):
                    raise SpreadsheetAuthoringError(
                        "spreadsheet_merge_occupied",
                        f"A merge cannot cover a cell with content: {_cell_name(r1, column)}. "
                        "Put the content in the leftmost cell and leave the others empty",
                    )
            cells[r1, c1] = value, formula, style
            area = (area[0], max(area[1], c2))
        heights = _row_heights(sheet.get("row_heights", {}), area[0])
        raw_charts = sheet.get("charts", [])
        if not isinstance(raw_charts, list):
            raise ValueError("charts must be a list of chart objects")
        sheet_charts, chart_widths = [], {}
        # Listed chart values go beside the sheet's cells, one blank column apart.
        next_column = area[1] + 2 if area[1] else 1
        for number, item in enumerate(raw_charts, 1):
            chart_count += 1
            if chart_count > charts.MAX_CHARTS:
                raise ValueError(f"A workbook can hold at most {charts.MAX_CHARTS} charts")
            where = f"Sheet {name!r} chart {number}"
            chart, anchor = _sheet_chart(item, where)
            data = None
            if chart.inline:
                last_row = 1 + len(chart.categories)
                last_column = next_column + len(chart.series)
                if last_column > MAX_COLUMNS:
                    raise ValueError(
                        f"{where}: its values do not fit beside the sheet's cells; put them in "
                        "the sheet and give cell ranges"
                    )
                data = (1, next_column)
                if next_column not in widths:
                    longest = max(
                        len(str(item)) for item in (chart.x_title or "", *chart.categories)
                    )
                    chart_widths[next_column] = min(40, max(10, longest + 2))
                next_column = last_column + 2
                area = (max(area[0], last_row), max(area[1], last_column))
                total_text += sum(
                    len(text.encode("utf-8"))
                    for text in (
                        chart.x_title or "",
                        *(item.name for item in chart.series),
                        *(c for c in chart.categories if isinstance(c, str)),
                    )
                )
            sheet_charts.append({"chart": chart, "anchor": anchor, "data": data, "where": where})
        if area[0] * area[1] > MAX_CELLS:
            raise ValueError(f"Sheet bounding area exceeds {MAX_CELLS} cells")
        total_area += area[0] * area[1]
        total_text += sum(
            len(v.encode("utf-8")) for v, _, _ in cells.values() if isinstance(v, str)
        )
        if total_area > MAX_CELLS or total_text > MAX_TEXT:
            raise ValueError("Workbook exceeds total cell/text limits")
        header = sheet.get("header_row", False)
        if not isinstance(header, bool):
            raise ValueError("header_row must be boolean")
        freeze = _position(sheet["freeze_panes"]) if "freeze_panes" in sheet else None
        page_setup = _page_setup(sheet.get("page_setup", {}), allow_print_area=True)
        print_bounds = (
            _print_range(page_setup["print_area"]) if "print_area" in page_setup else None
        )
        if (
            print_bounds
            and not sheet_charts  # _print_charts_whole looks where they end.
            and (print_bounds[2] > area[0] or print_bounds[3] > area[1])
        ):
            raise ValueError(
                "page_setup.print_area must fit existing cells, which end at "
                + _cell_name(max(1, area[0]), max(1, area[1]))
            )
        tables = sheet.get("tables", [])
        if not isinstance(tables, list) or len(tables) > 32:
            raise ValueError("tables must be a list of at most 32 tables")
        normalized_tables = []
        for table in tables:
            _object(table, {"range", "name", "style"}, "table")
            bounds = _range(table.get("range"))
            r1, c1, r2, c2 = bounds
            if any(
                r1 <= row <= r2 and start <= c2 and end >= c1
                for (row, start), end in merges.items()
            ):
                raise ValueError("A merge cannot overlap a table")
            if r2 > area[0] or c2 > area[1]:
                raise ValueError("Table range must fit existing cells")
            tname = table.get("name")
            if (
                not isinstance(tname, str)
                or not re.fullmatch(r"[^\W\d][\w.]{0,254}", _without_marks(tname))
                # A1 to XFD1048576, and the same places as Excel's rows and columns (R1C1).
                or re.fullmatch(r"(?i:[a-z]{1,3}[0-9]+|r[0-9]*(?:c[0-9]*)?|c[0-9]*)", tname)
            ):
                raise ValueError(
                    "A table name takes letters, digits, _ and . without spaces, starts with a "
                    'letter or _, and can\'t look like a cell ("B12", "R1C1")'
                )
            if tname.casefold() in table_names:
                raise ValueError("Table names must be unique ignoring case")
            table_names.add(tname.casefold())
            style = table.get("style", "Table Style Medium 2")
            if not isinstance(style, str) or not re.fullmatch(
                r"Table Style (Light (?:[1-9]|1[0-9]|2[01])|Medium (?:[1-9]|1[0-9]|2[0-8])|Dark (?:[1-9]|1[01]))",
                style,
            ):
                raise ValueError("Unsupported table style")
            headers = [cells.get((r1, c), (None, False, {})) for c in range(c1, c2 + 1)]
            if any(not isinstance(v, str) or not v or f or len(v) > 255 for v, f, _ in headers):
                raise ValueError(
                    "Table headers must be nonempty literal text, at most 255 characters"
                )
            if len({v.casefold() for v, _, _ in headers}) != len(headers):
                raise ValueError("Table headers must be unique ignoring case")
            for other in normalized_tables:
                a, b, c, d = other["bounds"]
                if not (r2 < a or r1 > c or c2 < b or c1 > d):
                    raise ValueError("Table ranges must not overlap")
            normalized_tables.append(
                {
                    "bounds": bounds,
                    "name": tname,
                    "style": style,
                    "headers": [v for v, _, _ in headers],
                }
            )
        headings = {
            (r1, column)
            for r1, c1, _, c2 in (table["bounds"] for table in normalized_tables)
            for column in range(c1, c2 + 1)
        }
        cells = {
            pos: (value, formula, style)
            if formula or pos in headings
            else (_serial(_dated(value, style.get("number_format"))), formula, style)
            for pos, (value, formula, style) in cells.items()
        }
        # Resolve explicit formula sheet references before creating an output in a later pass.
        result.append(
            {
                "name": name,
                "cells": cells,
                "widths": widths,
                "heights": heights,
                "merges": merges,
                "freeze": freeze,
                "header": header,
                "tables": normalized_tables,
                "page_setup": page_setup,
                "charts": sheet_charts,
                "chart_column": next_column,
                "area": area,
                "chart_widths": chart_widths,
                "number_widths": {},
            }
        )
    _fit_number_columns(result)
    all_names = [*beside, *(sheet["name"] for sheet in result)]
    for sheet in result:
        _part_text_from_numbers(sheet)
        _fit_text_columns(sheet)
        _place_number_headings(sheet)
        _default_page(sheet)
        for place, (value, formula, style) in sheet["cells"].items():
            if formula:
                sheet["cells"][place] = (_formula_sheets(value, all_names), formula, style)
        _size_merged_rows(sheet)
    _chart_ranges(result)
    for sheet in result:
        if sheet["charts"]:
            _print_layout(sheet)
    return result


# The parts of a number format whose characters do not stand for a digit or a date field.
_FORMAT_LITERAL = re.compile(r'"[^"]*"|\\.|\[[^\]]*\]|_.|\*.')
_DATE_FIELD = re.compile(r"(?i)am/pm|a/p|y+|m+|d+|h+|s+")


def _number_characters(value: float, number_format: str) -> int:
    """About how many characters Excel shows for a number in a number format."""
    if number_format.strip().casefold() in {"", "general", "@"}:
        # Excel rounds the decimals of a General number to the column, but not its whole part.
        text = charts.general(value)
        return len(text) if abs(value) < 1e15 and float(value).is_integer() else min(len(text), 11)
    literals = 0

    def literal(match) -> str:
        nonlocal literals
        text = match[0]
        if text[0] == '"':
            literals += len(text) - 2
        elif text.startswith("[$"):
            literals += len(text[2:-1].split("-")[0])
        elif text[0] in "\\_":
            literals += 1
        elif text[0] == "[" and text[1:-1].lower().strip("hms") == "":
            literals += 3  # Hours beyond a day.
            return "h"
        return ""

    sections = _FORMAT_LITERAL.sub(lambda match: match[0].replace(";", ","), number_format)
    sections = sections.split(";")
    own_negative = value < 0 and len(sections) > 1 and sections[1]
    pattern = _FORMAT_LITERAL.sub(literal, sections[1] if own_negative else sections[0])
    pattern = pattern.replace("General", "0")
    if _DATE_FIELD.search(pattern):

        def field(match) -> str:
            text = match[0].lower()
            if len(text) >= 4 and text[0] in "md":
                return "x" * 11  # A full month or day name; "Σεπτεμβρίου" is a long one.
            return text if len(text) > 1 else text * 2

        return literals + len(_DATE_FIELD.sub(field, pattern))
    whole, _, decimals = pattern.partition(".")
    if "%" in pattern:
        value *= 100
    digits = max(len(str(int(abs(value)))), whole.count("0"))
    if re.search(r"[0#?],[0#?]", whole):
        digits += (digits - 1) // 3
    others = len(re.sub(r"[0#?,.]", "", pattern))
    fraction = len(re.sub(r"[^0#?]", "", decimals))
    return literals + others + digits + (fraction + 1 if fraction else 0) + (value < 0)


def _fit_number_columns(sheets: list[dict]) -> None:
    """Widen columns without a given width so that their numbers and dates can be read.

    Excel shows ### for a number that does not fit.
    """
    numbers = [
        abs(value)
        for sheet in sheets
        for value, formula, style in sheet["cells"].values()
        if not formula and type(value) in (int, float)
    ]
    # Results are not known yet. A total of every number is about the largest to expect.
    largest = min(sum(numbers), 1000 * max(numbers, default=0), 1e15)
    for sheet in sheets:
        for (row, column), (value, formula, style) in sheet["cells"].items():
            if column in sheet["widths"] or (row, column) in sheet["merges"]:
                continue
            number_format = style.get("number_format", "")
            if formula:
                if not number_format:
                    continue
                value = 10 if "%" in number_format else largest
            elif type(value) not in (int, float):
                continue
            bold = style.get("bold", sheet["header"] and row == 1)
            size = style.get("font_size", 11) / 11 * (1.1 if bold else 1)
            width = min(60, math.ceil(_number_characters(value, number_format) * size) + 2)
            if width > max(DEFAULT_COLUMN_CHARACTERS, sheet["number_widths"].get(column, 0)):
                sheet["number_widths"][column] = width


WIDEST_TEXT_COLUMN = 45


def _fit_text_columns(sheet: dict) -> None:
    """Widen columns without a given width so that the next cell doesn't cut their text off.

    Text with nothing on either side, such as a title above a table, runs over the empty cells
    and needs no width. The last cell of a row does: past the last column its text would leave
    the printed page. Text longer than a readable line wraps in its column instead.
    """
    from xlsxwriter.utility import cell_autofit_width

    cells, widths = sheet["cells"], sheet["number_widths"]
    headers = {
        (table["bounds"][0], column)
        for table in sheet["tables"]
        for column in range(table["bounds"][1], table["bounds"][3] + 1)
    }
    for (row, column), (value, formula, style) in cells.items():
        if formula or not isinstance(value, str) or column in sheet["widths"]:
            continue
        if (row, column) in sheet["merges"]:
            continue
        beside = (cells.get((row, column + step), (None,))[0] for step in (-1, 1))
        if all(neighbour is None for neighbour in beside) and (row, column) not in headers:
            continue
        bold = style.get("bold", sheet["header"] and row == 1) or (row, column) in headers
        scale = style.get("font_size", 11) / 11 * (1.1 if bold else 1)
        pixels = max(
            (
                # The measured alphabet is Latin; East Asian characters are twice as wide.
                cell_autofit_width(line)
                + 7 * sum(unicodedata.east_asian_width(char) in ("W", "F") for char in line)
                for line in value.splitlines()
            ),
            default=0,
        )
        pixels *= scale
        if (row, column) in headers:
            pixels += FILTER_BUTTON_PIXELS
        pixels += 9 * style.get("indent", 0)
        width = math.ceil((pixels - 5) / EXCEL_DIGIT) + 1
        if width > WIDEST_TEXT_COLUMN:
            width = WIDEST_TEXT_COLUMN
            style.setdefault("wrap", True)
        if width > max(DEFAULT_COLUMN_CHARACTERS, widths.get(column, 0)):
            widths[column] = width


def _part_text_from_numbers(sheet: dict) -> None:
    """Indent a column of text that follows a column of numbers. Numbers end where such text
    begins, so without the space "150.5" and "Good" read as one."""
    if _reads_from_right(sheet):
        return  # There, numbers end on the far side of the text after them.
    cells = sheet["cells"]

    def number(row, column):
        value, formula, style = cells.get((row, column), (None, False, {}))
        return (formula or type(value) in (int, float)) and "align" not in style

    texts = [
        (row, column, style)
        for (row, column), (value, formula, style) in cells.items()
        if isinstance(value, str)
        and value
        and not formula
        and "align" not in style
        and (row, column) not in sheet["merges"]
        and cells.get((row, column - 1), (None,))[0] is not None
    ]
    beside = {column for row, column, _ in texts if number(row, column - 1)}
    for _, column, style in texts:
        if column in beside:
            style["indent"] = 1


def _reads_from_right(sheet: dict) -> bool:
    """Whether the sheet's title or headings are in a right-to-left script: its first column then
    belongs at the right. Names and codes further down may well be in another script."""
    first, directions = None, []
    for (row, _), (value, formula, _) in sorted(sheet["cells"].items(), key=lambda cell: cell[0]):
        if formula or not isinstance(value, str) or (found := right_to_left(value)) is None:
            continue
        if row != (first := first or row):
            break
        directions.append(found)
    return directions.count(True) > directions.count(False)


def _heading_rows(sheet: dict) -> tuple[int, int] | None:
    """The rows (from 1) that say what the columns hold, to repeat on every printed page."""
    if sheet["header"]:
        return 1, 1
    if len(sheet["tables"]) == 1:
        first = sheet["tables"][0]["bounds"][0]
        return first, first
    return None


def _place_number_headings(sheet: dict) -> None:
    """Put the heading of a column of numbers above them, at the right. A table's own heading
    stays at the left, where its filter button does not cover it."""
    if not sheet["header"] or any(table["bounds"][0] == 1 for table in sheet["tables"]):
        return
    numbers, other = set(), set()
    for (row, column), (value, formula, style) in sheet["cells"].items():
        if row > 1 and value is not None:
            number = (formula or type(value) in (int, float)) and "align" not in style
            (numbers if number else other).add(column)
    for column in numbers - other:
        value, formula, style = sheet["cells"].get((1, column), (None, False, {}))
        if isinstance(value, str) and not formula:
            style.setdefault("align", "right")


def _default_page(sheet: dict) -> None:
    """Keep all columns of a sheet on one page's width when nobody chose how it prints."""
    if sheet["page_setup"].keys() - {"paper"} or sheet["charts"] or not sheet["cells"]:
        return
    last = max(column for _, column in sheet["cells"])
    width = sum(_column_pixels(sheet, column) for column in range(1, last + 1))
    if width <= PRINTABLE["portrait"][0]:
        return
    # A little smaller, a list stays upright, with more rows to a page.
    if width <= PRINTABLE["portrait"][0] / 0.75:
        sheet["page_setup"] |= {"orientation": "portrait", "fit_to_pages": [1, 0]}
    # Smaller than half its size, a page can't be read: such a sheet prints on several.
    elif width <= 2 * PRINTABLE["landscape"][0]:
        sheet["page_setup"] |= {"orientation": "landscape", "fit_to_pages": [1, 0]}


def _size_merged_rows(sheet: dict) -> None:
    """Excel does not auto-fit wrapped merged cells; an explicit author height takes precedence."""
    from xlsxwriter.utility import cell_autofit_width

    affected = {row for row, _ in sheet["merges"]} - sheet["heights"].keys()
    if not affected:
        return
    for (row, first), (value, formula, style) in sheet["cells"].items():
        if row not in affected:
            continue
        last = sheet["merges"].get((row, first), first)
        size = style.get("font_size", 11)
        lines = 1
        if isinstance(value, str) and not formula:
            width = max(1, sum(_column_pixels(sheet, col) for col in range(first, last + 1)) - 7)
            lines = 0
            for line in value.split("\n"):
                line_count, used = 1, 0
                if style.get(
                    "wrap", last > first or style.get("bold") or (row == 1 and sheet["header"])
                ):
                    for word in line.split():
                        pixels = max(1, (cell_autofit_width(word) - 7) * size / 11)
                        if used and used + pixels > width:
                            line_count += 1
                            used = 0
                        line_count += math.ceil(pixels / width) - 1
                        used += (pixels - 1) % width + 1 + 4 * size / 11
                lines += line_count
        height = min(409, max(15, math.ceil(lines * size * 1.35 + 2)))
        sheet["heights"][row] = max(sheet["heights"].get(row, 0), height)


def _chart_range(cell_range, sheet: dict, lookup: dict, where: str, what: str):
    """A chart range's sheet and its cells, in order; one row or one column."""
    target = lookup.get((cell_range.sheet or sheet["name"]).casefold())
    if target is None:
        raise ValueError(f"{where}: {what} {cell_range.text} names a sheet the workbook lacks")
    try:
        (r1, c1), (r2, c2) = _position(cell_range.first), _position(cell_range.last)
    except ValueError as error:
        raise ValueError(f"{where}: {what} {cell_range.text}: {error}") from None
    (r1, r2), (c1, c2) = sorted((r1, r2)), sorted((c1, c2))
    if r1 != r2 and c1 != c2:
        raise ValueError(f"{where}: {what} {cell_range.text} must be a single row or column")
    cells = [(r, c) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)]
    if len(cells) > charts.MAX_POINTS:
        raise ValueError(
            f"{where}: {what} {cell_range.text} has more than {charts.MAX_POINTS} cells"
        )
    return target, (r1, c1, r2, c2), cells


def _chart_numbers(target: dict, cells: list, where: str, what: str, *, pie: bool) -> None:
    """Cells a chart plots as numbers hold numbers or formulas (blank cells are gaps)."""
    from xlsxwriter.utility import xl_rowcol_to_cell

    for r, c in cells:
        value, formula, _ = target["cells"].get((r, c), (None, False, {}))
        if formula or value is None:
            continue
        reference = xl_rowcol_to_cell(r - 1, c - 1)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"{where}: {what} cell {reference} is not a number; the cells a chart plots "
                "must hold numbers or formulas"
            )
        if pie and value < 0:
            raise ValueError(
                f"{where}: a pie chart's values must not be negative ({reference} is {value})"
            )


def _chart_ranges(sheets: list[dict]) -> None:
    """Resolve each ranged chart's cells, and size every chart."""
    lookup = {sheet["name"].casefold(): sheet for sheet in sheets}
    for sheet in sheets:
        for entry in sheet["charts"]:
            chart, where = entry["chart"], entry["where"]
            if chart.inline:
                points = len(chart.categories)
            else:
                target, bounds, cells = _chart_range(
                    chart.categories, sheet, lookup, where, "categories"
                )
                if chart.chart == "scatter":
                    _chart_numbers(target, cells, where, "categories", pie=False)
                entry["categories"] = (target["name"], bounds)
                points = len(cells)
                entry["values"] = []
                for item in chart.series:
                    target, bounds, cells = _chart_range(
                        item.values, sheet, lookup, where, f"series {item.name!r} values"
                    )
                    if len(cells) != points:
                        raise ValueError(
                            f"{where}: series {item.name!r} has {len(cells)} values for "
                            f"{points} categories; give ranges of the same length"
                        )
                    _chart_numbers(
                        target,
                        cells,
                        where,
                        f"series {item.name!r} value",
                        pie=chart.chart == "pie",
                    )
                    entry["values"].append((target["name"], bounds))
                if points * len(chart.series) > charts.MAX_VALUES:
                    raise ValueError(
                        f"{where}: a chart holds at most {charts.MAX_VALUES} values in all its "
                        "series"
                    )
            # 600 x 360 pixels; horizontal bars get about 24 pixels per category.
            height = 360
            if chart.chart == "bar":
                height = max(height, 100 + 24 * points)
            entry["size"] = (CHART_WIDTH, height)


# Default column width and row height in pixels, and the printable area of a page at 96
# pixels per inch: the smaller of A4 and Letter, less the default margins (0.7 inch at the
# sides, 0.75 inch at the top and bottom).
COLUMN_PIXELS = 64
ROW_PIXELS = 20
CHART_WIDTH = 600
PRINTABLE = {"landscape": (921, 650), "portrait": (659, 912)}
# A column width counts characters of the workbook font's widest digit: 7 pixels for its
# 11 point Calibri in Excel. A renderer without that font draws every column with the font it
# substitutes, whose digits can be up to 0.64 em wide (DejaVu Sans, Verdana): about 9.4 pixels.
EXCEL_DIGIT = 7
WIDEST_DIGIT = 0.64 * 11 * 96 / 72
DEFAULT_COLUMN_CHARACTERS = 8.43
# Excel's filter button occupies part of a table header on screen.
FILTER_BUTTON_PIXELS = 16


def _column_pixels(sheet: dict, column: int, digit: float = EXCEL_DIGIT) -> int:
    """A column's width in pixels, as a renderer whose font has digits `digit` pixels wide
    sizes a width given in characters (Excel's own: 7)."""
    width = sheet["chart_widths"].get(column)
    if width is None:
        width = sheet["widths"].get(column)
    if width is None:
        width = sheet["number_widths"].get(column, DEFAULT_COLUMN_CHARACTERS)
    return int(width * (digit + 5) + 0.5) if width < 1 else int(width * digit + 0.5) + 5


def _chart_edge(sheet: dict, column: int, width: int, digit: float = EXCEL_DIGIT) -> int:
    """Where the last column a chart covers ends, in pixels from the sheet's left edge, as a
    renderer whose font has digits `digit` pixels wide draws the sheet: printing breaks pages
    between whole columns, and a chart keeps the columns Excel's widths give it."""
    left = sum(_column_pixels(sheet, c) for c in range(1, column))
    edge = left
    drawn = sum(_column_pixels(sheet, c, digit) for c in range(1, column))
    while edge < left + width:
        edge += _column_pixels(sheet, column)
        drawn += _column_pixels(sheet, column, digit)
        column += 1
    return drawn


def _print_charts_whole(sheet: dict, tops: list[int]) -> None:
    """Let the sheet's own print area take in the whole of each chart that starts in it, and end
    where the cells and charts end: nobody can tell beforehand which cells a chart will cover."""
    first_row, first_column, last_row, last_column = _print_range(sheet["page_setup"]["print_area"])
    end_row, end_column = sheet["area"]
    for entry in sheet["charts"]:
        row, column = entry["anchor"]
        width, height = entry["size"]
        right, below = column, row
        while (width := width - _column_pixels(sheet, right)) > 0:
            right += 1
        while tops[below] < tops[row - 1] + height:
            below += 1
        end_row, end_column = max(end_row, below), max(end_column, right)
        if first_row <= row <= last_row and first_column <= column <= last_column:
            last_row, last_column = max(last_row, below), max(last_column, right)
    last_row = max(first_row, min(last_row, end_row))
    last_column = max(first_column, min(last_column, end_column))
    sheet["page_setup"]["print_area"] = (
        f"{_cell_name(first_row, first_column)}:{_cell_name(last_row, last_column)}"
    )


def _print_layout(sheet: dict) -> None:
    """Place the sheet's charts so that none is cut by a page when printed.

    Charts stack beside the data. Unless the sheet sets its own fit or print area, the page
    is scaled so the sheet's width fits it, and a chart that would cross a page starts the
    next one (with a page break there, which a scaled page honours).
    """
    setup = sheet["page_setup"]
    own_layout = "fit_to_pages" in setup or "print_area" in setup
    orientation = setup.get("orientation", "landscape")
    # The page is scaled for the widest columns a renderer may draw, so no font it uses in
    # place of the workbook's pushes a chart past the page's edge.
    right = _chart_edge(sheet, sheet["chart_column"], CHART_WIDTH, WIDEST_DIGIT)
    for entry in sheet["charts"]:
        if entry["anchor"] is not None:
            right = max(
                right, _chart_edge(sheet, entry["anchor"][1], entry["size"][0], WIDEST_DIGIT)
            )
    page_height = None
    if not own_layout:
        # A small reserve keeps a page's content inside what a renderer fits on it.
        width, height = (size * 0.95 for size in PRINTABLE[orientation])
        scale = max(10, min(100, int(100 * width / right)))
        page_height = int(height * 100 / scale) // ROW_PIXELS * ROW_PIXELS
        sheet["print"] = {"orientation": orientation, "scale": scale, "breaks": []}
    # XlsxWriter positions native chart anchors in worksheet pixels, including custom row heights.
    from bisect import bisect_left, bisect_right

    tops = [0]

    def extend_to(pixel):
        while tops[-1] < pixel:
            points = sheet["heights"].get(len(tops), 15)
            tops.append(tops[-1] + max(1, int(points * 4 / 3)))

    page_first = 1

    def page_end():
        bottom = tops[page_first - 1] + page_height
        extend_to(bottom)
        return bisect_right(tops, bottom) - 1

    row = 1
    for entry in sheet["charts"]:
        if page_height:
            # Never taller than a page, with a free row at either edge.
            entry["size"] = (
                entry["size"][0],
                min(entry["size"][1], page_height - 3 * ROW_PIXELS),
            )
        if entry["anchor"] is not None:
            continue
        if page_height:
            end = page_end()
            while row > end or tops[row - 1] + entry["size"][1] + ROW_PIXELS > tops[end]:
                if row == page_first:
                    break  # A tall first row can leave no whole row for additional padding.
                sheet["print"]["breaks"].append(end)
                row = page_first = end + 1
                end = page_end()
                if tops[row] + entry["size"][1] + ROW_PIXELS <= tops[end]:
                    row += 1
        entry["anchor"] = (row, sheet["chart_column"])
        bottom = tops[row - 1] + entry["size"][1] + 2 * ROW_PIXELS
        extend_to(bottom)
        row = bisect_left(tops, bottom) + 1
    if page_height:
        end = page_end()
        while page_first <= end < row - 1:
            sheet["print"]["breaks"].append(end)
            page_first = end + 1
            end = page_end()
    if "print_area" in setup:
        for entry in sheet["charts"]:
            while len(tops) < entry["anchor"][0]:
                extend_to(tops[-1] + 1)
            extend_to(tops[entry["anchor"][0] - 1] + entry["size"][1])
        _print_charts_whole(sheet, tops)


def _formula_sheets(value: str, names: Collection[str]) -> str:
    """The formula with every sheet it takes cells from as one of ``names``, those of the workbook.

    A name that only looks like one of them, as with an invisible character, becomes that one."""
    from openpyxl.formula import Tokenizer
    from xlsxwriter.utility import quote_sheetname

    tokens = Tokenizer(value)
    changed = False
    for token in tokens.items:
        if token.type == "OPERAND" and token.subtype == "RANGE" and "!" in token.value:
            sheet, reference = token.value.rsplit("!", 1)
            if sheet.startswith("'") and sheet.endswith("'"):
                sheet = sheet[1:-1].replace("''", "'")
            found = name_meant(sheet, names)
            if found is None:
                raise ValueError(
                    f"Formula refers to missing sheet: {sheet!r}. "
                    f"The workbook has: {', '.join(map(repr, names))}"
                )
            if found.casefold() != sheet.casefold():
                token.value, changed = f"{quote_sheetname(found)}!{reference}", True
    return tokens.render() if changed else value


def _luminance(rgb: str) -> float:
    """Relative luminance of a six-digit sRGB color."""
    channels = [int(rgb[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    red, green, blue = linear
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def create(spec: dict, output: Path, workspace: Path) -> dict:
    sheets = _create_spec(spec)
    with output.open("xb") as stream:
        _write_workbook(sheets, stream)
    return {**inspect(output), "status": "created"}


_WRITER = {
    "strings_to_formulas": False,
    "strings_to_urls": False,
    "strings_to_numbers": False,
    "in_memory": True,
}


def _write_workbook(sheets: list[dict], stream) -> None:
    import xlsxwriter
    from xlsxwriter.utility import cell_autofit_width

    with xlsxwriter.Workbook(stream, _WRITER) as book:
        book.set_calc_mode("auto")
        for sheet in sheets:
            ws = book.add_worksheet(sheet["name"])
            if _reads_from_right(sheet):
                ws.right_to_left()
            page_setup = sheet["page_setup"]
            ws.set_paper(PAPERS[page_setup.get("paper", "A4")])
            if page_setup.get("orientation") == "landscape":
                ws.set_landscape()
            elif page_setup.get("orientation") == "portrait":
                ws.set_portrait()
            if "fit_to_pages" in page_setup:
                ws.fit_to_pages(*page_setup["fit_to_pages"])
            if "print_area" in page_setup:
                ws.print_area(page_setup["print_area"])
            for column, width in (*sheet["widths"].items(), *sheet["number_widths"].items()):
                ws.set_column(column - 1, column - 1, width)
            for row, height in sheet["heights"].items():
                ws.set_row(row - 1, height)
            if sheet["freeze"]:
                row, col = sheet["freeze"]
                ws.freeze_panes(row - 1, col - 1)
            table_headers = {}
            for table in sheet["tables"]:
                row, first, _, last = table["bounds"]
                for column in range(first, last + 1):
                    table_headers[row, column] = None
            for (r, c), (value, formula, style) in sheet["cells"].items():
                style = dict(style)
                in_table_header = (r, c) in table_headers
                if (in_table_header or (sheet["header"] and r == 1)) and (
                    "fill" in style and "font_color" not in style
                ):
                    # A native table may supply white text even on an explicit pale fill.
                    light = _luminance(style["fill"][1:]) + 0.05
                    style["font_color"] = "#000000" if light / 0.05 >= 1.05 / light else "#FFFFFF"
                if sheet["header"] and r == 1 and not in_table_header:
                    style = {"bold": True, "fill": "#183153", "font_color": "#FFFFFF", **style}
                # A title or header next to another cell or at a print boundary cannot
                # rely on overflowing into the next column. Let the reader fit its row.
                last = sheet["merges"].get((r, c), c)
                width = sum(_column_pixels(sheet, col) for col in range(c, last + 1))
                font_size = style.get("font_size", 11)
                if (
                    isinstance(value, str)
                    and not formula
                    and (style.get("bold") or in_table_header or last > c)
                    and "wrap" not in style
                    and max((cell_autofit_width(line) for line in value.splitlines()), default=0)
                    * font_size
                    / 11
                    + (FILTER_BUTTON_PIXELS if in_table_header else 0)
                    > width
                ):
                    style["wrap"] = True
                mapped = {
                    {
                        "fill": "bg_color",
                        "number_format": "num_format",
                        "wrap": "text_wrap",
                    }.get(k, k): v
                    for k, v in style.items()
                }
                fmt = book.add_format(mapped) if mapped else None
                if last > c:
                    # Write the actual anchor below with its original literal/formula type.
                    ws.merge_range(r - 1, c - 1, r - 1, last - 1, "", fmt)
                if in_table_header:
                    # add_table rewrites these cells. Give it the intended alignment
                    # and explicit format while letting Excel supply the table theme.
                    table_headers[r, c] = fmt
                if formula:
                    # Empty cache avoids presenting XlsxWriter's default zero as a result.
                    ws.write_formula(r - 1, c - 1, value, fmt, "")
                elif isinstance(value, str):
                    ws.write_string(r - 1, c - 1, value, fmt)
                elif value is None:
                    ws.write_blank(r - 1, c - 1, None, fmt)
                else:
                    ws.write(r - 1, c - 1, value, fmt)
            for entry in sheet["charts"]:
                _write_chart(book, ws, sheet, entry)
            if "print" in sheet:
                if sheet["print"]["orientation"] == "landscape":
                    ws.set_landscape()
                ws.set_print_scale(sheet["print"]["scale"])
                if sheet["print"]["breaks"]:
                    ws.set_h_pagebreaks(sheet["print"]["breaks"])
            if heading := _heading_rows(sheet):
                ws.repeat_rows(heading[0] - 1, heading[1] - 1)
            for table in sheet["tables"]:
                r1, c1, r2, c2 = table["bounds"]
                ws.add_table(
                    r1 - 1,
                    c1 - 1,
                    r2 - 1,
                    c2 - 1,
                    {
                        "style": table["style"],
                        "columns": [
                            {"header": h, "header_format": table_headers[r1, column]}
                            for column, h in enumerate(table["headers"], c1)
                        ],
                    },
                )
                # Set here: the library takes fewer names than Excel does, and leaves out the
                # whole table over one it doesn't take.
                ws.tables[-1]["name"] = table["name"]


def _write_charts(sheets: list[dict], stream) -> None:
    """The sheets' charts, with the bare values of the cells around them."""
    import xlsxwriter

    with xlsxwriter.Workbook(stream, _WRITER) as book:
        written = [book.add_worksheet(sheet["name"]) for sheet in sheets]
        for ws, sheet in zip(written, sheets, strict=True):
            for (row, column), (value, _, _) in sheet["cells"].items():
                if value is not None:
                    ws.write(row - 1, column - 1, value)
            for entry in sheet["charts"]:
                _write_chart(book, ws, sheet, entry)


def _literal_text(chart) -> None:
    """Keep chart text literal: XlsxWriter otherwise reads text like 'Q1!A1' as a cell."""
    resolve = chart._process_names
    chart._process_names = lambda name, formula: (
        (name, formula) if isinstance(name, str) else resolve(name, formula)
    )


def _only_percentages(plot) -> None:
    """Say what the labels leave out too: some programs show whatever isn't mentioned."""
    write = plot._write_show_percent

    def written() -> None:
        for name in ("LegendKey", "Val", "CatName", "SerName"):
            plot._xml_empty_tag(f"c:show{name}", [("val", 0)])
        write()
        plot._xml_empty_tag("c:showBubbleSize", [("val", 0)])

    plot._write_show_percent = written


def _write_chart(book, ws, sheet: dict, entry: dict) -> None:
    """A native Excel chart; listed values are written to cells first so it refers to them."""
    chart, name = entry["chart"], sheet["name"]
    number_format = (
        book.add_format({"num_format": chart.number_format}) if chart.number_format else None
    )
    if chart.inline:
        top, left = entry["data"][0] - 1, entry["data"][1] - 1
        bold = book.add_format({"bold": True})
        count = len(chart.categories)
        if chart.x_title:
            ws.write_string(top, left, chart.x_title, bold)
        for row, category in enumerate(chart.categories, top + 1):
            if isinstance(category, str):
                ws.write_string(row, left, category)
            else:
                ws.write_number(row, left, category)
        names, values = [], []
        for column, item in enumerate(chart.series, left + 1):
            ws.write_string(top, column, item.name, bold)
            for row, value in enumerate(item.values, top + 1):
                ws.write_number(row, column, value, number_format)
            names.append([name, top, column])
            values.append([name, top + 1, column, top + count, column])
        categories = [name, top + 1, left, top + count, left]
        if left + 1 in sheet["chart_widths"]:
            ws.set_column(left, left, sheet["chart_widths"][left + 1])
    else:

        def cells(reference):
            target, (r1, c1, r2, c2) = reference
            return [target, r1 - 1, c1 - 1, r2 - 1, c2 - 1]

        categories = cells(entry["categories"])
        values = [cells(reference) for reference in entry["values"]]
        names = [item.name for item in chart.series]
    plot = book.add_chart({"type": chart.chart})
    _literal_text(plot)
    for series_name, series_values in zip(names, values, strict=True):
        options = {"name": series_name, "categories": categories, "values": series_values}
        if chart.chart == "line":
            options["marker"] = {"type": "automatic"}
        elif chart.chart == "scatter":
            options["marker"] = {"type": "circle", "size": 7}
        elif chart.chart == "pie":
            options["data_labels"] = {"percentage": True}
            _only_percentages(plot)
        plot.add_series(options)
    plot.set_title({"name": chart.title} if chart.title else {"none": True})
    plot.set_legend({"position": "bottom"} if chart.legend else {"none": True})
    if chart.chart != "pie":
        category_axis = {"name": chart.x_title} if chart.x_title else {}
        value_axis = {"name": chart.y_title} if chart.y_title else {}
        if chart.number_format:
            value_axis["num_format"] = chart.number_format
        if chart.chart == "bar":
            # XlsxWriter's y axis is the vertical one: here the categories, read from the top.
            plot.set_y_axis({**category_axis, "reverse": True})
            plot.set_x_axis(value_axis)
        else:
            plot.set_x_axis(category_axis)
            plot.set_y_axis(value_axis)
    plot.set_size({"width": entry["size"][0], "height": entry["size"][1]})
    row, column = entry["anchor"]
    ws.insert_chart(row - 1, column - 1, plot, {"description": chart.title} if chart.title else {})


def _snapshot(source: Path) -> bytes:
    from . import office_format

    if office_format(source) != "xlsx":
        raise ValueError("Only .xlsx and .xlsm workbooks are supported")
    if source.stat().st_size > MAX_ZIP_BYTES:
        raise ValueError("Workbook exceeds compressed size limit")
    return source.read_bytes()


def _package(data: bytes, *, preservation_profile: bool = False) -> list[str]:
    """Check bounds before openpyxl parses the package; report edit-fidelity blockers."""
    blockers = set()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_PARTS or sum(i.file_size for i in infos) > MAX_ZIP_BYTES:
                raise ValueError(
                    "Workbook exceeds package expansion limit. Its cells can still be read: "
                    "inspect it with cells set to a sheet's name."
                )
            if len({i.filename for i in infos}) != len(infos):
                raise ValueError("Workbook contains duplicate package parts")
            if preservation_profile:
                from .preserved_cells import admitted_root_children

                if "xl/styles.xml" not in archive.namelist():
                    raise ValueError("The preserved-cells profile requires a styles part")
                raw_styles = archive.read("xl/styles.xml")
                if (
                    b"<!DOCTYPE" in raw_styles.upper()
                    or b"<!ENTITY" in raw_styles.upper()
                    or b"\x00" in raw_styles
                ):
                    raise ValueError(
                        "Workbook XML must not contain DTDs, entities or alternate encodings"
                    )
                dxfs = ET.fromstring(raw_styles).find(
                    "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}dxfs"
                )
                dxf_count = len(dxfs) if dxfs is not None else 0
            sheet_count = cell_count = total_area = filled_area = total_text = 0
            merged_area = element_count = 0
            for info in infos:
                if info.flag_bits & 1:
                    raise ValueError("Encrypted workbook parts are unsupported")
                name = info.filename
                if re.fullmatch(r"xl/charts/chart[0-9]+\.xml", name):
                    blockers.add("Unsupported by a full rewrite: charts")
                if not _PARTS.fullmatch(name):
                    blockers.add(f"Unsupported package part: {name}")
                if not name.endswith((".xml", ".rels")):
                    continue
                raw = archive.read(info)
                if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper() or b"\x00" in raw:
                    raise ValueError(
                        "Workbook XML must not contain DTDs, entities or alternate encodings"
                    )
                root = ET.fromstring(raw)
                if (
                    name.startswith("xl/")
                    and not name.endswith(".rels")
                    and not name.startswith("xl/theme/")
                ):
                    if any(
                        not e.tag.startswith(
                            "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
                        )
                        for e in root.iter()
                    ):
                        blockers.add("Unsupported spreadsheet XML namespace")
                admitted = (
                    admitted_root_children(name, root, dxf_count) if preservation_profile else set()
                )
                root_tag = root.tag.rsplit("}", 1)[-1]
                if root_tag in _ROOT_CHILDREN:
                    for child in root:
                        child_tag = child.tag.rsplit("}", 1)[-1]
                        if child_tag not in _ROOT_CHILDREN[root_tag] and child not in admitted:
                            blockers.add(f"Unsupported {root_tag} feature: {child_tag}")
                if name == "[Content_Types].xml":
                    if any(
                        "macroenabled" in str(e.attrib).lower() or "vba" in str(e.attrib).lower()
                        for e in root
                    ):
                        blockers.add("Unsupported by a full rewrite: macros")
                sheet = bool(re.fullmatch(r"xl/worksheets/sheet[0-9]+\.xml", name))
                positions = {}
                extent_row = extent_col = row_number = column_number = 0
                if sheet:
                    sheet_count += 1
                for element in root.iter():
                    element_count += 1
                    if element_count > 500_000:
                        raise ValueError("Workbook exceeds XML element limit")
                    tag = element.tag.rsplit("}", 1)[-1]
                    if tag in _UNSUPPORTED_ELEMENTS and element not in admitted:
                        blockers.add(f"Unsupported workbook feature: {tag}")
                    if (
                        tag == "Relationship"
                        and element.get("TargetMode", "").lower() == "external"
                    ):
                        blockers.add("External relationships are unsupported")
                    if tag == "definedName" and not _is_local_print_area(element, root):
                        blockers.add(
                            "Defined names other than local print areas and titles are unsupported for editing"
                        )
                    if tag == "r" and name == "xl/sharedStrings.xml":
                        blockers.add("Rich cell text is unsupported for editing")
                    if tag in {"t", "f", "v"}:
                        total_text += len((element.text or "").encode("utf-8"))
                    if tag == "f":
                        if element.get("t", "normal") != "normal":
                            blockers.add("Shared, array and data-table formulas are unsupported")
                        if element.text:
                            try:
                                _formula("=" + element.text)
                            except ValueError:
                                blockers.add("Workbook contains unsupported formulas")
                    if sheet and tag == "row":
                        row_number = int(element.get("r") or row_number + 1)
                        column_number = 0
                    if sheet and tag == "c":
                        # The format lets a writer leave the reference out: the next cell then.
                        pos = (
                            _position(element.get("r"))
                            if element.get("r")
                            else (row_number, column_number + 1)
                        )
                        column_number = pos[1]
                        if pos in positions:
                            raise ValueError("Worksheet contains duplicate cells")
                        positions[pos] = None
                        if any(e.tag.rsplit("}", 1)[-1] == "r" for e in element.iter()):
                            blockers.add("Rich cell text is unsupported for editing")
                    if sheet and tag == "dimension":
                        for ref in element.get("ref", "A1").split(":"):
                            row, col = _position(ref)
                            extent_row, extent_col = max(row, extent_row), max(col, extent_col)
                    if tag == "mergeCell":
                        refs = element.get("ref", "").split(":")
                        if len(refs) != 2:
                            raise ValueError("Invalid merged-cell range")
                        r1, c1 = _position(refs[0])
                        r2, c2 = _position(refs[1])
                        if r2 < r1 or c2 < c1:
                            raise ValueError("Invalid merged-cell range")
                        merged_area += (r2 - r1 + 1) * (c2 - c1 + 1)
                        if merged_area > MAX_CELLS:
                            raise ValueError("Workbook exceeds merged-cell area limit")
                        extent_row, extent_col = max(r2, extent_row), max(c2, extent_col)
                    if tag == "calculatedColumnFormula" or tag == "totalsRowFormula":
                        blockers.add("Table formulas are unsupported for editing")
                if sheet:
                    max_row, max_col = _bounded(positions)
                    total_area += max(max_row, extent_row) * max(max_col, extent_col)
                    filled_area += max_row * max_col
                    cell_count += len(positions)
            if filled_area > MAX_CELLS:
                raise WorkbookBeyondEditing(f"Workbook holds more than {MAX_CELLS} cells")
            if (
                not 1 <= sheet_count <= MAX_EXISTING_SHEETS
                or cell_count > MAX_CELLS
                or total_area > MAX_CELLS
                or total_text > MAX_TEXT
            ):
                raise ValueError("Workbook exceeds sheet/cell/text limits")
    except (zipfile.BadZipFile, ET.ParseError, RuntimeError) as exc:
        raise ValueError("Invalid XLSX package") from exc
    return sorted(blockers)


# The modules that call warnings.warn about what openpyxl drops or replaces while it reads.
_OPENPYXL_READERS = (
    "openpyxl.packaging.custom",
    "openpyxl.packaging.relationship",
    "openpyxl.reader.drawings",
    "openpyxl.reader.excel",
    "openpyxl.reader.workbook",
    "openpyxl.styles.stylesheet",
    "openpyxl.workbook.child",
    "openpyxl.worksheet._reader",
    "openpyxl.worksheet.header_footer",
)
_openpyxl_notices: ContextVar[list[str] | None] = ContextVar("openpyxl_notices", default=None)


def _openpyxl_warn(message, category=None, stacklevel=1, source=None):
    notices = _openpyxl_notices.get()
    if notices is None:
        warnings.warn(message, category, stacklevel + 1, source)
    else:
        notices.append(str(message))


@cache
def _hear_openpyxl() -> None:
    """Let ``_load`` hear openpyxl's notices about its own workbook, and nothing else.

    ``warnings.catch_warnings`` changes the whole process. Recording there also catches what
    garbage collection and other threads report, which refuses a good workbook. And another
    thread that uses it meanwhile (FastAPI does for every answer) takes the recorder away, so
    a notice about lost content goes unheard.
    """
    for name in _OPENPYXL_READERS:
        module = importlib.import_module(name)
        if hasattr(module, "warn"):
            module.warn = _openpyxl_warn
        else:
            module.warnings = SimpleNamespace(warn=_openpyxl_warn)


def _load(data: bytes):
    from openpyxl import load_workbook

    _hear_openpyxl()
    heard: list[str] = []
    listening = _openpyxl_notices.set(heard)
    try:
        book = load_workbook(io.BytesIO(data), data_only=False, keep_links=False)
    except Exception as exc:
        raise ValueError("Workbook cannot be safely read by openpyxl") from exc
    finally:
        _openpyxl_notices.reset(listening)
    notes = ["openpyxl reported unsupported or lossy content"] if heard else []
    if any(
        isinstance(cell.value, float) and not math.isfinite(cell.value)
        for ws in book.worksheets
        for row in ws.iter_rows()
        for cell in row
    ):
        notes.append("Non-finite numeric values are unsupported for editing")
    return book, notes


def _json_value(value):
    if isinstance(value, float) and not math.isfinite(value):
        return {"non_finite_number": str(value)}
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return {"duration_seconds": value.total_seconds()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return {"unsupported_type": type(value).__name__}


def _stored_column_pixels(ws) -> list[float]:
    # Stored OOXML widths already include the padding which set_column adds.
    default = ws.sheet_format.defaultColWidth
    widths = [default * EXCEL_DIGIT if default else 64.0] * ws.max_column
    for dim in ws.column_dimensions.values():
        if dim.min and dim.max and dim.width is not None:
            for column in range(max(1, dim.min), min(dim.max, len(widths)) + 1):
                widths[column - 1] = 0.0 if dim.hidden else dim.width * EXCEL_DIGIT
    return widths


def _heading_overflows(cell, widths, merged_ends, table_headers) -> bool:
    key = (cell.row, cell.column)
    if not (
        cell.data_type == "s"
        and isinstance(cell.value, str)
        and (key in table_headers or (cell.font.bold and cell.fill.patternType == "solid"))
        and not cell.alignment.wrap_text
        and not cell.alignment.shrink_to_fit
        and not cell.alignment.text_rotation
    ):
        return False
    from xlsxwriter.utility import cell_autofit_width

    end_column = merged_ends.get(key, cell.column)
    width = sum(widths[cell.column - 1 : end_column])
    required = max((cell_autofit_width(line) for line in cell.value.splitlines()), default=0)
    return 0 < width < required * (cell.font.sz or 11) / 11 + table_headers.get(key, 0)


def _header_contrast(cell, in_table: bool) -> dict | None:
    """Only use solid, untinted direct sRGB. Excel can supply a table's actual font color."""
    if cell.data_type != "s" or not cell.value or not (in_table or cell.font.bold):
        return None
    fill = cell.fill
    if (
        getattr(fill, "patternType", None) != "solid"
        or fill.fgColor.type != "rgb"
        or fill.fgColor.tint
    ):
        return None
    background = fill.fgColor.rgb[-6:]
    font = cell.font.color
    if font is None or font.type != "rgb" or font.tint:
        return {"reason": "theme_dependent", "fill": "#" + background} if in_table else None
    foreground = font.rgb[-6:]
    dark, light = sorted((_luminance(foreground), _luminance(background)))
    ratio = (light + 0.05) / (dark + 0.05)
    minimum = 3 if (cell.font.sz or 11) >= (14 if cell.font.bold else 18) else 4.5
    if ratio >= minimum:
        return None
    return {
        "reason": "low_contrast",
        "font": "#" + foreground,
        "fill": "#" + background,
        "ratio": round(ratio, 3),
        "minimum": minimum,
    }


def _printed_table_continuations(ws) -> list[dict]:
    """Locate record-shaped rows immediately below both a printed area and a native table."""
    from openpyxl.worksheet.cell_range import CellRange
    from openpyxl.worksheet.print_settings import PrintArea

    if not ws.print_area or not ws.tables or ws.sheet_state != "visible":
        return []
    areas = PrintArea.from_string(ws.print_area).ranges
    if len(areas) != 1:
        return []
    area = next(iter(areas))
    last_row = min(ws.max_row, MAX_ROWS)
    if area.max_row >= last_row:
        return []
    ranges = {table.name: CellRange(table.ref) for table in ws.tables.values()}
    found = []

    def record_shape(row, body):
        cells = (ws.cell(row, col) for col in range(body.min_col, body.max_col + 1))
        return tuple(
            ("number" if cell.data_type in ("n", "f") else cell.data_type)
            if cell.value is not None
            else None
            for cell in cells
        )

    for table in ws.tables.values():
        body = ranges[table.name]
        if (
            table.totalsRowCount
            or table.totalsRowShown
            or body.max_row <= body.min_row
            or body.max_col > MAX_COLUMNS
            or body.max_row != area.max_row
            or not body.issubset(area)
        ):
            continue

        shape = record_shape(body.max_row, body)
        if not shape[0] or sum(kind is not None for kind in shape) < 2:
            continue
        through = body.max_row
        while through < last_row and record_shape(through + 1, body) == shape:
            through += 1
        if through == body.max_row:
            continue
        extended = CellRange(
            min_col=body.min_col, min_row=body.min_row, max_col=body.max_col, max_row=through
        )
        if any(
            not extended.isdisjoint(other) for name, other in ranges.items() if name != table.name
        ):
            continue
        printed = CellRange(
            min_col=area.min_col, min_row=area.min_row, max_col=area.max_col, max_row=through
        )
        found.append(
            {
                "sheet": ws.title,
                "table": table.name,
                "table_range": body.coord,
                "print_area": area.coord,
                "first_outside_row": body.max_row + 1,
                "through_row": through,
                "extended_table": extended.coord,
                "extended_print_area": printed.coord,
            }
        )
    return found


def _inspection(data: bytes, book, blockers: list[str]) -> dict:
    from openpyxl.utils.cell import range_boundaries

    preview_left, text_left = MAX_PREVIEW_CELLS, MAX_PREVIEW_TEXT
    sheets, total_cells, formula_count = [], 0, 0
    sheet_charts = charts.xlsx_charts(data)
    heading_count, heading_examples = 0, []
    contrast_count, contrast_examples = 0, []
    print_continuations = []
    for ws in book.worksheets:
        # Preflight bounded both dimensions and area; iter_rows cannot expand an
        # adversarial A1:XFD1048576 worksheet here.
        cells, count, formulas, next_row = [], 0, 0, None
        widths = _stored_column_pixels(ws)
        check_colors = not ws.conditional_formatting
        print_continuations.extend(_printed_table_continuations(ws))
        table_headers = {}
        for table in ws.tables.values():
            if table.headerRowCount:
                first, row, last, _ = range_boundaries(table.ref)
                for column in range(first, min(last, len(widths)) + 1):
                    table_headers[row, column] = FILTER_BUTTON_PIXELS if table.autoFilter else 0
        merged_ends = {
            (area.min_row, area.min_col): area.max_col for area in ws.merged_cells.ranges
        }
        for row in ws.iter_rows():
            dimension = ws.row_dimensions.get(row[0].row)
            visible_row = ws.sheet_state == "visible" and not (dimension and dimension.hidden)
            for cell in row:
                if cell.value is None and not cell.has_style:
                    continue
                count += 1
                is_formula = cell.data_type == "f"
                formulas += is_formula
                if check_colors and visible_row and widths[cell.column - 1]:
                    issue = _header_contrast(cell, (cell.row, cell.column) in table_headers)
                    if issue:
                        contrast_count += 1
                        if len(contrast_examples) < 20:
                            contrast_examples.append(
                                {"sheet": ws.title, "cell": cell.coordinate, **issue}
                            )
                if visible_row and _heading_overflows(cell, widths, merged_ends, table_headers):
                    heading_count += 1
                    if len(heading_examples) < 20:
                        heading_examples.append({"sheet": ws.title, "cell": cell.coordinate})
                if preview_left <= 0 or text_left <= 0:
                    next_row = next_row or cell.row
                    continue
                value = _json_value(cell.value)
                truncated = isinstance(value, str) and len(value) > min(512, text_left)
                if isinstance(value, str):
                    value = value[: min(512, text_left)]
                    text_left -= len(value)
                cells.append(
                    {
                        "cell": cell.coordinate,
                        "formula" if is_formula else "value": value,
                        "data_type": cell.data_type,
                        "number_format": cell.number_format,
                        **(
                            {"font_size": cell.font.sz}
                            if cell.font.sz and cell.font.sz != 11
                            else {}
                        ),
                        **({"text_truncated": True} if truncated else {}),
                    }
                )
                preview_left -= 1
        merged = sorted(ws.merged_cells.ranges, key=lambda span: (span.min_row, span.min_col))
        heights = [
            (row, dim.height)
            for row, dim in sorted(ws.row_dimensions.items())
            if dim.height is not None
        ]
        sheets.append(
            {
                "name": ws.title,
                "rows": ws.max_row,
                "columns": ws.max_column,
                "cell_count": count,
                "formula_count": formulas,
                "cells": cells,
                "cells_truncated": len(cells) < count,
                # What to pass as cells to read on.
                **({"next_cells": f"{ws.title}!{next_row}:{ws.max_row}"} if next_row else {}),
                "tables": [{"name": t.name, "range": t.ref} for t in ws.tables.values()],
                "charts": sheet_charts.get(ws.title, []),
                "layout": {
                    "print_area": ws.print_area or None,
                    "merge_ranges": [span.coord for span in merged[:20]],
                    "row_heights": dict(heights[:20]),
                    "truncated": len(merged) > 20 or len(heights) > 20,
                },
            }
        )
        total_cells += count
        formula_count += formulas
    return {
        "format": "xlsx",
        "source_sha256": hashlib.sha256(data).hexdigest(),
        "sheet_count": len(sheets),
        "cell_count": total_cells,
        "formula_count": formula_count,
        "heading_fit": {"count": heading_count, "examples": heading_examples},
        "header_contrast": {"count": contrast_count, "examples": contrast_examples},
        "print_coverage": {"count": len(print_continuations), "examples": print_continuations[:20]},
        "sheets": sheets,
        "editable": not blockers,
        "edit_blockers": sorted(set(blockers)),
        **({"editing": cell_editing.CELLS_ONLY} if blockers and _cells_editable(data) else {}),
        "needs_recalculation": bool(formula_count),
        "formula_results": "not_calculated",
        "cached_values": "not_read_or_trusted",
        "visual_review": "not_performed",
    }


def _cells_editable(data: bytes) -> bool:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return cell_editing.problem(archive.namelist()) is None


def inspect(source: Path) -> dict:
    from .cell_reading import overview

    data = _snapshot(source)
    try:
        blockers = _package(data)
    except WorkbookBeyondEditing as exc:
        # The limits are those of an edit. Reading goes a part at a time and has none on length.
        return overview(data, str(exc))
    book, notes = _load(data)
    try:
        return {**_inspection(data, book, blockers + notes), "status": "inspected"}
    finally:
        book.close()


def _apply_style(cell, style: dict) -> None:
    from openpyxl.styles import PatternFill

    if any(key in style for key in {"bold", "italic", "font_color", "font_size"}):
        font = copy(cell.font)
        if "bold" in style:
            font.bold = style["bold"]
        if "italic" in style:
            font.italic = style["italic"]
        if "font_size" in style:
            font.sz = style["font_size"]
        if "font_color" in style:
            font.color = style["font_color"][1:]
        cell.font = font
    if "fill" in style:
        cell.fill = PatternFill("solid", fgColor=style["fill"][1:])
    if "number_format" in style:
        cell.number_format = style["number_format"]
    if "align" in style or "wrap" in style:
        alignment = copy(cell.alignment)
        if "align" in style:
            alignment.horizontal = style["align"]
        if "wrap" in style:
            alignment.wrap_text = style["wrap"]
        cell.alignment = alignment


def _evidence_cell(cell) -> dict:
    value = _json_value(cell.value)
    entry = {"type": cell.data_type, "value": value}
    if isinstance(value, str) and len(value) > 160:
        entry.update(value=value[:160], text_truncated=True)
    if cell.number_format and cell.number_format != "General":
        entry["number_format"] = cell.number_format[:128]
    return entry


def saved_values(path, locations, *, without_new_sheets: bool = False):
    """Read selected cells from checked XLSX bytes without trusting worksheet dimension hints."""
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        values = {}
        for name, wanted in locations.items():
            if name not in book.sheetnames:
                if without_new_sheets:
                    continue
                raise ValueError("Checked cell must name an existing worksheet exactly")
            rows, columns = zip(*(_position(ref) for ref in wanted), strict=True)
            for row in book[name].iter_rows(
                min_row=min(rows), max_row=max(rows), min_col=min(columns), max_col=max(columns)
            ):
                for cell in row:
                    if getattr(cell, "coordinate", None) in wanted:
                        values[name, cell.coordinate] = cell
        return values
    finally:
        book.close()


def formula_changes(source: Path, output: Path, calculation: dict) -> dict:
    """Compare saved display values only at addresses actually calculated this operation."""
    from decimal import Decimal

    locations = {}
    for record in calculation["results"]:
        locations.setdefault(record["sheet"], set()).add(record["cell"])

    before = saved_values(source, locations, without_new_sheets=True)
    after = saved_values(output, locations)
    examples = []
    changed = missing = 0
    for key, current in after.items():
        previous = before.get(key)
        if previous is None or previous.value is None:
            missing += 1
            continue
        if previous.data_type == current.data_type and (
            previous.value == current.value
            # Excel and LibreOffice can differ in the last digit of a number they save.
            or (
                type(previous.value) in (int, float)
                and type(current.value) in (int, float)
                and math.isclose(previous.value, current.value, rel_tol=1e-12)
            )
        ):
            continue
        changed += 1
        if len(examples) < MAX_CHANGE_EXAMPLES:
            example = {
                "sheet": key[0],
                "cell": key[1],
                "previous": _evidence_cell(previous),
                "current": _evidence_cell(current),
            }
            if (
                previous.data_type == current.data_type == "n"
                and previous.number_format == current.number_format
                and type(previous.value) in (int, float)
                and type(current.value) in (int, float)
            ):
                example["numeric_difference"] = str(
                    Decimal(str(current.value)) - Decimal(str(previous.value))
                )
            examples.append(example)
    return {
        "basis": "Previous values are the displays saved in the source, which was not recalculated here. Current values come from the recalculated output.",
        "compared": len(after) - missing,
        "source_value_unavailable": missing,
        "changed": changed,
        "unexamined": calculation["formula_count"] - len(after),
        "examples": examples,
        "examples_truncated": changed > len(examples),
    }


def _edit_layout(ws, change: dict, printed: str) -> None:
    """`printed` is the print area before the edit: it may have grown with its list since."""
    from openpyxl.utils.cell import range_boundaries
    from openpyxl.worksheet.cell_range import CellRange

    merges = _heading_ranges(change.get("merge_ranges", []))
    heights = _row_heights(change.get("row_heights", {}), ws.max_row)
    if not merges and not heights and "extend_print_area" not in change:
        raise ValueError("A layout change requires a merge, row height or print area extension")
    tables = [CellRange(table.ref) for table in ws.tables.values()]
    for (row, first), last in merges.items():
        if row * last > MAX_CELLS or ws.cell(row, first).value is None:
            raise ValueError("Each merge requires a bounded span with content in its leftmost cell")
        span = CellRange(min_row=row, max_row=row, min_col=first, max_col=last)
        if span in ws.merged_cells.ranges:
            continue
        if any(not span.isdisjoint(other) for other in (*ws.merged_cells.ranges, *tables)):
            raise ValueError("A merge cannot overlap a table or an existing merge")
        for column in range(first + 1, last + 1):
            cell = ws.cell(row, column)
            if cell.value is not None or cell.comment or cell.hyperlink:
                raise SpreadsheetAuthoringError(
                    "spreadsheet_merge_occupied",
                    "A merge cannot cover an existing value, link or comment",
                )
        ws.merge_cells(span.coord)
    for row, height in heights.items():
        ws.row_dimensions[row].height = height
    if "extend_print_area" in change:
        ref = change["extend_print_area"]
        _, _, last_row, last_col = _print_range(ref)
        if not ws.print_area:
            return  # The whole sheet is printed anyway.
        if last_row > ws.max_row or last_col > ws.max_column:
            raise ValueError("Only extend an existing print area within the sheet's used cells")
        areas = [list_growth.one_area(area) for area in (printed, ws.print_area)]
        if None in areas:
            raise ValueError("This sheet's print area is no single range, so it can't be extended")
        ws.print_area = list_growth.printed_with(range_boundaries(ref), *areas)


def epoch(from_1904: bool):
    from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH

    return MAC_EPOCH if from_1904 else WINDOWS_EPOCH


def wants_calculation(workbook) -> bool:
    """Whether the workbook has its results worked out again as it opens."""
    settings = workbook.find("{*}calcPr")
    return settings is not None and settings.get("fullCalcOnLoad") in ("1", "true")


def cell_change(change, names: Collection[str] = ()) -> tuple[object, bool, dict]:
    """The checked value, whether it is a formula, and the format of one cell's change."""
    _object(change, {"sheet", "cell", "value", "formula", "format", "format_like"}, "change")
    _position(change.get("cell"))
    if "value" in change or "formula" in change:
        return _cell(
            {k: v for k, v in change.items() if k not in {"sheet", "cell", "format_like"}}, names
        )
    style = _format(change.get("format", {}))
    if not style and "format_like" not in change:
        raise ValueError("A formatting-only change requires a nonempty format")
    return None, False, style


def written_cells(changes: list) -> list[tuple[str, str]]:
    """The (sheet, cell) pairs that checked changes gave a value or a formula."""
    new, others, _ = workbook_additions.split(changes)
    return [
        (sheet["name"], _cell_name(row, column))
        for sheet in new
        for row, cells in enumerate(sheet.get("rows", ()), 1)
        for column in range(1, len(cells) + 1)
    ] + [
        (change["sheet"], change["cell"])
        for change in cell_ranges.expand(others, _position, MAX_CELLS)
        if "cell" in change and ("value" in change or "formula" in change)
    ]


def formulas_kept_as_text(sheets: list, changes: list = ()) -> str | None:
    """Says which texts written by a checked request read like formulas, and what to do.

    A text is kept as it is given, so "=SUM(B2:B9)" shows those characters and no sum. That can
    be meant, in a list of formulas for example; more often a formula was.
    """
    new, others, _ = workbook_additions.split(changes)
    written = [
        (sheet["name"], _cell_name(row, column), value)
        for sheet in [*sheets, *new]
        for row, cells in enumerate(sheet.get("rows", ()), 1)
        for column, value in enumerate(cells, 1)
    ]
    written += [
        (sheet["name"], cell, value)
        for sheet in [*sheets, *new]
        for cell, value in sheet.get("cells", {}).items()
    ]
    written += [
        (change["sheet"], change["cell"], change["value"])
        for change in cell_ranges.expand(others, _position, MAX_CELLS)
        if "cell" in change and "value" in change
    ]
    found = []
    for sheet, cell, value in written:
        text = value.get("value") if isinstance(value, dict) else value
        if not isinstance(text, str) or not text.startswith("="):
            continue
        try:
            _formula(text)
        except UnsupportedFormula:
            pass
        except ValueError:
            continue
        found.append(f"{sheet}!{cell} {text[:80]}")
    if not found:
        return None
    return (
        f"{len(found)} of the texts written here read like formulas, but they are plain text: the "
        "sheet shows the characters and no result. For a formula write "
        '{"formula": "=..."} in place of the text, also inside rows. ' + "; ".join(found[:5]) + "."
    )


def _feature(blocker: str) -> str | None:
    """The feature a blocker names, without package parts, which say nothing to a reader."""
    if not blocker.startswith("Unsupported ") or ": " not in blocker:
        return None
    name = blocker.rsplit(": ", 1)[1]
    return None if "/" in name else name


def _edit_in_place(data: bytes, changes: list, blockers: list) -> tuple[bytes, dict]:
    """Change only the cells of a workbook that a resave through openpyxl would damage."""
    changes_by_cell = cell_ranges.expand(changes, _position, MAX_CELLS)
    print_areas = [
        change
        for change in changes_by_cell
        if isinstance(change, dict) and set(change) == {"sheet", "extend_print_area"}
    ]
    changes_by_cell = [change for change in changes_by_cell if change not in print_areas]
    refused = sorted(
        {
            str(key)
            for change in changes_by_cell
            if isinstance(change, dict) and "cell" not in change
            for key in change
            if key not in ("sheet", "extend_print_area")
        }
    )
    if refused:
        features = sorted({name for item in blockers if (name := _feature(item))})
        raise ValueError(
            f"Leave {', '.join(refused)} out of the spec and run the edit again. "
            f"{cell_editing.CELLS_ONLY} Rows written directly below a table join it by "
            f"themselves. It has: {', '.join(features) or 'features of its own program'}."
        )
    result, evidence = cell_editing.edit(data, changes_by_cell, sys.modules[__name__], print_areas)
    return result, {
        "edit_profile": cell_editing.PROFILE,
        "formula_count": evidence["formula_count"],
        "results_kept": evidence["results_kept"],
        "added_cells": evidence["added_cells"],
        "left_out_cells": evidence["left_out_cells"],
        **{
            key: evidence[key]
            for key in ("extended_tables", "rows_outside_tables", "extended_ranges", "looks_lost")
            if evidence.get(key)
        },
        "cell_edits": evidence["cell_edits"],
    }


def _extend_tables(book, before: dict) -> tuple[list[dict], list[dict]]:
    """Take rows written directly below a table into it, as the in-place edit does. The second
    list names rows of totals that stay outside."""
    extended, left_out = [], []
    for ws in book.worksheets:
        merged = cell_editing.Areas(area.bounds for area in ws.merged_cells.ranges)

        def now(row: int, column: int, ws=ws):
            # Reading ws.cell would create the cell, and with it a longer sheet.
            cell = ws._cells.get((row, column))
            return None if cell is None else cell.value

        def held_before(row: int, column: int, ws=ws, now=now):
            key = (ws.title, row, column)
            return before[key] if key in before else now(row, column)

        for table in ws.tables.values():
            if table.totalsRowCount or table.tableType == "queryTable":
                continue
            top, left, bottom, right = _range(table.ref)
            last, total = cell_ranges.rows_joining_table(
                (left, top, right, bottom),
                held_before,
                now,
                lambda row, column, ws=ws: (ws.title, row, column) in before,
                lambda row, column, merged=merged: merged.at(row, column) is not None,
                sheet=ws.title,
            )
            if total:
                left_out.append(cell_ranges.outside(ws.title, table.name, last + 1))
            if last > bottom:
                first = table.ref.partition(":")[0]
                table.ref = f"{first}:{_cell_name(last, right)}"
                if table.autoFilter:
                    table.autoFilter.ref = table.ref
                extended.append({"sheet": ws.title, "table": table.name, "range": table.ref})
    return extended, left_out


def _extend_print_areas(book, before: dict, given: set[str]) -> list_growth.Growth:
    """Print the rows written directly below a printed list too, but for the sheets whose area
    the edit gives itself."""
    lists = {}
    for ws in book.worksheets:
        if ws.title in given or not ws.print_area or ws.protection.sheet:
            continue
        merged = cell_editing.Areas(area.bounds for area in ws.merged_cells.ranges)

        def now(row: int, column: int, ws=ws):
            cell = ws._cells.get((row, column))
            return None if cell is None else cell.value

        lists[ws.title] = list_growth.Lists(
            ws.title,
            lambda row, column, ws=ws, now=now: (
                before[key] if (key := (ws.title, row, column)) in before else now(row, column)
            ),
            now,
            lambda row, column, ws=ws: (ws.title, row, column) in before,
            lambda row, column, merged=merged: merged.at(row, column) is not None,
        )
    growth = list_growth.Growth(lists)
    for name in lists:
        area = growth.places(book[name].print_area, name, printed=True)
        if area != book[name].print_area:
            book[name].print_area = area.replace("$", "").rpartition("!")[2]
            growth.grown.append({"sheet": name, "what": "print area", "range": area})
    return growth


def edit(source: Path, spec: dict, output: Path, workspace: Path) -> dict:
    _object(spec, {"expected_source_sha256", "changes", "profile"}, "edit")
    if "profile" in spec and spec["profile"] != "preserve_package_cells":
        raise ValueError("Unknown XLSX edit profile")
    expected = spec.get("expected_source_sha256")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("expected_source_sha256 from inspect is required")
    if source.resolve() == output.resolve() or (output.exists() and source.samefile(output)):
        raise ValueError("Editing must write a separate output; the original is never overwritten")
    data = _snapshot(source)
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Source is stale: expected_source_sha256 does not match")
    if spec.get("profile") == "preserve_package_cells":
        from . import preserved_cells

        return preserved_cells.edit(source, data, expected, spec.get("changes"), output)
    _package(data)
    changes = spec.get("changes")
    if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_CELLS:
        raise ValueError("changes must be a nonempty bounded list")
    # A new sheet comes first, so that the other changes can use it; a chart comes last, so
    # that it can show what they wrote.
    new, others, extra = workbook_additions.split(changes)
    this = sys.modules[__name__]
    result = workbook_additions.add_sheets(data, new, this) if new else data
    result, details = _edit_cells(result, others)
    if extra:
        unset = [
            sheet["name"]
            for sheet in new
            if not sheet.get("page_setup", {}).keys() & {"orientation", "fit_to_pages"}
        ]
        result = workbook_additions.change_sheets(result, extra, this, unset=unset)
    _package(result)
    if hashlib.sha256(_snapshot(source)).hexdigest() != expected:
        raise ValueError("Source is stale: changed during edit")
    with output.open("xb") as stream:
        stream.write(result)
    evidence = {"source_sha256": expected, "cell_edits": details.pop("cell_edits")}
    return {
        **inspect(output),
        "status": "edited",
        "original_sha256": expected,
        "changes_applied": len(changes),
        **details,
        "revision_evidence": evidence,
    }


def _edit_cells(data: bytes, changes: list) -> tuple[bytes, dict]:
    """The workbook with its cells and layout changed, and what is worth saying about it."""
    from openpyxl.cell.cell import MergedCell
    from openpyxl.workbook.properties import CalcProperties

    blockers = _package(data)
    looks = {"sheet", "cell", "range", "format", "format_like"}
    only_looks = all(isinstance(change, dict) and set(change) <= looks for change in changes)
    if blockers or only_looks:
        # A change of look keeps every result, which saving through openpyxl would drop.
        return _edit_in_place(data, changes, blockers)
    book, notes = _load(data)
    try:
        if notes:
            return _edit_in_place(data, changes, notes)
        names = book.sheetnames
        normalized, touched = [], set()
        layouts = {}
        extended_tables = set()
        extents = {ws.title: (ws.max_row, ws.max_column) for ws in book.worksheets}
        for change in cell_ranges.expand(changes, _position, MAX_CELLS):
            if isinstance(change, dict) and {
                "merge_ranges",
                "row_heights",
                "extend_print_area",
            }.intersection(change):
                _object(
                    change,
                    {
                        "sheet",
                        "merge_ranges",
                        "row_heights",
                        "extend_print_area",
                    },
                    "sheet layout change",
                )
                name = change.get("sheet")
                if not isinstance(name, str) or name not in book.sheetnames or name in layouts:
                    raise ValueError("Specify layout changes once per existing worksheet")
                layouts[name] = change
                continue
            if isinstance(change, dict) and "extend_printed_table" in change:
                _object(change, {"sheet", "extend_printed_table"}, "printed table change")
                name, table_name = change.get("sheet"), change.get("extend_printed_table")
                if (
                    not isinstance(name, str)
                    or name not in book.sheetnames
                    or not isinstance(table_name, str)
                ):
                    raise ValueError(
                        "Name the sheet and table identified by the print coverage check"
                    )
                ws = book[name]
                match = next(
                    (
                        item
                        for item in _printed_table_continuations(ws)
                        if item["table"] == table_name
                    ),
                    None,
                )
                if not match or name in extended_tables:
                    raise ValueError(
                        "Choose one printed table per sheet with adjacent rows flagged by the print coverage check"
                    )
                table = ws.tables[table_name]
                table.ref = match["extended_table"]
                if table.autoFilter:
                    table.autoFilter.ref = table.ref
                ws.print_area = match["extended_print_area"]
                extended_tables.add(name)
                continue
            value, formula, style = cell_change(change)
            sheet, ref = change.get("sheet"), change.get("cell")
            if not isinstance(sheet, str) or sheet not in book.sheetnames:
                raise ValueError(cell_editing.unknown_sheet(sheet, book.sheetnames))
            if (sheet, ref) in touched:
                raise ValueError(cell_editing.two_contents(sheet, ref))
            touched.add((sheet, ref))
            style_only = "value" not in change and "formula" not in change
            if formula:
                value = _formula_sheets(value, names)
            ws = book[sheet]
            cell = ws[ref]
            if isinstance(cell, MergedCell):
                raise ValueError("Cannot change a merged cell except its top-left cell")
            for table in ws.tables.values():
                r1, c1, r2, c2 = _range(table.ref)
                if (
                    not style_only
                    and table.headerRowCount != 0
                    and r1 == cell.row
                    and c1 <= cell.column <= c2
                ):
                    titled = table.tableColumns[cell.column - c1]
                    others = [item.name for item in table.tableColumns if item is not titled]
                    formulas = (
                        other.value
                        for page in book.worksheets
                        for row in page.iter_rows()
                        for other in row
                        if other.data_type == "f" and isinstance(other.value, str)
                    )
                    titled.name = cell_ranges.column_title(value, others, titled.name, formulas)
            if "format_like" in change:
                cell_ranges.copy_look(cell, change["format_like"], extents[sheet])
            new_look = "number_format" in style or "format_like" in change
            normalized.append((cell, value, formula, style, style_only, new_look))
        changed = 0
        examples = []
        before = {
            (cell.parent.title, cell.row, cell.column): cell.value
            for cell, _, _, _, style_only, _ in normalized
            if not style_only
        }
        for cell, value, formula, style, style_only, new_look in normalized:
            if not style_only:
                old_value, old_type = cell.value, cell.data_type
                previous = _evidence_cell(cell) if len(examples) < MAX_CHANGE_EXAMPLES else None
                # A date already kept as text in a cell with a date format stays text unless asked.
                if not formula and (new_look or not _keeps_text(old_value, cell.number_format)):
                    value = _dated(value, style.get("number_format", cell.number_format))
                cell.value = value
                if isinstance(value, str) and not formula:
                    cell.data_type = "s"
            _apply_style(cell, style)
            if not style_only and (old_type != cell.data_type or old_value != cell.value):
                changed += 1
                if previous is not None:
                    examples.append(
                        {
                            "sheet": cell.parent.title,
                            "cell": cell.coordinate,
                            "previous": previous,
                            "current": _evidence_cell(cell),
                        }
                    )
        grown, left_out = _extend_tables(book, before)
        printed = {name: book[name].print_area for name in layouts}
        growth = _extend_print_areas(book, before, extended_tables)
        for name, layout in layouts.items():
            _edit_layout(book[name], layout, printed[name])
        if sum(ws.max_row * ws.max_column for ws in book.worksheets) > MAX_CELLS:
            raise ValueError("Edited workbook exceeds total cell area limit")
        total_text = sum(
            len(cell.value.encode("utf-8"))
            for ws in book.worksheets
            for row in ws.iter_rows()
            for cell in row
            if isinstance(cell.value, str)
        )
        if total_text > MAX_TEXT:
            raise ValueError("Edited workbook exceeds total text limit")
        book.calculation = CalcProperties(calcMode="auto", fullCalcOnLoad=True, forceFullCalc=True)
        stream = io.BytesIO()
        book.save(stream)
    finally:
        book.close()
    return stream.getvalue(), {
        **({"extended_tables": grown} if grown else {}),
        **({"rows_outside_tables": left_out} if left_out else {}),
        **({"extended_ranges": growth.said()} if growth.grown else {}),
        "added_cells": growth.new_cells(before),
        "left_out_cells": growth.left_out(),
        "cell_edits": {
            "changed": changed,
            "examples": examples,
            "examples_truncated": changed > len(examples),
        },
    }
