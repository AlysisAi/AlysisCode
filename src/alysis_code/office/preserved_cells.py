"""A small package-preserving, explicitly selected XLSX cell edit profile."""

from __future__ import annotations

import hashlib
import io
import math
import posixpath
import re
import tempfile
import zipfile
from collections.abc import Collection
from pathlib import Path

from lxml import etree as ET
from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import Token, TokenizerError
from openpyxl.utils.cell import column_index_from_string

from . import calculation, input_checks, sheets
from .cell_editing import Areas
from .package_parts import rels_name

PROFILE = "preserve_package_cells"
_NS = "{" + calculation.NS + "}"
_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_OFFICE_REL = "{" + calculation.REL + "}"
_SHEET = re.compile(r"xl/worksheets/sheet[0-9]+\.xml\Z")
# A conditional-format rule is preserved when it compares one local cell with one constant.
_RULE_CELL = re.compile(r"\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})")
_RULE_COMPARISONS = frozenset({"=", "<>", "<", ">", "<=", ">="})
# A number written the way Excel writes one; the tokenizer would also call "inf" a number.
_RULE_NUMBER = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,6})?(?:[Ee][+-]?[0-9]{1,3})?")
_RULE_TEXT_LENGTH = 40
# The last row of an Excel worksheet.
_EXCEL_ROWS = 1_048_576
_SAFE_FUNCTIONS = frozenset(
    {
        "ABS",
        "AND",
        "AVERAGE",
        "COUNT",
        "COUNTA",
        "COUNTIF",
        "COUNTIFS",
        "IF",
        "IFERROR",
        "INDEX",
        "MATCH",
        "MAX",
        "MIN",
        "NOT",
        "OR",
        "ROUND",
        "SUM",
        "SUMIF",
        "SUMIFS",
        "TEXT",
    }
)


def admitted_root_children(part: str, root, dxf_count: int) -> set:
    """Return only exact validated element instances, never names to ignore globally."""
    result = set()
    for element in root:
        if (
            part == "xl/workbook.xml"
            and root.tag == _NS + "workbook"
            and element.tag == _NS + "workbookProtection"
            and not element.attrib
            and not len(element)
            and not (element.text or "").strip()
        ):
            result.add(element)
        elif (
            _SHEET.fullmatch(part)
            and root.tag == _NS + "worksheet"
            and element.tag == _NS + "conditionalFormatting"
        ):
            _check_conditional_format(element, dxf_count)
            result.add(element)
    if sum(e.tag == _NS + "workbookProtection" for e in result) > 1:
        raise ValueError("Duplicate workbook protection metadata is unsupported")
    return result


def _check_conditional_format(element, dxf_count: int) -> None:
    if set(element.attrib) != {"sqref"} or not 1 <= len(element) <= 8:
        raise ValueError("Conditional formatting is outside the preserved-cells profile")
    ref = element.attrib["sqref"]
    sheets._print_range(ref if ":" in ref else f"{ref}:{ref}")
    for rule in element:
        if (
            rule.tag != _NS + "cfRule"
            or set(rule.attrib) - {"type", "priority", "dxfId", "stopIfTrue"}
            or rule.get("type") != "expression"
            or not re.fullmatch(r"[1-9][0-9]{0,3}", rule.get("priority", ""))
            or not re.fullmatch(r"[0-9]{1,4}", rule.get("dxfId", ""))
            or int(rule.get("dxfId")) >= dxf_count
            or rule.get("stopIfTrue") not in {None, "0", "1", "false", "true"}
            or len(rule) != 1
            or rule[0].tag != _NS + "formula"
            or rule[0].attrib
            or len(rule[0])
        ):
            raise ValueError("Conditional formatting is outside the preserved-cells profile")
        cell = _compared_cell(rule[0].text or "")
        if cell is None:
            raise ValueError("Only ordinary local conditional-format comparisons are preserved")
        row, column = cell
        if row > _EXCEL_ROWS or column > sheets.MAX_COLUMNS:
            raise ValueError(
                "Conditional formatting refers to a cell outside the preserved-cells profile"
            )


def _compared_cell(formula: str) -> tuple[int, int] | None:
    """The row and column a conditional-format rule compares, or None for any other rule.

    The formula is read as Excel formula tokens: one cell reference, one comparison operator and
    one number or text operand. Text may be in any language and may contain escaped quotes.
    """
    try:
        tokens = list(Tokenizer("=" + formula).items)
    except TokenizerError:
        return None
    if len(tokens) == 4 and tokens[2].type == Token.OP_PRE and tokens[2].value == "-":
        if tokens[3].subtype != Token.NUMBER:
            return None
        del tokens[2]
    if len(tokens) != 3:
        return None
    reference, operator, operand = tokens
    cell = (
        _RULE_CELL.fullmatch(reference.value)
        if reference.type == Token.OPERAND and reference.subtype == Token.RANGE
        else None
    )
    if (
        cell is None
        or operator.type != Token.OP_IN
        or operator.value not in _RULE_COMPARISONS
        or operand.type != Token.OPERAND
    ):
        return None
    if operand.subtype == Token.NUMBER:
        if not _RULE_NUMBER.fullmatch(operand.value) or not math.isfinite(float(operand.value)):
            return None
    elif operand.subtype == Token.TEXT:
        if not 1 <= len(operand.value[1:-1].replace('""', '"')) <= _RULE_TEXT_LENGTH:
            return None
    else:
        return None
    return int(cell[2]), column_index_from_string(cell[1])


def _relationships(archive: zipfile.ZipFile, part: str, parent: str, grammar: dict[str, str]):
    """Accept only relationship records and targets appropriate for this exact owner."""
    if part not in archive.namelist():
        raise ValueError(f"Missing relationship part: {part}")
    root = calculation._xml(archive.read(part))
    if root.tag != _REL_NS + "Relationships" or root.attrib or (root.text or "").strip():
        raise ValueError(f"Unknown relationship root or namespace: {part}")
    targets = set()
    result = {}
    for rel in root:
        identity, kind, target = rel.get("Id"), rel.get("Type"), rel.get("Target")
        if (
            rel.tag != _REL_NS + "Relationship"
            or not identity
            or identity in result
            or len(rel)
            or (rel.text or "").strip()
            or (rel.tail or "").strip()
            or set(rel.attrib) != {"Id", "Type", "Target"}
        ):
            raise ValueError(f"Unknown or duplicate relationship in {part}")
        allowed = grammar.get(kind)
        if not target or allowed is None or re.fullmatch(allowed, target) is None:
            raise ValueError(f"Unknown relationship type or target in {part}")
        target = posixpath.normpath(posixpath.join(parent, target)).lstrip("/")
        if target not in archive.namelist() or target in targets:
            raise ValueError(f"Missing or duplicate relationship target in {part}")
        result[identity] = (kind, target)
        targets.add(target)
    return result


def _worksheet_parts(archive: zipfile.ZipFile):
    """Validate all admitted relationships before using the shared tree resolver."""
    rel = calculation.REL + "/"
    names = set(archive.namelist())
    root_rels = _relationships(
        archive,
        "_rels/.rels",
        "",
        {
            rel + "officeDocument": r"/?xl/workbook\.xml",
            _REL_NS[1:-1] + "/metadata/core-properties": r"/?docProps/core\.xml",
            rel + "extended-properties": r"/?docProps/app\.xml",
        },
    )
    if {target for _, target in root_rels.values()} != (
        {"xl/workbook.xml"} | names.intersection({"docProps/core.xml", "docProps/app.xml"})
    ):
        raise ValueError("Package root relationship inventory does not match the workbook")

    rels = _relationships(
        archive,
        "xl/_rels/workbook.xml.rels",
        "xl",
        {
            rel + "worksheet": r"(?:/xl/)?worksheets/sheet[0-9]+\.xml",
            rel + "styles": r"(?:/xl/)?styles\.xml",
            rel + "theme": r"(?:/xl/)?theme/theme1\.xml",
            rel + "sharedStrings": r"(?:/xl/)?sharedStrings\.xml",
        },
    )
    worksheet_targets = {
        identity: target for identity, (kind, target) in rels.items() if kind == rel + "worksheet"
    }
    workbook_resources = {
        part
        for part in names
        if part in {"xl/styles.xml", "xl/sharedStrings.xml"}
        or re.fullmatch(r"xl/theme/theme[0-9]+\.xml", part)
    }
    workbook_targets = {target for kind, target in rels.values() if kind != rel + "worksheet"}
    if workbook_targets != workbook_resources:
        raise ValueError("Workbook resources do not match relationship inventory")

    resource_roots = {
        "docProps/core.xml": "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}coreProperties",
        "docProps/app.xml": "{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}Properties",
        "xl/styles.xml": _NS + "styleSheet",
        "xl/sharedStrings.xml": _NS + "sst",
        "xl/theme/theme1.xml": "{http://schemas.openxmlformats.org/drawingml/2006/main}theme",
    }
    for part in names.intersection(resource_roots):
        if calculation._xml(archive.read(part)).tag != resource_roots[part]:
            raise ValueError(f"Unknown related XML resource root or namespace: {part}")
    workbook = calculation._xml(archive.read("xl/workbook.xml"))
    if workbook.tag != _NS + "workbook" or len(workbook.findall(_NS + "sheets")) != 1:
        raise ValueError("Unknown workbook sheet inventory")
    tags = list(workbook.find(_NS + "sheets"))
    sheet_names = [sheets._sheet_name(tag.get("name")) for tag in tags]
    ids = [tag.get(_OFFICE_REL + "id") for tag in tags]
    if (
        any(tag.tag != _NS + "sheet" for tag in tags)
        or len(set(name.casefold() for name in sheet_names)) != len(sheet_names)
        or len(set(ids)) != len(ids)
        or set(ids) != set(worksheet_targets)
        or set(worksheet_targets.values()) != {p for p in names if _SHEET.fullmatch(p)}
    ):
        raise ValueError("Worksheet inventory is ambiguous")

    worksheets = calculation._worksheets(archive)
    seen_relationship_parts = {"_rels/.rels", "xl/_rels/workbook.xml.rels"}
    seen_tables = set()
    for part, tree in worksheets.values():
        if tree.tag != _NS + "worksheet":
            raise ValueError(f"Unexpected worksheet XML root or namespace: {part}")
        relationships_file = rels_name(part)
        table_sets = tree.findall(_NS + "tableParts")
        if len(table_sets) > 1:
            raise ValueError("Worksheet table inventory is ambiguous")
        table_list = list(table_sets[0]) if table_sets else []
        if not table_list:
            if relationships_file in names:
                raise ValueError("Only relationships of explicit worksheet tables are supported")
            continue
        table_ids = [tag.get(_OFFICE_REL + "id") for tag in table_list]
        if any(
            tag.tag != _NS + "tablePart" or set(tag.attrib) != {_OFFICE_REL + "id"}
            for tag in table_list
        ):
            raise ValueError("Unknown worksheet table reference")
        table_rels = _relationships(
            archive,
            relationships_file,
            posixpath.dirname(part),
            {rel + "table": r"(?:/xl/|\.\./)tables/table[0-9]+\.xml"},
        )
        if len(table_ids) != len(set(table_ids)) or set(table_ids) != set(table_rels):
            raise ValueError("Worksheet table references do not match their relationships")
        seen_relationship_parts.add(relationships_file)
        for _, table_part in table_rels.values():
            if (
                table_part in seen_tables
                or calculation._xml(archive.read(table_part)).tag != _NS + "table"
            ):
                raise ValueError("Worksheet table target is ambiguous or has the wrong XML root")
            seen_tables.add(table_part)
    if {p for p in names if p.endswith(".rels")} != seen_relationship_parts:
        raise ValueError("Unassigned relationship part")
    if {p for p in names if re.fullmatch(r"xl/tables/table[0-9]+\.xml", p)} != seen_tables:
        raise ValueError("Unassigned table part")
    return workbook, worksheets


def _check_formula(value: str, names: Collection[str]) -> str:
    sheets._formula(value)
    value = sheets._formula_sheets(value, names)
    if any(
        token.type == "FUNC"
        and token.subtype == "OPEN"
        and token.value[:-1].upper() not in _SAFE_FUNCTIONS
        for token in Tokenizer(value).items
    ):
        raise ValueError("Formula function is outside the preserved-cells profile")
    return value


def _calculation_options(workbook):
    options = workbook.findall(_NS + "calcPr")
    if len(options) != 1:
        raise ValueError(
            "The preserved-cells profile requires explicit automatic calculation metadata"
        )
    option = options[0]
    if option.get("calcMode") not in {None, "auto"} or option.get("iterate") not in {
        None,
        "0",
        "false",
    }:
        raise ValueError(
            "Manual or iterative calculation is unsupported in the preserved-cells profile"
        )
    return option


def _build(data: bytes, changes: list[dict], expected: str) -> tuple[dict[str, bytes], dict]:
    # The existing ZIP/OOXML preflight still owns limits and all other blockers.
    blockers = sheets._package(data, preservation_profile=True)
    if blockers:
        raise ValueError("Workbook cannot be safely edited: " + "; ".join(blockers[:8]))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        workbook, worksheets = _worksheet_parts(archive)
    options = _calculation_options(workbook)
    book, notes = sheets._load(data)
    if notes:
        book.close()
        raise ValueError("Workbook cannot be safely edited: " + "; ".join(notes))
    dirty = {}
    targets = set()
    examples = []
    actual = 0
    try:
        # Validate original formulas before any conversion in the native runner.
        for _, tree in worksheets.values():
            for cell in calculation._formulas(tree).values():
                _check_formula("=" + cell.findtext(_NS + "f"), worksheets)

        # Collected once: looking through a sheet for every change makes many changes very slow.
        cells, merged = {}, {}
        for name, (_, tree) in worksheets.items():
            listed = cells[name] = {}
            for found in tree.iterfind(f"./{_NS}sheetData/{_NS}row/{_NS}c"):
                listed.setdefault(found.get("r"), []).append(found)
            merged[name] = Areas(span.bounds for span in book[name].merged_cells.ranges)
        for record in changes:
            sheets._object(record, {"sheet", "cell", "value", "formula"}, "preserved-cell change")
            name, ref = record.get("sheet"), record.get("cell")
            sheets._position(ref)
            if not isinstance(name, str) or name not in worksheets or (name, ref) in targets:
                raise ValueError("Specify each existing target sheet and cell once")
            targets.add((name, ref))
            part, tree = worksheets[name]
            candidates = cells[name].get(ref, [])
            ws = book[name]
            row, col = sheets._position(ref)
            if (
                len(candidates) != 1
                or merged[name].at(row, col) is not None
                or any(
                    r1 == row and c1 <= col <= c2
                    for r1, c1, _, c2 in (sheets._range(table.ref) for table in ws.tables.values())
                )
            ):
                raise ValueError(
                    "This profile changes only existing, unmerged cells outside table headers. "
                    "To add cells, leave profile out of the specification."
                )
            cell = candidates[0]
            if cell.get("t") == "s":
                raise ValueError(
                    "Shared-string target cells are outside the preserved-cells profile"
                )
            if set(cell.attrib) - {"r", "s", "t"} or any(
                child.tag not in {_NS + "v", _NS + "f", _NS + "is"} for child in cell
            ):
                raise ValueError("Unrecognized target cell markup")
            value, formula, _ = sheets._cell(
                {k: v for k, v in record.items() if k not in {"sheet", "cell"}}
            )
            if formula:
                value = _check_formula(value, worksheets)
            typed_cell = ws[ref]
            before = (typed_cell.data_type, typed_cell.value)
            previous = sheets._evidence_cell(typed_cell)
            if not formula and not sheets._keeps_text(typed_cell.value, typed_cell.number_format):
                value = sheets._dated(value, typed_cell.number_format)
            typed_cell.value = value
            if isinstance(value, str) and not formula:
                typed_cell.data_type = "s"
            current = sheets._evidence_cell(typed_cell)
            if before == (typed_cell.data_type, typed_cell.value):
                continue
            for old_formula in cell.findall(_NS + "f"):
                cell.remove(old_formula)
            if formula:
                input_checks._substitute(cell, None)
                ET.SubElement(cell, _NS + "f").text = value[1:]
            else:
                input_checks._substitute(cell, sheets._serial(value, book.epoch))
            dirty[part] = tree
            actual += 1
            if len(examples) < sheets.MAX_CHANGE_EXAMPLES:
                examples.append(
                    {
                        "sheet": name,
                        "cell": ref,
                        "previous": previous,
                        "current": current,
                    }
                )
    finally:
        book.close()

    formula_count, cleared = 0, 0
    # Result dependencies may span arbitrary local references and multiple tabs.
    # Invalidate every ordinary formula cache rather than keep stale values.
    for part, tree in worksheets.values():
        for cell in calculation._formulas(tree).values():
            formula_count += 1
            values = cell.findall(_NS + "v")
            if len(values) > 1 or cell.get("t", "n") not in {"n", "b", "str", "e"}:
                raise ValueError("Unsupported formula cache representation")
            if any(v.text is not None for v in values) or "t" in cell.attrib:
                for v in values:
                    cell.remove(v)
                cell.attrib.pop("t", None)
                dirty[part] = tree
                cleared += 1
    if formula_count:
        for key in ("fullCalcOnLoad", "forceFullCalc"):
            if options.get(key) not in {"1", "true"}:
                options.set(key, "1")
                dirty["xl/workbook.xml"] = workbook
    changed = {
        part: ET.tostring(tree, xml_declaration=True, encoding="UTF-8")
        for part, tree in dirty.items()
    }
    return changed, {
        "status": "edited",
        "original_sha256": expected,
        "edit_profile": PROFILE,
        "formula_count": formula_count,
        "changes_applied": len(changes),
        "formula_caches_invalidated": cleared,
        "revision_evidence": {
            "source_sha256": expected,
            "cell_edits": {
                "changed": actual,
                "examples": examples,
                "examples_truncated": actual > len(examples),
            },
        },
    }


def edit(source: Path, data: bytes, expected: str, changes, output: Path) -> dict:
    if not isinstance(changes, list) or not 1 <= len(changes) <= sheets.MAX_CELLS:
        raise ValueError("Changes must be a nonempty bounded list")
    if output.exists() or output.is_symlink():
        raise ValueError("Choose a new output path")
    replacements, details = _build(data, changes, expected)
    with tempfile.TemporaryDirectory(prefix=".alysis-xlsx-preserve-", dir=output.parent) as stage:
        candidate = Path(stage) / "output.xlsx"
        calculation._write_parts(data, replacements, candidate)
        produced = sheets._snapshot(candidate)
        blockers = sheets._package(produced, preservation_profile=True)
        if blockers:
            raise ValueError(
                "Edited workbook failed preservation preflight: " + "; ".join(blockers[:8])
            )
        if hashlib.sha256(sheets._snapshot(source)).hexdigest() != expected:
            raise ValueError("Source is stale: changed during edit")
        # This is private staging; the runner still checks and publishes atomically.
        with output.open("xb") as stream:
            stream.write(produced)
    return details
