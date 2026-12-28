"""How text looks, asked for in the same words in Word and PowerPoint as in Excel cells."""

from __future__ import annotations

import re

SWITCHES = ("bold", "italic", "underline")
ALIGNMENTS = ("left", "center", "right")
FIELDS = {*SWITCHES, "font_size", "font_color", "align"}
GUIDE = (
    "format: {bold, italic, underline: true/false, font_size: points, font_color: '#RRGGBB', "
    "align: left/center/right}, any of them; the rest keeps its look."
)
_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")


def parse(value: object, *, aligned: bool = True) -> dict:
    """The checked format. Alignment belongs to a paragraph, so words inside one can't have it."""
    allowed = FIELDS if aligned else FIELDS - {"align"}
    if not isinstance(value, dict) or not value:
        raise ValueError(f"format must be an object with any of {', '.join(sorted(allowed))}")
    if "align" in value and not aligned:
        raise ValueError("align belongs in the format of the whole paragraph, not of a run")
    if unknown := sorted(map(str, value.keys() - allowed)):
        raise ValueError(
            f"Unsupported format fields: {', '.join(unknown)}. Allowed: {', '.join(sorted(allowed))}"
        )
    for name in SWITCHES:
        if name in value and not isinstance(value[name], bool):
            raise ValueError(f"{name} must be true or false")
    size = value.get("font_size", 6)
    if type(size) not in (int, float) or not 6 <= size <= 200:
        raise ValueError("font_size must be from 6 to 200 points")
    color = value.get("font_color", "#000000")
    if not isinstance(color, str) or not _COLOR.fullmatch(color):
        raise ValueError("font_color must be a #RRGGBB color")
    if value.get("align", "left") not in ALIGNMENTS:
        raise ValueError("align must be left, center or right")
    return value
