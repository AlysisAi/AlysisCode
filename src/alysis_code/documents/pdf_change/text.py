"""The letters of a page and their places, as PDFium reads them."""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable

import pypdfium2.raw as raw

from .pages import Box


def page_characters(page) -> tuple[list[str], Callable[[int], Box | None]]:
    """What the page's text holds, letter by letter, and where each letter stands."""
    textpage = page.get_textpage()
    count = max(0, raw.FPDFText_CountChars(textpage))
    codes = (raw.FPDFText_GetUnicode(textpage, n) for n in range(count))
    chars = [chr(code) if 0 < code <= sys.maxunicode else "\ufffd" for code in codes]

    def box(index: int) -> Box | None:
        if raw.FPDFText_IsGenerated(textpage, index) == 1:
            return None
        rect = raw.FS_RECTF()
        if not raw.FPDFText_GetLooseCharBox(textpage, index, ctypes.byref(rect)):
            return None
        return Box(
            min(rect.left, rect.right),
            min(rect.bottom, rect.top),
            max(rect.left, rect.right),
            max(rect.bottom, rect.top),
        )

    return chars, box
