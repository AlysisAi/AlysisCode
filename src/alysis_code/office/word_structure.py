"""Adding and removing paragraphs and table rows in an existing Word document.

A new paragraph or row takes the formatting of one the document already has. The elements around
it are not touched.
"""

from __future__ import annotations

from copy import deepcopy

from docx.oxml.ns import qn
from lxml import etree

from . import word_tracking

SPACE = "{http://www.w3.org/XML/1998/namespace}space"
# Word's own identities of a paragraph or row; a copy must not repeat them.
_IDENTITY = {
    "{http://schemas.microsoft.com/office/word/2010/wordml}paraId",
    "{http://schemas.microsoft.com/office/word/2010/wordml}textId",
}
ACTIONS = ("insert_after", "insert_before", "insert_row_after", "remove", "remove_row")
GUIDE = {
    "edits": [
        {
            "insert_after": "paragraph:4",
            "expected_text_sha256": "This paragraph's text_sha256 from inspect",
            "text": "New paragraph, or a list with one text per paragraph",
            "like": "paragraph:2",
            "format": {"align": "center"},
        },
        {
            "insert_row_after": "paragraph:12",
            "expected_text_sha256": "Text_sha256 of that paragraph, in any cell of the row",
            "cells": ["Item", "10"],
        },
        {"remove": "paragraph:7", "expected_text_sha256": "..."},
        {"remove_row": "paragraph:15", "expected_text_sha256": "..."},
    ],
    "rules": "Entries of edits, beside text replacements. Locators are always those of the "
    "inspected file. insert_before works like insert_after. New text takes the formatting of the "
    "paragraph it is placed next to, or of the optional like (for example an existing heading or "
    "list item), with format on top. A new row takes the formatting of the row above it and one text per cell. "
    "A paragraph's in_table says which table, row and cell holds it: for a row at the end of a "
    "table, take a paragraph of its last row, not one of a table inside a cell. A paragraph with "
    "page_break starts a new page, also when it looks empty: removing it joins two pages. Removing a "
    "paragraph or row that also holds a picture, chart, drawing or note is refused; add "
    "with_contents: true to that edit only when the person asked for that to go too. The result's "
    "added_or_removed says where each change went; check it against the request.",
}


# Content that inspect doesn't show as text, so whoever removes the paragraph can't see it goes.
_NOT_SHOWN = {
    **dict.fromkeys(map(qn, ("w:drawing", "w:pict")), "a picture, chart or drawing"),
    **dict.fromkeys(map(qn, ("w:object", "w:control")), "an embedded object"),
    qn("w:footnoteReference"): "a footnote",
    qn("w:endnoteReference"): "an endnote",
    **dict.fromkeys(word_tracking.MARKS, "a tracked change that nobody accepted yet"),
}
# What marks a stretch of text by its two ends. Both ends may stand between paragraphs too.
_RANGES = {
    qn(f"w:{name}{end}"): (name, end)
    for name in ("bookmark", "commentRange", "perm", "moveFromRange", "moveToRange")
    for end in ("Start", "End")
}


class TablePlaces:
    """Which table, row and cell of a document hold an element, in words and one-based.

    Paragraphs are listed in one flat sequence, and those of a table's cells often look alike
    or are empty.
    """

    def __init__(self, paragraphs: list):
        # Tables in the order of the listed paragraphs; every cell has one.
        self._tables: dict = {}
        self._rows: dict = {}
        for paragraph in paragraphs:
            for table in reversed(list(paragraph.iterancestors(qn("w:tbl")))):
                self._tables.setdefault(table, len(self._tables) + 1)

    def _children(self, parent, tag: str) -> dict:
        """The rows of a table or cells of a row, also those a content control holds."""
        found = self._rows.get(parent)
        if found is None:
            inner = parent.iterdescendants(qn(tag))
            found = [node for node in inner if next(node.iterancestors(parent.tag)) is parent]
            found = self._rows[parent] = {node: n for n, node in enumerate(found, 1)}
        return found

    def row(self, row) -> str:
        table = next(row.iterancestors(qn("w:tbl")))
        rows = self._children(table, "w:tr")
        place = f"table {self._tables[table]}, row {rows[row]} of {len(rows)}"
        outer = self.cell(table)
        return f"{place} (this table is inside {outer})" if outer else place

    def cell(self, element) -> str | None:
        cell = next(element.iterancestors(qn("w:tc")), None)
        if cell is None:
            return None
        row = next(cell.iterancestors(qn("w:tr")))
        table, *outer = self.row(row).split(" (", 1)
        return " (".join([f"{table}, cell {self._children(row, 'w:tc')[cell]}", *outer])

    def neighbours(self, row) -> str:
        rows = list(self._children(next(row.iterancestors(qn("w:tbl"))), "w:tr"))
        at = rows.index(row)
        above = f"below the row {_row_text(rows[at - 1])}" if at else "the first row"
        below = f"above the row {_row_text(rows[at + 1])}" if at + 1 < len(rows) else "the last row"
        return f"{above}, {below}"


def _row_text(row) -> str:
    cells = [
        " ".join(
            " ".join(
                "".join(node.text or "" for node in paragraph.iter(qn("w:t")))
                for paragraph in cell.iter(qn("w:p"))
            ).split()
        )
        for cell in row.iter(qn("w:tc"))
        if next(cell.iterancestors(qn("w:tr"))) is row
    ]
    text = " | ".join(cells)
    return f'"{text[:80]}…"' if len(text) > 80 else f'"{text}"'


def _strip_identity(element) -> None:
    for node in element.iter():
        for name in _IDENTITY:
            node.attrib.pop(name, None)


def _run(pattern, text: str):
    run = etree.Element(qn("w:r"))
    properties = next(pattern.iter(qn("w:rPr")), None) if pattern is not None else None
    # A paragraph without text keeps the look of its text in its own properties.
    if properties is not None:
        properties = deepcopy(properties)
        word_tracking.settle(properties)
        run.append(properties)
    node = etree.SubElement(run, qn("w:t"))
    node.text = text
    node.set(SPACE, "preserve")
    return run


def _first_run(paragraph):
    return next(
        (run for run in paragraph.findall(qn("w:r")) if run.find(qn("w:t")) is not None), None
    )


def _paragraph_like(pattern, text: str):
    paragraph = etree.Element(qn("w:p"))
    properties = pattern.find(qn("w:pPr"))
    if properties is not None:
        properties = deepcopy(properties)
        for section in properties.findall(qn("w:sectPr")):
            properties.remove(section)
        word_tracking.settle(properties)
        paragraph.append(properties)
    source = _first_run(pattern)
    paragraph.append(_run(source if source is not None else properties, text))
    return paragraph


def breaks_page(element) -> bool:
    """Whether a new page starts here. In the text it looks like any other line break, or like
    nothing at all."""
    if any(node.get(qn("w:type")) == "page" for node in element.iter(qn("w:br"))):
        return True
    return any(
        node.get(qn("w:val"), "1") not in ("0", "false", "off")
        for node in element.iter(qn("w:pageBreakBefore"))
    )


def _row_of(paragraph):
    cell = paragraph.getparent()
    if cell.tag != qn("w:tc") or cell.getparent().tag != qn("w:tr"):
        raise ValueError("Select a paragraph in a cell of the table row")
    return cell.getparent()


def _new_row(row, texts: list[str]):
    cells = row.findall(qn("w:tc"))
    if any(child.tag not in (qn("w:trPr"), qn("w:tblPrEx"), qn("w:tc")) for child in row):
        raise ValueError("The selected row has unsupported complex content")
    if next(row.iter(qn("w:vMerge")), None) is not None:
        raise ValueError("The selected row has cells merged with other rows; choose another row")
    if len(texts) != len(cells):
        raise ValueError(f"The selected row has {len(cells)} cells; give one text for each")
    new = deepcopy(row)
    _strip_identity(new)
    properties = new.find(qn("w:trPr"))
    if properties is not None:
        # A copy of a heading row is an ordinary row, not a second heading, and has no heading's color.
        for header in properties.findall(qn("w:tblHeader")):
            properties.remove(header)
            for shade in list(new.iterfind(f"{qn('w:tc')}/{qn('w:tcPr')}/{qn('w:shd')}")):
                shade.getparent().remove(shade)
    for cell, text in zip(new.findall(qn("w:tc")), texts, strict=True):
        pattern = cell.find(qn("w:p"))
        for child in list(cell):
            if child.tag != qn("w:tcPr"):
                cell.remove(child)
        cell.append(
            _paragraph_like(pattern, text) if pattern is not None else etree.Element(qn("w:p"))
        )
    word_tracking.settle(new)
    return new


def _halves_a_field(root, removed: set) -> bool:
    """Whether a field would lose one of its ends, or both but not all that stands between."""
    going = {node for item in removed for node in item.iter(qn("w:fldChar"), qn("w:p"))}
    if not any(node.tag == qn("w:fldChar") for node in going):
        return False
    fields: list[list[bool]] = []  # begins in what goes, something of it stays
    for node in root.iter(qn("w:fldChar"), qn("w:p")):
        goes = node in going
        if node.tag == qn("w:p"):
            for field in fields:
                field[1] = field[1] or not goes
            continue
        kind = node.get(qn("w:fldCharType"))
        if kind == "begin":
            fields.append([goes, False])
        elif kind == "end":
            begins, stays = fields.pop() if fields else (False, False)
            if begins != goes or (goes and stays):
                return True
    return any(begins for begins, _stays in fields)


def _not_shown(element) -> list[str]:
    return sorted({_NOT_SHOWN[node.tag] for node in element.iter(*_NOT_SHOWN)})


def _kept_marks(elements: list, agreed: set) -> dict:
    """What must stay when paragraphs and rows are removed: the one end of a range whose other
    end is elsewhere, by the element it stands in. Refuses if the removal would take content
    along that nobody was shown, or half of something.

    All that one edit removes is looked at together: a table of contents or the stretch that a
    comment is about often runs over several paragraphs, and may go as a whole. `agreed` holds
    the elements whose pictures and notes may go with them."""
    outer = [
        element
        for element in elements
        if not any(above is other for above in element.iterancestors() for other in elements)
    ]
    if not outer:
        return {}
    wanted = set(outer)
    in_order = [node for node in outer[0].getroottree().getroot().iter() if node in wanted]
    kinds = sorted({kind for item in in_order if item not in agreed for kind in _not_shown(item)})
    if kinds:
        raise ValueError(
            f"This also holds {' and '.join(kinds)}, which removing it would delete. "
            "If the person asked for that to go as well, add with_contents: true to this edit. "
            "Otherwise replace its text instead, or leave it and tell the person"
        )
    if _halves_a_field(outer[0].getroottree().getroot(), wanted):
        raise ValueError(
            "Only part of a field, such as a table of contents, stands here; it can't be removed "
            "without the rest. Remove all its paragraphs in one edit"
        )
    ends: dict = {}
    for item in in_order:
        for node in item.iter(*_RANGES):
            name, _end = _RANGES[node.tag]
            ends.setdefault((name, node.get(qn("w:id"))), []).append((item, node))
    comments = {
        node.get(qn("w:id")) for item in in_order for node in item.iter(qn("w:commentReference"))
    }
    if any(
        len(nodes) == 1 and name == "commentRange" and number in comments
        for (name, number), nodes in ends.items()
    ):
        raise ValueError(
            "This holds a comment that is about other text as well, which removing it would delete. "
            "Replace its text instead, or leave it and tell the person"
        )
    kept: dict = {}
    for nodes in ends.values():
        if len(nodes) == 1:
            kept.setdefault(nodes[0][0], []).append(nodes[0][1])
    return kept


def _take_out(element, kept: dict) -> None:
    place = element
    for node in kept.get(element, ()):
        place.addnext(node)
        place = node
    element.getparent().remove(element)


def recorded_as_deleted(paragraph) -> bool:
    return paragraph.find(f"{qn('w:pPr')}/{qn('w:rPr')}/{qn('w:del')}") is not None


def _remove_paragraph(paragraph, kept: dict, tracker) -> None:
    holder = paragraph.getparent()
    if paragraph.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") is not None:
        raise ValueError("This paragraph ends a section with its own page layout")
    if holder.tag == qn("w:tc") and (
        len(holder.findall(qn("w:p"))) == 1 or holder[-1] is paragraph
    ):
        raise ValueError("A table cell must end with a paragraph; replace its text instead")
    if tracker is not None:
        tracker.paragraph_deleted(paragraph)
    else:
        _take_out(paragraph, kept)


def _remove_row(row, kept: dict, tracker) -> None:
    table = row.getparent()
    if next(row.iter(qn("w:vMerge")), None) is not None:
        raise ValueError("The selected row has cells merged with other rows")
    if table.tag != qn("w:tbl") or len(table.findall(qn("w:tr"))) == 1:
        raise ValueError("A table needs at least one row")
    if tracker is not None:
        tracker.row(row, "w:del")
    else:
        _take_out(row, kept)


def apply(
    changes: list[tuple[str, dict]], paragraph_at, read_text, listed, format_text, tracker=None
) -> list[str]:
    """Apply the changes, each to the paragraph `paragraph_at` finds and checks. Insertions come
    first, so a paragraph can be the pattern for its replacement and then be removed. Returns
    where each change went; `listed` lists the document's paragraphs and `format_text` gives a new
    one its own look. With a `tracker`, each change is recorded as Word records it."""
    before = TablePlaces(listed())
    added: list[tuple[str, list]] = []
    last: dict = {}
    removals = []
    for action, change in changes:
        target = paragraph_at(change[action], change.get("expected_text_sha256"))
        if action in ("remove", "remove_row"):
            with_contents = change.get("with_contents", False)
            if type(with_contents) is not bool:
                raise ValueError("with_contents must be true or false")
            removals.append((action, target, change[action], with_contents))
            continue
        if action == "insert_row_after":
            cells = change.get("cells")
            if not isinstance(cells, list) or not 1 <= len(cells) <= 100:
                raise ValueError("cells must list one text per cell")
            row = _row_of(target)
            new = _new_row(row, [read_text(text) for text in cells])
            last.get(row, row).addnext(new)
            last[row] = new
            created = [new]
            if tracker is not None:
                tracker.row(new, "w:ins")
        else:
            texts = change.get("text")
            texts = texts if isinstance(texts, list) else [texts]
            if not 1 <= len(texts) <= 200:
                raise ValueError("text takes a string or 1 to 200 paragraphs")
            pattern = paragraph_at(change["like"], None) if "like" in change else target
            created = []
            for text in texts:
                new = _paragraph_like(pattern, read_text(text))
                if action == "insert_before":
                    target.addprevious(new)
                else:
                    last.get(target, target).addnext(new)
                    last[target] = new
                if "format" in change:
                    format_text(new, change["format"])
                if tracker is not None:
                    tracker.paragraph_added(new)
                created.append(new)
        added.append((f"{action} {change[action]}", created))
    rows = set()
    removed = []
    going = [t if action == "remove" else _row_of(t) for action, t, _, _ in removals]
    agreed = {element for element, removal in zip(going, removals, strict=True) if removal[3]}
    kept = _kept_marks(going, agreed)
    for action, target, locator, _ in removals:
        place = before.cell(target)
        contents = _not_shown(target)
        comments = len(list(target.iter(qn("w:commentReference"))))
        new_page = action == "remove" and breaks_page(target)
        if action == "remove":
            _remove_paragraph(target, kept, tracker)
        elif (row := _row_of(target)) not in rows:
            place = f"{before.row(row)}: {_row_text(row)}"
            rows.add(row)
            comments = len(list(row.iter(qn("w:commentReference"))))
            contents = _not_shown(row)
            _remove_row(row, kept, tracker)
        else:
            comments, contents = 0, []
        if tracker is not None:
            removed.append(f"{action} {locator}: recorded as deleted")
            continue
        removed.append(
            f"{action} {locator}"
            + (f": was in {place}" if place else "")
            + (f"; {comments} comment(s) on it went with it, tell the person" if comments else "")
            + ("; its page break went with it, so what follows moves up" if new_page else "")
            + (f"; {' and '.join(contents)} in it went with it" if contents else "")
        )
    paragraphs = listed()
    after = TablePlaces(paragraphs)
    numbers = {paragraph: n for n, paragraph in enumerate(paragraphs, 1)}
    done = []
    for label, created in added:
        if created[0].tag == qn("w:tr"):
            row = created[0]
            done.append(f"{label}: now {after.row(row)}, {after.neighbours(row)}")
            continue
        first, final = numbers[created[0]], numbers[created[-1]]
        now = f"paragraph:{first}" + (f" to paragraph:{final}" if final > first else "")
        place = after.cell(created[0])
        done.append(f"{label}: now {now}" + (f" in {place}" if place else ""))
    return done + removed
