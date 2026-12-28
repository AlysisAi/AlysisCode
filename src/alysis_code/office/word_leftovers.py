"""What a removed paragraph kept in other parts of a Word file.

A comment, a footnote, a link's address, a picture and a chart with its data stand in parts of
their own; the paragraph only points to them. Removing the paragraph alone would leave them in
the file, where nobody who opens it in Word can see that they are still there.
"""

from __future__ import annotations

from docx.oxml.ns import qn
from lxml import etree

from .package_parts import CT, R, rels_name, target_part, xml_bytes

_W14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
_W15 = "{http://schemas.microsoft.com/office/word/2012/wordml}"

# By the reference in the text: the relationship to the part with the notes, and one note there.
_NOTES = {
    qn("w:commentReference"): ("comments", qn("w:comment")),
    qn("w:footnoteReference"): ("footnotes", qn("w:footnote")),
    qn("w:endnoteReference"): ("endnotes", qn("w:endnote")),
}


def _local(name: str) -> str:
    return etree.QName(name).localname


def _attribute(element, name: str) -> str | None:
    """An attribute by its local name: each Word version put its comment lists in a namespace of
    its own."""
    return next((value for key, value in element.attrib.items() if _local(key) == name), None)


class _Package:
    def __init__(self, parts: dict[str, bytes], read_xml) -> None:
        self.parts = dict(parts)
        self.read_xml = read_xml

    def relations(self, part: str) -> list:
        rels = self.parts.get(rels_name(part))
        return list(self.read_xml(rels)) if rels else []

    def related(self, part: str, kind: str) -> str | None:
        for relation in self.relations(part):
            if (
                relation.get("Type", "").rpartition("/")[2] == kind
                and relation.get("TargetMode") != "External"
                and (name := target_part(part, relation.get("Target", ""))) in self.parts
            ):
                return name
        return None

    def reached(self) -> set[str]:
        found: set[str] = set()
        waiting = [target_part("", rel.get("Target", "")) for rel in self.relations("")]
        while waiting:
            part = waiting.pop()
            if part in found or part not in self.parts:
                continue
            found.add(part)
            waiting += [
                target_part(part, relation.get("Target", ""))
                for relation in self.relations(part)
                if relation.get("TargetMode") != "External"
            ]
        return found

    def replace(self, part: str, root) -> None:
        """Save the part, and drop its relationships that only what left it used."""
        used_before = _used_relations(self.read_xml(self.parts[part]))
        self.parts[part] = xml_bytes(root)
        unused = used_before - _used_relations(root)
        if unused and (name := rels_name(part)) in self.parts:
            rels = self.read_xml(self.parts[name])
            for relation in list(rels):
                if relation.get("Id") in unused:
                    rels.remove(relation)
            self.parts[name] = xml_bytes(rels)


def _used_relations(root) -> set[str]:
    return {
        value for node in root.iter() for key, value in node.attrib.items() if key.startswith(R)
    }


def _numbers(root, reference: str) -> set[str]:
    return {node.get(qn("w:id")) for node in root.iter(reference)}


def without_leftovers(parts: dict[str, bytes], part: str, root, read_xml) -> dict[str, bytes]:
    """The package once `root` takes the place of its `part`, without what only the text that
    left it used. Everything else stays byte for byte as it was."""
    package = _Package(parts, read_xml)
    reached = package.reached()
    before = read_xml(parts[part])
    for reference, (kind, tag) in _NOTES.items():
        kept = _numbers(root, reference)
        gone = _numbers(before, reference) - kept
        if gone and (name := package.related(part, kind)):
            _drop_notes(package, part, name, tag, gone, kept)
    package.replace(part, root)
    orphans = reached - package.reached()
    if orphans:
        for name in orphans:
            del package.parts[name]
            package.parts.pop(rels_name(name), None)
        types = read_xml(package.parts["[Content_Types].xml"])
        for override in types.findall(CT + "Override"):
            if override.get("PartName", "").lstrip("/") in orphans:
                types.remove(override)
        package.parts["[Content_Types].xml"] = xml_bytes(types)
    return package.parts


def _drop_notes(
    package: _Package, part: str, name: str, tag: str, gone: set[str], kept: set[str]
) -> None:
    notes = package.read_xml(package.parts[name])
    going = [note for note in notes.iter(tag) if note.get(qn("w:id")) in gone]
    if tag == qn("w:comment"):
        rest = [n for n in notes.iter(tag) if n not in going and n.get(qn("w:id")) not in kept]
        going += _replies(package, part, going, rest)
        _drop_comment_details(package, part, going)
    authors = {note.get(qn("w:author")) for note in going} - {None}
    for note in going:
        note.getparent().remove(note)
    package.replace(name, notes)
    if authors:
        _drop_people(package, part, authors)


def _paragraph_ids(note) -> set[str]:
    return {value for p in note.iter(qn("w:p")) if (value := p.get(_W14 + "paraId"))}


def _replies(package: _Package, part: str, going: list, rest: list) -> list:
    """The comments of `rest` that answer one that goes: without it they would answer nothing."""
    details = package.related(part, "commentsExtended")
    if details is None:
        return []
    parents = {
        _attribute(entry, "paraId"): _attribute(entry, "paraIdParent")
        for entry in package.read_xml(package.parts[details])
    }
    found: list = []
    ids = {value for note in going for value in _paragraph_ids(note)}
    while answers := [
        note for note in rest if any(parents.get(value) in ids for value in _paragraph_ids(note))
    ]:
        found += answers
        rest = [note for note in rest if note not in answers]
        ids |= {value for note in answers for value in _paragraph_ids(note)}
    return found


def _drop_comment_details(package: _Package, part: str, going: list) -> None:
    """Newer Word versions list each comment again, by its paragraph and then by a lasting id."""
    paragraphs = {value for note in going for value in _paragraph_ids(note)}
    lasting: set[str | None] = set()
    for kind, key, values in (
        ("commentsExtended", "paraId", paragraphs),
        ("commentsIds", "paraId", paragraphs),
        ("commentsExtensible", "durableId", lasting),
    ):
        name = package.related(part, kind)
        if name is None or not values:
            continue
        root = package.read_xml(package.parts[name])
        entries = [entry for entry in root if _attribute(entry, key) in values]
        if kind == "commentsIds":
            lasting |= {_attribute(entry, "durableId") for entry in entries} - {None}
        for entry in entries:
            root.remove(entry)
        if entries:
            package.replace(name, root)


def _drop_people(package: _Package, part: str, authors: set[str]) -> None:
    """The list of people keeps the name and account of everyone who wrote a comment."""
    name = package.related(part, "people")
    if name is None:
        return
    still = {
        node.get(qn("w:author"))
        for other, data in package.parts.items()
        if other != name and other.lower().endswith(".xml")
        for node in package.read_xml(data).iter()
        if node.get(qn("w:author"))
    }
    root = package.read_xml(package.parts[name])
    people = [
        person
        for person in root.findall(_W15 + "person")
        if person.get(_W15 + "author") in authors - still
    ]
    for person in people:
        root.remove(person)
    if people:
        package.replace(name, root)
