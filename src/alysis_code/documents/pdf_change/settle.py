"""Make a PDF ready to give its pages to another one.

What fields hold and which layers are hidden stands in the document, not on its pages. So the fields
become a fixed part of their page here, and each layer gets a mark by which ``join_layers`` finds it
again in the joined file.
"""

from __future__ import annotations

import io
from contextlib import closing

import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NumberObject,
    StreamObject,
)

from .drawing import put
from .forms import inherited
from .glyphs import _get, _numbers
from .pages import Box, open_to_change, rewritten, saved

_HIDDEN, _NO_VIEW = 1 << 1, 1 << 5
_LOCKED = 1 << 6 | 1 << 7 | 1 << 9  # Read-only, with its place and contents.
_MARK = "/AlysisLayer"


def settled(data: bytes, first_layer: int) -> tuple[bytes, bool, list[dict]]:
    """The PDF without fields, whether it had any, and its layers, numbered from ``first_layer``."""
    try:
        root = PdfReader(io.BytesIO(data)).trailer["/Root"]
        has_form, has_layers = "/AcroForm" in root, "/OCProperties" in root
    except Exception:  # noqa: BLE001 - damaged or protected; read once it is written anew
        data = rewritten(data)
        root = PdfReader(io.BytesIO(data)).trailer["/Root"]
        has_form, has_layers = "/AcroForm" in root, "/OCProperties" in root
    if not (has_form or has_layers):
        return data, False, []
    writer = open_to_change(_with_drawn_fields(data) if has_form else data)
    fixed = sum([_fix_fields(writer, page) for page in writer.pages]) if has_form else 0
    writer.root_object.pop("/AcroForm", None)
    layers = _mark_layers(writer, first_layer) if has_layers else []
    return saved(writer), bool(fixed), layers


def _with_drawn_fields(data: bytes) -> bytes:
    """PDFium draws the fields that have no drawing yet when it opens their page."""
    stream = io.BytesIO()
    with closing(pdfium.PdfDocument(data)) as pdf:
        pdf.init_forms()
        for number in range(len(pdf)):
            pdf[number].close()
        pdf.save(stream, flags=pdfium.raw.FPDF_REMOVE_SECURITY)
    return stream.getvalue()


def _fix_fields(writer: PdfWriter, page) -> int:
    """Put what the page's fields show on the page itself. Returns how many fields it had."""
    kept, above, drawings, covered, fields = ArrayObject(), [], [], [], []
    for reference in list.__iter__(_get(page.get("/Annots")) or ArrayObject()):
        annotation = _get(reference)
        if not isinstance(annotation, DictionaryObject) or annotation.get("/Subtype") != "/Widget":
            kept.append(reference)
            if isinstance(annotation, DictionaryObject) and "/AP" in annotation:
                covered.append(_box(annotation))
        else:
            fields.append((reference, annotation))
    for reference, field in fields:
        if (look := _look(field)) is None:
            continue
        if any(_box(field).meets(other) for other in covered):
            # On the page it would lie under this drawing or note, which is drawn later.
            _make_picture(field, look)
            above.append(reference)
        elif matrix := _matrix(look, _box(field)):
            drawings.append((look, matrix))
    if fields:
        page[NameObject("/Annots")] = ArrayObject([*list.__iter__(kept), *above])
    if drawings:
        put(writer, page, *drawings)
    return len(fields)


def _box(annotation: DictionaryObject) -> Box:
    x0, y0, x1, y1 = _numbers(_get(annotation.get("/Rect")) or (0, 0, 0, 0), 4)
    return Box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _look(field: DictionaryObject) -> StreamObject | None:
    """What the field shows, unless it is hidden or empty."""
    if int(_get(field.get("/F", 0))) & (_HIDDEN | _NO_VIEW):
        return None
    looks = [_get((_get(field.get("/AP")) or {}).get("/N"))]
    if isinstance(looks[0], DictionaryObject) and not isinstance(looks[0], StreamObject):
        state = str(_get(field.get("/AS")) or inherited(field, "/V") or "/Off")
        # A tick whose own drawing is broken is still a tick: PDFium adds one under another name.
        ticked = state != "/Off" and state in looks[0]
        others = [name for name in looks[0] if ticked and name not in (state, "/Off")]
        looks = [_get(looks[0].get(name)) for name in (state, *others)]
    look = next((look for look in looks if _is_drawing(look)), None)
    if look is None:
        return None
    look[NameObject("/Type")] = NameObject("/XObject")
    look[NameObject("/Subtype")] = NameObject("/Form")
    if "/OC" in field:
        look[NameObject("/OC")] = field.raw_get("/OC")
    return look


def _is_drawing(look) -> bool:
    if not isinstance(look, StreamObject) or "/BBox" not in look:
        return False
    left, bottom, right, top = _numbers(_get(look["/BBox"]), 4)
    return left != right and bottom != top


def _make_picture(field: DictionaryObject, look: StreamObject) -> None:
    for key in set(field) - {"/Type", "/Rect", "/F", "/OC", "/P"}:
        del field[key]
    field[NameObject("/Subtype")] = NameObject("/Stamp")
    field[NameObject("/F")] = NumberObject(int(_get(field.get("/F", 0))) | _LOCKED)
    field[NameObject("/AP")] = DictionaryObject({NameObject("/N"): look.indirect_reference})


def _matrix(look: StreamObject, box: Box) -> tuple | None:
    """How the look has to be moved and stretched to fill the box."""
    b = _numbers(_get(look["/BBox"]), 4)
    m = _numbers(_get(look.get("/Matrix")) or (1, 0, 0, 1, 0, 0), 6)
    corners = [(m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])
               for x in (b[0], b[2]) for y in (b[1], b[3])]  # fmt: skip
    left, bottom = (min(values) for values in zip(*corners, strict=True))
    right, top = (max(values) for values in zip(*corners, strict=True))
    if right <= left or top <= bottom:
        return None
    wide, high = (box.right - box.left) / (right - left), (box.top - box.bottom) / (top - bottom)
    return wide, 0, 0, high, box.left - left * wide, box.bottom - bottom * high


def _mark_layers(writer: PdfWriter, first: int) -> list[dict]:
    everything = _get(writer.root_object["/OCProperties"])
    usual = _get(everything.get("/D")) or DictionaryObject()
    layers = [_get(layer) for layer in _get(everything.get("/OCGs")) or []]
    layers = [layer for layer in layers if isinstance(layer, DictionaryObject)]
    # The same layer can be listed twice.
    layers = list({id(layer): layer for layer in layers}.values())

    def listed(value) -> set[int]:
        return {id(_get(layer)) for layer in _get(value) or []}

    on, off = listed(usual.get("/ON")), listed(usual.get("/OFF"))
    starts_off = usual.get("/BaseState") == "/OFF"
    rules = [_get(rule) for rule in _get(usual.get("/AS")) or []]
    found = []
    for number, layer in enumerate(layers, first):
        layer[NameObject(_MARK)] = NumberObject(number)
        found.append(
            {
                "number": number,
                "off": id(layer) in off or (starts_off and id(layer) not in on),
                "rules": [
                    [str(rule.get("/Event")), [str(_get(c)) for c in _get(rule.get("/Category")) or []]]
                    for rule in rules
                    if id(layer) in listed(rule.get("/OCGs"))
                ],
            }
        )  # fmt: skip
    return found


def join_layers(writer: PdfWriter, layers: list[dict]) -> None:
    """List the marked layers in the joined file, hidden or shown as they were."""
    known = {layer["number"]: layer for layer in layers}
    every, off = ArrayObject(), ArrayObject()
    rules: dict[tuple, ArrayObject] = {}
    for thing in writer._objects:
        if not isinstance(thing, DictionaryObject) or _MARK not in thing:
            continue
        layer = known[int(thing.pop(_MARK))]
        reference: IndirectObject = thing.indirect_reference
        every.append(reference)
        if layer["off"]:
            off.append(reference)
        for event, categories in layer["rules"]:
            rules.setdefault((event, tuple(categories)), ArrayObject()).append(reference)
    if not every:
        return
    usual = DictionaryObject(
        {
            NameObject("/Order"): ArrayObject(every),
            NameObject("/OFF"): off,
            NameObject("/AS"): ArrayObject(
                DictionaryObject(
                    {
                        NameObject("/Event"): NameObject(event),
                        NameObject("/Category"): ArrayObject(map(NameObject, categories)),
                        NameObject("/OCGs"): listed,
                    }
                )
                for (event, categories), listed in rules.items()
            ),
        }
    )
    writer.root_object[NameObject("/OCProperties")] = DictionaryObject(
        {NameObject("/OCGs"): every, NameObject("/D"): usual}
    )
