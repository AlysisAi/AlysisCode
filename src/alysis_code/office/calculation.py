"""Recalculate a private XLSX copy and copy only its result caches back.

The converter never saves over the original. Original formulas, styles and other
package parts survive; conversion is used solely as a calculation engine.
"""

from __future__ import annotations

import copy
import io
import posixpath
import re
import tempfile
import warnings
import zipfile
from collections.abc import Collection
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lxml import etree as ET

from alysis_code.office import renderer_path, sheets
from alysis_code.office.macros import without_macros
from alysis_code.office.rendering import _check_renderable, _convert

if TYPE_CHECKING:
    from alysis_code.office.formula_results import FormulaResults

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _xml(data: bytes):
    return ET.fromstring(data, parser=ET.XMLParser(resolve_entities=False, no_network=True))


def _worksheets(archive: zipfile.ZipFile) -> dict[str, tuple[str, object]]:
    relationships = {
        item.get("Id"): item.get("Target")
        for item in _xml(archive.read("xl/_rels/workbook.xml.rels"))
    }
    result = {}
    for sheet in _xml(archive.read("xl/workbook.xml")).find(f"{{{NS}}}sheets"):
        target = relationships[sheet.get(f"{{{REL}}}id")]
        part = posixpath.normpath(posixpath.join("xl", target)).lstrip("/")
        result[sheet.get("name")] = (part, _xml(archive.read(part)))
    return result


def _names(archive: zipfile.ZipFile) -> set[str]:
    tables = [
        _xml(archive.read(part))
        for part in archive.namelist()
        if re.fullmatch(r"xl/tables/[^/]+\.xml", part)
    ]
    return sheets.local_names(_xml(archive.read("xl/workbook.xml")), tables)


def _formulas(tree, names: Collection[str] = (), *, shared: bool = False) -> dict[str, object]:
    """The cells with a formula. With shared, also those that repeat another cell's formula."""
    kinds = {"normal", "shared"} if shared else {"normal"}
    result = {}
    for cell in tree.iter(f"{{{NS}}}c"):
        formula = cell.find(f"{{{NS}}}f")
        if formula is not None:
            if (
                formula.get("t", "normal") not in kinds
                or set(formula.attrib)
                - {"t", "ca", "aca"}
                - ({"si", "ref"} if formula.get("t") == "shared" else set())
                or any(
                    formula.get(flag, "false") not in {"0", "1", "false", "true"}
                    for flag in ("ca", "aca")
                )
                # Only the first of the cells that share a formula spells it out.
                or not (formula.text or formula.get("t") == "shared")
            ):
                raise sheets.UnsupportedFormula(
                    "Recalculation takes formulas of single cells; array formulas and data tables are unsupported."
                )
            if formula.text:
                sheets._formula("=" + formula.text, names)
            result[cell.get("r")] = cell
    return result


def _formulas_without_error(data: bytes, *, without_result: bool) -> dict[tuple[str, str], str]:
    """The formula of each cell whose saved result is a value and not an error. It is empty for
    a cell that repeats another cell's formula. A workbook that asks to be calculated on opening
    has none to go by: a program that can't calculate writes a placeholder. `without_result` adds
    the cells that hold no result at all, as after an edit that couldn't be calculated."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        trusted = not sheets.wants_calculation(_xml(archive.read("xl/workbook.xml")))
        trees = _worksheets(archive)
    return {
        (name, cell.get("r")): formula.text or ""
        for name, (_, tree) in trees.items()
        for cell in tree.iter(f"{{{NS}}}c")
        if cell.get("t") != "e"
        and (formula := cell.find(f"{{{NS}}}f")) is not None
        and (without_result if cell.find(f"{{{NS}}}v") is None else trusted)
    }


_SHEET = re.compile(r"'[^']*'")
_COLUMNS = re.compile(r"\[(?:[^\[\]']|'.)*\]")  # Table[net(eur)]
_CALLED = re.compile(r"((?:_xlfn\.|_xlws\.)*)([^\W\d][\w.]*)\(")


def _unknown_functions(formula: str) -> dict[str, bool]:
    """The functions the calculator doesn't know, from the formula as it saved it, and whether
    the workbook marks them as functions of a newer program. It writes those it knows in
    capitals, and leaves the others in small letters. An IFERROR around one hides its error."""
    plain = re.sub(r"\"[^\"]*\"", "", formula)
    while (without := _COLUMNS.sub("", plain)) != plain:
        plain = without
    return {
        match[2]: bool(match[1])
        for match in _CALLED.finditer(_SHEET.sub("", plain))
        if match[2] != match[2].upper()
    }


def _write_parts(original: bytes, changed: dict[str, bytes], output: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(original)) as source, zipfile.ZipFile(output, "w") as target:
        target.comment = source.comment
        for entry in source.infolist():
            target.writestr(entry, changed.get(entry.filename, source.read(entry.filename)))


def save_result(cell, result: Any) -> bool:
    """Save a formula's result in its cell, and say whether the file format can hold it."""
    if isinstance(result, bool):
        kind, text = "b", str(int(result))
    elif isinstance(result, str):
        kind, text = "str", result
        if _NOT_AS_TEXT.search(text):
            return False
    elif isinstance(result, (int, float)):
        whole = isinstance(result, float) and result.is_integer()
        kind, text = None, repr(int(result) if whole else result)
    else:
        return False
    _set_result(cell, kind, text)
    return True


# Characters XML can't hold, and the way a workbook writes them instead.
_NOT_AS_TEXT = re.compile("[\x00-\x08\x0b-\x1f\ud800-\udfff\ufffe\uffff]|_x[0-9A-Fa-f]{4}_")


def _set_result(cell, kind: str | None, text: str) -> None:
    for old in cell.findall(f"{{{NS}}}v"):
        cell.remove(old)
    cell.attrib.pop("t", None)
    if kind is not None:
        cell.set("t", kind)
    ET.SubElement(cell, f"{{{NS}}}v").text = text


# Stands for a formula nobody can work out here, whatever its cell holds.
_UNKNOWN = ("",)


def _formula_results(
    data: bytes, trees: dict[str, object], kept: dict[tuple[str, str], tuple[str | None, str]]
) -> FormulaResults:
    """The results of a workbook's formulas. Each sheet is read when one first needs it. ``kept``
    are saved results that still hold."""
    from openpyxl import load_workbook
    from openpyxl.utils.cell import range_boundaries

    from alysis_code.office.formula_results import FormulaResults

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # Features this reading does not need.
        book = load_workbook(io.BytesIO(data), read_only=True, keep_links=False)
    names = {name.casefold(): name for name in trees}
    read: dict[str, tuple[dict, list, list, tuple[int, int]]] = {}

    def sheet_of(sheet: str) -> tuple[dict, list, list, tuple[int, int]]:
        if sheet in read:
            return read[sheet]
        name = names[sheet]
        filled, growing = [], []
        for formula in trees[name].iter(f"{{{NS}}}f"):
            if formula.get("t", "normal") not in {"normal", "shared"}:
                # The cells it fills hold its old results, and look like typed values.
                bounds = range_boundaries(formula.get("ref") or formula.getparent().get("r"))
                filled.append(bounds)
                if formula.getparent().get("cm"):
                    growing.append(bounds[:2])  # It fills as many cells as it then needs.
        numbers = {
            cell.get("r"): number.text
            for cell in trees[name].iter(f"{{{NS}}}c")
            if cell.get("t", "n") == "n" and (number := cell.find(f"{{{NS}}}v")) is not None
        }
        rows = book[name]
        rows.reset_dimensions()
        cells = {
            (cell.row, cell.column): (
                _saved(*kept[name, cell.coordinate])
                if (name, cell.coordinate) in kept
                else _held(cell, numbers)
            )
            for row in rows.iter_rows()
            for cell in row
            if cell.value is not None
        }
        used = zip(*cells, strict=True) if cells else ((1,), (1,))
        last_row, last_column = map(max, used)
        read[sheet] = cells, filled, growing, (last_row, last_column)
        return read[sheet]

    def value(sheet: str, row: int, column: int) -> Any:
        if sheet not in names:  # Another workbook, or several sheets at once.
            return _UNKNOWN
        cells, filled, growing, _ = sheet_of(sheet)
        if any(left <= column <= right and top <= row <= low for left, top, right, low in filled):
            return _UNKNOWN
        found = cells.get((row, column))
        if found is None and any(left <= column and top <= row for left, top in growing):
            return _UNKNOWN
        return found

    def last_cell(sheet: str) -> tuple[int, int]:
        return sheet_of(sheet)[3] if sheet in names else (1, 1)

    return FormulaResults(value, last_cell)


def _saved(kind: str | None, text: str | float) -> Any:
    if kind == "str":
        return _UNKNOWN if _NOT_AS_TEXT.search(text) else text
    if kind == "b":
        return text == "1"
    if kind not in (None, "n"):
        return _UNKNOWN
    number = float(text)
    return int(number) if number.is_integer() else number


def _held(cell, numbers: dict[str, str]) -> Any:
    """What a cell holds, for FormulaResults. ``numbers`` are the sheet's numbers as saved."""
    value = cell.value
    if cell.data_type == "f":
        return (value,) if isinstance(value, str) else _UNKNOWN
    if cell.data_type == "e":
        return _UNKNOWN
    if not isinstance(value, (date, time, timedelta)):
        return value
    from openpyxl.utils.datetime import to_excel

    # Read as a date or a time, a number is rounded to a thousandth of a second.
    number = _saved(None, numbers.get(cell.coordinate) or to_excel(value))
    # Before March 1900 programs don't agree which day a number is.
    whole_day = isinstance(value, datetime) and type(number) is int and number > 60
    return value.date() if whole_day else number


def work_out(
    source: Path, output: Path, *, made_from: Path | None = None, saved_here: bool = False
) -> dict:
    """Save the results of the formulas that FormulaResults is sure of, where no spreadsheet
    program can calculate them. The others are left without one, and named under `missing`.
    `made_from` is the workbook an edit started from, when `source` is the edited one: the
    results it holds stay where no cell they rest on has changed. `saved_here`: see kept_results.
    Whatever opens the workbook is asked to calculate it anew, as after any edit here."""
    from openpyxl.utils.cell import coordinate_to_tuple

    from alysis_code.office.kept_results import kept_results

    original = sheets._snapshot(source)
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        originals = _worksheets(archive)
        workbook = _xml(archive.read("xl/workbook.xml"))
    trees = {name: tree for name, (_, tree) in originals.items()}
    formulas = [
        (name, cell)
        for name, tree in trees.items()
        for cell in tree.iter(f"{{{NS}}}c")
        if cell.find(f"{{{NS}}}f") is not None
    ]
    results, kept = None, {}
    if (
        _counts_as_usual(workbook)
        and len({name.casefold() for name in trees}) == len(trees)
        and all(cell.get("r") for _, cell in formulas)  # A file may leave out where a cell is.
    ):
        results = _formula_results(original, trees, {})
        unsure = {
            (name, cell.get("r"))
            for name, cell in formulas
            if results.of(*(place := (name, *coordinate_to_tuple(cell.get("r"))))) is None
            and not results.divides_by_zero(*place)
        }
        if unsure and made_from is not None:
            before = kept_results(sheets._snapshot(made_from), original, saved_here=saved_here)
            kept = {place: before[place] for place in unsure & before.keys()}
        if kept:
            results = _formula_results(original, trees, kept)  # Others can rest on them.
    changed, missing, errors, values = set(), [], [], []
    for name, cell in formulas:
        reference = cell.get("r")
        place = (name, *coordinate_to_tuple(reference)) if results else None
        old = kept.get((name, reference))
        result = results.of(*place) if results and old is None else None
        if old is not None:
            _set_result(cell, *old)
        elif result is not None and save_result(cell, result):
            pass
        elif results and results.divides_by_zero(*place):
            _set_result(cell, "e", "#DIV/0!")
        else:
            missing.append(f"{name}!{reference}" if reference else name)
            continue
        changed.add(name)
        shown = cell.find(f"{{{NS}}}v").text or ""
        record = {
            "sheet": name,
            "cell": reference,
            "type": cell.get("t", "n"),
            # A spreadsheet program shows no more digits either.
            "value": f"{result:.15g}" if type(result) is float else shown,
        }
        if record["type"] == "e":
            errors.append(record)
        if len(values) < sheets.MAX_PREVIEW_CELLS:
            values.append(record)
    parts = {
        originals[name][0]: ET.tostring(trees[name], xml_declaration=True, encoding="UTF-8")
        for name in changed
    }
    _write_parts(original, parts, output)
    return {
        "state": "failed" if errors else "unavailable" if missing else "passed",
        "engine": "Alysis",
        "basis": "Worked out from the cells of the workbook, without a spreadsheet program. "
        "Results counted under kept_from_source were saved in the source, and no cell they rest "
        "on changed.",
        "formula_count": len(formulas),
        "error_count": len(errors),
        "errors": errors[: sheets.MAX_PREVIEW_CELLS],
        "results": values,
        "results_truncated": len(formulas) - len(missing) > len(values),
        "missing": missing,
        **({"kept_from_source": len(kept)} if kept else {}),
    }


def _counts_as_usual(workbook) -> bool:
    """Whether the workbook counts days from 1900 and with all digits, as FormulaResults does."""
    properties = workbook.find(f"{{{NS}}}workbookPr")
    settings = workbook.find(f"{{{NS}}}calcPr")
    return (properties is None or properties.get("date1904", "0") in {"0", "false"}) and (
        settings is None or settings.get("fullPrecision", "1") in {"1", "true"}
    )


class UnknownToCalculator(ValueError):
    """The calculator doesn't know something in a formula that worked where the file was made.
    `errors` are the other cells that showed an error here."""

    def __init__(self, message: str, errors: Collection[str] = ()) -> None:
        super().__init__(message)
        self.errors = list(errors)


def recalculate(
    source: Path, output: Path, root: Path, *, made_from: Path | None = None, **conversion_options
) -> dict:
    """`made_from` is the workbook an edit started from, when `source` is the edited one."""
    executable = renderer_path()
    if executable is None:
        raise ValueError(
            "Spreadsheet recalculation is unavailable: install LibreOffice or configure ALYSIS_OFFICE_SOFFICE."
        )
    original = sheets._snapshot(source)
    # Editing rewrites a workbook through openpyxl, so its fidelity restrictions
    # are stricter than calculation. Here every original package part survives;
    # only ordinary cell-result caches are replaced. Print titles, custom
    # properties and formatting must not prevent a fresh calculation.
    sheets._package(original)
    # The calculator gets the workbook without its macros; the result keeps them.
    plain = without_macros(original)
    _check_renderable(io.BytesIO(plain))
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        originals = _worksheets(archive)
        local = _names(archive)
    expected = {name: _formulas(tree, local, shared=True) for name, (_, tree) in originals.items()}
    cleared = {}
    for part, tree in originals.values():
        clone = copy.deepcopy(tree)
        for cell in _formulas(clone, local, shared=True).values():
            for value in cell.findall(f"{{{NS}}}v"):
                cell.remove(value)
        cleared[part] = ET.tostring(clone, xml_declaration=True, encoding="UTF-8")
    with tempfile.TemporaryDirectory(prefix=".alysis-office-calc-", dir=root) as temporary:
        stage = Path(temporary)
        calculation_input = stage / "input.xlsx"
        _write_parts(plain, cleared, calculation_input)
        converted = stage / "converted"
        converted.mkdir()
        _convert(
            executable,
            calculation_input,
            converted,
            stage / "profile",
            target_format="xlsx:Calc MS Excel 2007 XML",
            **conversion_options,
        )
        calculated = converted / "input.xlsx"
        if not calculated.is_file() or calculated.is_symlink():
            raise ValueError("Spreadsheet calculator did not produce its expected workbook.")
        # Bound and validate the converter output before reading any XML caches.
        sheets.inspect(calculated)
        with zipfile.ZipFile(calculated) as archive:
            results = _worksheets(archive)
        if set(results) != set(originals):
            raise ValueError("Calculation changed the worksheet set; output was not published.")
        changed, failures, values = {}, [], []
        unknown: dict[tuple[str, str], dict[str, bool]] = {}
        formula_count = 0
        for name, (part, tree) in originals.items():
            result_tree = results[name][1]
            result_cells = {c.get("r"): c for c in result_tree.iter(f"{{{NS}}}c")}
            for reference, cell in expected[name].items():
                result = result_cells.get(reference)
                value = None if result is None else result.find(f"{{{NS}}}v")
                if result is None or result.find(f"{{{NS}}}f") is None or value is None:
                    raise ValueError(
                        f"Calculation did not return a formula result for {name}!{reference}; output was not published."
                    )
                # A shared-string index belongs to the converter's string table,
                # which is deliberately not copied over the original package.
                if result.get("t", "n") not in {"n", "b", "e", "str"}:
                    raise ValueError(
                        f"Calculation returned an unsupported cache type for {name}!{reference}; output was not published."
                    )
                if result.get("t", "n") != "str" and not (value.text or "").strip():
                    raise ValueError(
                        f"Calculation returned an empty result for {name}!{reference}; output was not published."
                    )
                functions = _unknown_functions(result.find(f"{{{NS}}}f").text or "")
                if functions or (result.get("t") == "e" and value.text == "#NAME?"):
                    unknown[name, reference] = functions
                for old_value in cell.findall(f"{{{NS}}}v"):
                    cell.remove(old_value)
                cell.append(copy.deepcopy(value))
                cell.attrib.pop("t", None)
                if result.get("t") is not None:
                    cell.set("t", result.get("t"))
                record = {
                    "sheet": name,
                    "cell": reference,
                    "type": result.get("t", "n"),
                    "value": value.text or "",
                }
                formula_count += 1
                if record["type"] == "e":
                    failures.append(record)
                if len(values) < sheets.MAX_PREVIEW_CELLS:
                    values.append(record)
            if expected[name]:
                changed[part] = ET.tostring(tree, xml_declaration=True, encoding="UTF-8")
        # A name it doesn't know says something about this calculator, which lacks functions of
        # other programs, and nothing about the workbook, unless the edit brought the name.
        if unknown:
            before = _formulas_without_error(
                original if made_from is None else sheets._snapshot(made_from),
                without_result=made_from is not None,
            )
            for place, functions in unknown.items():
                now, then = expected[place[0]][place[1]], before.get(place)
                text = now.find(f"{{{NS}}}f").text or ""
                stood = then is not None and (then == text or not then or not text)
                if stood or any(functions.values()):
                    name = f": {', '.join(sorted(functions)).upper()}" if functions else ""
                    errors = [
                        f"{item['sheet']}!{item['cell']} {item['value']}"
                        for item in failures
                        if (item["sheet"], item["cell"]) not in unknown
                    ]
                    raise UnknownToCalculator(
                        f"The calculator here doesn't know a function or name in {place[0]}!"
                        f"{place[1]}{name}. The formula itself can be right."
                        + (
                            " Other formulas show an error here, of their own or because of "
                            f"that one: {', '.join(errors[:5])} ({len(errors)} in all)."
                            if errors
                            else ""
                        ),
                        errors,
                    )
        _write_parts(original, changed, output)
    return {
        "state": "failed" if failures else "passed",
        "engine": "LibreOffice",
        "basis": "Fresh profile, forced recalculation, input caches removed; only computed caches copied into the original package.",
        "formula_count": formula_count,
        "error_count": len(failures),
        "errors": failures[: sheets.MAX_PREVIEW_CELLS],
        "results": values,
        "results_truncated": formula_count > len(values),
        "limitations": "Checks ordinary cell formula errors and cache completeness, not business requirements. Chart caches and other embedded content are preserved, not refreshed. External content is disabled; unsupported functions may produce errors.",
    }
