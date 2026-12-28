"""Changes recorded the way Word records them, for a document that keeps track of its changes.

Where Track Changes is on, an edit saved plainly would go past everybody who reviews the file. So
what goes stays as deleted text and what comes is marked as added, under Alysis's name, and each
can be accepted or rejected in Word.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime

from docx.oxml.ns import qn
from lxml import etree

AUTHOR = "Alysis"
_OFF = ("0", "false", "off")
#: Every mark Word leaves for a change somebody made and nobody accepted yet.
MARKS = tuple(
    qn(f"w:{name}")
    for name in (
        *("ins", "del", "moveFrom", "moveTo", "cellIns", "cellDel", "cellMerge", "numberingChange"),
        *("pPrChange", "rPrChange", "sectPrChange"),
        *("tblPrChange", "tblPrExChange", "tblGridChange", "trPrChange", "tcPrChange"),
    )
)

_DELETED = {qn("w:t"): qn("w:delText"), qn("w:instrText"): qn("w:delInstrText")}


def recording(settings) -> bool:
    """Whether the document's settings (their root, or None) ask for changes to be recorded."""
    if settings is None:
        return False
    track = settings.find(qn("w:trackRevisions"))
    if track is not None and track.get(qn("w:val"), "1").lower() not in _OFF:
        return True
    guard = settings.find(qn("w:documentProtection"))
    return (
        guard is not None
        and guard.get(qn("w:edit")) == "trackedChanges"
        and guard.get(qn("w:enforcement"), "0").lower() not in _OFF
    )


def settle(element) -> None:
    """Make a copy of somebody's text a new one: without the marks of the changes made to it."""
    for mark in list(element.iter(*MARKS)):
        if mark.getparent() is not None:
            mark.getparent().remove(mark)


class Recorder:
    """Marks the changes of one edit."""

    def __init__(self, root) -> None:
        numbers = [
            int(mark.get(qn("w:id")))
            for mark in root.iter(*MARKS)
            if (mark.get(qn("w:id")) or "").isdigit()
        ]
        self._next = max(numbers, default=0)
        self._date = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def mark(self, name: str):
        self._next += 1
        mark = etree.Element(qn(name))
        mark.set(qn("w:id"), str(self._next))
        mark.set(qn("w:author"), AUTHOR)
        mark.set(qn("w:date"), self._date)
        return mark

    def deleted(self, run) -> None:
        """Keep a run as deleted text."""
        for node in run:
            if node.tag in _DELETED:
                node.tag = _DELETED[node.tag]
        mark = self.mark("w:del")
        run.addprevious(mark)
        mark.append(run)

    def replaced(self, runs: list, replacement: str) -> None:
        """Delete these runs, and add the replacement after them in the look of the first."""
        new = etree.Element(qn("w:r"))
        if (look := runs[0].find(qn("w:rPr"))) is not None:
            new.append(deepcopy(look))
            settle(new)
        text = etree.SubElement(new, qn("w:t"))
        text.text = replacement
        text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        for run in runs:
            self.deleted(run)
        if not replacement:
            return
        place = runs[-1].getparent()
        if (outer := place.getparent()).tag in (qn("w:ins"), qn("w:moveTo")):
            # One addition can't stand inside another: the other person's is parted in two.
            rest = etree.Element(outer.tag, outer.attrib)
            rest.extend(list(place.itersiblings()))
            if len(rest):
                self._next += 1
                rest.set(qn("w:id"), str(self._next))
                outer.addnext(rest)
            place = outer
        added = self.mark("w:ins")
        added.append(new)
        place.addnext(added)

    def _paragraph_mark(self, paragraph, name: str) -> None:
        properties = paragraph.find(qn("w:pPr"))
        if properties is None:
            properties = etree.Element(qn("w:pPr"))
            paragraph.insert(0, properties)
        look = properties.find(qn("w:rPr"))
        if look is None:
            look = etree.Element(qn("w:rPr"))
            # After everything but these two, as the format has it.
            place = next(
                (child for child in properties if child.tag in (qn("w:sectPr"), qn("w:pPrChange"))),
                None,
            )
            if place is not None:
                place.addprevious(look)
            else:
                properties.append(look)
        # An addition stands before a deletion here, also when it is somebody else's.
        after_addition = name == "w:del" and look.find(qn("w:ins")) is not None
        look.insert(1 if after_addition else 0, self.mark(name))

    def paragraph_added(self, paragraph) -> None:
        for run in paragraph.findall(qn("w:r")):
            mark = self.mark("w:ins")
            run.addprevious(mark)
            mark.append(run)
        self._paragraph_mark(paragraph, "w:ins")

    def paragraph_deleted(self, paragraph) -> None:
        for run in list(paragraph.iter(qn("w:r"))):
            # Text that is deleted already stays the other person's deletion.
            if not any(above.tag == qn("w:del") for above in run.iterancestors()):
                self.deleted(run)
        self._paragraph_mark(paragraph, "w:del")

    def row(self, row, name: str) -> None:
        """Mark a table row as added (w:ins) or deleted (w:del), with all it holds."""
        for paragraph in row.iter(qn("w:p")):
            if name == "w:ins":
                self.paragraph_added(paragraph)
            else:
                self.paragraph_deleted(paragraph)
        properties = row.find(qn("w:trPr"))
        if properties is None:
            properties = etree.Element(qn("w:trPr"))
            before = row.find(qn("w:tblPrEx"))
            if before is not None:
                before.addnext(properties)
            else:
                row.insert(0, properties)
        change = properties.find(qn("w:trPrChange"))
        if change is not None:
            change.addprevious(self.mark(name))
        else:
            properties.append(self.mark(name))

    def look_changed(self, properties, before, name: str) -> None:
        """Note in run or paragraph properties what they were before (w:rPrChange, w:pPrChange)."""
        if properties.find(qn(name)) is not None:
            return  # An older change is still open: what it was before stays the first state.
        mark = self.mark(name)
        old = etree.SubElement(mark, properties.tag)
        inside = (qn("w:rPr"), qn("w:sectPr"), *MARKS) if name == "w:pPrChange" else MARKS
        old.extend(
            deepcopy(child)
            for child in (before if before is not None else ())
            if child.tag not in inside
        )
        properties.append(mark)
