"""Changing cells of a workbook in place.

Most workbooks people have were saved by Excel and hold things a spreadsheet library drops or
rewrites: charts, filters, conditional formats, validations, printer settings, pivot tables. Here
only the XML of the changed cells is written, and every other part of the file stays as it was.
"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from bisect import bisect_right
from collections.abc import Iterable
from copy import deepcopy

from lxml import etree
from openpyxl.formula.translate import Translator
from openpyxl.styles.colors import COLOR_INDEX
from openpyxl.styles.numbers import BUILTIN_FORMATS
from openpyxl.utils.cell import absolute_coordinate, get_column_letter, range_boundaries

from . import cell_ranges, list_growth, mixed_looks, themes
from .everywhere import changed_words, written_over
from .package_parts import rels_name, target_part, xml_bytes

PROFILE = "cells_in_place"
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
CT = "{http://schemas.openxmlformats.org/package/2006/content-types}"
SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
CELLS_ONLY = (
    "In this workbook cells can be changed, added and formatted, sheets and charts added, and "
    "column widths, the page setup and the print area (extend_print_area) changed; everything "
    "else, such as filters and rules, stays as it is, or grows with its list (extended_ranges). "
    "Layout changes other than those (merges, row heights) are not available for it."
)
# What may come after an element this module adds, in the order the format prescribes.
_AFTER_COLS = ("sheetData",)
_AFTER_CALC = (
    *("oleSize", "customWorkbookViews", "pivotCaches", "smartTagPr", "smartTagTypes"),
    *("webPublishing", "fileRecoveryPr", "webPublishObjects", "extLst"),
)


def _xml(data: bytes):
    root = etree.fromstring(
        data,
        etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=True),
    )
    if root.getroottree().docinfo.doctype:
        raise ValueError("Workbook XML must not contain DTDs or entities")
    return root


def _rels(parts: dict[str, bytes], part: str) -> dict[str, tuple[str, str]]:
    data = parts.get(rels_name(part))
    result = {}
    for rel in _xml(data) if data else ():
        if rel.get("TargetMode") == "External":
            continue
        target = target_part(part, rel.get("Target") or "")
        result[rel.get("Id")] = (str(rel.get("Type")), target)
    return result


def two_contents(sheet: str, reference: str) -> str:
    return (
        f"{sheet}!{reference} gets two contents. Give each cell one value or formula; a range "
        "counts for every cell in it."
    )


def unknown_sheet(name: object, sheets) -> str:
    """What to say about a change of a worksheet the workbook doesn't have."""
    if not isinstance(name, str) or not name:
        return "Each change names its worksheet: sheet, with its exact name."
    return (
        f"There is no worksheet named {name!r}. The workbook has: {', '.join(map(repr, sheets))}. "
        'To add one, put {"add_sheet": {"name": ..., "rows": [[...], ...]}} into the same '
        "changes; the other changes can then name it."
    )


def problem(parts) -> str | None:
    """Why no cell of this package can be changed, or None."""
    names = {name.lower() for name in parts}
    if any(name.startswith("_xmlsignatures/") for name in names):
        return "The workbook is digitally signed; a change would void the signature"
    if not {"xl/workbook.xml", "xl/_rels/workbook.xml.rels", "xl/styles.xml"} <= names:
        return "The workbook's package layout is unsupported"
    return None


def _insert_before(parent, element, following: tuple[str, ...]) -> None:
    for index, child in enumerate(parent):
        if child.tag in {NS + name for name in following}:
            parent.insert(index, element)
            return
    parent.append(element)


class Areas:
    """Ranges of cells, found by a cell in them without looking through all of them."""

    _SMALL = 64

    def __init__(self, bounds) -> None:
        self.cells: dict[tuple[int, int], tuple[int, int, int, int]] = {}
        self.large: list[tuple[int, int, int, int]] = []
        for area in bounds:
            left, top, right, bottom = area
            if (right - left + 1) * (bottom - top + 1) > self._SMALL:
                self.large.append(area)
                continue
            for row in range(top, bottom + 1):
                for column in range(left, right + 1):
                    self.cells.setdefault((row, column), area)

    def at(self, row: int, column: int) -> tuple[int, int, int, int] | None:
        found = self.cells.get((row, column))
        if found is not None:
            return found
        return next(
            (
                area
                for area in self.large
                if area[0] <= column <= area[2] and area[1] <= row <= area[3]
            ),
            None,
        )


class _Sheet:
    """A worksheet's cells, with what each change needs to know about the others.

    Everything about the whole sheet is collected once here: a change that looked through the
    sheet by itself would make filling a long column take minutes."""

    def __init__(self, name: str, part: str, root, position) -> None:
        self.name, self.part, self.root = name, part, root
        self.data = root.find(NS + "sheetData")
        if self.data is None:
            raise ValueError("Cells can only be changed on an ordinary worksheet")
        self.rows: dict[int, object] = {}
        self.cells: dict[tuple[int, int], object] = {}
        last = 0
        for row in self.data.findall(NS + "row"):
            # The format lets a writer leave the numbers out: then it is the next row or cell.
            last = int(row.get("r") or last + 1)
            row.set("r", str(last))
            self.rows[last] = row
            column = 0
            for cell in row.findall(NS + "c"):
                column = position(cell.get("r"))[1] if cell.get("r") else column + 1
                cell.set("r", f"{get_column_letter(column)}{last}")
                self.cells[last, column] = cell
        # In order, to find where a new row or cell belongs.
        self.row_order = sorted(self.rows)
        self.column_order: dict[int, list[int]] = {}
        # The formulas cells have in common: ranges with one result, and shared ones by their id.
        self.shared: dict[str | None, list[tuple]] = {}
        results = []
        for (number, column), cell in self.cells.items():
            self.column_order.setdefault(number, []).append(column)
            formula = cell.find(NS + "f")
            if formula is None:
                continue
            if formula.get("t") in ("array", "dataTable"):
                results.append(range_boundaries(formula.get("ref") or cell.get("r")))
            elif formula.get("t") == "shared":
                self.shared.setdefault(formula.get("si"), []).append((cell, formula))
        for columns in self.column_order.values():
            columns.sort()
        self.results = Areas(results)
        self.merged = Areas(
            range_boundaries(area.get("ref"))
            for area in root.iterfind(f"{NS}mergeCells/{NS}mergeCell")
        )
        self.dimensions: dict[int, object] = {}
        self.tables: dict[str, object] = {}
        # The tables of these with a changed column title.
        self.retitled: set = set()
        # What each changed cell held before; None for an empty one.
        self.before: dict[tuple[int, int], object] = {}

    def column(self, number: int):
        if number not in self.dimensions:
            self.dimensions[number] = next(
                (
                    column
                    for column in self.root.iterfind(f"{NS}cols/{NS}col")
                    if int(column.get("min")) <= number <= int(column.get("max"))
                ),
                None,
            )
        return self.dimensions[number]

    def cell(self, row: int, column: int):
        """The cell's element, made in its place when the sheet has none there."""
        found = self.cells.get((row, column))
        if found is not None:
            return found
        line = self.rows.get(row)
        if line is None:
            line = etree.Element(NS + "row", r=str(row))
            place = bisect_right(self.row_order, row)
            if place == len(self.row_order):
                self.data.append(line)
            else:
                self.rows[self.row_order[place]].addprevious(line)
            self.row_order.insert(place, row)
            self.rows[row] = line
        # A new cell shows its row's or its column's look, as it does when a person types in it.
        style = self.look(row, column)
        found = etree.Element(NS + "c", r=f"{get_column_letter(column)}{row}")
        if style:
            found.set("s", style)
        columns = self.column_order.setdefault(row, [])
        place = bisect_right(columns, column)
        if place == len(columns):
            extension = line.find(NS + "extLst")
            line.append(found) if extension is None else extension.addprevious(found)
        else:
            self.cells[row, columns[place]].addprevious(found)
        columns.insert(place, column)
        line.attrib.pop("spans", None)
        self.cells[row, column] = found
        return found

    def look(self, row: int, column: int) -> str | None:
        """The style of a cell, or the one a new cell there gets from its row or column."""
        found = self.cells.get((row, column))
        if found is not None:
            return found.get("s")
        line = self.rows.get(row)
        if line is not None and line.get("customFormat") in ("1", "true") and line.get("s"):
            return line.get("s")
        dimension = self.column(column)
        return None if dimension is None else dimension.get("style")

    def check(self, row: int, column: int, *, unlocked: bool) -> None:
        merged = self.merged.at(row, column)
        if merged is not None and (column, row) != merged[:2]:
            raise ValueError("Cannot change a merged cell except its top-left cell")
        if not unlocked and self.protected():
            raise ValueError(
                f"The sheet {self.name} is protected, and {get_column_letter(column)}{row} is locked; "
                "its owner has to unlock it first. Only the contents of cells left open for input "
                "can be changed, without format or format_like"
            )

    def protected(self) -> bool:
        protection = self.root.find(NS + "sheetProtection")
        return protection is not None and protection.get("sheet") in ("1", "true")

    def check_unprotected(self) -> None:
        if self.protected():
            raise ValueError(
                f"The sheet {self.name} is protected; its owner has to unlock it first"
            )

    def titled_column(self, row: int, column: int):
        """The table's column whose title this cell holds, if it holds one."""
        for table in self.tables.values():
            left, top, right, _ = range_boundaries(table.get("ref"))
            if table.get("headerRowCount", "1") != "0" and row == top and left <= column <= right:
                return table.findall(f"{NS}tableColumns/{NS}tableColumn")[column - left]
        return None

    def release_formula(self, row: int, column: int) -> None:
        """Free a cell from a formula it shares, so changing it leaves the others as they are."""
        if self.results.at(row, column) is not None:
            raise ValueError("This cell is part of an array formula or data table")
        own = self.cells.get((row, column))
        formula = None if own is None else own.find(NS + "f")
        if formula is None or formula.get("t") != "shared":
            return
        group = self.shared.pop(formula.get("si"))
        first, text = next((cell.get("r"), f.text) for cell, f in group if f.text)
        for cell, shared in group:
            shared.text = Translator("=" + text, origin=first).translate_formula(cell.get("r"))[1:]
            for name in ("t", "si", "ref"):
                shared.attrib.pop(name, None)

    def grow(self, row: int, column: int) -> None:
        dimension = self.root.find(NS + "dimension")
        if dimension is None or not dimension.get("ref"):
            return
        left, top, right, bottom = range_boundaries(dimension.get("ref"))
        area = (min(left, column), min(top, row), max(right, column), max(bottom, row))
        dimension.set(
            "ref",
            f"{get_column_letter(area[0])}{area[1]}:{get_column_letter(area[2])}{area[3]}",
        )

    def copy_width(self, source: int, target: int) -> None:
        pattern = self.column(source)
        if pattern is None or not pattern.get("width") or self.column(target) is not None:
            return
        columns = self.root.find(NS + "cols")
        new = deepcopy(pattern)
        new.set("min", str(target))
        new.set("max", str(target))
        for name in ("hidden", "outlineLevel", "collapsed"):
            new.attrib.pop(name, None)
        later = next((c for c in columns if int(c.get("min")) > target), None)
        columns.append(new) if later is None else later.addprevious(new)
        self.dimensions[target] = new


class _Styles:
    """The workbook's looks. A changed look is added; the ones other cells use stay."""

    def __init__(self, data: bytes) -> None:
        self.root = _xml(data)
        self.looks = self.root.find(NS + "cellXfs")
        if self.looks is None:
            raise ValueError("The workbook's styles are unsupported")
        self.changed = False
        self.known: dict = {}
        self.listed = self.looks.findall(NS + "xf")
        self.formats: dict[int, str] = {}

    def _look(self, index: int):
        return self.listed[index] if 0 <= index < len(self.listed) else self.listed[0]

    def unlocked(self, index: int) -> bool:
        """Whether a protected sheet leaves cells with this look open for input."""
        protection = self._look(index).find(NS + "protection")
        return protection is not None and protection.get("locked") in ("0", "false")

    def font_id(self, index: int) -> int:
        return int(self._look(index).get("fontId") or 0)

    def font(self, index: int):
        return self.root.find(NS + "fonts").findall(NS + "font")[self.font_id(index)]

    def number_format(self, index: int) -> str:
        if index not in self.formats:
            self.formats[index] = self._number_format(index)
        return self.formats[index]

    def _number_format(self, index: int) -> str:
        code = int(self._look(index).get("numFmtId") or 0)
        for item in self.root.iterfind(f"{NS}numFmts/{NS}numFmt"):
            if int(item.get("numFmtId")) == code:
                return item.get("formatCode") or "General"
        return BUILTIN_FORMATS.get(code, "General")

    def _add(self, group: str, element) -> str:
        holder = self.root.find(NS + group)
        holder.append(element)
        size = len([child for child in holder if isinstance(child.tag, str)])
        holder.set("count", str(size))
        return str(size - 1)

    def _font(self, index: int, style: dict):
        fonts = self.root.find(NS + "fonts").findall(NS + "font")
        font = deepcopy(fonts[index])
        order = ("b", "i", "strike", "condense", "extend", "outline", "shadow", "u", "vertAlign")
        order += ("sz", "color", "name", "family", "charset", "scheme")

        def put(name: str, **attributes) -> None:
            for old in font.findall(NS + name):
                font.remove(old)
            if attributes.pop("off", False):
                return
            _insert_before(
                font, etree.Element(NS + name, **attributes), order[order.index(name) + 1 :]
            )

        if "bold" in style:
            put("b", off=not style["bold"])
        if "italic" in style:
            put("i", off=not style["italic"])
        if "font_size" in style:
            put("sz", val=f"{style['font_size']:g}")
        if "font_color" in style:
            put("color", rgb="FF" + style["font_color"][1:].upper())
        return font

    def _number_format_id(self, code: str) -> str:
        for number, built_in in BUILTIN_FORMATS.items():
            if built_in == code:
                return str(number)
        formats = self.root.find(NS + "numFmts")
        if formats is None:
            formats = etree.Element(NS + "numFmts")
            self.root.insert(0, formats)
        for item in formats:
            if item.get("formatCode") == code:
                return item.get("numFmtId")
        number = str(max([163, *(int(item.get("numFmtId")) for item in formats)]) + 1)
        etree.SubElement(formats, NS + "numFmt", numFmtId=number, formatCode=code)
        formats.set("count", str(len(formats)))
        return number

    def changed_look(self, index: int, style: dict) -> int:
        key = (index, tuple(sorted(style.items())))
        if key in self.known:
            return self.known[key]
        look = deepcopy(self._look(index))
        if {"bold", "italic", "font_size", "font_color"} & set(style):
            look.set("fontId", self._add("fonts", self._font(int(look.get("fontId") or 0), style)))
            look.set("applyFont", "1")
        if "fill" in style:
            fill = etree.Element(NS + "fill")
            pattern = etree.SubElement(fill, NS + "patternFill", patternType="solid")
            etree.SubElement(pattern, NS + "fgColor", rgb="FF" + style["fill"][1:].upper())
            etree.SubElement(pattern, NS + "bgColor", indexed="64")
            look.set("fillId", self._add("fills", fill))
            look.set("applyFill", "1")
        if "number_format" in style:
            look.set("numFmtId", self._number_format_id(style["number_format"]))
            look.set("applyNumberFormat", "1")
        if "align" in style or "wrap" in style:
            alignment = look.find(NS + "alignment")
            if alignment is None:
                alignment = etree.Element(NS + "alignment")
                look.insert(0, alignment)
            if "align" in style:
                alignment.set("horizontal", style["align"])
            if "wrap" in style:
                alignment.set("wrapText", "1" if style["wrap"] else "0")
            look.set("applyAlignment", "1")
        self.known[key] = int(self._add("cellXfs", look))
        self.listed.append(look)
        self.changed = True
        return self.known[key]


def _extend_table(sheet: _Sheet, table, texts: list[str]) -> tuple[dict | None, dict | None]:
    """Take rows written directly below a table into it; the second is a row of totals that
    stays outside."""
    # A totals row ends its table, and a table filled by a query gets its rows from there.
    if int(table.get("totalsRowCount") or 0) or table.get("tableType") == "queryTable":
        return None, None
    bounds = left, top, right, bottom = range_boundaries(table.get("ref"))

    def now(row: int, column: int):
        return _content(sheet.cells.get((row, column)), texts)

    def before(row: int, column: int):
        return sheet.before[row, column] if (row, column) in sheet.before else now(row, column)

    last, total = cell_ranges.rows_joining_table(
        bounds,
        before,
        now,
        lambda row, column: (row, column) in sheet.before,
        lambda row, column: sheet.merged.at(row, column) is not None,
        sheet=sheet.name,
    )
    name = table.get("displayName") or table.get("name")
    left_out = cell_ranges.outside(sheet.name, name, last + 1) if total else None
    if last == bottom:
        return None, left_out
    area = f"{get_column_letter(left)}{top}:{get_column_letter(right)}{last}"
    chosen = table.find(NS + "autoFilter")
    if chosen is not None:
        chosen.set("ref", area)
    table.set("ref", area)
    return {"sheet": sheet.name, "table": name, "range": area}, left_out


def _shared_items(parts: dict[str, bytes]) -> list:
    data = parts.get("xl/sharedStrings.xml")
    return _xml(data).findall(NS + "si") if data else []


def _item_text(item) -> str:
    return "".join(
        node.text or "" for node in item.iter(NS + "t") if node.getparent().tag != NS + "rPh"
    )


def _shared_texts(parts: dict[str, bytes]) -> list[str]:
    return [_item_text(item) for item in _shared_items(parts)]


def _runs(item) -> list[tuple[object, str]]:
    """The stretches of a text in several looks, each with its properties, or None where it looks
    like the cell. A plain text has none."""
    if item is None or item.find(NS + "r") is None:
        return []
    return [
        (
            deepcopy(node.find(NS + "rPr")) if node.tag == NS + "r" else None,
            "".join(text.text or "" for text in node.iter(NS + "t")),
        )
        for node in item
        if node.tag in (NS + "r", NS + "t")
    ]


def _shown_color(color, theme: themes.Theme, palette_changed: bool) -> str | None:
    """A colour as it is shown, or None where that can't be told."""
    if color is None or color.get("auto") in ("1", "true"):
        return "#000000"
    if rgb := color.get("rgb"):
        shown = f"#{rgb[-6:].upper()}"
    elif (number := color.get("theme") or "").isdigit():
        order = themes.EXCEL_ORDER
        shown = theme.colors.get(order[int(number)], "") if int(number) < len(order) else ""
    elif (number := color.get("indexed") or "").isdigit():
        known = int(number) < len(COLOR_INDEX) and not palette_changed
        # 64 stands for the colour of the system's text.
        shown = (
            "#000000" if number == "64" else f"#{COLOR_INDEX[int(number)][-6:]}" if known else ""
        )
    else:
        return None
    if not re.fullmatch(r"#[0-9A-F]{6}", shown):
        return None
    tint = mixed_looks.number(color.get("tint"))
    if not tint:
        return shown
    return themes.shaded(shown, times=1 - abs(tint), plus=max(tint, 0))


def _run_look(properties, cell_look: mixed_looks.Look, color_of) -> mixed_looks.Look:
    """The look in the properties of a stretch of text, or in a cell's font. What a stretch says
    nothing about looks like the cell."""
    look: mixed_looks.Look = {
        name: cell_look[name] for name in ("font_size", "font", "font_color") if name in cell_look
    }
    for item in properties:
        name, value = etree.QName(item).localname, item.get("val")
        if name in ("b", "i", "strike"):
            if value not in ("0", "false"):
                look[{"b": "bold", "i": "italic", "strike": "strikethrough"}[name]] = True
        elif name == "u" and value != "none":
            look["underline"] = True if value in (None, "single") else value
        elif name == "vertAlign" and value != "baseline":
            look[value] = True
        elif name == "sz":
            look["font_size"] = mixed_looks.number(value)
        elif name in ("rFont", "name"):
            look["font"] = value
        elif name == "color":
            look["font_color"] = color_of(item)
    return look


def _content(cell, texts: list[str]):
    """What a cell holds: its formula with "=", or its value."""
    if cell is None:
        return None
    formula = cell.find(NS + "f")
    if formula is not None:
        return "=" + (formula.text or "")
    if cell.get("t") == "inlineStr":
        return "".join(node.text or "" for node in cell.iter(NS + "t"))
    value = cell.find(NS + "v")
    if value is None or value.text is None:
        return None
    kind = cell.get("t", "n")
    if kind == "s":
        return texts[int(value.text)]
    if kind == "b":
        return value.text == "1"
    if kind != "n":
        return value.text
    number = float(value.text)
    return int(number) if number.is_integer() and abs(number) < 1e15 else number


def _write(cell, value, formula: bool) -> None:
    for child in list(cell):
        if child.tag in (NS + "f", NS + "v", NS + "is"):
            cell.remove(child)
    # Which picture or spilled range the old content had doesn't belong to the new one.
    for name in ("t", "cm", "vm"):
        cell.attrib.pop(name, None)
    if value is None:
        return
    if formula:
        node = etree.Element(NS + "f")
        node.text = value[1:]
    elif isinstance(value, str):
        cell.set("t", "inlineStr")
        node = etree.Element(NS + "is")
        text = etree.SubElement(node, NS + "t")
        text.text = value
        text.set(SPACE, "preserve")
    else:
        if isinstance(value, bool):
            cell.set("t", "b")
        node = etree.Element(NS + "v")
        node.text = str(int(value)) if isinstance(value, bool) else repr(value)
    cell.insert(0, node)


def _calculate_on_open(parts: dict[str, bytes], workbook, sheets: dict[str, _Sheet]) -> int:
    """Have the spreadsheet program work every formula out again, and drop the old results: they
    may rest on the changed cells. Returns how many formulas the workbook has."""
    calculation = workbook.find(NS + "calcPr")
    if calculation is None:
        calculation = etree.Element(NS + "calcPr")
        _insert_before(workbook, calculation, _AFTER_CALC)
    calculation.set("fullCalcOnLoad", "1")
    loaded = {sheet.part: sheet.root for sheet in sheets.values()}
    formulas = 0
    for name in list(parts):
        if not name.startswith("xl/worksheets/") or not name.endswith(".xml"):
            continue
        root = loaded[name] if name in loaded else _xml(parts[name])
        cells = [cell for cell in root.iter(NS + "c") if cell.find(NS + "f") is not None]
        for cell in cells:
            for value in cell.findall(NS + "v"):
                cell.remove(value)
            cell.attrib.pop("t", None)
        formulas += len(cells)
        if cells and name not in loaded:
            parts[name] = xml_bytes(root)
    return formulas


def _saved_formulas(parts: dict[str, bytes], sheets: dict[str, _Sheet]) -> int | None:
    """How many formulas the workbook has when each still has its saved result, None otherwise."""
    loaded = {sheet.part: sheet.root for sheet in sheets.values()}
    formulas = 0
    for name in parts:
        if name.startswith("xl/worksheets/") and name.endswith(".xml"):
            root = loaded[name] if name in loaded else _xml(parts[name])
            for cell in root.iter(NS + "c"):
                if cell.find(NS + "f") is not None:
                    if cell.find(NS + "v") is None:
                        return None
                    formulas += 1
    return formulas


def _formula_texts(parts: dict[str, bytes], sheets: dict[str, _Sheet]):
    """Every formula of the workbook's cells and tables."""
    loaded = {sheet.part: sheet.root for sheet in sheets.values()}
    for name, data in parts.items():
        if name.startswith("xl/worksheets/") and name.endswith(".xml"):
            root = loaded[name] if name in loaded else _xml(data)
            yield from (node.text or "" for node in root.iter(NS + "f"))
        elif name.startswith("xl/tables/") and name.endswith(".xml"):
            for kind in ("calculatedColumnFormula", "totalsRowFormula"):
                yield from (node.text or "" for node in _xml(data).iter(NS + kind))


def _drop_calculation_order(parts: dict[str, bytes]) -> None:
    """The saved calculation order names cells whose formulas may be gone; programs rebuild it."""
    links = "xl/_rels/workbook.xml.rels"
    relations = _xml(parts[links])
    for rel in list(relations):
        if rel.get("Type") == _REL_TYPE + "calcChain":
            relations.remove(rel)
            part = posixpath.normpath(posixpath.join("xl", rel.get("Target"))).lstrip("/")
            parts.pop(part, None)
            types = _xml(parts["[Content_Types].xml"])
            for override in types.findall(CT + "Override"):
                if (override.get("PartName") or "").lstrip("/") == part:
                    types.remove(override)
            parts["[Content_Types].xml"] = xml_bytes(types)
            parts[links] = xml_bytes(relations)


def _write_runs(cell, runs: list[tuple[object, str]]) -> None:
    """Give a cell just written with a text the looks of its stretches."""
    holder = cell.find(NS + "is")
    for child in list(holder):
        holder.remove(child)
    for properties, words in runs:
        if words:
            run = etree.SubElement(holder, NS + "r")
            if properties is not None:
                run.append(deepcopy(properties))
            text = etree.SubElement(run, NS + "t")
            text.text = words
            text.set(SPACE, "preserve")


def _keep_looks(
    cell, value, runs: list, fonts: tuple, color_of, *, keep: bool, chosen: dict
) -> list[dict]:
    """Give a cell just written the looks its old text had in the words that stay, and return the
    looks that are gone. ``fonts`` are the cell's own, before and now.

    A number or a formula can't have several looks, and a font given to the whole cell is for all
    of its text (``keep``). So is the cell's own font for a text in which no old word stays."""
    plain: mixed_looks.Look = {"font_color": color_of(None)}
    before, now = (_run_look(font, plain, color_of) for font in fonts)
    pieces = [(words, True) for _, words in runs]
    old = "".join(words for words, _ in pieces)
    written = [(0, len(old), str(value))]
    if keep and isinstance(value, str) and old.strip():
        changes = changed_words(old, value)
        staying = written_over(pieces, [(start, end, "") for start, end, _ in changes])
        if any(char.isalnum() for char in "".join(staying)):
            written, now = changes, None
            texts = written_over(pieces, changes)
            _write_runs(cell, [(own, text) for (own, _), text in zip(runs, texts, strict=True)])
    looks = [
        (words, _run_look(own, before, color_of) if own is not None and len(own) else before)
        for own, words in runs
    ]
    return mixed_looks.lost(looks, written, chosen=chosen, now=now)


def _grow_ranges(
    parts, workbook, listed: dict, sheets: dict, texts: list[str]
) -> list_growth.Growth:
    """Take along what covers a list when rows were written directly below it."""

    def lists(sheet: _Sheet) -> list_growth.Lists:
        def now(row: int, column: int):
            return _content(sheet.cells.get((row, column)), texts)

        def before(row: int, column: int):
            place = row, column
            return sheet.before[place] if place in sheet.before else now(row, column)

        return list_growth.Lists(
            sheet.name,
            before,
            now,
            lambda row, column: (row, column) in sheet.before,
            lambda row, column: sheet.merged.at(row, column) is not None,
        )

    found = {
        name: lists(sheet)
        for name, sheet in sheets.items()
        # Emptying cells makes no list longer. The rules of a protected sheet are its owner's.
        if any(
            old is None and _content(sheet.cells.get(place), texts) is not None
            for place, old in sheet.before.items()
        )
        and not sheet.protected()
    }
    growth = list_growth.Growth(found)
    if not found:
        return growth
    growth.names(workbook, list(listed))
    for name, (kind, part) in listed.items():
        if kind != _REL_TYPE + "worksheet" or part not in parts:
            continue
        if name in sheets:
            growth.sheet(name, sheets[name].root)
        elif b"dataValidation" in parts[part]:
            # A drop-down list can take its choices from another sheet.
            root = _xml(parts[part])
            if growth.sheet(name, root):
                parts[part] = xml_bytes(root)
        for relation, drawing in _rels(parts, part).values():
            for kind_of, chart in (
                _rels(parts, drawing).values() if relation == _REL_TYPE + "drawing" else ()
            ):
                if kind_of == _REL_TYPE + "chart" and chart in parts:
                    root = _xml(parts[chart])
                    if growth.chart(name, root):
                        parts[chart] = xml_bytes(root)
    return growth


def _extend_print_area(workbook, listed: dict, change: dict, before: dict, tools) -> None:
    """Print the given range too. A sheet without a print area prints all of it anyway.

    `before` are the texts of the names as they were: the area may have grown with its list."""
    name, wanted = change.get("sheet"), change["extend_print_area"]
    if not isinstance(name, str) or listed.get(name, ("",))[0] != _REL_TYPE + "worksheet":
        raise ValueError(unknown_sheet(name, listed))
    tools._print_range(wanted)
    of_wish = range_boundaries(wanted)
    for item in workbook.iterfind(f"{NS}definedNames/{NS}definedName"):
        own = item.get("localSheetId") == str(list(listed).index(name))
        if not own or item.get("name") != "_xlnm.Print_Area":
            continue
        areas = [list_growth.one_area(text or "") for text in (before[item], item.text)]
        if None in areas:
            raise ValueError("This sheet's print area is no single range, so it can't be extended")
        sheet = item.text.rpartition("!")[0]
        area = absolute_coordinate(list_growth.printed_with(of_wish, *areas))
        item.text = f"{sheet}!{area}"


def edit(data: bytes, changes: list, tools, print_areas: Iterable[dict] = ()) -> tuple[bytes, dict]:
    """Return the package with the changes made, and the evidence of what changed.

    `tools` is the module with the rules both ways of editing share (sheets). `print_areas` are
    the changes that extend one."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos, comment = archive.infolist(), archive.comment
        parts = {info.filename: archive.read(info) for info in infos}
    if reason := problem(parts):
        raise ValueError("Workbook cannot be safely edited: " + reason)
    workbook = _xml(parts["xl/workbook.xml"])
    relations = _rels(parts, "xl/workbook.xml")
    listed = {
        sheet.get("name"): relations.get(sheet.get(R + "id"), ("", ""))
        for sheet in workbook.iterfind(f"{NS}sheets/{NS}sheet")
    }
    defined = tools.local_names(workbook, [])
    properties = workbook.find(NS + "workbookPr")
    epoch = tools.epoch(properties is not None and properties.get("date1904") in ("1", "true"))
    styles = _Styles(parts["xl/styles.xml"])
    items = _shared_items(parts)
    texts = [_item_text(item) for item in items]
    shared_runs = {index: runs for index, item in enumerate(items) if (runs := _runs(item))}
    del items  # A long list of texts takes many times its size as XML.
    looks_lost = []
    theme = themes.read(
        next(
            (parts.get(part) for kind, part in relations.values() if kind == _REL_TYPE + "theme"),
            None,
        )
    )
    own_palette = styles.root.find(f"{NS}colors/{NS}indexedColors") is not None

    def color_of(color) -> str | None:
        return _shown_color(color, theme, own_palette)

    sheets: dict[str, _Sheet] = {}
    existing: dict[str, set[tuple[int, int]]] = {}
    touched, examples, changed = set(), [], 0
    for change in changes:
        if not isinstance(change, dict) or "cell" not in change:
            raise ValueError(CELLS_ONLY)
        style_only = "value" not in change and "formula" not in change
        value, is_formula, style = tools.cell_change(change, defined)
        name, reference = change.get("sheet"), change["cell"]
        kind, part = listed.get(name, ("", "")) if isinstance(name, str) else ("", "")
        if kind != _REL_TYPE + "worksheet" or part not in parts:
            raise ValueError(unknown_sheet(name, listed))
        if name not in sheets:
            sheet = sheets[name] = _Sheet(name, part, _xml(parts[part]), tools._position)
            for relation, target in _rels(parts, part).values():
                if relation == _REL_TYPE + "table":
                    sheet.tables[target] = _xml(parts[target])
            existing[name] = set(sheet.cells)
        sheet = sheets[name]
        row, column = tools._position(reference)
        if (name, reference) in touched:
            raise ValueError(two_contents(name, reference))
        touched.add((name, reference))
        only_value = not style_only and not {"format", "format_like"} & set(change)
        sheet.check(
            row,
            column,
            unlocked=only_value and styles.unlocked(int(sheet.look(row, column) or 0)),
        )
        if not style_only and (titled := sheet.titled_column(row, column)) is not None:
            old = titled.get("name")
            others = [item.get("name") for item in titled.getparent() if item is not titled]
            formulas = _formula_texts(parts, sheets)
            sheet.retitled.add(titled.getroottree().getroot())
            titled.set("name", cell_ranges.column_title(value, others, old, formulas))
        if is_formula:
            value = tools._formula_sheets(value, listed)
        if not style_only:
            sheet.release_formula(row, column)
        previous = _content(sheet.cells.get((row, column)), texts)
        if not style_only:
            sheet.before[row, column] = previous
        cell = sheet.cell(row, column)
        old_look = int(cell.get("s") or 0)
        looked = styles.number_format(old_look)
        runs = (
            shared_runs.get(int(cell.findtext(NS + "v")), [])
            if cell.get("t") == "s" and cell.find(NS + "v") is not None
            else _runs(cell.find(NS + "is"))
        )
        if "format_like" in change:
            like_row, like_column = tools._position(change["format_like"])
            like = sheet.cells.get((like_row, like_column))
            if like is None:
                raise cell_ranges.no_such_look(
                    change["format_like"],
                    max((place[0] for place in existing[name]), default=0),
                    max((place[1] for place in existing[name]), default=0),
                )
            cell.attrib.pop("s", None)
            if like.get("s"):
                cell.set("s", like.get("s"))
            sheet.copy_width(like_column, column)
        look = int(cell.get("s") or 0)
        if style:
            look = styles.changed_look(look, style)
            cell.set("s", str(look))
        if style_only:
            continue
        number_format = styles.number_format(look)
        new_look = "number_format" in style or "format_like" in change
        # A date already kept as text in a cell with a date format stays text unless asked.
        if not is_formula and (new_look or not tools._keeps_text(previous, number_format)):
            value = tools._dated(value, number_format)
        shown = tools._json_value(value)
        stored = tools._serial(value, epoch)
        _write(cell, stored, is_formula)
        if runs and stored is not None:
            fonts = styles.font(old_look), styles.font(look)
            keep = not is_formula and styles.font_id(look) == styles.font_id(old_look)
            looks_lost += [
                {"sheet": name, "cell": reference, **lost}
                for lost in _keep_looks(
                    cell, stored, runs, fonts, color_of, keep=keep, chosen=style
                )
            ]
        sheet.grow(row, column)
        if previous == value and type(previous) is type(value):
            continue
        changed += 1
        if len(examples) < tools.MAX_CHANGE_EXAMPLES:
            examples.append(
                {
                    "sheet": name,
                    "cell": reference,
                    "previous": _evidence(
                        previous, tools.shown_moment(previous, looked, epoch), looked
                    ),
                    "current": _evidence(value, shown, number_format),
                }
            )
    extended, left_out = [], []
    for sheet in sheets.values():
        for part, table in sheet.tables.items():
            grown, total = _extend_table(sheet, table, texts)
            if grown or table in sheet.retitled:
                parts[part] = xml_bytes(table)
            if grown:
                extended.append(grown)
            if total:
                left_out.append(total)
    names = {item: item.text for item in workbook.iterfind(f"{NS}definedNames/{NS}definedName")}
    growth = _grow_ranges(parts, workbook, listed, sheets, texts)
    for change in print_areas:
        _extend_print_area(workbook, listed, change, names, tools)
    # Formatting leaves every result as true as it was. Working them out again could only lose
    # those of functions that the calculator here doesn't know.
    trusted = not changed and not tools.wants_calculation(workbook)
    formulas = _saved_formulas(parts, sheets) if trusted else None
    kept = formulas is not None
    if not kept:
        formulas = _calculate_on_open(parts, workbook, sheets)
        _drop_calculation_order(parts)
    for sheet in sheets.values():
        parts[sheet.part] = xml_bytes(sheet.root)
    parts["xl/workbook.xml"] = xml_bytes(workbook)
    if styles.changed:
        parts["xl/styles.xml"] = xml_bytes(styles.root)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as target:
        target.comment = comment
        for info in infos:
            if info.filename in parts:
                target.writestr(info, parts[info.filename])
    return stream.getvalue(), {
        "formula_count": formulas,
        "results_kept": kept,
        "added_cells": growth.new_cells(
            {
                (sheet.name, *place): value
                for sheet in sheets.values()
                for place, value in sheet.before.items()
            }
        ),
        "left_out_cells": growth.left_out(),
        "extended_tables": extended,
        "rows_outside_tables": left_out,
        "extended_ranges": growth.said(),
        **mixed_looks.report(looks_lost, mixed_looks.ONLY_WHOLE_CELLS),
        "cell_edits": {
            "changed": changed,
            "examples": examples,
            "examples_truncated": changed > len(examples),
        },
    }


def _evidence(stored, value, number_format: str) -> dict:
    """What a receipt says of a cell. `value` shows what is `stored`, a date as ISO text."""
    kind = "f" if isinstance(value, str) and re.match(r"=.", value) else "s"
    if not isinstance(value, str):
        kind = "b" if isinstance(value, bool) else "n"
    elif not isinstance(stored, str):
        kind = "d"
    entry = {"type": kind, "value": value[:160] if isinstance(value, str) else value}
    if isinstance(value, str) and len(value) > 160:
        entry["text_truncated"] = True
    if number_format and number_format != "General":
        entry["number_format"] = number_format[:128]
    return entry
