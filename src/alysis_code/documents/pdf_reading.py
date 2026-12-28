"""What a person sees on a PDF page, for every place the engine reads or draws one.

PDFium keeps the answers typed into a form, and notes added to a page, apart from the page's own
text, and draws form answers only once the document's form is loaded. Without both, a filled-in
form reads and looks like a blank one. No script in a document is run.
"""

from __future__ import annotations

import ctypes
import math
import tempfile
from collections.abc import Iterator
from contextlib import closing
from itertools import islice
from pathlib import Path

from .right_to_left import LINE_END_HYPHEN, page_lines

MAX_ANNOTATIONS = 5_000
MAX_PAGE_OBJECTS = 2_000
# A page that is a picture with a line of text on it, such as the stamp a scanning app leaves.
_FEW_CHARACTERS = 200
_MOST_OF_A_PAGE = 0.5
# The longer side of a page drawn to be looked at, in pixels, and the most a small page is enlarged.
VIEW_SIDE = 1600
_LARGEST_SCALE = 4.0


def open_pdf(source):
    """The document (a path or bytes) with its form loaded. Hold PDFIUM_LOCK in-process."""
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(source)
    try:
        pdf.init_forms()  # before any page is loaded, as PDFium requires
    except BaseException:
        pdf.close()
        raise
    return pdf


def open_failure(error) -> str:
    """What to say about a PDF that PDFium could not open or read."""
    import pypdfium2.raw as raw

    if getattr(error, "err_code", None) in (raw.FPDF_ERR_PASSWORD, raw.FPDF_ERR_SECURITY):
        return (
            "This PDF is protected with a password, so it can't be read. A copy without it can be: "
            "when the person gives the password, document_operation saves one (action edit, "
            "remove_password)."
        )
    return "This PDF looks damaged or incomplete, so it can't be read. No OCR was performed."


def page_text(page) -> str:
    """The text printed on the page; empty for a scan."""
    textpage = page.get_textpage()
    try:
        text = textpage.get_text_range()
        text = page_lines(textpage, text, page.get_bbox(), page.get_rotation())
    finally:
        textpage.close()
    return text.replace("\r\n", "\n").replace(LINE_END_HYPHEN, "-\n").strip()


def needs_a_look(page, text: str) -> bool:
    """Whether the page says more than its text: it is empty of text, or mostly a picture."""
    if not text.strip():
        return True
    return len("".join(text.split())) < _FEW_CHARACTERS and _picture_share(page) >= _MOST_OF_A_PAGE


def _picture_share(page) -> float:
    """How much of the page its largest picture covers, from 0 to 1."""
    import pypdfium2.raw as raw

    left, bottom, right, top = page.get_bbox()
    area = (right - left) * (top - bottom)
    if area <= 0:
        return 0.0
    largest = 0.0
    pictures = page.get_objects(filter=(raw.FPDF_PAGEOBJ_IMAGE,), max_depth=4)
    for picture in islice(pictures, MAX_PAGE_OBJECTS):
        x0, y0, x1, y1 = picture.get_bounds()
        width = min(x1, right) - max(x0, left)
        height = min(y1, top) - max(y0, bottom)
        if width > 0 and height > 0:
            largest = max(largest, width * height)
    return largest / area


def draw_page(source: bytes, number: int, crop: list[int] | None = None, **execution):
    """Page ``number`` as a picture to look at, and the size of the whole page in pixels.

    ``crop`` is [left, top, right, bottom] in those pixels; the part is drawn larger, so that
    its small print can be read.
    """
    import pypdfium2 as pdfium
    from PIL import Image

    from . import PDFIUM_LOCK
    from .pdf_program import draw

    try:
        with PDFIUM_LOCK, open_pdf(source) as pdf:
            if not 1 <= number <= len(pdf):
                raise ValueError(f"This PDF has {len(pdf)} pages, so there is no page {number}.")
            with closing(pdf[number - 1]) as page:
                width, height = page.get_size()
                if width < 1 or height < 1:
                    raise ValueError("The PDF has a page without a visible area.")
                scale = min(_LARGEST_SCALE, VIEW_SIDE / max(width, height))
                size = [math.ceil(width * scale), math.ceil(height * scale)]
                margins = (0, 0, 0, 0)
                if crop is not None:
                    left, top, right, bottom = crop
                    if not (0 <= left < right <= size[0] and 0 <= top < bottom <= size[1]):
                        raise ValueError(
                            f"crop must lie within the drawn page, {size[0]} x {size[1]} pixels."
                        )
                    margins = (
                        left / scale,
                        max(0, height - bottom / scale),
                        max(0, width - right / scale),
                        top / scale,
                    )
                    enlarged = VIEW_SIDE / max(right - left, bottom - top)
                    scale *= max(1.0, min(_LARGEST_SCALE, enlarged))
    except pdfium.PdfiumError as exc:
        raise ValueError(open_failure(exc)) from exc
    with tempfile.TemporaryDirectory(prefix="alysis-page-") as folder:
        output = Path(folder) / "page.png"
        page = {"page": number, "scale": scale, "crop": margins, "output": str(output), "pack": 1}
        draw(source, [page], **execution)
        with Image.open(output) as image:
            return image.convert("RGB"), size


def page_additions(pdf, page) -> str:
    """What was added to the page: its form fields with their answers and the notes on it."""
    return "\n".join(_annotations(pdf, page))


def _annotations(pdf, page) -> Iterator[str]:
    import pypdfium2.raw as raw

    seen: set[str] = set()
    for index in range(min(raw.FPDFPage_GetAnnotCount(page), MAX_ANNOTATIONS)):
        annotation = raw.FPDFPage_GetAnnot(page, index)
        if not annotation:
            continue
        try:
            kind = raw.FPDFAnnot_GetSubtype(annotation)
            if kind == raw.FPDF_ANNOT_WIDGET:
                line = _field(raw, pdf.formenv, annotation) if pdf.formenv else None
            elif kind == raw.FPDF_ANNOT_LINK or kind == raw.FPDF_ANNOT_POPUP:
                line = None  # a popup repeats the note it belongs to
            else:
                contents = _string(raw.FPDFAnnot_GetStringValue, annotation, b"Contents")
                line = f"[Note on the page] {contents}" if contents else None
        finally:
            raw.FPDFPage_CloseAnnot(annotation)
        # One field can be drawn in several places of a page.
        if line and line not in seen:
            seen.add(line)
            yield line


def _field(raw, form, annotation) -> str | None:
    kind = raw.FPDFAnnot_GetFormFieldType(form, annotation)
    if kind in (raw.FPDF_FORMFIELD_UNKNOWN, raw.FPDF_FORMFIELD_PUSHBUTTON):
        return None
    # The label written for people, else the field's own name.
    name = _string(raw.FPDFAnnot_GetFormFieldAlternateName, form, annotation) or _string(
        raw.FPDFAnnot_GetFormFieldName, form, annotation
    )
    if kind == raw.FPDF_FORMFIELD_CHECKBOX:
        value = "[checked]" if raw.FPDFAnnot_IsChecked(form, annotation) else "[not checked]"
    elif kind == raw.FPDF_FORMFIELD_SIGNATURE:
        value = "[signature field]"
    else:
        value = _string(raw.FPDFAnnot_GetFormFieldValue, form, annotation)
        if not value or (kind == raw.FPDF_FORMFIELD_RADIOBUTTON and value == "Off"):
            value = "[empty]"
    return f"[Form field] {name}: {value}"


def _string(read, *arguments) -> str:
    """A string PDFium writes as UTF-16 into a buffer whose byte size it reports first."""
    size = read(*arguments, None, 0)
    if size <= 2:
        return ""
    buffer = (ctypes.c_ushort * (size // 2))()
    read(*arguments, buffer, size)
    text = bytes(buffer).decode("utf-16-le", errors="replace").rstrip("\x00")
    return " ".join(text.split())
