"""Links and bookmarks in a PDF that was joined from several.

PDFium takes pages over one by one. A link to a page that comes later, as in every table of
contents, then leads nowhere, and bookmarks stay behind. ``read`` notes in the source what leads
where, ``connect`` puts it into the result.
"""

from __future__ import annotations

import ctypes
from contextlib import closing
from pathlib import Path

_MOST_BOOKMARKS = 20_000
_MOST_DEPTH = 30


def _place(dest, numbers: dict[int, int]) -> dict | None:
    """Where in the result ``dest`` leads; None for a page that wasn't taken."""
    import pypdfium2.raw as raw

    page = numbers.get(dest.get_index())
    if page is None:
        return None
    mode, position = dest.get_view()
    if mode == raw.PDFDEST_VIEW_XYZ:
        given = [ctypes.c_int() for _ in range(3)]
        values = [ctypes.c_float() for _ in range(3)]
        raw.FPDFDest_GetLocationInPage(dest, *given, *values)
        # What the file leaves open stays open: a zero in its place would lead to the page's foot.
        position = [v.value if g.value else None for g, v in zip(given, values, strict=True)]
    return {"page": page, "mode": mode, "position": position}


def _links(pdf, page, numbers: dict[int, int]):
    """The page's links to pages of the same file, by their place among its annotations."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    for number in range(raw.FPDFPage_GetAnnotCount(page)):
        annotation = raw.FPDFPage_GetAnnot(page, number)
        if not annotation:
            continue
        try:
            link = raw.FPDFAnnot_GetLink(annotation)
            dest = raw.FPDFLink_GetDest(pdf, link) if link else None
            if dest:
                dest = pdfium.PdfDest(dest, pdf)
                if dest.get_index() is not None:
                    yield {"annotation": number, "to": _place(dest, numbers)}
        finally:
            raw.FPDFPage_CloseAnnot(annotation)


def _bookmarks(pdf, numbers: dict[int, int]) -> tuple[list[dict], int]:
    """The bookmarks as a tree, and how many lead to nothing that was taken."""
    top: list[dict] = []
    branch = [top]
    for count, mark in enumerate(pdf.get_toc(max_depth=_MOST_DEPTH)):
        if count == _MOST_BOOKMARKS:
            break
        dest = mark.get_dest()
        entry = {
            "title": mark.get_title(),
            "to": _place(dest, numbers) if dest else None,
            "open": mark.get_count() > 0,
            "below": [],
        }
        del branch[mark.level + 1 :]
        branch[-1].append(entry)
        branch.append(entry["below"])
    return _only_leading(top)


def _only_leading(entries: list[dict]) -> tuple[list[dict], int]:
    kept, lost = [], 0
    for entry in entries:
        entry["below"], below = _only_leading(entry["below"])
        lost += below
        if entry["to"] is None and entry["below"]:
            # A heading stays above what is left of its part.
            entry["to"] = entry["below"][0]["to"]
        if entry["to"] is None:
            lost += 1
        else:
            kept.append(entry)
    return kept, lost


def read(pdf, chosen: list[int], first: int) -> dict:
    """What leads where among the pages ``chosen`` once they start at page ``first`` (from 0)."""
    numbers: dict[int, int] = {}
    for number, page in enumerate(chosen, first):
        numbers.setdefault(page, number)
    links = {}
    for number in numbers:
        with closing(pdf[number]) as page:
            links[number] = list(_links(pdf, page, numbers))
    bookmarks, lost = _bookmarks(pdf, numbers)
    return {
        "links": [
            link | {"page": number}
            for number, page in enumerate(chosen, first)
            for link in links[page]
        ],
        "bookmarks": bookmarks,
        "bookmarks_lost": lost,
    }


def _fit(place: dict):
    from pypdf.generic import Fit

    # In the order of PDFium's PDFDEST_VIEW constants.
    names = ("/Fit", "/XYZ", "/Fit", "/FitH", "/FitV", "/FitR", "/FitB", "/FitBH", "/FitBV")
    return Fit(names[place["mode"]], tuple(place["position"]))


def connect(
    joined: Path, links: list[dict], bookmarks: list[dict], layers: list[dict], output: Path
) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, NameObject

    from .pdf_change.pages import changed_pages, saved
    from .pdf_change.settle import join_layers

    writer = PdfWriter(clone_from=str(joined))
    pages = list(writer.pages)
    gone: dict[int, set[int]] = {}
    for link in links:
        annotation = pages[link["page"]]["/Annots"][link["annotation"]].get_object()
        if annotation.get("/Subtype") != "/Link":
            raise ValueError("The links of the new file are not where they were.")
        if link["to"] is None:
            gone.setdefault(link["page"], set()).add(link["annotation"])
            continue
        annotation.pop("/A", None)
        fit = _fit(link["to"])
        annotation[NameObject("/Dest")] = ArrayObject(
            [pages[link["to"]["page"]].indirect_reference, fit.fit_type, *fit.fit_args]
        )
    for number, places in gone.items():
        kept = list.__iter__(pages[number]["/Annots"])
        pages[number][NameObject("/Annots")] = ArrayObject(
            annotation for place, annotation in enumerate(kept) if place not in places
        )
    todo = [(None, bookmarks)]
    while todo:
        above, entries = todo.pop()
        for entry in entries:
            item = writer.add_outline_item(
                entry["title"],
                entry["to"]["page"],
                parent=above,
                fit=_fit(entry["to"]),
                is_open=entry["open"],
            )
            if entry["below"]:
                todo.append((item, entry["below"]))
    data = saved(writer)
    # Before the layers, which hide what the joined file still shows.
    if changed_pages(joined.read_bytes(), data):
        raise ValueError("A page of the new file would look different.")
    if layers:
        join_layers(writer, layers)
        data = saved(writer)
    output.write_bytes(data)
