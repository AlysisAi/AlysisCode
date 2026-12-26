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
import zipfile
from collections.abc import Collection
from pathlib import Path

from lxml import etree as ET

from alysis_code.office import renderer_path, sheets
from alysis_code.office.rendering import _check_renderable, _convert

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
    _check_renderable(source)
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
        _write_parts(original, cleared, calculation_input)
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
