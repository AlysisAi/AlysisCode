"""The colours and fonts an Office file's theme stands for, so that looks can be compared as shown."""

from __future__ import annotations

import colorsys
from dataclasses import dataclass, field

from lxml import etree

_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
#: The order in which Excel counts the colours of a theme.
EXCEL_ORDER = (
    *("lt1", "dk1", "lt2", "dk2"),
    *(f"accent{number}" for number in range(1, 7)),
    *("hlink", "folHlink"),
)


@dataclass(frozen=True)
class Theme:
    #: Such as {"dk1": "#000000"}.
    colors: dict[str, str] = field(default_factory=dict)
    #: By "major" or "minor" and "latin", "ea" or "cs". One the theme leaves open isn't here.
    fonts: dict[tuple[str, str], str] = field(default_factory=dict)


def read(data: bytes | None) -> Theme:
    if not data:
        return Theme()
    try:
        root = etree.fromstring(
            data, etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
        )
    except etree.XMLSyntaxError:
        return Theme()  # Then nothing can be said about what depends on it.
    colors, fonts = {}, {}
    for item in root.iterfind(f"{_A}themeElements/{_A}clrScheme/*"):
        for color in item:
            value = color.get("lastClr") or color.get("val")
            if color.tag in (_A + "srgbClr", _A + "sysClr") and value and len(value) == 6:
                colors[etree.QName(item).localname] = f"#{value.upper()}"
    for kind in ("major", "minor"):
        for item in root.iterfind(f"{_A}themeElements/{_A}fontScheme/{_A}{kind}Font/*"):
            if item.get("typeface"):
                fonts[kind, etree.QName(item).localname] = item.get("typeface")
    return Theme(colors, fonts)


def shaded(color: str, *, times: float = 1.0, plus: float = 0.0) -> str:
    """The colour with another lightness."""
    red, green, blue = (int(color[at : at + 2], 16) / 255 for at in (1, 3, 5))
    hue, light, full = colorsys.rgb_to_hls(red, green, blue)
    light = min(max(light * times + plus, 0.0), 1.0)
    return "#" + "".join(
        f"{round(part * 255):02X}" for part in colorsys.hls_to_rgb(hue, light, full)
    )
