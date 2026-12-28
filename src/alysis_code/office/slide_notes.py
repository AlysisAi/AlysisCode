"""Speaker notes of the slides in a deck's package.

PowerPoint keeps the notes of each slide in a part of their own, and every notes part belongs to
the deck's one notes master. A deck that never had notes has neither, so both are made here from
the library's own templates.
"""

from __future__ import annotations

import re
from functools import cache
from typing import TYPE_CHECKING

from lxml import etree
from pptx import Presentation

from .package_parts import CT, REL, R, rels_name, target_part, xml_bytes
from .slide_structure import _NOTES, _REL_TYPE, A, P, _xml
from .text_direction import right_to_left

if TYPE_CHECKING:
    from .slide_structure import Deck

_MASTER = _REL_TYPE + "notesMaster"
_THEME = _REL_TYPE + "theme"
_SLIDE = _REL_TYPE + "slide"
_CONTENT = "application/vnd.openxmlformats-officedocument."


@cache
def _templates() -> tuple[bytes, bytes, bytes]:
    """An empty notes page, a notes master and its theme."""
    deck = Presentation()
    page = deck.slides.add_slide(deck.slide_layouts[6]).notes_slide.part
    master = page.part_related_by(_MASTER)
    return page.blob, master.blob, master.part_related_by(_THEME).blob


def of(deck: Deck, member: str) -> str | None:
    """The part that holds the notes of the slide in `member`, when it has any."""
    links = deck.parts.get(rels_name(member))
    for link in _xml(links) if links else ():
        if link.get("Type") == _NOTES:
            return target_part(member, link.get("Target"))
    return None


def write(deck: Deck, member: str, text: str) -> None:
    """Give the slide in `member` these notes, in place of any it has."""
    page = of(deck, member) or _new_page(deck, member)
    notes = _xml(deck.parts[page])
    body = next(
        (
            shape.find(P + "txBody")
            for shape in notes.iter(P + "sp")
            if (kind := shape.find(f"{P}nvSpPr/{P}nvPr/{P}ph")) is not None
            and kind.get("type") == "body"
        ),
        None,
    )
    if body is None:
        raise ValueError("The notes page of this slide has no place for text")
    deck._write(body, text.split("\n"))
    for paragraph in body.findall(A + "p"):
        from_right = right_to_left("".join(node.text or "" for node in paragraph.iter(A + "t")))
        properties = paragraph.find(A + "pPr")
        was_from_right = properties is not None and properties.get("rtl") in ("1", "true")
        if from_right is None or from_right == was_from_right:
            continue
        if properties is None:
            properties = etree.Element(A + "pPr")
            paragraph.insert(0, properties)
        properties.set("rtl", "1" if from_right else "0")
        properties.set("algn", "r" if from_right else "l")
    deck.parts[page] = xml_bytes(notes)


def _new_page(deck: Deck, member: str) -> str:
    master = _master(deck)
    page = _free_name(deck, "ppt/notesSlides/notesSlide{}.xml")
    deck.parts[page] = _templates()[0]
    deck.parts[rels_name(page)] = _links((_MASTER, master), (_SLIDE, member))
    _declare(deck, page, "presentationml.notesSlide+xml")
    links = deck.parts.get(rels_name(member))
    slide_links = _xml(links) if links else _xml(_links())
    _link(slide_links, _NOTES, page)
    deck.parts[rels_name(member)] = xml_bytes(slide_links)
    return page


def _master(deck: Deck) -> str:
    for link in deck.rels:
        if link.get("Type") == _MASTER:
            return target_part(deck.main, link.get("Target"))
    master = _free_name(deck, "ppt/notesMasters/notesMaster{}.xml")
    theme = _free_name(deck, "ppt/theme/theme{}.xml")
    _, deck.parts[master], deck.parts[theme] = _templates()
    deck.parts[rels_name(master)] = _links((_THEME, theme))
    _declare(deck, master, "presentationml.notesMaster+xml")
    _declare(deck, theme, "theme+xml")
    # The list of notes masters stands right behind that of the slide masters.
    masters = etree.Element(P + "notesMasterIdLst")
    etree.SubElement(masters, P + "notesMasterId").set(R + "id", _link(deck.rels, _MASTER, master))
    deck.presentation.find(P + "sldMasterIdLst").addnext(masters)
    return master


def _free_name(deck: Deck, pattern: str) -> str:
    before, after = map(re.escape, pattern.split("{}"))
    numbers = (re.fullmatch(f"{before}(\\d+){after}", name) for name in deck.parts)
    return pattern.format(1 + max((int(found[1]) for found in numbers if found), default=0))


def _declare(deck: Deck, part: str, kind: str) -> None:
    etree.SubElement(deck.types, CT + "Override", PartName="/" + part, ContentType=_CONTENT + kind)


def _links(*targets: tuple[str, str]) -> bytes:
    root = etree.Element(REL + "Relationships", nsmap={None: REL[1:-1]})
    for kind, part in targets:
        _link(root, kind, part)
    return xml_bytes(root)


def _link(links, kind: str, part: str) -> str:
    used = {link.get("Id") for link in links}
    name = next(f"rId{i}" for i in range(1, len(used) + 2) if f"rId{i}" not in used)
    etree.SubElement(links, REL + "Relationship", Id=name, Type=kind, Target="/" + part)
    return name
