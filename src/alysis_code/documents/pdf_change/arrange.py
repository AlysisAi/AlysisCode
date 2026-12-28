"""Another order of the pages, or fewer of them, with everything that points to them."""

from __future__ import annotations

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    TextStringObject,
)

from .forms import fields_of
from .glyphs import _get

# What a page takes from the pages above it when it has none of its own.
_FROM_ABOVE = ("/Resources", "/MediaBox", "/CropBox", "/Rotate")
# What a part of the outline for reading aloud says and holds.
_WORDS_OF_A_PART = {"/ActualText", "/Alt", "/E", "/T", "/K", "/A"}
_MOST_DEPTH = 100


def arrange(writer: PdfWriter, order: list[int]) -> list[str]:
    """Keep the pages in ``order`` (1-based). Returns what the person should know."""
    pages = list(writer.pages)
    labels = _labels(writer, len(pages))
    kept = [pages[number - 1] for number in order]
    gone = {id(page) for number, page in enumerate(pages, 1) if number not in set(order)}
    tree = _get(writer.root_object["/Pages"])
    root = tree.indirect_reference
    for page in kept:
        for key in _FROM_ABOVE:
            if key not in page and (value := _above(page, key)) is not None:
                page[NameObject(key)] = value
    for page in kept:
        page[NameObject("/Parent")] = root
    tree[NameObject("/Kids")] = ArrayObject([page.indirect_reference for page in kept])
    tree[NameObject("/Count")] = NumberObject(len(kept))
    for key in _FROM_ABOVE:
        tree.pop(key, None)
    writer.flattened_pages = list(kept)
    if labels:
        _label(writer, [labels[number - 1] for number in order])
    if not gone:
        return []
    return _cut_loose(writer, kept, gone)


def _above(page, key: str):
    above = _get(page.get("/Parent"))
    for _ in range(_MOST_DEPTH):
        if not isinstance(above, DictionaryObject):
            return None
        if key in above:
            return above.raw_get(key)
        above = _get(above.get("/Parent"))
    return None


def _cut_loose(writer: PdfWriter, kept: list, gone: set[int]) -> list[str]:
    """Take away what leads to a removed page: such a page would stay in the file unseen."""
    notes = []
    leads = {id(place) for name, place in _named(writer) if _target(place) in gone}
    lost_names = {name for name, place in _named(writer) if _target(place) in gone}

    def is_lost(thing: DictionaryObject) -> bool:
        place = _get(thing.get("/Dest"))
        action = _get(thing.get("/A"))
        if place is None and isinstance(action, DictionaryObject) and action.get("/S") == "/GoTo":
            place = _get(action.get("/D"))
        if isinstance(place, (str, bytes)):
            return _plain(place) in lost_names
        return _target(place) in gone or id(place) in leads

    links = 0
    for page in kept:
        if "/Annots" not in page:
            continue
        annotations = ArrayObject()
        for reference in list.__iter__(_get(page["/Annots"])):
            annotation = _get(reference)
            if isinstance(annotation, DictionaryObject) and is_lost(annotation):
                links += 1
                continue
            annotations.append(reference)
        page[NameObject("/Annots")] = annotations
    if links:
        notes.append(f"Links to removed pages were taken away: {links}.")
    if bookmarks := _prune_bookmarks(writer, is_lost):
        notes.append(f"Bookmarks of removed pages were taken away: {bookmarks}.")
    _prune_fields(writer)
    _forget(writer, gone, lost_names)
    return notes


def _target(place) -> int | None:
    place = _get(place)
    if isinstance(place, DictionaryObject):
        place = _get(place.get("/D"))
    if isinstance(place, list) and place:
        return id(_get(list.__getitem__(place, 0)))
    return None


def _plain(name) -> str:
    return str(name) if isinstance(name, str) else bytes(name).decode("latin-1")


def _named(writer: PdfWriter):
    """The places in the document that have a name."""
    old = _get(writer.root_object.get("/Dests")) or {}
    yield from ((str(name), _get(place)) for name, place in old.items())
    names = _get(writer.root_object.get("/Names")) or {}
    todo, seen = [_get(names.get("/Dests"))], set()
    while todo:
        node = todo.pop()
        if not isinstance(node, DictionaryObject) or id(node) in seen:
            continue
        seen.add(id(node))
        pairs = _get(node.get("/Names")) or []
        yield from (
            (_plain(_get(pairs[n])), _get(pairs[n + 1])) for n in range(0, len(pairs) - 1, 2)
        )
        todo += [_get(kid) for kid in _get(node.get("/Kids")) or []]


def _prune_bookmarks(writer: PdfWriter, is_lost) -> int:
    """Take out bookmarks of removed pages; one with others below it stays as their heading."""
    outlines = _get(writer.root_object.get("/Outlines"))
    if not isinstance(outlines, DictionaryObject):
        return 0
    seen: set[int] = set()
    removed = 0

    def level(parent: DictionaryObject, depth: int) -> int:
        nonlocal removed
        kept, item = [], _get(parent.get("/First"))
        below = 0
        while isinstance(item, DictionaryObject) and id(item) not in seen:
            seen.add(id(item))
            following = _get(item.get("/Next"))
            count = level(item, depth + 1) if depth < _MOST_DEPTH else 0
            if is_lost(item):
                if not count:
                    removed += 1
                    item = following
                    continue
                item.pop("/Dest", None)
                item.pop("/A", None)
            kept.append(item)
            below += 1 + count
            item = following
        for key in ("/First", "/Last"):
            parent.pop(key, None)
        for index, item in enumerate(kept):
            for key, near in (("/Prev", index - 1), ("/Next", index + 1)):
                item.pop(key, None)
                if 0 <= near < len(kept):
                    item[NameObject(key)] = kept[near].indirect_reference
        if kept:
            parent[NameObject("/First")] = kept[0].indirect_reference
            parent[NameObject("/Last")] = kept[-1].indirect_reference
        if "/Count" in parent:
            closed = int(_get(parent["/Count"])) < 0
            parent[NameObject("/Count")] = NumberObject(-below if closed else below)
        return below

    if not level(outlines, 0):
        del writer.root_object["/Outlines"]
    return removed


def _prune_fields(writer: PdfWriter) -> None:
    """Form fields whose boxes all stood on removed pages."""
    form = _get(writer.root_object.get("/AcroForm"))
    if not isinstance(form, DictionaryObject):
        return
    boxes = {id(box) for field in fields_of(writer) for box, _ in field.boxes}

    def stays(reference, depth: int = 0) -> bool:
        field = _get(reference)
        if not isinstance(field, DictionaryObject) or depth > _MOST_DEPTH:
            return False
        if id(field) in boxes:
            return True
        kids = _get(field.get("/Kids"))
        if kids is None:
            return field.get("/Subtype") != "/Widget" and depth == 0
        left = ArrayObject([kid for kid in list.__iter__(kids) if stays(kid, depth + 1)])
        field[NameObject("/Kids")] = left
        return bool(left)

    fields = _get(form.get("/Fields")) or []
    form[NameObject("/Fields")] = ArrayObject([f for f in list.__iter__(fields) if stays(f)])
    if "/CO" in form:
        order = [f for f in list.__iter__(_get(form["/CO"])) if id(_get(f)) in boxes]
        form[NameObject("/CO")] = ArrayObject(order)


def _forget(writer: PdfWriter, gone: set[int], lost_names: set[str]) -> None:
    """Replace what still names a removed page, wherever it stands in the file."""
    lost = {
        index + 1 for index, thing in enumerate(writer._objects) if id(thing) in gone
    }  # fmt: skip

    def is_gone(value) -> bool:
        return isinstance(value, IndirectObject) and value.idnum in lost

    def clean(thing, depth: int) -> None:
        if depth > _MOST_DEPTH:
            return
        if isinstance(thing, DictionaryObject):
            if is_gone(thing.raw_get("/Pg") if "/Pg" in thing else None):
                # A part of the document's outline for reading aloud, with the text in it.
                for key in _WORDS_OF_A_PART:
                    thing.pop(key, None)
            for key in list(thing.keys()):
                value = thing.raw_get(key)
                if is_gone(value):
                    del thing[key]
                else:
                    clean(value, depth + 1)
        elif isinstance(thing, ArrayObject):
            for index, value in enumerate(list.__iter__(thing)):
                if is_gone(value):
                    thing[index] = NullObject()
                else:
                    clean(value, depth + 1)

    for index, thing in enumerate(writer._objects):
        if index + 1 not in lost and thing is not None:
            clean(thing, 0)


def _labels(writer: PdfWriter, count: int) -> list[tuple] | None:
    """The style, the text before and the number of each page's own page label."""
    tree = _get(writer.root_object.get("/PageLabels"))
    if not isinstance(tree, DictionaryObject):
        return None
    starts, todo, seen = {}, [tree], set()
    while todo:
        node = _get(todo.pop())
        if not isinstance(node, DictionaryObject) or id(node) in seen:
            continue
        seen.add(id(node))
        numbers = _get(node.get("/Nums")) or []
        for n in range(0, len(numbers) - 1, 2):
            starts[int(_get(numbers[n]))] = _get(numbers[n + 1]) or {}
        todo += list(_get(node.get("/Kids")) or [])
    labels, style, before, number = [], "/D", None, 1
    for page in range(count):
        if page in starts:
            look = starts[page]
            style, before, number = look.get("/S"), look.get("/P"), int(_get(look.get("/St", 1)))
        labels.append((style, before, number))
        number += 1
    return labels


def _label(writer: PdfWriter, labels: list[tuple]) -> None:
    numbers = ArrayObject()
    expected = None
    for index, (style, before, number) in enumerate(labels):
        if (style, before, number) != expected:
            look = DictionaryObject()
            if style:
                look[NameObject("/S")] = NameObject(style)
                look[NameObject("/St")] = NumberObject(number)
            if before is not None:
                look[NameObject("/P")] = TextStringObject(str(before))
            numbers += [NumberObject(index), look]
        expected = (style, before, number + 1)
    writer.root_object[NameObject("/PageLabels")] = DictionaryObject({NameObject("/Nums"): numbers})


def turn(writer: PdfWriter, numbers: list[int], degrees: int) -> None:
    for number in numbers:
        page = writer.pages[number - 1]
        page[NameObject("/Rotate")] = NumberObject((page.rotation + degrees) % 360)
