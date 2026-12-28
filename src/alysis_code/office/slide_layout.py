"""Choose the editable font size for PowerPoint's built-in title and body layouts."""

from __future__ import annotations

import html
from functools import lru_cache

# The preset writes 120% line spacing in Arial. Include the font's line gap
# and a small width allowance for substitution by different Office readers.
LINE_HEIGHT = 1.42
WIDTH_ALLOWANCE = 0.98


@lru_cache(maxsize=2)
def _font(bold: bool) -> tuple[str, frozenset[int]]:
    from reportlab.pdfbase import pdfmetrics

    from ..documents.__main__ import _font_setup

    font = _font_setup()[int(bold)]
    return font, frozenset(pdfmetrics.getFont(font).face.charToGlyph)


def preset_font_size(
    paragraphs, width: float, height: float, maximum: int, minimum: int, *, bold: bool
) -> int:
    """Fit a standard slide text box using bundled font metrics and actual paragraph breaks.

    Width and height are the usable space in points. Explicitly positioned text retains
    its requested typography. This selects a default and cannot certify a rendering.
    """
    lines = ["".join(text for text, *_ in runs) for runs in paragraphs]

    def too_dense():
        return ValueError(
            f"The default slide layout cannot fit this text at {minimum} pt. "
            "Shorten it, split it across slides, or use positioned text and table elements."
        )

    if len(lines) * minimum * LINE_HEIGHT > height:
        raise too_dense()
    # In an installation without the optional PDF typography or a locally available
    # glyph, PowerPoint may still have the reader's own fonts. Keep all its native text.
    explicit_lines_limit = int(height / (max(1, len(lines)) * LINE_HEIGHT))
    fallback = max(minimum, min(maximum, explicit_lines_limit))
    try:
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.platypus import Paragraph

        from ..documents.__main__ import _fallback_fonts, _font_runs, _paragraph_style

        font, coverage = _font(bold)
        alternatives = _fallback_fonts("".join(lines), coverage)
        markup = []
        for line in lines:
            bits = []
            for substitute, text in _font_runs(line.expandtabs(4), coverage, alternatives):
                escaped = html.escape(text)
                bits.append(
                    f'<font name="{substitute}">{escaped}</font>' if substitute else escaped
                )
            markup.append("".join(bits))
    except (ImportError, OSError, ValueError):
        return fallback

    def fits(size: int) -> bool:
        leading = size * LINE_HEIGHT
        style = ParagraphStyle("Slide text", fontName=font, fontSize=size, leading=leading)
        used = 0.0
        for text, line in zip(markup, lines, strict=True):
            paragraph = Paragraph(text, _paragraph_style(style, line))
            _, measured_height = paragraph.wrap(width * WIDTH_ALLOWANCE, height)
            used += max(leading, measured_height)
            if used > height:
                return False
        return True

    if fits(maximum):
        return maximum
    if not fits(minimum):
        raise too_dense()
    low, high = minimum, maximum - 1
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return low
