"""How a run of PowerPoint text looks, with what it inherits from its shape, layout and master."""

from __future__ import annotations

import re
from collections.abc import Callable

from pptx.oxml.ns import qn

from . import themes
from .mixed_looks import Look, number
from .package_parts import rels_name, target_part

_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
#: The placeholder a master has for one of another kind on a slide.
_ON_THE_MASTER = {"ctrTitle": "title", "subTitle": "body", "obj": "body"}


def _number(value: str | None) -> float | None:
    """A whole number or, as newer files write it, a percentage, in thousandths of a percent."""
    text = (value or "").strip()
    found = number(text.removesuffix("%"))
    return None if found is None else found * (1000 if text.endswith("%") else 1)


class Looks:
    """Reads looks on one slide or its notes. ``read`` gives a part's XML."""

    def __init__(self, parts: dict[str, bytes], name: str, read: Callable[[bytes], object]) -> None:
        self._parts, self._read = parts, read
        self._links: dict[str, str] = {}
        above = self._related(name, ("slideLayout", "notesMaster"), links=True)
        self._layout = self._part(above) if "slideLayout" in above else None
        master = self._related(above, ("slideMaster",)) if self._layout is not None else above
        self._master = self._part(master)
        self._deck = self._part("ppt/presentation.xml")
        self._theme = themes.read(parts.get(self._related(master, ("theme",))))
        names = None if self._master is None else self._master.find(qn("p:clrMap"))
        for one in (self._layout, self._part(name)):
            own = None if one is None else one.find(f".//{qn('a:overrideClrMapping')}")
            names = names if own is None else own
        self._names = dict(names.attrib) if names is not None else {}

    def _part(self, name: str):
        data = self._parts.get(name)
        return None if data is None else self._read(data)

    def _related(self, name: str, kinds: tuple[str, ...], *, links: bool = False) -> str:
        data, found = self._parts.get(rels_name(name)) if name else None, ""
        for rel in self._read(data) if data else ():
            kind, target = rel.get("Type") or "", rel.get("Target") or ""
            if links and kind == _REL + "hyperlink":
                self._links[rel.get("Id")] = target
            if rel.get("TargetMode") != "External" and kind.removeprefix(_REL) in kinds:
                found = target_part(name, target)
        return found

    def _placeholder(self, root, kind: str, index: str | None):
        """The shape of a layout or master that a placeholder follows."""
        if root is None:
            return None
        same = None
        for shape in root.iter(qn("p:sp")):
            mark = shape.find(f"{qn('p:nvSpPr')}/{qn('p:nvPr')}/{qn('p:ph')}")
            if mark is None:
                continue
            if index is not None and mark.get("idx") == index:
                return shape
            if same is None and mark.get("type", "obj") in (kind, _ON_THE_MASTER.get(kind)):
                same = shape
        return same

    def _layers(self, paragraph) -> list:
        """What a paragraph's runs inherit, the nearest first."""
        properties = paragraph.find(qn("a:pPr"))
        level = 1 + int((None if properties is None else number(properties.get("lvl"))) or 0)
        styles = []
        shape = next(paragraph.iterancestors(qn("p:sp")), None)
        mark = font = None
        if shape is not None:
            styles.append(shape.find(f"{qn('p:txBody')}/{qn('a:lstStyle')}"))
            mark = shape.find(f"{qn('p:nvSpPr')}/{qn('p:nvPr')}/{qn('p:ph')}")
            font = shape.find(f"{qn('p:style')}/{qn('a:fontRef')}")
        kind = "" if mark is None else mark.get("type", "obj")
        if mark is not None:
            for root, index in ((self._layout, mark.get("idx")), (self._master, None)):
                above = self._placeholder(root, kind, index)
                if above is not None:
                    styles.append(above.find(f"{qn('p:txBody')}/{qn('a:lstStyle')}"))
        if self._master is not None:
            wanted = "p:otherStyle"
            if mark is not None and kind not in ("dt", "ftr", "sldNum"):
                wanted = "p:titleStyle" if kind in ("title", "ctrTitle") else "p:bodyStyle"
            of_master = self._master.find(f"{qn('p:txStyles')}/{qn(wanted)}")
            if self._master.tag == qn("p:notesMaster"):
                of_master = self._master.find(qn("p:notesStyle"))
            if mark is not None:
                styles.append(of_master)
        if self._deck is not None:
            styles.append(self._deck.find(qn("p:defaultTextStyle")))
        layers = [] if font is None else [font]
        found = [
            None if style is None else style.find(f"{qn(f'a:lvl{level}pPr')}/{qn('a:defRPr')}")
            for style in styles
        ]
        # A drawn shape's own style comes after what is set in its text.
        return [item for item in [*found[:1], *layers, *found[1:]] if item is not None]

    def _color(self, holder) -> str | None:
        """The colour of an element that holds one, or None where it can't be told."""
        color = next(iter(holder), None)
        if color is None:
            return None
        value = color.get("val") or ""
        if color.tag == qn("a:srgbClr"):
            shown = f"#{value.upper()}"
        elif color.tag == qn("a:sysClr"):
            shown = f"#{(color.get('lastClr') or '').upper()}"
        elif color.tag == qn("a:schemeClr"):
            shown = self._theme.colors.get(self._names.get(value, value), "")
        else:
            return None
        if not re.fullmatch(r"#[0-9A-F]{6}", shown):
            return None
        times, plus = 1.0, 0.0
        for change in color:
            amount = _number(change.get("val"))
            if amount is None or change.tag not in (qn("a:lumMod"), qn("a:lumOff")):
                return None
            if change.tag == qn("a:lumMod"):
                times *= amount / 100_000
            else:
                plus += amount / 100_000
        return (
            shown if (times, plus) == (1.0, 0.0) else themes.shaded(shown, times=times, plus=plus)
        )

    @staticmethod
    def _fill(properties):
        return next((item for item in properties if str(item.tag).endswith("Fill")), None)

    def _font(self, name: str) -> str | None:
        found = re.fullmatch(r"\+(mj|mn)-(lt|ea|cs)", name)
        if found is None:
            return name or None
        script = {"lt": "latin"}.get(found[2], found[2])
        return self._theme.fonts.get(({"mj": "major", "mn": "minor"}[found[1]], script))

    def of(self, text) -> Look:
        """The look of the run that a text element stands in. What can't be told is None."""
        run = text.getparent()
        own, paragraph = run.find(qn("a:rPr")), run.getparent()
        layers = [*([] if own is None else [own]), *self._layers(paragraph)]
        # A table's style can make its rows bold and coloured. That isn't worked out here.
        in_table = next(paragraph.iterancestors(qn("a:tc")), None) is not None

        def nearest(name: str) -> str | None:
            return next((value for one in layers if (value := one.get(name)) is not None), None)

        def set_here(name: str) -> bool:
            return own is not None and own.get(name) is not None

        look: Look = {}
        for name, mark in (("bold", "b"), ("italic", "i")):
            if in_table and not set_here(mark):
                look[name] = None
            elif nearest(mark) in ("1", "true"):
                look[name] = True
        for name, mark, plain in (
            ("underline", "u", "none"),
            ("strikethrough", "strike", "noStrike"),
            ("capitals", "cap", "none"),
        ):
            if (value := nearest(mark) or plain) != plain:
                look[name] = True if value in ("sng", "sngStrike") else value
        size = _number(nearest("sz") or "1800")
        look["font_size"] = None if size is None else size / 100
        if raised := _number(nearest("baseline") or "0"):
            look["superscript" if raised > 0 else "subscript"] = True
        look["font_color"] = None
        for one in layers[:1] if in_table and own is not None else [] if in_table else layers:
            # A drawn shape's style holds its colour itself; elsewhere the colour is in a fill.
            fill = one if one.tag == qn("a:fontRef") else self._fill(one)
            if fill is not None and len(fill):
                look["font_color"] = self._color(fill)
                break
        marker = None if own is None else own.find(qn("a:highlight"))
        if marker is not None:
            color = self._color(marker)
            # White shows only on another colour, and what is behind the text isn't known.
            look["highlight"] = None if color == "#FFFFFF" else color
        look["font"] = None
        for one in layers:
            face = one.find(qn("a:latin"))
            name = None if face is None else face.get("typeface")
            if one.tag == qn("a:fontRef") and one.get("idx") in ("major", "minor"):
                name = {"major": "+mj-lt", "minor": "+mn-lt"}[one.get("idx")]
            if name:
                look["font"] = self._font(name)
                break
        link = None if own is None else own.find(qn("a:hlinkClick"))
        if link is not None:
            look["link"] = self._links.get(link.get(qn("r:id"))) or "a link"
            look["font_color"] = None  # The theme's colour for links is part of being one.
            look.pop("underline", None)
        return look
