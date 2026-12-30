"""Black words or places out of a PDF so that they are gone from the file, not only covered.

The letters are taken out of the page's content and a black box stands in their place. Where that
can't be done for certain (a name in a scan or drawn as shapes, an unusual font), the page becomes
a picture of itself with the box in it. The same words also go from links, notes, form fields,
bookmarks, the file's properties and attached text. In the end the finished file is read again; if
a word or an image that a box lies on is still there, there is no file.
"""

from __future__ import annotations

import hashlib
import io
import re
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing
from urllib.parse import unquote

import pypdfium2 as pdfium
import pypdfium2.raw as raw
from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    ContentStream,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    StreamObject,
    TextStringObject,
)

from .edges import cuts_through_words
from .glyphs import Cutter, Unsure, _get, drawings_of, packed, refill
from .pages import Box, changed_pages, looks_different, saved
from .shapes import Places
from .text import page_characters
from .words import JOINTS, Words, folded

_PICTURE_DPI = 200
_MOST_PICTURE_SIDE = 5000
_MAX_NAMED = 25
_MOST_PARENTS = 32
#: What is removed or emptied when it holds a word; elsewhere only the word goes.
_GONE_WHOLE = ("notes", "links", "form fields", "attached files")
#: The captions of a button. Beside them stand its pictures, its colors and how it is turned.
_BUTTON_SAYS = ("/CA", "/RC", "/AC")
_BUTTON_KEEPS = ("/BC", "/BG", "/R")
#: The kind of button that has captions. A checkbox has the code of its symbol there: "4" is a tick.
_PUSHED = 1 << 16
#: What a covered field still leads to or says: an address, a script, a note, a tooltip.
_LEADS_TO = ("/A", "/AA", "/Contents", "/RC", "/TU")
_LEFT_IN = "The words could not be taken out of {} for certain, so nothing was written."
#: Marks beside the letters that say more than which part of the document they belong to.
_TELLING_MARK = re.compile(rb"<<(?!\s*/MCID\s+\d+\s*>>)")
_REMOVED = b"This file held a word that was blacked out, so its content was removed."


def _joined(boxes: list[Box]) -> list[Box]:
    """One box for the letters that stand side by side."""
    lines: list[Box] = []
    for box in boxes:
        if lines:
            last = lines[-1]
            height = max(last.top - last.bottom, box.top - box.bottom)
            overlap = min(last.top, box.top) - max(last.bottom, box.bottom)
            apart = max(box.left - last.right, last.left - box.right)
            if overlap > 0.6 * height and apart < height:
                lines[-1] = Box(
                    min(last.left, box.left),
                    min(last.bottom, box.bottom),
                    max(last.right, box.right),
                    max(last.top, box.top),
                )
                continue
        lines.append(box)
    return lines


def _on_page(page, fractions: list[float]) -> Box:
    """A place given in shares of the page as it is seen, from its top left corner."""
    left, bottom, right, top = page.get_bbox()
    x0, y0, x1, y1 = fractions
    turned = page.get_rotation()
    # The corners as shares from the bottom left of the page before it is turned.
    corners = {
        0: (x0, 1 - y1, x1, 1 - y0),
        90: (y0, x0, y1, x1),
        180: (1 - x1, y0, 1 - x0, y1),
        270: (1 - y1, 1 - x1, 1 - y0, 1 - x0),
    }[turned % 360]
    width, height = right - left, top - bottom
    return Box(
        left + corners[0] * width,
        bottom + corners[1] * height,
        left + corners[2] * width,
        bottom + corners[3] * height,
    )


class BlackOut:
    def __init__(
        self,
        writer: PdfWriter,
        words: list[str],
        areas: list[tuple[int, list[float]]],
        pages: list[int] | None,
    ) -> None:
        self.writer = writer
        self.words = Words(words) if words else None
        self.areas = areas
        self.only = None if pages is None else set(pages)
        self.places: dict[int, list[Box]] = {}
        # The letters outside the boxes: they all have to stay.
        self.others: dict[int, Counter] = {}
        self.found = dict.fromkeys(words, 0)
        self.pictures: set[int] = set()
        self.around: dict[int, tuple[int, int]] = {}
        self.elsewhere: dict[str, int] = {}
        self.unread_attachments: list[str] = []
        self.marks: dict[int, set[tuple[int | None, int]]] = {}
        self.gone_notes: set[int] = set()
        # The images that a box lies on, as in the first file, and the letters that are like them.
        self.covered: set[bytes] = set()
        self.letters: set[bytes] = set()  # Those of them that are only letters of a heading.
        self.shown_on: set[int] = set()  # Other pages that still show one of them.
        self.cut_words: set[int] = set()  # Pages where a given place ends inside a word.

    def _touches(self, number: int) -> bool:
        return self.only is None or number in self.only

    def run(self) -> dict:
        data = saved(self.writer)
        without_text = self._find(data)
        self._marks()
        self._annotations()
        if self.only is None and self.words:
            self._elsewhere()
        if not any(self.places.values()) and not self.elsewhere:
            message = "None of the words were found in the text, so nothing was written."
            if without_text:
                message += (
                    f" Page {_pages(without_text)} has no text, only a picture: look at it with "
                    "asset_view and give the place as black_out_area."
                )
            raise ValueError(message)
        on = [self.writer.pages[number - 1] for number, boxes in self.places.items() if boxes]
        first = {_print(thing) for thing in _drawn_on(on, self.writer)}
        for number, boxes in self.places.items():
            if boxes:
                try:
                    self._cut(number, boxes)
                except Exception:  # noqa: BLE001 - whatever is odd in the content, a picture isn't
                    self.pictures.add(number)
        self._compare(data)
        self._as_pictures(data)
        self._said_instead()
        self._first_versions(first)
        if self.only is None and self.words:
            before = saved(self.writer)
            self._unused_drawings()
            if changed_pages(before, saved(self.writer)):
                raise ValueError(_LEFT_IN.format("a drawing"))
        # Written anew from what the document still uses: nothing cut off stays behind.
        clean = PdfWriter(clone_from=PdfReader(io.BytesIO(saved(self.writer))))
        similar = self._check(saved(clean))
        self.writer = clean
        return self._report(without_text, similar)

    def _find(self, data: bytes) -> list[int]:
        """Where the words stand; returns the pages without any text."""
        without_text = []
        with closing(pdfium.PdfDocument(data)) as pdf:
            for number, page in enumerate(pdf, 1):
                boxes = self.places.setdefault(number, [])
                boxes += [_on_page(page, area) for on, area in self.areas if on == number]
                if any(cuts_through_words(pdf[number - 1], box) for box in boxes):
                    self.cut_words.add(number)
                chars, box = page_characters(page)
                if self.words is None or not self._touches(number):
                    self._keep(number, chars, box)
                    continue
                if not "".join(chars).strip():
                    without_text.append(number)
                for word, first, last in self.words.spans(chars):
                    self.found[self.words.words[word]] += 1
                    boxes += _joined([b for n in range(first, last + 1) if (b := box(n))])
                self._keep(number, chars, box)
        return without_text

    def _keep(self, number: int, chars: list[str], box) -> None:
        if boxes := self.places[number]:
            self.others[number] = _letters(chars, box, boxes)

    def _count(self, what: str) -> None:
        self.elsewhere[what] = self.elsewhere.get(what, 0) + 1

    def _annotations(self) -> None:
        """Links, notes and form fields that hold a word or lie under a box."""
        for number, page in enumerate(self.writer.pages, 1):
            if not (self._touches(number) or self.places[number]) or "/Annots" not in page:
                continue
            kept, gone = [], []
            for reference in _get(page["/Annots"]):
                annotation = _get(reference)
                if isinstance(annotation, DictionaryObject):
                    stays = self._annotation_stays(number, annotation)
                    (kept if stays else gone).append((reference, annotation))
            page[NameObject("/Annots")] = ArrayObject(
                reference
                for reference, annotation in kept
                if annotation.get("/Subtype") != "/Popup"
                or not any(_get(annotation.get("/Parent")) is note for _, note in gone)
            )
            self.gone_notes |= {id(annotation) for _, annotation in gone}
            for _, annotation in gone:
                # A window beside it, an answer or the document's structure can still lead to it.
                for key in set(annotation) - {"/Type", "/Subtype", "/Rect"}:
                    del annotation[key]

    def _annotation_stays(self, number: int, annotation: DictionaryObject) -> bool:
        kind = annotation.get("/Subtype")
        rect = annotation.get("/Rect")
        place = None
        if rect is not None:
            x0, y0, x1, y1 = (float(_get(value)) for value in _get(rect))
            place = Box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        areas = self.places[number] if self.areas else []
        covered = place is not None and any(place.meets(box) for box in areas)
        # Words are only looked for on the pages they were given for.
        holds = self._holds if self._touches(number) else lambda _text: False
        if kind == "/Widget":
            field = _field_of(annotation)
            texts = [_text(field.get(key)) for key in ("/V", "/DV", "/RV")]
            texts += [self._drawn_text(annotation)]
            button = _get(annotation.get("/MK")) or {}
            if _flags(annotation) & _PUSHED:
                texts += [_text(button.get(key)) for key in _BUTTON_SAYS]
            if covered or any(holds(text) for text in texts):
                for key in ("/V", "/DV", "/RV", "/I"):
                    field.pop(key, None)
                if button:  # Another button can have the same one.
                    annotation[NameObject("/MK")] = DictionaryObject(
                        {NameObject(key): button[key] for key in _BUTTON_KEEPS if key in button}
                    )
                alone = len(_get(field.get("/Kids")) or ()) < 2
                for key in _LEADS_TO if covered else ():
                    annotation.pop(key, None)
                    if alone:  # Other places on the pages can belong to the same field.
                        field.pop(key, None)
                annotation.pop("/AP", None)
                annotation.pop("/AS", None)
                form = _get(self.writer.root_object.get("/AcroForm")) or {}
                if covered and "/XFA" in form:
                    del form["/XFA"]  # A second copy of the form with all its answers.
                if place:
                    self.places[number].append(place)
                self._count("form fields")
            return True
        held = any(holds(text) for text in _strings(annotation))
        if kind == "/Link":
            if held or covered:
                self._count("links")
            return not (held or covered)
        if held or covered or holds(self._drawn_text(annotation)):
            if kind not in ("/Text", "/Popup") and place:
                self.places[number].append(place)
            if kind != "/Popup":
                self._count("notes")
            return False
        return True

    def _holds(self, text: str) -> bool:
        return bool(text) and self.words is not None and self.words.within(text)

    def _drawn_text(self, annotation: DictionaryObject) -> str:
        """The text of an annotation's own drawing, which no text of the page holds."""
        drawing = _get((_get(annotation.get("/AP")) or {}).get("/N"))
        if not isinstance(drawing, StreamObject):
            return ""
        page = self.writer.pages[0].__class__(self.writer)
        page[NameObject("/Resources")] = drawing.get("/Resources") or DictionaryObject()
        page[NameObject("/Contents")] = self._own(drawing)
        try:
            return page.extract_text()
        except Exception:  # A damaged drawing says nothing here; the last check reads it too.
            return ""

    def _own(self, stream: StreamObject):
        content = DecodedStreamObject()
        content.set_data(stream.get_data())
        return content

    def _marks(self) -> None:
        """Text that stands beside the letters in the content of a page or of a drawing on it, and
        is never drawn: what a screen reader says instead of them."""
        done: set[int] = set()
        for number, page in enumerate(self.writer.pages, 1):
            if self.words is None or not self._touches(number):
                continue
            try:
                contents = page.get_contents()
                if contents is not None and (new := self._unmarked(contents)) is not None:
                    page[NameObject("/Contents")] = self.writer._add_object(packed(new))
                for drawing in _drawings_on(page, done, self._properties):
                    if (new := self._unmarked(drawing)) is not None:
                        refill(drawing, new)
            except Exception:  # noqa: BLE001 - whatever is odd in the content, a picture isn't
                self.pictures.add(number)

    def _unmarked(self, stream: StreamObject) -> bytes | None:
        """The content without the words in its marks, or None when they hold none."""
        content = _with_marks(stream, self.writer)
        if content is None:
            return None
        operations = content.operations
        changed = [self._properties(mark) for mark in _marks_in(operations)]
        if not any(changed):
            return None
        content.operations = operations
        return content.get_data()

    def _properties(self, thing) -> bool:
        """Take the words out of the properties of a mark."""
        counted, before = dict(self.elsewhere), repr(thing)
        self._clean(thing, "", set(), 0)
        self.elsewhere = counted
        if changed := repr(thing) != before:
            self._count("other texts")
        return changed

    def _elsewhere(self) -> None:
        """Bookmarks, properties, descriptions, attached files: every other text in the file."""
        attached = _attachments(self.writer)
        for name, stream in attached.items():
            text = _plain(stream)
            if text is None:
                self.unread_attachments.append(self.words.without(name))
            elif self.words.within(text):
                refill(stream, _REMOVED)
                self._count("attached files")
        form = _get(self.writer.root_object.get("/AcroForm")) or {}
        if self._holds(_text(form.get("/XFA"))):
            # A second copy of the form, for programs that hardly exist any more.
            del form["/XFA"]
            self._count("form fields")
        info = self.writer._info
        bookmarks = {id(item) for item in _bookmarks(self.writer)}
        content = _page_contents(self.writer.pages)
        for index, thing in enumerate(self.writer._objects):
            if isinstance(thing, StreamObject) and index + 1 not in content and _is_text(thing):
                if thing.get("/Type") != "/Metadata" and self._holds(_text(thing)):
                    refill(thing, self.words.without(_text(thing)).encode())
                    self._count("other texts")
            if (new := self._cleaned(thing)) is not None:
                self.writer._objects[index] = new
                self._count("other texts")
                continue
            self._clean(thing, "properties" if thing is info else "", bookmarks, 0)
        _sort_names(self.writer)

    def _clean(self, thing, where: str, bookmarks: set[int], depth: int) -> None:
        if depth > 100:
            raise ValueError(
                "The PDF nests its data too deeply to be checked, nothing was written."
            )
        if isinstance(thing, DictionaryObject):
            where = where or ("bookmarks" if id(thing) in bookmarks else "")
            for key in list(thing.keys()):
                value = thing.raw_get(key)
                if key == "/Metadata" and self._holds_data(_get(value)):
                    del thing[key]
                    self._count("properties")
                elif key in ("/PieceInfo", "/Thumb"):
                    del thing[key]  # Private data of programs, and small pictures of the pages.
                elif key in ("/ActualText", "/Alt", "/E") and self._part(_text(value)):
                    del thing[key]
                elif (new := self._cleaned(value)) is not None:
                    thing[NameObject(key)] = new
                    if not (where == "bookmarks" and key != "/Title"):
                        self._count(where or "other texts")
                else:
                    self._clean(value, where, bookmarks, depth + 1)
        elif isinstance(thing, ArrayObject):
            for index, value in enumerate(list(thing)):
                if (new := self._cleaned(value)) is not None:
                    thing[index] = new
                else:
                    self._clean(value, where, bookmarks, depth + 1)

    def _part(self, text: str) -> bool:
        """Whether a description of a single piece of text holds any of the words' parts."""
        plain = folded(text)
        return any(len(token) > 2 and token in plain for token in self.words.tokens)

    def _cleaned(self, value):
        if not isinstance(value, (TextStringObject, ByteStringObject)):
            return None
        text = _text(value)
        if self._holds(text):
            return TextStringObject(self.words.without(text))
        return TextStringObject("") if self._holds(unquote(text)) else None

    def _holds_data(self, stream) -> bool:
        if not isinstance(stream, StreamObject):
            return False
        return self._holds(stream.get_data().decode("utf-8", "replace"))

    def _compare(self, data: bytes) -> None:
        """Find pages where a letter too many or too few is gone, an image reaches into a box, or
        the rest of the page looks different."""
        drawn = [n for n, boxes in self.places.items() if boxes and n not in self.pictures]
        before, after = pdfium.PdfDocument(data), pdfium.PdfDocument(saved(self.writer))
        with closing(before), closing(after):
            for number, boxes in self.places.items():
                for thing, at in _images(before[number - 1]) if boxes else ():
                    if thing.type == raw.FPDF_PAGEOBJ_IMAGE and any(at.meets(b) for b in boxes):
                        self.covered.add(_image_print(thing))
            for number in drawn:
                boxes, page = self.places[number], after[number - 1]
                if (
                    _letters(*page_characters(page), []) != self.others[number]
                    or _letters_in(page, boxes)
                    or any(box.meets(at) for _, at in _images(page) for box in boxes)
                    or looks_different(before[number - 1], page, boxes)
                ):
                    self.pictures.add(number)
        for number in drawn:
            if number not in self.pictures:
                self._draw_boxes(number, self.places[number])

    def _cut(self, number: int, boxes: list[Box]) -> None:
        shapes = Places(boxes)
        cutter = Cutter(self.writer, lambda x, y: any(box.holds(x, y) for box in boxes), shapes)
        try:
            cutter.page(self.writer.pages[number - 1])
        finally:  # What it found up to something odd is under a box all the same.
            for letter, resources, plain in cutter.covered:
                around = [(letter, resources, None)]
                prints = {_print(thing) for thing in _drawn_in(around, self.writer)}
                if plain:
                    self.letters |= prints - self.covered
                else:
                    self.letters -= prints
                self.covered |= prints
        self.around[number] = (cutter.restored_early, cutter.saved_open)
        self.marks[number] = cutter.marks
        if shapes.telling:
            self.pictures.add(number)

    def _draw_boxes(self, number: int, boxes: list[Box]) -> None:
        page = self.writer.pages[number - 1]
        drawing = "".join(
            f"{b.left:.2f} {b.bottom:.2f} {b.right - b.left:.2f} {b.top - b.bottom:.2f} re\n"
            for b in boxes
        )
        content = page.get_contents()
        before = content.get_data() if content is not None else b""
        early, late = self.around[number]
        # The boxes stand in the page's own places, whatever its content leaves open.
        changed = b"q\n" * (early + 1) + before + b"\nn\n" + b"Q\n" * (late + 1)
        changed += b"q 0 g\n" + drawing.encode() + b"f Q\n"
        page[NameObject("/Contents")] = self.writer._add_object(packed(changed))

    def _said_instead(self) -> None:
        """What a changed page says once more out of sight: small pictures of it, and the words of
        the document's structure in place of the letters and pictures that are gone."""
        numbers = {}
        for number, page in enumerate(self.writer.pages, 1):
            numbers[page.indirect_reference.idnum] = number
            if self.places[number]:
                for key in ("/Thumb", "/PieceInfo", "/Metadata"):
                    page.pop(key, None)
        if self.only is None and not self.areas:
            return  # The words were looked for in every text of the file.
        silent: set[int] = set()
        seen: set[int] = set()
        # Each part of the structure with its page and the parts it belongs to, from the inside.
        todo: list = [(_get(self.writer.root_object.get("/StructTreeRoot")), None, None)]
        while todo:
            part, number, above = todo.pop()
            if isinstance(part, ArrayObject):
                todo += [(_get(kid), number, above) for kid in part]
                continue
            if isinstance(part, DictionaryObject):
                if "/Pg" in part:
                    number = numbers.get(getattr(part.raw_get("/Pg"), "idnum", None), number)
                if part.get("/Type") not in ("/MCR", "/OBJR"):
                    if id(part) not in seen:
                        seen.add(id(part))
                        todo.append((_get(part.get("/K")), number, (part, above)))
                    continue
            if self._is_gone(part, number):
                while above and id(above[0]) not in silent:
                    silent.add(id(above[0]))
                    if _silenced(above[0]):
                        self._count("other texts")
                    above = above[1]

    def _is_gone(self, content, number: int | None) -> bool:
        """Whether something was taken out of a piece of a page that the structure names."""
        holder = None
        if isinstance(content, DictionaryObject):
            if content.get("/Type") == "/OBJR" and id(_get(content.get("/Obj"))) in self.gone_notes:
                return True
            holder = id(_get(content["/Stm"])) if "/Stm" in content else None
            content = _get(content.get("/MCID"))
        return number in self.pictures or (holder, content) in self.marks.get(number, ())

    def _first_versions(self, first: set[bytes]) -> None:
        """Images and drawings of the changed pages that no page shows any more. Something else can
        still lead to them, such as a list of what is drawn that all pages share."""
        self.writer = PdfWriter(clone_from=PdfReader(io.BytesIO(saved(self.writer))))
        left = [
            thing
            for thing in self.writer._objects
            if isinstance(thing, StreamObject) and _print(thing) in first
        ]
        if not left:
            return
        unseen = {id(thing): thing for thing in left}
        for thing in _drawn_on(self.writer.pages, self.writer):
            unseen.pop(id(thing), None)
            if not unseen:
                break  # As a logo that the next page shows again.
        for thing in unseen.values():
            _emptied(thing)

    def _unused_drawings(self) -> None:
        """Drawings that still hold a word although no page shows it: earlier versions of what was
        changed above, or some that never were in use."""
        clean = PdfWriter(clone_from=PdfReader(io.BytesIO(saved(self.writer))))
        for drawing, text in _drawings(clean):
            if self._holds(text):
                refill(drawing, b"")
        self.writer = clean

    def _as_pictures(self, data: bytes) -> None:
        if not self.pictures:
            return
        from PIL import ImageDraw

        with closing(pdfium.PdfDocument(data)) as pdf:
            for number in sorted(self.pictures):
                page = pdf[number - 1]
                page.set_rotation(0)
                left, bottom, right, top = page.get_bbox()
                side = max(right - left, top - bottom)
                scale = min(_PICTURE_DPI / 72, _MOST_PICTURE_SIDE / max(side, 1))
                image = page.render(scale=scale, draw_annots=False).to_pil().convert("RGB")
                pen = ImageDraw.Draw(image)
                for box in self.places[number]:
                    pen.rectangle(
                        (
                            (box.left - left) * scale - 1,
                            (top - box.top) * scale - 1,
                            (box.right - left) * scale + 1,
                            (top - box.bottom) * scale + 1,
                        ),
                        fill="black",
                    )
                self._put_picture(self.writer.pages[number - 1], image, (left, bottom, right, top))

    def _put_picture(self, page, image, bounds) -> None:
        gray = image.convert("L")
        if _is_gray(image):
            image = gray
        packed = io.BytesIO()
        image.save(packed, format="JPEG", quality=85)
        picture = StreamObject()
        picture._data = packed.getvalue()
        for key, value in {
            "/Type": NameObject("/XObject"),
            "/Subtype": NameObject("/Image"),
            "/Width": NumberObject(image.width),
            "/Height": NumberObject(image.height),
            "/BitsPerComponent": NumberObject(8),
            "/ColorSpace": NameObject("/DeviceGray" if image.mode == "L" else "/DeviceRGB"),
            "/Filter": NameObject("/DCTDecode"),
        }.items():
            picture[NameObject(key)] = value
        left, bottom, right, top = bounds
        content = DecodedStreamObject()
        content.set_data(
            f"q {right - left:.3f} 0 0 {top - bottom:.3f} {left:.3f} {bottom:.3f} cm /Page Do Q".encode()
        )
        page[NameObject("/Contents")] = self.writer._add_object(content)
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/XObject"): DictionaryObject(
                    {NameObject("/Page"): self.writer._add_object(picture)}
                )
            }
        )

    def _check(self, data: bytes) -> dict[str, list]:
        """Read the finished file again. Returns other forms of the words that are still in it."""
        self._check_places(data)
        similar: dict[str, list] = {}
        if self.words is None:
            return similar

        def look(text: str, where) -> None:
            if self.words.within(text):
                raise ValueError(_LEFT_IN.format(where))
            for word in self.words.similar(text):
                places = similar.setdefault(word, [])
                if where not in places:
                    places.append(where)

        with closing(pdfium.PdfDocument(data)) as pdf:
            pdf.init_forms()
            for number, page in enumerate(pdf, 1):
                if not self._touches(number):
                    continue
                look("".join(page_characters(page)[0]), f"page {number}")
                # Again with what fields and notes draw on the page.
                raw.FPDFPage_Flatten(page, raw.FLAT_NORMALDISPLAY)
                with closing(pdf[number - 1]) as flat:
                    look("".join(page_characters(flat)[0]), f"page {number}")
        reader = PdfReader(io.BytesIO(data))
        for number, page in enumerate(reader.pages, 1):
            if self._touches(number) and number in self.places and self.places[number]:
                try:
                    text = page.extract_text()
                except Exception:  # noqa: BLE001 - this second reader knows fewer files
                    continue
                look(text, f"page {number}")
        done: set[int] = set()
        for number, page in enumerate(reader.pages, 1):
            if not self._touches(number):
                continue
            marks: list[DictionaryObject] = []
            contents = page.get_contents()
            for stream in [contents, *_drawings_on(page, done, marks.append)]:
                try:
                    if stream is not None and (content := _with_marks(stream, reader)) is not None:
                        marks += _marks_in(content.operations)
                except Exception as exc:  # What can't be read can't be called clean.
                    raise ValueError(_LEFT_IN.format(f"page {number}")) from exc
            for mark in marks:
                for text in _texts_in(mark, 0):
                    look(text, f"page {number}")
        if self.only is None:
            for _, text in _drawings(PdfWriter(clone_from=reader)):
                look(text, "an unused drawing")
            for text in _every_text(reader):
                look(text, "the file's other data")
                look(unquote(text), "the file's other data")
        return similar

    def _check_places(self, data: bytes) -> None:
        """No letter or image reaches into a box, and no image that did is left in the file, apart
        from one that another page shows as well."""
        with closing(pdfium.PdfDocument(data)) as pdf:
            for number, boxes in self.places.items():
                if not boxes:
                    continue
                page = pdf[number - 1]
                things = list(_images(page))
                if number in self.pictures:
                    left = [_image_print(thing) in self.covered for thing, _ in things] != [False]
                else:
                    left = any(box.meets(at) for _, at in things for box in boxes)
                if left or _letters_in(page, boxes):
                    raise ValueError(_LEFT_IN.format(f"page {number}"))
        reader = PdfReader(io.BytesIO(data))
        left = {
            _print(thing) for _, thing in _objects(reader) if isinstance(thing, StreamObject)
        } & self.covered
        for number, page in enumerate(reader.pages, 1) if left else ():
            if shown := left & {_print(thing) for thing in _drawn_on([page], reader)}:
                if shown - self.letters:
                    self.shown_on.add(number)
                self.covered -= shown
        if left & self.covered:
            raise ValueError(_LEFT_IN.format("a picture"))

    def _report(self, without_text: list[int], similar: dict[str, list]) -> dict:
        report: dict = {}
        if self.words:
            report["blacked_out"] = dict(self.found)
        on = [number for number, boxes in self.places.items() if boxes]
        if on:
            report["on_pages"] = _pages(on)
        if self.elsewhere:
            report["also_removed_from"] = self.elsewhere
        notes = []
        if missing := [word for word, count in self.found.items() if not count]:
            if not self.elsewhere:
                notes.append(f"Not in the text: {', '.join(missing)}.")
        gone = [
            f"{count} {what[:-1] if count == 1 else what}"
            for what, count in self.elsewhere.items()
            if what in _GONE_WHOLE
        ]
        if gone:
            notes.append(
                f"Gone as a whole, with whatever else was in it: {', '.join(gone)}. The person "
                "has to be told."
            )
        if self.cut_words:
            notes.append(
                f"On page {_pages(self.cut_words)} an edge of the area seems to run "
                "through a word. Then a neighbor is partly covered, or a part of the words can "
                "still be read. Look at it; if so, give the area anew in an edit of the first file."
            )
        if self.pictures:
            notes.append(
                f"Page {_pages(self.pictures)} is now a picture, because the words could not be "
                "taken out of it alone: its text can't be selected or searched any more."
            )
        if self.shown_on:
            notes.append(
                f"A picture under a box is also shown on page {_pages(self.shown_on)}, where it "
                "was not covered: look at it there."
            )
        if similar:
            named = sorted(similar.items())[:_MAX_NAMED]
            report["still_in_the_file"] = {
                word: ", ".join(places[:8]) + (" and more" if len(places) > 8 else "")
                for word, places in named
            }
            notes.append(
                "still_in_the_file lists other forms or parts of the words. Black out those that "
                "mean the same, in one more edit of the first file with all the words together."
            )
        if self.words and without_text:
            notes.append(
                f"Page {_pages(without_text)} has no text, only a picture, where words can't be "
                "found: look at it with asset_view and give places there as black_out_area."
            )
        if self.unread_attachments:
            notes.append(f"Attached and not looked into: {', '.join(self.unread_attachments)}.")
        if self.only is not None:
            notes.append(
                "Only the named pages were changed: bookmarks, properties and other pages may "
                "still hold the words."
            )
        if self.areas and (left := self._not_searched()):
            notes.append(
                f"What stood in the given places may also be in the file's {', '.join(left)}, "
                "which were not changed for it. If so, black out those words too."
            )
        if notes:
            report["notes"] = notes
        return report

    def _not_searched(self) -> list[str]:
        """What else can hold the words of a place, which nobody told."""
        info = self.writer._info or {}
        root = self.writer.root_object
        there = {
            "title and properties": "/Metadata" in root
            or any(_text(info.get(key)) for key in ("/Title", "/Subject", "/Keywords", "/Author")),
            "bookmarks": any(True for _ in _bookmarks(self.writer)),
            "attached files": bool(_attachments(self.writer)),
        }
        return [name for name, is_there in there.items() if is_there]


def _pages(numbers) -> str:
    return ", ".join(map(str, sorted(numbers)))


def _field_of(annotation: DictionaryObject) -> DictionaryObject:
    """Where the value of a form field stands: at the box on the page or further up."""
    field = annotation
    for _ in range(_MOST_PARENTS):
        above = _get(field.get("/Parent"))
        if "/V" in field or not isinstance(above, DictionaryObject):
            break
        field = above
    return field


def _flags(annotation: DictionaryObject) -> int:
    """What kind of field it is; a field further up says it for all below."""
    field = annotation
    for _ in range(_MOST_PARENTS):
        if "/Ff" in field:
            return int(_get(field["/Ff"]))
        field = _get(field.get("/Parent"))
        if not isinstance(field, DictionaryObject):
            break
    return 0


def _silenced(part: DictionaryObject) -> bool:
    """Take away every text a part of the structure says itself or in its attributes."""
    found = False
    attributes = _get(part.get("/A"))
    for owner in [part, *(attributes if isinstance(attributes, ArrayObject) else [attributes])]:
        owner = _get(owner)
        if not isinstance(owner, DictionaryObject):
            continue
        for key in set(owner) - {"/ID", "/Lang"}:
            if key == "/AF" or isinstance(_get(owner[key]), (TextStringObject, ByteStringObject)):
                del owner[key]
                found = True
    return found


def _letters(chars: list[str], box, cut: list[Box]) -> Counter:
    """How often each letter is on a page, leaving out those with their middle in a place."""
    return Counter(
        char
        for index, char in enumerate(chars)
        if not char.isspace()
        and char not in JOINTS
        and (at := box(index)) is not None
        and not any(
            place.holds((at.left + at.right) / 2, (at.bottom + at.top) / 2) for place in cut
        )
    )


def _letters_in(page, boxes: list[Box]) -> bool:
    chars, box = page_characters(page)
    return _letters(chars, box, boxes) != _letters(chars, box, [])


def _any(box: Box, others: list[Box]) -> bool:
    return any(box.meets(other) for other in others)


def _is_gray(image) -> bool:
    small = image.resize((64, 64)).convert("RGB")
    red, green, blue = (band.tobytes() for band in small.split())
    return all(max(rgb) - min(rgb) < 12 for rgb in zip(red, green, blue, strict=True))


def _text(value) -> str:
    value = _get(value)
    if isinstance(value, TextStringObject):
        return str(value)
    if isinstance(value, bytes):
        return _decoded(value) or ""
    if isinstance(value, StreamObject):
        try:
            return _decoded(value.get_data()) or ""
        except Exception:  # noqa: BLE001 - packed in a way that no text is
            return ""
    if isinstance(value, list):
        return " ".join(map(_text, value))
    return ""


def _decoded(data: bytes) -> str | None:
    if data[:2] in (b"\xfe\xff", b"\xff\xfe"):
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _plain(stream) -> str | None:
    try:
        data = stream.get_data()
    except Exception:  # noqa: BLE001 - packed or locked in a way that can't be read here
        return None
    return None if b"\0" in data[:4096] and data[:2] not in (b"\xfe\xff", b"\xff\xfe") else _decoded(data)  # fmt: skip


def _strings(thing, depth: int = 0):
    """The texts of an annotation and of what belongs to it alone."""
    if depth > 6:
        return
    if isinstance(thing, (TextStringObject, bytes)):
        text = _text(thing)
        yield text
        yield unquote(text)
    elif isinstance(thing, DictionaryObject):
        for key, value in thing.items():
            if key in ("/Contents", "/T", "/RC", "/Subj", "/TU", "/URI", "/F", "/UF", "/NM"):
                yield from _strings(_get(value), depth + 1)
                if isinstance(_get(value), StreamObject):
                    yield _text(value)
            elif key == "/A":
                yield from _strings(_get(value), depth + 1)


def _page_contents(pages) -> set[int]:
    """The numbers of the objects that hold what the pages show, which is read as such."""
    found = set()
    for page in pages:
        contents = page.raw_get("/Contents") if "/Contents" in page else None
        parts = _get(contents)
        for part in [contents, *(parts if isinstance(parts, list) else ())]:
            found.add(getattr(part, "idnum", None))
        if isinstance(parts, ArrayObject):
            found |= {getattr(part, "idnum", None) for part in list.__iter__(parts)}
    return found


def _images(page):
    """The images and shadings of a page, also in its drawings, and where they stand on it."""
    for thing in page.get_objects((raw.FPDF_PAGEOBJ_IMAGE, raw.FPDF_PAGEOBJ_SHADING)):
        left, bottom, right, top = thing.get_bounds()
        corners = [(left, bottom), (right, bottom), (right, top), (left, top)]
        # PDFium gives the place in the drawing that holds it, which may stand in another one.
        holder = thing.container
        while holder is not None:
            matrix = holder.get_matrix()
            corners = [matrix.on_point(*corner) for corner in corners]
            holder = holder.container
        xs, ys = zip(*corners, strict=True)
        yield thing, Box(min(xs), min(ys), max(xs), max(ys))


def _print(stream: StreamObject) -> bytes:
    """What tells a stream from others, also in a copy of the file."""
    return hashlib.sha256(stream._data).digest()


def _image_print(thing) -> bytes:
    """The same of an image as PDFium gives it, also one that stands in a page's content."""
    return hashlib.sha256(bytes(thing.get_data())).digest()


def _emptied(stream: StreamObject) -> None:
    """What leads to the stream finds a drawing of nothing."""
    stream.clear()
    stream[NameObject("/Type")] = NameObject("/XObject")
    stream[NameObject("/Subtype")] = NameObject("/Form")
    stream[NameObject("/BBox")] = ArrayObject([NumberObject(0)] * 4)
    refill(stream, b"")


#: What in a content shows something named in its resources.
_DRAWS = {b"Do": "/XObject", b"scn": "/Pattern", b"SCN": "/Pattern", b"gs": "/ExtGState"}


def _drawn_on(pages, pdf) -> Iterator[StreamObject]:
    """The images, drawings, patterns and drawn letters that the pages really show. What they only
    could show, by their resources, is often the same list for the whole document."""
    pages = list(pages)
    todo = [(look, None, None) for page in pages for look in _looks(page)]
    return _drawn_in(todo + [(page, None, None) for page in pages], pdf)


def _drawn_in(todo: list[tuple], pdf) -> Iterator[StreamObject]:
    """The same from anything drawn on, each with the resources and the font around it."""
    done: set[tuple[int, ...]] = set()
    while todo:
        thing, resources, font = todo.pop()
        if isinstance(thing, StreamObject):
            yield thing
        if not isinstance(thing, (StreamObject, PageObject)) or thing.get("/Subtype") == "/Image":
            continue
        resources = _get(thing.get("/Resources")) or resources or {}
        if (around := (id(thing), id(resources), id(font))) in done:
            continue
        done.add(around)
        try:
            page = isinstance(thing, PageObject)
            content = thing.get_contents() if page else ContentStream(thing, pdf)
            todo += _shown(content.operations if content is not None else (), resources, font)
        except Exception:  # noqa: BLE001 - what can't be followed may show all that it could
            for kind in ("/XObject", "/Pattern", "/ExtGState"):
                for named in (_get(resources.get(kind)) or {}).values():
                    todo += _behind(kind, _get(named), resources, font)
            fonts = map(_get, (_get(resources.get("/Font")) or {}).values())
            for one in [font, *fonts]:
                todo += _letters_of(one, None, resources)


def _shown(operations, resources, font) -> list[tuple]:
    """What a content shows, with the resources and the font it is shown with."""
    found: dict[tuple, list[tuple]] = {}
    codes: dict[int, tuple[DictionaryObject, set[int]]] = {}
    saved = []
    for operands, operator in operations:
        if operator == b"q":
            saved.append(font)
        elif operator == b"Q" and saved:
            font = saved.pop()
        elif operator == b"Tf":
            font = _get((_get(resources.get("/Font")) or {}).get(operands[0]))
        elif operator in (b"Tj", b"TJ", b"'", b'"') and _is_drawn(font):
            pieces = operands[0] if operator == b"TJ" else [operands[-1]]
            for piece in map(_get, pieces):
                if isinstance(piece, (TextStringObject, bytes)):
                    text = getattr(piece, "original_bytes", piece)
                    codes.setdefault(id(font), (font, set()))[1].update(text)
        elif operator in _DRAWS and operands:
            kind, name = _DRAWS[operator], operands[-1]
            if not isinstance(name, NameObject):
                continue
            named = _get((_get(resources.get(kind)) or {}).get(name))
            if (key := (kind, name, id(font))) not in found:
                found[key] = _behind(kind, named, resources, font)
            if kind == "/ExtGState" and isinstance(named, DictionaryObject) and "/Font" in named:
                font = _get(_get(named["/Font"])[0])
    letters = [one for used, text in codes.values() for one in _letters_of(used, text, resources)]
    return [one for some in found.values() for one in some] + letters


def _behind(kind: str, named, resources, font) -> list[tuple]:
    if kind == "/ExtGState":
        mask = _get(named.get("/SMask")) if isinstance(named, DictionaryObject) else None
        named = _get(mask.get("/G")) if isinstance(mask, DictionaryObject) else None
    return [(named, resources, font)]


def _is_drawn(font) -> bool:
    return isinstance(font, DictionaryObject) and _get(font.get("/Subtype")) == "/Type3"


def _letters_of(font, codes: set[int] | None, resources) -> list[tuple]:
    """The drawings of a font's letters with these codes; without codes, or where it isn't certain
    which they are, of all its letters."""
    if not _is_drawn(font):
        return []
    drawings = _get(font.get("/CharProcs"))
    if not isinstance(drawings, DictionaryObject):
        return []
    drawings = [_get(drawing) for drawing in drawings.values()]
    if codes is not None:
        try:
            drawings = drawings_of(font, bytes(codes))
        except (Unsure, TypeError, ValueError):
            pass
    own = _get(font.get("/Resources")) or resources
    return [(drawing, own, None) for drawing in drawings]


def _looks(page):
    """How the page's notes and fields are drawn."""
    for note in _get(page.get("/Annots")) or []:
        looks = _get((_get((_get(note) or {}).get("/AP"))) or {})
        for look in map(_get, looks.values()):
            yield from [look] if isinstance(look, StreamObject) else map(_get, (look or {}).values())  # fmt: skip


def _drawings_on(page, done: set[int], properties: Callable[[DictionaryObject], object]):
    """The drawings a page shows, also inside each other and in its notes and fields, each once.
    ``properties`` gets the ones that marks in the content only name."""
    todo = [page, *_looks(page)]
    while todo:
        thing = todo.pop()
        if not isinstance(thing, DictionaryObject) or id(thing) in done:
            continue
        done.add(id(thing))
        if isinstance(thing, StreamObject):
            if thing.get("/Subtype") == "/Image" or thing.get("/PatternType") == 2:
                continue
            yield thing
        resources = _get(thing.get("/Resources")) or {}
        for mark in map(_get, (_get(resources.get("/Properties")) or {}).values()):
            if isinstance(mark, DictionaryObject):
                properties(mark)
        for kind in ("/XObject", "/Pattern"):
            todo += map(_get, (_get(resources.get(kind)) or {}).values())


def _with_marks(stream: StreamObject, pdf) -> ContentStream | None:
    """A page's or a drawing's content to go through, or None when no mark in it can hold text."""
    data = stream.get_data()
    if not _TELLING_MARK.search(data):
        return None
    if isinstance(stream, ContentStream):
        return stream
    content = DecodedStreamObject()
    content.set_data(data)
    return ContentStream(content, pdf)


def _marks_in(operations) -> list[DictionaryObject]:
    return [
        operands[-1]
        for operands, operator in operations
        if operator in (b"BDC", b"DP") and operands and isinstance(operands[-1], DictionaryObject)
    ]


def _is_text(stream: StreamObject) -> bool:
    """Not a picture, a font, the content of a page or packed objects."""
    if stream.get("/Type") in ("/Metadata", "/EmbeddedFile"):
        return True
    packed = {"/Subtype", "/PatternType", "/FunctionType", "/ShadingType", "/Length1", "/N"}
    return stream.get("/Type") is None and not packed & set(stream)


def _drawings(writer: PdfWriter) -> list[tuple[StreamObject, str]]:
    """Every drawing in the file, on a page or not, with the text in it."""
    found = [
        thing
        for thing in writer._objects
        if isinstance(thing, StreamObject)
        and (thing.get("/Subtype") == "/Form" or thing.get("/PatternType") == 1)
    ]
    if not found:
        return []
    shown = PdfWriter()
    for drawing in found:
        page = shown.add_blank_page(612, 792)
        content = DecodedStreamObject()
        content.set_data(drawing.get_data())
        page[NameObject("/Contents")] = shown._add_object(content)
        if (resources := _get(drawing.get("/Resources"))) is not None:
            page[NameObject("/Resources")] = resources.clone(shown)
    with closing(pdfium.PdfDocument(saved(shown))) as pdf:
        return [
            (drawing, "".join(page_characters(page)[0]))
            for drawing, page in zip(found, pdf, strict=True)
        ]


def _every_text(reader: PdfReader):
    """Every text and every readable stream of the finished file."""
    content = _page_contents(reader.pages)
    for number, thing in _objects(reader):
        if number not in content:
            yield from _texts_in(thing, 0)


def _objects(reader: PdfReader):
    """Everything that stands in the finished file, with its number."""
    for number in range(1, len(reader.xref_objStm) + sum(map(len, reader.xref.values())) + 2):
        try:
            thing = reader.get_object(number)
        except Exception:  # A free number; nothing in the file leads to it.
            continue
        yield number, thing


def _texts_in(thing, depth: int):
    if depth > 100:
        return
    if isinstance(thing, (TextStringObject, bytes)):
        yield _text(thing)
    elif isinstance(thing, DictionaryObject):
        if isinstance(thing, StreamObject) and _is_text(thing):
            yield _text(thing)
        for key in thing.keys():
            yield from _texts_in(thing.raw_get(key), depth + 1)
    elif isinstance(thing, ArrayObject):
        for index in range(len(thing)):
            yield from _texts_in(list.__getitem__(thing, index), depth + 1)


def _bookmarks(writer: PdfWriter):
    todo = [_get((_get(writer.root_object.get("/Outlines")) or {}).get("/First"))]
    seen: set[int] = set()
    while todo:
        item = todo.pop()
        if not isinstance(item, DictionaryObject) or id(item) in seen:
            continue
        seen.add(id(item))
        yield item
        todo += [_get(item.get("/First")), _get(item.get("/Next"))]


def _attachments(writer: PdfWriter) -> dict[str, StreamObject]:
    found = {}
    for thing in writer._objects:
        if isinstance(thing, DictionaryObject) and "/EF" in thing:
            files = _get(thing["/EF"])
            stream = _get(files.get("/UF") or files.get("/F"))
            if isinstance(stream, StreamObject):
                found[_text(thing.get("/UF") or thing.get("/F")) or "file"] = stream
    return found


def _sort_names(writer: PdfWriter) -> None:
    """Names are looked up in their order, which a blacked-out one no longer keeps."""
    trees = _get(writer.root_object.get("/Names"))
    for key, tree in (trees or {}).items():
        pairs: list = []
        todo, seen = [_get(tree)], set()
        while todo:
            node = todo.pop()
            if not isinstance(node, DictionaryObject) or id(node) in seen:
                continue
            seen.add(id(node))
            names = _get(node.get("/Names")) or []
            pairs += [
                (names[n], list.__getitem__(names, n + 1)) for n in range(0, len(names) - 1, 2)
            ]
            todo += [_get(kid) for kid in _get(node.get("/Kids")) or []]
        if any("\N{FULL BLOCK}" in _text(name) for name, _ in pairs):
            pairs.sort(key=lambda pair: getattr(pair[0], "original_bytes", None) or _text(pair[0]).encode("utf-16"))  # fmt: skip
            flat = ArrayObject()
            for name, value in pairs:
                flat += [name, value]
            trees[NameObject(key)] = DictionaryObject({NameObject("/Names"): flat})
