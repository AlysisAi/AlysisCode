"""Whether the lines and areas of a page could tell what stood in a blacked-out place.

A box over a drawing hides it only from sight: the drawing stays in the file. That does no harm
where it says nothing about the place: an area whose edges all lie outside it, as a background, a
rule that can be seen on both sides of the box, or the line under a word. Everything else, above
all letters drawn as shapes, has to go. How dark or full the place looks is never asked.
"""

from __future__ import annotations

from collections.abc import Iterable

from .pages import Box

Point = tuple[float, float]
#: A straight piece of an outline has two points, a curved one four.
Piece = tuple[Point, ...]

# A line is thin beside the letters, whose height is the box's own or at most this.
_LETTERS = 20.0
_THIN = 0.12
# Two lines may stand close together under a word; more of them could draw letters or bars.
_CLOSE = 10.0
# How far a letter that is a drawing may stand out of the box it is gone from, as letters do.
_STANDS_OUT = 10.0
# Numbers this close mean the same place; an area without any height is still drawn.
_SAME = 0.02


def rectangle(box: Box) -> list[Piece]:
    corners = [(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])]
    return list(zip(corners, [*corners[1:], corners[0]], strict=True))


class Outline:
    """The path a page's content is just drawing, in the page's own places."""

    def __init__(self) -> None:
        self.parts: list[list[Piece]] = []
        self.start = self.at = (0.0, 0.0)

    def draw(self, operator: bytes, points: list[Point]) -> None:
        if operator == b"re":
            self.parts.append(list(zip(points, [*points[1:], points[0]], strict=True)))
            self.start = self.at = points[0]
            return
        if operator == b"m" or not self.parts:
            self.parts.append([])
            self.start = self.at = points[0] if points else self.at
        if operator == b"h":
            points = [self.start]
        elif operator == b"v":
            points = [self.at, *points]
        elif operator == b"y":
            points = [*points, points[-1]]
        if operator != b"m":
            self.parts[-1].append((self.at, *points))
            self.at = points[-1]

    def closed(self) -> list[list[Piece]]:
        return [[*part, (part[-1][-1], part[0][0])] for part in self.parts if part]


class Places:
    """The boxes of a page, and whether a drawing in one of them could say what stood there."""

    def __init__(self, boxes: Iterable[Box]) -> None:
        self.telling = False
        self._places = []
        for box in boxes:
            # What only reaches a little into the box belongs to its neighbor.
            inset = min(1.0, (box.top - box.bottom) / 6, (box.right - box.left) / 6)
            self._places.append((box, _grown(box, -inset), set()))

    def paint(
        self,
        parts: list[list[Piece]],
        *,
        width: float | None,
        plain: bool,
        dashed: bool,
        clips: Iterable[Piece],
    ) -> None:
        """An area, or with a ``width`` a line, as it is painted inside of ``clips``."""
        if self.telling:
            return
        reach = max((width or 0.0) / 2, _SAME / 2)
        for part in filter(None, parts):
            around = _around(part, reach)
            for box, inner, lines in self._places:
                if around.meets(inner) and not (
                    plain
                    and (
                        _is_bar(part)
                        and self._is_rule(around, box, lines, dashed=dashed, clips=clips)
                        or not _runs_through(clips, inner)
                        and not _runs_through(part, _grown(inner, reach))
                    )
                ):
                    self.telling = True
                    return

    def picture(self, corners: list[Point]) -> None:
        """A picture on the page itself. Those are found where the page is read as a whole."""

    def letter(self, corners: list[Point], *, gone: bool, picture: bool) -> tuple[bool, bool]:
        """A letter that is a drawing of its own and stays, or stood in a box and is gone. Returns
        whether it is too large for a letter: then it may hold a whole scan, as a picture does.
        Also returns whether it is no more than a letter of a heading, by all that can be told.

        The letters of a heading are as large. One that is gone and lay in its box took nothing
        else of the page with it, so the page can stay as it is."""
        around = _around([tuple(corners)], 0.0)
        large = max(around.right - around.left, around.top - around.bottom) > _LETTERS
        covered = gone or any(around.meets(inner) for _, inner, _ in self._places)
        by = _SAME if picture else _STANDS_OUT
        inside = gone and any(_within(around, _grown(box, by)) for box, _, _ in self._places)
        if covered and not inside and (large or not gone):
            self.telling = True
        return covered and large, inside and not picture

    @staticmethod
    def _is_rule(bar: Box, box: Box, lines: set[float], *, dashed: bool, clips) -> bool:
        wider = _grown(box, 1.0)
        if (
            not dashed
            and not _runs_through(clips, wider)
            and (
                (bar.left < wider.left and bar.right > wider.right)
                or (bar.bottom < wider.bottom and bar.top > wider.top)
            )
        ):
            return True  # What the box hides of it can be seen on both sides.
        height = bar.top - bar.bottom
        if (
            height >= _THIN * min(box.top - box.bottom, _LETTERS)
            or bar.right - bar.left < 2 * height
        ):
            return False
        lines.add(round((bar.bottom + bar.top) / 2, 1))
        heights = sorted(lines)
        return all(high - low >= _CLOSE for low, high in zip(heights, heights[2:], strict=False))


class Extent(Places):
    """How far a letter that is a drawing of its own reaches, whatever it draws."""

    def __init__(self) -> None:
        super().__init__(())
        self.box: Box | None = None
        self.holds_picture = False

    def paint(self, parts: list[list[Piece]], *, width: float | None, **_: object) -> None:
        reach = max((width or 0.0) / 2, _SAME / 2)
        for part in filter(None, parts):
            self.add(_around(part, reach))

    def picture(self, corners: list[Point]) -> None:
        self.holds_picture = True
        self.add(_around([tuple(corners)], 0.0))

    def add(self, box: Box) -> None:
        old = self.box or box
        self.box = Box(
            min(old.left, box.left),
            min(old.bottom, box.bottom),
            max(old.right, box.right),
            max(old.top, box.top),
        )


def _within(inner: Box, outer: Box) -> bool:
    return (
        outer.left <= inner.left
        and inner.right <= outer.right
        and outer.bottom <= inner.bottom
        and inner.top <= outer.top
    )


def _grown(box: Box, by: float) -> Box:
    return Box(box.left - by, box.bottom - by, box.right + by, box.top + by)


def _around(part: list[Piece], reach: float) -> Box:
    xs = [x for piece in part for x, _ in piece]
    ys = [y for piece in part for _, y in piece]
    left, right, bottom, top = min(xs), max(xs), min(ys), max(ys)
    # A straight line is as wide as its pen on its two sides only, not at its ends.
    beside = 0.0 if len(part) == 1 and bottom == top and left != right else reach
    above = 0.0 if len(part) == 1 and left == right and bottom != top else reach
    return Box(left - beside, bottom - above, right + beside, top + above)


def _is_bar(part: list[Piece]) -> bool:
    """A single line or a rectangle, both along the page's edges."""
    around = _around(part, 0.0)
    return all(
        len(piece) == 2
        and min(abs(piece[0][0] - piece[1][0]), abs(piece[0][1] - piece[1][1])) < _SAME
        and all(
            min(x - around.left, around.right - x) < _SAME
            and min(y - around.bottom, around.top - y) < _SAME
            for x, y in piece
        )
        for piece in part
    )


def _runs_through(pieces: Iterable[Piece], place: Box) -> bool:
    return any(_crosses(piece, place) for piece in pieces)


def _halves(curve: Piece) -> tuple[Piece, Piece]:
    first, last = [curve[0]], [curve[-1]]
    while len(curve) > 1:
        curve = tuple(
            ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2) for a, b in zip(curve, curve[1:], strict=False)
        )
        first.append(curve[0])
        last.append(curve[-1])
    return tuple(first), tuple(reversed(last))


def _crosses(piece: Piece, place: Box, halvings: int = 5) -> bool:
    xs, ys = [x for x, _ in piece], [y for _, y in piece]
    if (
        max(xs) <= place.left
        or min(xs) >= place.right
        or max(ys) <= place.bottom
        or min(ys) >= place.top
    ):
        return False
    if len(piece) > 2:
        # A curve lies within its points, so the shorter it is, the better its place is known.
        return not halvings or any(_crosses(half, place, halvings - 1) for half in _halves(piece))
    (x0, y0), (x1, y1) = piece
    # The part of the line within the place's sides, then within its foot and head.
    start, end = 0.0, 1.0
    for at, along, low, high in (
        (x0, x1 - x0, place.left, place.right),
        (y0, y1 - y0, place.bottom, place.top),
    ):
        if along:
            first, last = sorted(((low - at) / along, (high - at) / along))
            start, end = max(start, first), min(end, last)
    return start < end or (x0, y0) == (x1, y1)
