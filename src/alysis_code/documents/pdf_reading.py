"""What a person sees on a PDF page, for every place the engine reads or draws one.

PDFium keeps the answers typed into a form, and notes added to a page, apart from the page's own
text, and draws form answers only once the document's form is loaded. Without both, a filled-in
form reads and looks like a blank one. No script in a document is run.
"""

from __future__ import annotations

import ctypes
from collections.abc import Iterator

from .right_to_left import has_right_to_left, page_lines

# PDFium's stand-in for a hyphen that ends a line, where it also leaves out the line break.
_LINE_END_HYPHEN = "\ufffe"
MAX_ANNOTATIONS = 5_000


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
            "This PDF is protected with a password, so it can't be read. A copy saved without "
            "the password can be read."
        )
    return "This PDF looks damaged or incomplete, so it can't be read. No OCR was performed."


def page_text(page) -> str:
    """The text printed on the page; empty for a scan."""
    textpage = page.get_textpage()
    try:
        text = textpage.get_text_range()
        if has_right_to_left(text):
            text = page_lines(textpage, text, page.get_bbox(), page.get_rotation())
    finally:
        textpage.close()
    return text.replace("\r\n", "\n").replace(_LINE_END_HYPHEN, "-\n").strip()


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
