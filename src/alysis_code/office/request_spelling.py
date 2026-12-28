"""Cells and formulas of a workbook request, spelled the way Excel spells them.

Models write a1 for A1, or put characters into a formula that nobody can see. Each of them can
only mean one thing, so the request is put right before anything is read from it. Only the request
is: what a workbook already holds stays as it is.
"""

from __future__ import annotations

import re
import unicodedata

from openpyxl.formula import Tokenizer

_CELL = r"\$?[A-Za-z]{1,3}\$?[1-9][0-9]{0,6}"
_CELLS = re.compile(rf"{_CELL}(?::{_CELL})?")
_REFERENCE = re.compile(rf"{_CELLS.pattern}|\$?[A-Za-z]{{1,3}}:\$?[A-Za-z]{{1,3}}|\$?\d+:\$?\d+")
_FUNCTION = re.compile(r"[A-Za-z][A-Za-z0-9._]*\(")
#: The fields that hold a cell or a range.
_PLACES = {"cell", "range", "format_like", "freeze_panes", "print_area", "anchor"}


def _place(value: object) -> object:
    if isinstance(value, str) and _CELLS.fullmatch(value):
        return value.replace("$", "").upper()
    return value


def _visible(text: str) -> str:
    return "".join(char for char in text if unicodedata.category(char) != "Cf")


def formula(value: str) -> str:
    """The formula without invisible characters in its functions and cells.

    Excel takes a function or a cell with one for an unknown name. Texts, and names of sheets and
    cells in scripts that need such characters, keep theirs.
    """
    if value.isascii() or _visible(value) == value:
        return value
    try:
        tokens = Tokenizer(value)
    except Exception:  # The check of the formula says what is wrong with it.
        return value
    for token in tokens.items:
        if token.type == "FUNC" and token.subtype == "OPEN":
            before, known = "", _FUNCTION
            written = token.value
        elif token.type == "OPERAND" and token.subtype == "RANGE":
            sheet, mark, written = token.value.rpartition("!")
            before, known = sheet + mark, _REFERENCE
        else:
            continue
        if known.fullmatch(shown := _visible(written)):
            token.value = before + shown
    return tokens.render()


def respelled(request):
    """``request``, a workbook's spec or a part of it, with its cells and formulas put right."""
    if isinstance(request, list):
        return [respelled(item) if isinstance(item, (dict, list)) else item for item in request]
    result = {}
    for key, value in request.items():
        if key in _PLACES:
            value = _place(value)
        elif key == "formula" and isinstance(value, str):
            value = formula(value)
        elif key == "merge_ranges" and isinstance(value, list):
            value = [_place(item) for item in value]
        elif key == "cells" and isinstance(value, dict):
            filled = {}
            for place, content in value.items():
                if (named := _place(place)) in filled:
                    raise ValueError(f"cells names {named} twice. Give each place one entry")
                filled[named] = content
            value = filled
        result[key] = respelled(value) if isinstance(value, (dict, list)) else value
    return result
