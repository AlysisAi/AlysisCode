"""Whether a place chosen by eye ends inside printed words."""

from __future__ import annotations

from PIL import Image

from .pages import Box

_SCALE = 3
_ASIDE = 12 * _SCALE  # What is looked at on both sides of an edge.
_ONE_LINE = 30 * _SCALE


def cuts_through_words(page, box: Box) -> bool:
    """Whether an edge of ``box`` runs through letters, or between two letters of one word.

    Then a neighbor is partly covered, or a part of what had to go can still be read.
    """
    left, bottom, right, top = page.get_bbox()
    turned = page.get_rotation() % 180 == 90
    page.set_rotation(0)
    image = page.render(scale=_SCALE, draw_annots=False).to_pil().convert("L")
    place = [
        round(value * _SCALE)
        for value in (box.left - left, top - box.top, box.right - left, top - box.bottom)
    ]
    # Twice: for the left and right edge, then with the page laid on its side for the others.
    for along_the_lines in (not turned, turned):
        x0, y0, x1, y1 = place
        inset = round(0.15 * (y1 - y0))
        for edge in (x0, x1):
            part = image.crop((edge - _ASIDE, y0 + inset, edge + _ASIDE, y1 - inset))
            if _runs_through(part, y1 - y0 if along_the_lines else 0):
                return True
        image = image.transpose(Image.Transpose.TRANSPOSE)
        place = [y0, x0, y1, x1]
    return False


def _runs_through(part: Image.Image, line_height: int) -> bool:
    """Whether the middle of a strip lies in print; with a height also within a word."""
    width, height = part.size
    data = part.tobytes()
    shades = part.histogram()
    paper = shades.index(max(shades))
    rows = [
        [abs(shade - paper) > 60 for shade in data[start : start + width]]
        for start in range(0, width * height, width)
    ]
    rows = [row for row in rows if sum(row) < 0.95 * width]  # Without rules and table lines.
    middle = width // 2
    # Above and below, a single letter of a close line may reach in, such as a g.
    if sum(row[middle - 1] and row[middle] for row in rows) > (1 if line_height else 0.1 * height):
        return True
    if not 0 < line_height < _ONE_LINE:
        return False
    inked = [sum(row[column] for row in rows) > 1 for column in range(width)]
    if not any(inked[:middle]) or not any(inked[middle:]):
        return False
    gap = inked[:middle][::-1].index(True) + inked[middle:].index(True)
    # A space between words is about a quarter of the letters' size, between letters far less.
    return gap < 0.1 * min(line_height, 18 * _SCALE)
