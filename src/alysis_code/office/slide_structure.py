"""Adding, removing and moving slides in an existing deck.

Works on the package's own XML: every part that is not about the changed slides stays byte for
byte what it was. A new slide is a copy of one the deck already has, so it keeps the deck's look,
with new text in the shapes the caller names.
"""

from __future__ import annotations

import posixpath
import re
from copy import deepcopy

from lxml import etree

P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
CT = "{http://schemas.openxmlformats.org/package/2006/content-types}"
P14 = "{http://schemas.microsoft.com/office/powerpoint/2010/main}"
_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
SLIDE_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"
# What a copied slide may point at: parts slides share anyway. A chart, a video or an embedded
# file belongs to one slide, so a copy would tie two slides to the same data.
_SHARED = {_REL_TYPE + kind for kind in ("slideLayout", "image", "hyperlink")}
_NOTES = _REL_TYPE + "notesSlide"
ACTIONS = ("add_slide", "remove_slide", "move_slide")
GUIDE = {
    "edits": [
        {
            "add_slide": {
                "after": 2,
                "copy_of": 2,
                "texts": [
                    {"shape_id": 2, "text": "New title"},
                    {"shape_id": 3, "text": ["First point", "Second point"]},
                ],
                "remove_shapes": [5],
            }
        },
        {"remove_slide": 4},
        {"move_slide": {"slide": 5, "after": 1}},
    ],
    "rules": "Entries of edits, beside text edits. A new slide is a copy of an existing one with "
    "the same look: give new text for the copy's shapes by the shape_id that inspect shows for "
    "copy_of (a list makes one paragraph per item), and list in remove_shapes those the new "
    "slide should not have. Text you don't replace stays as it was and is returned as "
    "kept_texts. Charts, "
    "videos and embedded files can't be copied: remove such shapes from the copy. A copied "
    "table keeps its cells until you edit them in a next revision. Slide numbers are always those of the inspected "
    "file; after 0 means first. Speaker notes and animations are not copied.",
}


def _xml(data: bytes):
    root = etree.fromstring(
        data, etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    )
    if root.getroottree().docinfo.doctype:
        raise ValueError("Presentation XML document type declarations are unsupported")
    return root


def _bytes(root) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _rels_name(part: str) -> str:
    folder, name = posixpath.split(part)
    return f"{folder}/_rels/{name}.rels"


def _target(part: str, target: str) -> str:
    return posixpath.normpath(
        target.lstrip("/")
        if target.startswith("/")
        else posixpath.join(posixpath.dirname(part), target)
    )


def _integer(value, label: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label} must be a whole number from {low} to {high}")
    return value


def _fields(value, required: set[str], optional: set[str], label: str) -> dict:
    if not isinstance(value, dict) or not required <= set(value) <= required | optional:
        raise ValueError(
            f"{label} takes {', '.join(sorted(required))}"
            + (f" and optionally {', '.join(sorted(optional))}" if optional else "")
        )
    return value


class Deck:
    """The slides of a package, by their number in the inspected file."""

    def __init__(self, parts: dict[str, bytes], read_text) -> None:
        self.parts = parts
        self.read_text = read_text
        office = next(
            rel
            for rel in _xml(parts["_rels/.rels"])
            if str(rel.get("Type")).endswith("/officeDocument")
        )
        self.main = _target("x", office.get("Target"))
        self.presentation = _xml(parts[self.main])
        self.rels = _xml(parts[_rels_name(self.main)])
        self.types = _xml(parts["[Content_Types].xml"])
        self.ids = self.presentation.find(P + "sldIdLst")
        targets = {rel.get("Id"): _target(self.main, rel.get("Target")) for rel in self.rels}
        self.entries = list(self.ids)
        self.members = [targets[entry.get(R + "id")] for entry in self.entries]
        # What removed slides used. The parts nothing else uses go with them.
        self.orphans: set[str] = set()
        self.removed: set[str] = set()

    # -- new slide -----------------------------------------------------------------------------
    def add(self, spec: dict, slide_xml: bytes) -> dict:
        _fields(spec, {"after"}, {"copy_of", "texts", "remove_shapes"}, "add_slide")
        count = len(self.entries)
        after = _integer(spec["after"], "after", 0, count)
        source = _integer(spec.get("copy_of", after or 1), "copy_of", 1, count)
        member = self.members[source - 1]
        slide = _xml(slide_xml)
        for name in ("timing", "transition"):
            for element in slide.findall(P + name):
                slide.remove(element)
        for wrapper in slide.findall(
            "{http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent"
        ):
            slide.remove(wrapper)
        slide.attrib.pop("show", None)
        for tags in slide.findall(f"{P}cSld/{P}custDataLst"):
            tags.getparent().remove(tags)  # an add-in's notes about the slide it was made for
        tree = slide.find(f"{P}cSld/{P}spTree")
        shapes = {
            int(props.get("id")): shape
            for shape in tree
            if (props := shape.find(f"./*/{P}cNvPr")) is not None and shape.tag != P + "grpSpPr"
        }
        for shape_id in self._list(spec.get("remove_shapes", []), "remove_shapes"):
            shape = shapes.pop(shape_id, None) if type(shape_id) is int else None
            if shape is None:
                raise ValueError("remove_shapes must name shapes of the copied slide")
            tree.remove(shape)
        replaced = set()
        for entry in self._list(spec.get("texts", []), "texts"):
            _fields(entry, {"shape_id", "text"}, set(), "texts")
            shape = shapes.get(entry["shape_id"]) if type(entry["shape_id"]) is int else None
            body = None if shape is None else shape.find(P + "txBody")
            if body is None or entry["shape_id"] in replaced:
                raise ValueError("Each of texts must name a different text shape of copy_of")
            replaced.add(entry["shape_id"])
            texts = entry["text"] if isinstance(entry["text"], list) else [entry["text"]]
            lines = [
                line for text in texts for line in self.read_text(text, "slide text").split("\n")
            ]
            if not 1 <= len(lines) <= 100:
                raise ValueError("text takes a string or 1 to 100 paragraphs")
            self._write(body, lines)
        kept = [
            {"shape_id": shape_id, "text": text[:200]}
            for shape_id, shape in shapes.items()
            if shape_id not in replaced
            and (text := "".join(node.text or "" for node in shape.iter(A + "t")).strip())
        ]
        number = 1 + max(
            (int(n) for name in self.parts for n in re.findall(r"^ppt/slides/slide(\d+)\.", name)),
            default=0,
        )
        new = f"ppt/slides/slide{number}.xml"
        self.parts[_rels_name(new)] = self._copied_rels(member, new, slide)
        self.parts[new] = _bytes(slide)
        etree.SubElement(self.types, CT + "Override", PartName="/" + new, ContentType=SLIDE_TYPE)
        used = {rel.get("Id") for rel in self.rels}
        rel_id = next(f"rId{i}" for i in range(1, len(used) + 2) if f"rId{i}" not in used)
        etree.SubElement(
            self.rels,
            REL + "Relationship",
            Id=rel_id,
            Type=_REL_TYPE + "slide",
            Target="/" + new,
        )
        entry = etree.Element(P + "sldId")
        entry.set("id", str(1 + max(255, *(int(item.get("id")) for item in self.ids))))
        entry.set(R + "id", rel_id)
        self._place(entry, after)
        return {"part": new, "copy_of": source, "kept_texts": kept}

    @staticmethod
    def _list(value, label: str) -> list:
        if not isinstance(value, list) or len(value) > 100:
            raise ValueError(f"{label} must be a list")
        return value

    @staticmethod
    def _write(body, lines: list[str]) -> None:
        paragraphs = body.findall(A + "p")
        pattern = next((p for p in paragraphs if p.find(A + "r") is not None), None)
        if pattern is None:
            pattern = paragraphs[0] if paragraphs else etree.SubElement(body, A + "p")
        properties = pattern.find(A + "pPr")
        run = pattern.find(f"{A}r/{A}rPr")
        if run is None:
            run = pattern.find(A + "endParaRPr")
        for paragraph in body.findall(A + "p"):
            body.remove(paragraph)
        for line in lines:
            paragraph = etree.SubElement(body, A + "p")
            if properties is not None:
                paragraph.append(deepcopy(properties))
            node = etree.SubElement(paragraph, A + "r")
            if run is not None:
                style = deepcopy(run)
                style.tag = A + "rPr"
                # The words are new: a link on the old ones doesn't belong to them.
                for link in (
                    *style.findall(A + "hlinkClick"),
                    *style.findall(A + "hlinkMouseOver"),
                ):
                    style.remove(link)
                node.append(style)
            etree.SubElement(node, A + "t").text = line

    def _copied_rels(self, member: str, new: str, slide) -> bytes:
        used = {
            value
            for element in slide.iter()
            for key, value in element.items()
            if key[: len(R)] == R
        }
        old = self.parts.get(_rels_name(member))
        root = etree.Element(REL + "Relationships", nsmap={None: REL[1:-1]})
        for rel in _xml(old) if old else ():
            kind = rel.get("Type")
            if rel.get("Id") not in used and kind != _REL_TYPE + "slideLayout":
                continue
            if kind not in _SHARED:
                raise ValueError(
                    f"The slide to copy has a {str(kind).rsplit('/', 1)[-1]}, which can't be shared "
                    "between slides. List that shape in remove_shapes, or copy another slide."
                )
            copied = etree.SubElement(root, REL + "Relationship", dict(rel.attrib))
            if rel.get("TargetMode") != "External":
                copied.set("Target", "/" + _target(member, rel.get("Target")))
        return _bytes(root)

    # -- order ---------------------------------------------------------------------------------
    def _place(self, entry, after: int) -> None:
        """Put a slide behind the inspected slide number `after`, and those already put there."""
        anchor = self.entries[after - 1] if after else None
        if anchor is not None and anchor.getparent() is None:
            raise ValueError("A slide can't be placed after one that is removed")
        index = 0 if anchor is None else self.ids.index(anchor) + 1
        while index < len(self.ids) and self.ids[index].get("placed") == str(after):
            index += 1
        entry.set("placed", str(after))
        self.ids.insert(index, entry)

    def move(self, spec: dict) -> int:
        _fields(spec, {"slide", "after"}, set(), "move_slide")
        count = len(self.entries)
        number = _integer(spec["slide"], "slide", 1, count)
        after = _integer(spec["after"], "after", 0, count)
        entry = self.entries[number - 1]
        if after == number or entry.getparent() is None or entry.get("placed"):
            raise ValueError("Move each remaining slide once, after another one")
        self.ids.remove(entry)
        self._place(entry, after)
        return number

    def remove(self, number) -> int:
        number = _integer(number, "remove_slide", 1, len(self.entries))
        entry = self.entries[number - 1]
        if entry.getparent() is None or entry.get("placed"):
            raise ValueError("Remove each slide once, and don't move it as well")
        member = self.members[number - 1]
        if self.presentation.find(P + "custShowLst") is not None:
            raise ValueError("This deck has custom shows; removing a slide could break them")
        self.removed.add(member)
        self.orphans |= self._reached(member)
        for rel in list(self.rels):
            if rel.get("Id") == entry.get(R + "id"):
                self.rels.remove(rel)
        self.ids.remove(entry)
        return number

    def _reached(self, *starts: str) -> set[str]:
        """The parts of the package that `starts` use, directly or through others."""
        found: set[str] = set()
        waiting = list(starts)
        while waiting:
            part = waiting.pop()
            if part in found or part not in self.parts:
                continue
            found.add(part)
            relations = self.parts.get(_rels_name(part))
            waiting += [
                _target(part, rel.get("Target"))
                for rel in (_xml(relations) if relations else ())
                if rel.get("TargetMode") != "External"
            ]
        return found

    def _close_in_outline(self) -> None:
        """The deck's view settings remember which slides are folded up in the outline. That is
        no link from a slide, so it goes with the slide it is about."""
        for view in [rel for rel in self.rels if str(rel.get("Type")).endswith("/viewProps")]:
            part = _target(self.main, view.get("Target"))
            if part not in self.parts or _rels_name(part) not in self.parts:
                continue
            settings, relations = _xml(self.parts[part]), _xml(self.parts[_rels_name(part)])
            gone = [
                rel
                for rel in relations
                if rel.get("TargetMode") != "External"
                and _target(part, rel.get("Target")) in self.removed
            ]
            if not gone:
                continue
            names = {rel.get("Id") for rel in gone}
            for item in list(settings.iter(P + "sld")):
                if item.get(R + "id") in names:
                    item.getparent().remove(item)
            for rel in gone:
                relations.remove(rel)
            self.parts[part] = _bytes(settings)
            self.parts[_rels_name(part)] = _bytes(relations)

    def _drop_orphans(self) -> None:
        """Nothing of a removed slide stays in the file: not its notes, and not the data behind
        its charts or an embedded file, which nobody opening the deck could see is still there."""
        self._close_in_outline()
        roots = [
            _target("x", rel.get("Target"))
            for rel in _xml(self.parts["_rels/.rels"])
            if rel.get("TargetMode") != "External"
        ]
        still_used = self._reached(*roots)
        if self.removed & still_used:
            raise ValueError("Another slide links to the one to remove. Remove that link first.")
        gone = self.orphans - still_used
        for part in gone:
            del self.parts[part]
            self.parts.pop(_rels_name(part), None)
        for override in self.types.findall(CT + "Override"):
            if str(override.get("PartName")).lstrip("/") in gone:
                self.types.remove(override)

    # -- result --------------------------------------------------------------------------------
    def finish(self) -> None:
        if not len(self.ids):
            raise ValueError("A presentation needs at least one slide")
        self._sections()
        for entry in self.ids:
            entry.attrib.pop("placed", None)
        self.parts[self.main] = _bytes(self.presentation)
        self.parts[_rels_name(self.main)] = _bytes(self.rels)
        self._drop_orphans()
        self.parts["[Content_Types].xml"] = _bytes(self.types)

    def _sections(self) -> None:
        """Keep the deck's sections in step: each slide belongs to exactly one, in slide order.
        A slide that is new or was moved joins the section of the slide before it."""
        lists = list(self.presentation.iter(P14 + "sectionLst"))
        if not lists:
            return
        sections = lists[0].findall(P14 + "section")
        if not sections:
            return
        belongs = {
            item.get("id"): section for section in sections for item in section.iter(P14 + "sldId")
        }
        members: dict = {section: [] for section in sections}
        current = sections[0]
        for entry in self.ids:
            section = None if entry.get("placed") else belongs.get(entry.get("id"))
            current = section if section is not None else current
            members[current].append(entry.get("id"))
        for section in sections:
            holder = section.find(P14 + "sldIdLst")
            if holder is None:
                holder = etree.Element(P14 + "sldIdLst")
                section.insert(0, holder)
            for item in list(holder):
                holder.remove(item)
            for slide_id in members[section]:
                etree.SubElement(holder, P14 + "sldId", id=slide_id)
