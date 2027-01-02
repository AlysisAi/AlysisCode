"""How a stretch of Word text looks, with its paragraph's and its own styles taken into account."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from docx.oxml.ns import qn

from .mixed_looks import Look
from .themes import Theme

_OFF = ("0", "false", "off", "none")
_SWITCHES = {
    "bold": "b",
    "italic": "i",
    "strikethrough": "strike",
    "double_strikethrough": "dstrike",
    "all_caps": "caps",
    "small_caps": "smallCaps",
}
#: Word keeps these a second time for right-to-left and other complex scripts.
_COMPLEX = {"b": "bCs", "i": "iCs", "sz": "szCs"}
#: The attributes for a theme's font and for a named one, and the theme's name for the script.
_FONT = ("asciiTheme", "ascii", "latin")
_EAST_ASIAN_FONT = ("eastAsiaTheme", "eastAsia", "ea")
_COMPLEX_FONT = ("cstheme", "cs", "cs")
#: What is behind a text where that depends on more than is worked out here, such as the rows a
#: table's style colours.
_UNKNOWN = "unknown"
_BLACK, _WHITE = "000000", "FFFFFF"


def _value(element, name: str = "val", default: str = "") -> str:
    return element.get(qn(f"w:{name}"), default)


def _ground(shade) -> str:
    """The colour a shading puts behind its text, or nothing."""
    if shade is None:
        return ""
    if _value(shade) not in ("", "clear", "nil"):
        return _UNKNOWN  # A pattern of two colours.
    fill = _value(shade, "fill").upper()
    return "" if fill == "AUTO" else fill


def _automatic(ground: str) -> tuple[str, ...]:
    """What Word's automatic colour looks like there: black, and white on something dark."""
    if not re.fullmatch("[0-9A-F]{6}", ground):
        return (_BLACK, _WHITE) if ground else (_BLACK,)
    red, green, blue = (int(ground[at : at + 2], 16) for at in (0, 2, 4))
    return (_WHITE,) if 0.299 * red + 0.587 * green + 0.114 * blue < 62 else (_BLACK,)


def _is_on(element) -> bool:
    return _value(element, default="1").lower() not in _OFF


class Looks:
    """Reads looks of one document. ``styles`` is the root of its styles, or None."""

    def __init__(self, styles, link_targets: Mapping[str, str], theme: Theme) -> None:
        self._links, self._theme = link_targets, theme
        self._styles = {}
        self._chains: dict[str | None, list] = {}
        self._first: list = []
        self._default = None
        for style in styles.findall(qn("w:style")) if styles is not None else ():
            name = _value(style, "styleId")
            self._styles[name] = style
            if _value(style, "type") == "paragraph" and _value(style, "default") in ("1", "true"):
                self._default = name
        if styles is not None:
            self._first = styles.findall(
                f"{qn('w:docDefaults')}/{qn('w:rPrDefault')}/{qn('w:rPr')}"
            )

    def pieces(
        self, paragraph, nodes: Iterable[tuple[object, str]]
    ) -> list[tuple[str, Look | None]]:
        """Each of a paragraph's texts with its look; what can't be written into has none."""
        behind = self._behind(paragraph)
        table = next(paragraph.iterancestors(qn("w:tbl")), None)
        by_table = set() if table is None else self._set_by_style(table)
        return [
            (
                text,
                self._of(node.getparent(), paragraph, behind, by_table)
                if node is not None
                else None,
            )
            for node, text in nodes
        ]

    def _styles_of(self, name: str | None) -> list:
        """A style and those it is based on, itself first."""
        found: list = []
        while name in self._styles and self._styles[name] not in found:
            found.append(self._styles[name])
            based = found[-1].find(qn("w:basedOn"))
            name = _value(based) if based is not None else None
        return found

    def _styles_of_table(self, table) -> list:
        named = table.find(f"{qn('w:tblPr')}/{qn('w:tblStyle')}")
        return [] if named is None else self._styles_of(_value(named))

    def _set_by_style(self, table) -> set[str]:
        """What the table's style sets of its text's look, in some of its rows or in all."""
        return {
            item.tag
            for style in self._styles_of_table(table)
            for properties in style.iter(qn("w:rPr"))
            for item in properties
        }

    def _behind(self, paragraph) -> str:
        """The colour behind the paragraph: nothing on plain paper, or _UNKNOWN."""
        properties = paragraph.find(qn("w:pPr"))
        named = None if properties is None else properties.find(qn("w:pStyle"))
        styles = self._styles_of(_value(named) if named is not None else self._default)
        of_styles = (style.find(qn("w:pPr")) for style in styles)
        for place in (properties, *of_styles):
            if place is not None and (found := _ground(place.find(qn("w:shd")))):
                return found
        for above in paragraph.iterancestors():
            found = ""
            if above.tag == qn("w:tc"):
                found = _ground(above.find(f"{qn('w:tcPr')}/{qn('w:shd')}"))
            elif above.tag == qn("w:tbl"):
                found = _ground(above.find(f"{qn('w:tblPr')}/{qn('w:shd')}"))
                in_style = (
                    shade
                    for style in self._styles_of_table(above)
                    for shade in style.iter(qn("w:shd"))
                )
                if not found and any(map(_ground, in_style)):
                    found = _UNKNOWN
            elif above.tag == qn("w:txbxContent"):
                found = _UNKNOWN  # A text box can have any colour.
            elif above.tag == qn("w:document") and above.find(qn("w:background")) is not None:
                found = _UNKNOWN  # A page's colour shows only in some views.
            if found:
                return found
        return ""

    def _chain(self, name: str | None) -> list:
        """The properties a style gives, those it is based on first."""
        if name not in self._chains:
            self._chains[name] = self._read_chain(name)
        return self._chains[name]

    def _read_chain(self, name: str | None) -> list:
        found = (style.find(qn("w:rPr")) for style in reversed(self._styles_of(name)))
        return [properties for properties in found if properties is not None]

    def _font(self, fonts: list, script: tuple[str, str, str]) -> str | None:
        """The font for a script by its real name, or None where that can't be told."""
        of_theme, named, part = script
        for item in fonts:
            if theme := _value(item, of_theme):
                kind = "major" if theme.startswith("major") else "minor"
                return self._theme.fonts.get((kind, part))
            if name := _value(item, named):
                return name
        return None

    def _of(self, run, paragraph, behind: str, by_table: set[str]) -> Look:
        """The look of a run of text in its paragraph. What can't be told is None."""
        own = run.find(qn("w:rPr"))
        chosen = paragraph.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
        named = own.find(qn("w:rStyle")) if own is not None else None
        of_paragraph = self._chain(_value(chosen) if chosen is not None else self._default)
        of_run = self._chain(_value(named)) if named is not None else []
        layers = [*self._first, *of_paragraph, *of_run, *([own] if own is not None else [])]

        def last(tag: str, among=layers):
            found = [item for layer in among if (item := layer.find(qn(f"w:{tag}"))) is not None]
            return found[-1] if found else None

        def switched(tag: str) -> bool:
            if own is not None and (direct := own.find(qn(f"w:{tag}"))) is not None:
                return _is_on(direct)
            # Bold words of a bold heading's style stand out by not being bold.
            states = [last(tag, among) for among in ([*self._first, *of_paragraph], of_run)]
            return sum(state is not None and _is_on(state) for state in states) == 1

        complex_script = any(
            (mark := last(tag, [own] if own is not None else [])) is not None and _is_on(mark)
            for tag in ("rtl", "cs")
        )

        def tag(name: str) -> str:
            return _COMPLEX.get(name, name) if complex_script else name

        look: Look = {name: True for name, mark in _SWITCHES.items() if switched(tag(mark))}
        line = last("u")
        if line is not None and _value(line, default="single") != "none":
            kind = _value(line, default="single")
            look["underline"] = True if kind == "single" else kind
        if (size := last(tag("sz"))) is not None and _value(size).isdigit():
            look["font_size"] = int(_value(size)) / 2
        shade = _ground(last("shd"))
        ground = shade or behind
        color = last("color")
        value = "" if color is None else _value(color).upper()
        if value not in ("", "AUTO", *_automatic(ground)):
            look["font_color"] = f"#{value}"
        marker = last("highlight")
        white = "white" if behind in ("", _WHITE, _UNKNOWN) else None
        if marker is not None and _value(marker) not in ("none", white):
            look["highlight"] = _value(marker)
        if shade == _UNKNOWN:
            look["background"] = None
        elif shade and not (shade == _WHITE and white):
            look["background"] = f"#{shade}"
        raised = last("vertAlign")
        if raised is not None and _value(raised) != "baseline":
            look[_value(raised)] = True
        fonts = [
            item for layer in reversed(layers) if (item := layer.find(qn("w:rFonts"))) is not None
        ]
        look["font"] = self._font(fonts, _COMPLEX_FONT if complex_script else _FONT)
        look["font_east_asian"] = self._font(fonts, _EAST_ASIAN_FONT)
        # Which rows a table's style colours or makes bold isn't worked out here.
        for name, mark in (
            *((name, tag(mark)) for name, mark in _SWITCHES.items()),
            ("underline", "u"),
            ("font_size", tag("sz")),
            ("font_color", "color"),
            ("font", "rFonts"),
            ("font_east_asian", "rFonts"),
        ):
            here = last(mark, [*of_run, *([own] if own is not None else [])])
            if here is None and qn(f"w:{mark}") in by_table:
                look[name] = None
        link = next(run.iterancestors(qn("w:hyperlink")), None)
        if link is not None:
            url = self._links.get(link.get(qn("r:id")), "")
            anchor = _value(link, "anchor")
            look["link"] = url + (f"#{anchor}" if anchor and "#" not in url else "") or "a link"
        return look
