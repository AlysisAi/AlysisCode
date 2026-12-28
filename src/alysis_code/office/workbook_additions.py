"""Adding to a workbook that exists: sheets, charts, column widths and print settings.

Each addition is a part of the file or an entry of its own, so everything the workbook already has
stays as it is. New sheets and charts are written the way a new workbook gets them (sheets.py), and
moved over from there.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Collection, Iterator
from copy import deepcopy

from lxml import etree
from openpyxl.utils.cell import get_column_letter

from . import charts
from .cell_editing import (
    _AFTER_CALC,
    _AFTER_COLS,
    CT,
    NS,
    SPACE,
    R,
    _content,
    _insert_before,
    _rels,
    _shared_texts,
    _Sheet,
    _Styles,
    _xml,
    problem,
    unknown_sheet,
)
from .package_parts import rels_name, xml_bytes

GUIDE = (
    "An existing workbook can get more in the same changes list. A new sheet, placed last: "
    "{add_sheet: {name, rows, cells, ...}} with the fields a sheet has in create, except charts; its "
    "formulas can use the other sheets. Charts: {sheet, charts: [{chart: 'line', title, "
    "categories: 'A2:A9', series: [{name, values: 'B2:B9'}], anchor?: 'H2'}]}; categories and "
    "values are cell ranges, also of cells that the same edit writes. Without anchor a chart goes "
    "beside the sheet's data. {sheet, remove_charts: ['H2']} removes charts by the anchor that "
    "inspect shows; to change a chart, remove it and add it anew. {sheet, column_widths: {'B': 24, "
    "'D:F': 12}} sets widths in characters."
)
# Letter, Letter Small, Tabloid, Ledger, Legal, Statement and Executive, as workbooks number them.
_US_SIZES = {b"1", b"2", b"3", b"4", b"5", b"6", b"7"}
_FOR_SHEET = ("charts", "remove_charts", "column_widths", "page_setup")
_DRAWING = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_XDR = "{" + _DRAWING + "}"
_PACKAGE_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
_CONTENT = "application/vnd.openxmlformats-officedocument."
_EMU = 9525
_AFTER_DRAWING = (
    *("legacyDrawing", "legacyDrawingHF", "drawingHF", "picture", "oleObjects", "controls"),
    *("webPublishItems", "tableParts", "extLst"),
)
_AFTER_PAGE = (
    *("headerFooter", "rowBreaks", "colBreaks", "customProperties", "cellWatches"),
    *("ignoredErrors", "smartTags", "drawing", *_AFTER_DRAWING),
)


def split(changes: list) -> tuple[list[dict], list, dict[str, dict]]:
    """The sheets to add, the changes of cells and layout, and what each sheet gets besides."""
    new, rest, extra = [], [], {}
    for change in changes:
        if not isinstance(change, dict):
            rest.append(change)
            continue
        if "add_sheet" in change:
            if set(change) != {"add_sheet"} or not isinstance(change["add_sheet"], dict):
                raise ValueError("add_sheet is a change of its own: {add_sheet: {name, rows, ...}}")
            if "charts" in change["add_sheet"]:
                raise ValueError(
                    "Give the new sheet's charts as another change: {sheet: its name, charts: [...]}"
                )
            new.append(change["add_sheet"])
            continue
        wanted = {key: change[key] for key in _FOR_SHEET if key in change}
        left = {key: value for key, value in change.items() if key not in wanted}
        if wanted:
            name = change.get("sheet")
            if not isinstance(name, str):
                raise ValueError(unknown_sheet(name, ()))
            entry = extra.setdefault(name, {})
            for key, value in wanted.items():
                if key == "column_widths":
                    if not isinstance(value, dict) or not value:
                        raise ValueError("column_widths maps columns to widths: {'B': 24}")
                    entry.setdefault(key, {}).update(value)
                elif key == "page_setup":
                    if key in entry:
                        raise ValueError("Give each sheet's page_setup once")
                    entry[key] = value
                else:
                    if not isinstance(value, list) or not value:
                        raise ValueError(f"{key} must be a non-empty list")
                    entry.setdefault(key, []).extend(value)
        if set(left) - {"sheet"} or not wanted:
            rest.append(left)
    return new, rest, extra


class _Package:
    """The parts of a workbook file, with what adding and removing one takes."""

    def __init__(self, data: bytes) -> None:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.infos, self.comment = archive.infolist(), archive.comment
            self.parts = {info.filename: archive.read(info) for info in self.infos}
        if reason := problem(self.parts):
            raise ValueError("Workbook cannot be safely edited: " + reason)
        self.types = _xml(self.parts["[Content_Types].xml"])
        self.workbook = _xml(self.parts["xl/workbook.xml"])
        self.sheets = {}
        relations = _rels(self.parts, "xl/workbook.xml")
        for sheet in self.workbook.iterfind(f"{NS}sheets/{NS}sheet"):
            kind, part = relations.get(sheet.get(R + "id"), ("", ""))
            if kind == _TYPE + "worksheet" and part in self.parts:
                self.sheets[sheet.get("name")] = part

    def data(self) -> bytes:
        self.parts["[Content_Types].xml"] = xml_bytes(self.types)
        self.parts["xl/workbook.xml"] = xml_bytes(self.workbook)
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as target:
            target.comment = self.comment
            known = {info.filename: info for info in self.infos}
            for name, content in self.parts.items():
                target.writestr(known.get(name, name), content)
        return stream.getvalue()

    def free(self, folder: str, stem: str) -> str:
        """A part name with the next number; names differ only in case nowhere in a package."""
        taken = [
            int(match[1])
            for name in self.parts
            if (match := re.fullmatch(rf"{folder}/{stem}(\d+)\.xml", name, re.IGNORECASE))
        ]
        return f"{folder}/{stem}{max(taken, default=0) + 1}.xml"

    def add(self, part: str, content: bytes, content_type: str) -> None:
        self.parts[part] = content
        etree.SubElement(
            self.types, CT + "Override", PartName="/" + part, ContentType=_CONTENT + content_type
        )

    def relate(self, part: str, kind: str, target: str) -> str:
        """The id under which `part` now refers to `target`."""
        name = rels_name(part)
        tag = "{" + _PACKAGE_RELS + "}"
        relations = (
            _xml(self.parts[name])
            if name in self.parts
            else etree.Element(tag + "Relationships", nsmap={None: _PACKAGE_RELS})
        )
        used = {relation.get("Id") for relation in relations}
        number = next(n for n in range(1, len(used) + 2) if f"rId{n}" not in used)
        etree.SubElement(
            relations,
            tag + "Relationship",
            Id=f"rId{number}",
            Type=_TYPE + kind,
            Target="/" + target,
        )
        self.parts[name] = xml_bytes(relations)
        return f"rId{number}"

    def unrelate(self, part: str, identifier: str) -> None:
        """Take the reference away, and the part it led to if nothing else refers to it."""
        name = rels_name(part)
        target = _rels(self.parts, part).get(identifier, ("", ""))[1]
        relations = _xml(self.parts[name])
        for relation in list(relations):
            if relation.get("Id") == identifier:
                relations.remove(relation)
        self.parts[name] = xml_bytes(relations)
        self._drop_unused(target)

    def _drop_unused(self, part: str) -> None:
        if part not in self.parts or any(part == target for target in self._targets()):
            return
        below = [target for _, target in _rels(self.parts, part).values()]
        self.parts.pop(rels_name(part), None)
        del self.parts[part]
        for override in self.types.findall(CT + "Override"):
            if (override.get("PartName") or "").lstrip("/") == part:
                self.types.remove(override)
        for target in below:
            self._drop_unused(target)

    def _targets(self) -> Iterator[str]:
        for name in self.parts:
            folder, separator, own = name.rpartition("_rels/")
            if separator and own.endswith(".rels") and folder:
                for _, target in _rels(self.parts, folder + own.removesuffix(".rels")).values():
                    yield target


# ---------------------------------------------------------------- new sheets


class _LooksOver:
    """Looks of cells in another workbook's styles, added to this workbook's as they are used."""

    def __init__(self, styles: _Styles, other: bytes) -> None:
        self.styles, self.other = styles, _xml(other)
        self.xfs = self.other.find(NS + "cellXfs").findall(NS + "xf")
        self.formats = {
            item.get("numFmtId"): item.get("formatCode")
            for item in self.other.iterfind(f"{NS}numFmts/{NS}numFmt")
        }
        # The ordinary font, empty fill and missing border mean the same in every workbook.
        self.known = {("fonts", "0"): "0", ("fills", "0"): "0", ("fills", "1"): "1"}
        self.known["borders", "0"] = "0"
        self.looks = {"0": "0"}

    def _part(self, group: str, index: str) -> str:
        if (group, index) not in self.known:
            element = [e for e in self.other.find(NS + group) if isinstance(e.tag, str)][int(index)]
            self.known[group, index] = self.styles._add(group, deepcopy(element))
        return self.known[group, index]

    def look(self, index: str) -> str:
        if index not in self.looks:
            look = deepcopy(self.xfs[int(index)])
            for name, group in (("fontId", "fonts"), ("fillId", "fills"), ("borderId", "borders")):
                look.set(name, self._part(group, look.get(name) or "0"))
            if code := self.formats.get(look.get("numFmtId")):
                look.set("numFmtId", self.styles._number_format_id(code))
            look.set("xfId", "0")
            self.looks[index] = self.styles._add("cellXfs", look)
            self.styles.changed = True
        return self.looks[index]


def add_sheets(data: bytes, new: list[dict], tools) -> bytes:
    """The workbook with the sheets after its own ones."""
    package = _Package(data)
    listing = package.workbook.find(NS + "sheets")
    names = [sheet.get("name") for sheet in listing]
    protection = package.workbook.find(NS + "workbookProtection")
    if protection is not None and protection.get("lockStructure") in ("1", "true"):
        raise ValueError(
            "The workbook's structure is protected, so no sheet can be added; its owner has to "
            "unlock it first"
        )
    if len(names) + len(new) > tools.MAX_SHEETS:
        raise ValueError(f"A workbook can hold at most {tools.MAX_SHEETS} worksheets here")
    written = io.BytesIO()
    tools._write_workbook(tools._create_spec({"sheets": new}, names), written)
    other = _Package(written.getvalue())
    texts = _shared_texts(other.parts)
    styles = _Styles(package.parts["xl/styles.xml"])
    looks = _LooksOver(styles, other.parts["xl/styles.xml"])
    tables = [_xml(content) for name, content in package.parts.items() if _is_table(name)]
    taken = {(table.get("displayName") or "").casefold() for table in tables}
    taken |= {
        (name.get("name") or "").casefold()
        for name in package.workbook.iterfind(f"{NS}definedNames/{NS}definedName")
    }
    last_table = max((int(table.get("id")) for table in tables), default=0)
    paper = _own_paper(package)
    for (name, source), wanted in zip(other.sheets.items(), new, strict=True):
        root = _xml(other.parts[source])
        if "paper" not in wanted.get("page_setup", {}):
            root.find(NS + "pageSetup").set("paperSize", str(tools.PAPERS[paper]))
        for view in root.iter(NS + "sheetView"):
            view.attrib.pop("tabSelected", None)
        for cell in root.iter(NS + "c"):
            if cell.get("s"):
                cell.set("s", looks.look(cell.get("s")))
            value = cell.find(NS + "v")
            if value is not None and not value.text:
                cell.remove(value)
            elif cell.get("t") == "s":
                _write_text(cell, value, texts[int(value.text)])
        part = package.free("xl/worksheets", "sheet")
        package.add(part, b"", "spreadsheetml.worksheet+xml")
        references = {item.get(R + "id"): item for item in root.iter(NS + "tablePart")}
        for identifier, (kind, target) in _rels(other.parts, source).items():
            if kind != _TYPE + "table":
                continue
            table = _xml(other.parts[target])
            if table.get("displayName").casefold() in taken:
                raise ValueError(
                    f"The workbook already has something called {table.get('displayName')}; give "
                    "the new table another name"
                )
            last_table += 1
            table.set("id", str(last_table))
            moved = package.free("xl/tables", "table")
            package.add(moved, xml_bytes(table), "spreadsheetml.table+xml")
            references[identifier].set(R + "id", package.relate(part, "table", moved))
        package.parts[part] = xml_bytes(root)
        etree.SubElement(
            listing,
            NS + "sheet",
            {
                "name": name,
                "sheetId": str(max(int(sheet.get("sheetId")) for sheet in listing) + 1),
                R + "id": package.relate("xl/workbook.xml", "worksheet", part),
            },
        )
    _move_names(package.workbook, other.workbook, len(names))
    if styles.changed:
        package.parts["xl/styles.xml"] = xml_bytes(styles.root)
    return package.data()


def _own_paper(package: _Package) -> str:
    """The name of the paper for what is added: US Letter where the workbook prints on US sizes."""
    sizes = {
        # A page that names no size is US Letter.
        size[1] if (size := re.search(rb"paperSize=[\"'](\d+)", page)) else b"1"
        for part in package.sheets.values()
        for page in re.findall(rb"<(?:\w+:)?pageSetup\b[^>]*>", package.parts[part])
    }
    return "Letter" if sizes and sizes <= _US_SIZES else "A4"


def _is_table(part: str) -> bool:
    return part.startswith("xl/tables/") and part.endswith(".xml")


def _write_text(cell, value, text: str) -> None:
    """The text itself instead of its number in the other workbook's list of texts."""
    cell.remove(value)
    cell.set("t", "inlineStr")
    node = etree.SubElement(etree.SubElement(cell, NS + "is"), NS + "t")
    node.text = text
    node.set(SPACE, "preserve")


def _move_names(workbook, other, sheets_before: int) -> None:
    """The new sheets' own names, such as their print areas."""
    names = other.findall(f"{NS}definedNames/{NS}definedName")
    if not names:
        return
    listing = workbook.find(NS + "definedNames")
    if listing is None:
        listing = etree.Element(NS + "definedNames")
        _insert_before(workbook, listing, ("calcPr", *_AFTER_CALC))
    for name in names:
        if name.get("localSheetId") is not None:
            name.set("localSheetId", str(int(name.get("localSheetId")) + sheets_before))
            listing.append(name)


# ---------------------------------------------------------------- charts and widths


def change_sheets(data: bytes, wanted: dict[str, dict], tools, *, unset: Collection[str]) -> bytes:
    """The workbook with the charts, column widths and page setup that each sheet is to get.

    `unset` names the sheets that this edit added without saying how they print. Printing one of
    them shows its charts whole; how the person's own sheets print stays theirs to say."""
    package = _Package(data)
    sheets: dict[str, _Sheet] = {}

    def sheet_named(name: str) -> _Sheet:
        if name not in sheets:
            part = package.sheets[name]
            sheets[name] = _Sheet(name, part, _xml(package.parts[part]), tools._position)
        return sheets[name]

    for name in wanted:
        if name not in package.sheets:
            raise ValueError(unknown_sheet(name, package.sheets))
        sheet_named(name).check_unprotected()
    paper = _own_paper(package)
    for name, change in wanted.items():
        sheet = sheet_named(name)
        for columns, width in change.get("column_widths", {}).items():
            _set_width(sheet.root, columns, width, tools)
        if "page_setup" in change:
            _set_page(sheet.root, change["page_setup"], tools, paper)
        elif name in unset and "charts" in change:
            _set_page(
                sheet.root, {"orientation": "landscape", "fit_to_pages": [1, 0]}, tools, paper
            )
        if "remove_charts" in change:
            _remove_charts(package, sheet, change["remove_charts"])
    entries = {
        name: [
            _chart(item, f"Sheet {name!r} chart {number}", tools)
            for number, item in enumerate(change["charts"], 1)
        ]
        for name, change in wanted.items()
        if "charts" in change
    }
    if entries:
        had = sum(name.startswith("xl/charts/chart") for name in package.parts)
        if had + sum(map(len, entries.values())) > charts.MAX_CHARTS:
            raise ValueError(f"A workbook can hold at most {charts.MAX_CHARTS} charts")
        _add_charts(package, entries, sheet_named, tools)
    for sheet in sheets.values():
        if sheet.name in wanted:
            package.parts[sheet.part] = xml_bytes(sheet.root)
    return package.data()


def _set_width(root, columns: str, width, tools) -> None:
    named = tools._column_widths({columns: width})
    first, last = min(named), max(named)
    listing = root.find(NS + "cols")
    if listing is None:
        listing = etree.Element(NS + "cols")
        _insert_before(root, listing, _AFTER_COLS)
    # An entry can stand for several columns: those outside the wanted ones keep theirs.
    kept, patterns = [], {}
    for entry in list(listing):
        start, end = int(entry.get("min")), int(entry.get("max"))
        for low, high in ((start, min(end, first - 1)), (max(start, last + 1), end)):
            if low <= high:
                piece = deepcopy(entry)
                piece.set("min", str(low))
                piece.set("max", str(high))
                kept.append(piece)
        for column in range(max(start, first), min(end, last) + 1):
            patterns[column] = entry
        listing.remove(entry)
    for column in range(first, last + 1):
        piece = deepcopy(patterns[column]) if column in patterns else etree.Element(NS + "col")
        piece.set("min", str(column))
        piece.set("max", str(column))
        # Stored widths include the padding beside the text, as Excel saves them.
        piece.set("width", f"{int((width * 7 + 5) / 7 * 256) / 256:g}")
        piece.set("customWidth", "1")
        piece.attrib.pop("bestFit", None)
        kept.append(piece)
    listing.extend(sorted(kept, key=lambda piece: int(piece.get("min"))))


def _set_page(root, setup, tools, paper: str) -> None:
    setup = tools._page_setup(setup, allow_print_area=False)
    if not setup:
        raise ValueError("page_setup must have at least one field")
    page = root.find(NS + "pageSetup")
    if page is None:
        page = etree.Element(NS + "pageSetup")
        _insert_before(root, page, _AFTER_PAGE)
        setup = {"paper": paper} | setup
    if "paper" in setup:
        page.set("paperSize", str(tools.PAPERS[setup["paper"]]))
    if "orientation" in setup:
        page.set("orientation", setup["orientation"])
    if "fit_to_pages" in setup:
        properties = root.find(NS + "sheetPr")
        if properties is None:
            properties = etree.Element(NS + "sheetPr")
            root.insert(0, properties)
        fit = properties.find(NS + "pageSetUpPr")
        if fit is None:
            fit = etree.SubElement(properties, NS + "pageSetUpPr")
        fit.set("fitToPage", "1")
        for name, pages in zip(("fitToWidth", "fitToHeight"), setup["fit_to_pages"], strict=True):
            page.set(name, str(pages))


def _chart(item, where: str, tools) -> dict:
    chart, anchor = tools._sheet_chart(item, where)
    if chart.inline:
        raise ValueError(
            f"{where}: in an existing workbook the categories and values of a chart are cell "
            "ranges, such as 'A2:A9'. Write numbers the workbook doesn't hold yet into cells in "
            "the same edit"
        )
    return {"chart": chart, "anchor": anchor, "data": None, "where": where}


def _drawing(package: _Package, sheet: _Sheet) -> tuple[object | None, str | None]:
    """The sheet's reference to its drawing, and the drawing's part."""
    reference = sheet.root.find(NS + "drawing")
    if reference is None:
        return None, None
    return reference, _rels(package.parts, sheet.part).get(reference.get(R + "id"), ("", None))[1]


def _place(anchor) -> tuple[int, int] | None:
    start = anchor.find(_XDR + "from")
    if start is None:
        return None
    return int(start.findtext(_XDR + "row")) + 1, int(start.findtext(_XDR + "col")) + 1


def _remove_charts(package: _Package, sheet: _Sheet, anchors: list) -> None:
    reference, part = _drawing(package, sheet)
    root = _xml(package.parts[part]) if part else etree.Element(_XDR + "wsDr")
    found: dict[str, list] = {}
    for anchor in root:
        chart = anchor.find(f".//{{{charts.C}}}chart")
        if chart is not None and (place := _place(anchor)):
            where = f"{get_column_letter(place[1])}{place[0]}"
            found.setdefault(where, []).append((anchor, chart.get(R + "id")))
    for wanted in dict.fromkeys(str(anchor).upper() for anchor in anchors):
        if wanted not in found:
            raise ValueError(
                f"{sheet.name} has no chart at {wanted}. "
                + (f"Its charts are at {', '.join(found)}." if found else "It has no charts.")
            )
        for anchor, identifier in found.pop(wanted):
            root.remove(anchor)
            package.unrelate(part, identifier)
    if len(root):
        package.parts[part] = xml_bytes(root)
    else:
        sheet.root.remove(reference)
        package.unrelate(sheet.part, reference.get(R + "id"))


def _add_charts(package: _Package, entries: dict[str, list], sheet_named, tools) -> None:
    """Write the charts into a workbook of their own, with the cells they show, and move them."""
    texts = _shared_texts(package.parts)
    by_name = {name.casefold(): name for name in package.sheets}
    needed = dict.fromkeys(entries)
    for host, items in entries.items():
        for item in items:
            chart = item["chart"]
            for area in (chart.categories, *(series.values for series in chart.series)):
                if name := by_name.get((area.sheet or host).casefold()):
                    needed[name] = None
    known = []
    for name in needed:
        cells = {}
        for place, cell in sheet_named(name).cells.items():
            value = _content(cell, texts)
            formula = cell.find(NS + "f") is not None
            cells[place] = (_saved_result(cell) if formula else value, formula, {})
        known.append(
            {"name": name, "cells": cells, "charts": entries.get(name, []), "chart_widths": {}}
        )
    tools._chart_ranges(known)
    for sheet in known:
        if sheet["charts"]:
            _place_beside_data(package, sheet_named(sheet["name"]), sheet, tools)
    written = io.BytesIO()
    tools._write_charts(known, written)
    other = _Package(written.getvalue())
    for sheet in known:
        if sheet["charts"]:
            _move_charts(package, sheet_named(sheet["name"]), other, sheet)


def _saved_result(cell) -> object:
    value = cell.find(NS + "v")
    try:
        return float(value.text) if cell.get("t", "n") == "n" else value.text
    except (AttributeError, TypeError, ValueError):
        return None


def _row_pixels(sheet: _Sheet) -> float:
    default = sheet.root.find(NS + "sheetFormatPr")
    height = default.get("defaultRowHeight") if default is not None else None
    return max(1.0, float(height or 15) * 4 / 3)


def _place_beside_data(package: _Package, sheet: _Sheet, wanted: dict, tools) -> None:
    """Charts without a place go beside the data, under what already is there."""
    pixels = _row_pixels(sheet)
    used = [column for (_, column), cell in sheet.cells.items() if len(cell)]
    column, bottom = max(used, default=-1) + 2, 0
    _, part = _drawing(package, sheet)
    for anchor in _xml(package.parts[part]) if part else ():
        place, size, end = _place(anchor), anchor.find(_XDR + "ext"), anchor.find(_XDR + "to")
        if end is not None:
            right, low = (int(end.findtext(_XDR + name)) + 1 for name in ("col", "row"))
        elif place and size is not None:
            right = place[1] + int(size.get("cx")) // _EMU // tools.COLUMN_PIXELS
            low = place[0] + int(int(size.get("cy")) / _EMU / pixels) + 1
        else:
            continue
        if right >= column:
            bottom = max(bottom, low)
    for entry in wanted["charts"]:
        rows = int(entry["size"][1] / pixels) + 1
        if entry["anchor"] is None:
            entry["anchor"] = (bottom + 2 if bottom else 1, column)
            bottom = entry["anchor"][0] + rows


def _move_charts(package: _Package, sheet: _Sheet, other: _Package, wanted: dict) -> None:
    source = next(
        target
        for kind, target in _rels(other.parts, other.sheets[sheet.name]).values()
        if kind == _TYPE + "drawing"
    )
    links = _rels(other.parts, source)
    _, part = _drawing(package, sheet)
    if part is None:
        part = package.free("xl/drawings", "drawing")
        nsmap = {"xdr": _DRAWING, "a": charts.A}
        package.add(part, xml_bytes(etree.Element(_XDR + "wsDr", nsmap=nsmap)), "drawing+xml")
        reference = etree.Element(NS + "drawing")
        reference.set(R + "id", package.relate(sheet.part, "drawing", part))
        _insert_before(sheet.root, reference, _AFTER_DRAWING)
    root = _xml(package.parts[part])
    number = max((int(item.get("id")) for item in root.iter(_XDR + "cNvPr")), default=1)
    frames = _xml(other.parts[source]).iter(_XDR + "graphicFrame")
    for frame, entry in zip(list(frames), wanted["charts"], strict=True):
        number += 1
        shape = frame.find(f".//{_XDR}cNvPr")
        shape.set("id", str(number))
        shape.set("name", f"Chart {number - 1}")
        link = frame.find(f".//{{{charts.C}}}chart")
        chart = package.free("xl/charts", "chart")
        package.add(chart, other.parts[links[link.get(R + "id")][1]], "drawingml.chart+xml")
        link.set(R + "id", package.relate(part, "chart", chart))
        # Its place is a cell and its size its own, so columns can change without bending it.
        anchor = etree.SubElement(root, _XDR + "oneCellAnchor")
        start = etree.SubElement(anchor, _XDR + "from")
        row, column = entry["anchor"]
        for name, value in (("col", column - 1), ("colOff", 0), ("row", row - 1), ("rowOff", 0)):
            etree.SubElement(start, _XDR + name).text = str(value)
        width, height = entry["size"]
        etree.SubElement(anchor, _XDR + "ext", cx=str(width * _EMU), cy=str(height * _EMU))
        anchor.append(frame)
        etree.SubElement(anchor, _XDR + "clientData")
    package.parts[part] = xml_bytes(root)
