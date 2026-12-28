"""Take single letters out of a page's content, leaving every other letter where it stands.

A PDF page shows text by codes in its content; a black box drawn over them hides nothing from a
copy of the text. This follows the content as a viewer does, finds the letters that stand in the
given places and removes their codes, with a gap as wide as they were. Whatever it does not know
for certain, such as an unusual font, raises ``Unsure``: the caller then has a safer way.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    ContentStream,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    StreamObject,
)

MAX_DEPTH = 12
MAX_OPERATIONS = 2_000_000

Matrix = tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


class Unsure(Exception):
    """The content has something whose place can't be worked out here."""


def multiply(m: Matrix, n: Matrix) -> Matrix:
    return (
        m[0] * n[0] + m[1] * n[2],
        m[0] * n[1] + m[1] * n[3],
        m[2] * n[0] + m[3] * n[2],
        m[2] * n[1] + m[3] * n[3],
        m[4] * n[0] + m[5] * n[2] + n[4],
        m[4] * n[1] + m[5] * n[3] + n[5],
    )


def packed(data: bytes) -> StreamObject:
    stream = DecodedStreamObject()
    stream.set_data(data)
    return stream.flate_encode()


def refill(stream: StreamObject, data: bytes) -> None:
    """Give a stream other content, whichever way the old one was packed."""
    for key in ("/Filter", "/DecodeParms"):
        stream.pop(key, None)
    stream._data = data
    if hasattr(stream, "decoded_self"):
        stream.decoded_self = None


def _numbers(values, count: int) -> tuple[float, ...]:
    try:
        numbers = tuple(float(value) for value in values)
    except (TypeError, ValueError) as exc:
        raise Unsure("a number is missing") from exc
    if len(numbers) != count:
        raise Unsure("a number is missing")
    return numbers


def _get(value: Any) -> Any:
    return value.get_object() if hasattr(value, "get_object") else value


class _Font:
    """How a font's text splits into letters, and how far each moves the pen (1 = font size)."""

    def __init__(self, font: DictionaryObject) -> None:
        self.kind = font.get("/Subtype")
        self.height = 1.0
        self.unit = 0.001
        self.bytes_per_code = 1
        if self.kind == "/Type0":
            if font.get("/Encoding") != "/Identity-H":
                raise Unsure("a font with its own codes")
            self.bytes_per_code = 2
            below = _get(_get(font["/DescendantFonts"])[0])
            self.default = float(_get(below.get("/DW", 1000)))
            self.widths = self._cid_widths(_get(below.get("/W")) or [])
            return
        if self.kind == "/Type3":
            matrix = _numbers(_get(font["/FontMatrix"]), 6)
            self.unit, self.height = matrix[0], abs(matrix[3]) * 1000
        listed = _get(font.get("/Widths"))
        if listed is None:
            self.widths, self.default = self._standard_widths(font), 0.0
            return
        first = int(_get(font.get("/FirstChar", 0)))
        self.widths = {first + n: float(_get(width)) for n, width in enumerate(listed)}
        described = _get(font.get("/FontDescriptor")) or {}
        self.default = float(_get(described.get("/MissingWidth", 0)))

    @staticmethod
    def _cid_widths(listed) -> dict[int, float]:
        widths: dict[int, float] = {}
        items = [_get(item) for item in listed]
        at = 0
        while at + 1 < len(items):
            first = int(items[at])
            if isinstance(items[at + 1], list):
                widths.update((first + n, float(_get(w))) for n, w in enumerate(items[at + 1]))
                at += 2
            elif at + 2 < len(items):
                last = min(int(items[at + 1]), 0xFFFF)
                widths.update(dict.fromkeys(range(first, last + 1), float(items[at + 2])))
                at += 3
            else:
                break
        return widths

    @staticmethod
    def _standard_widths(font) -> dict[int, float]:
        """Of the fonts every PDF reader has, which a file may name without their widths."""
        from reportlab.pdfbase import _fontdata

        glyphs = _fontdata.widthsByFontGlyph.get(str(font.get("/BaseFont", ""))[1:])
        encoding = _get(font.get("/Encoding", "/StandardEncoding"))
        changes = []
        if isinstance(encoding, DictionaryObject):
            changes = _get(encoding.get("/Differences")) or []
            encoding = encoding.get("/BaseEncoding", "/StandardEncoding")
        names = _fontdata.encodings.get(str(encoding)[1:])
        if glyphs is None or names is None:
            raise Unsure("a font without widths")
        names, code = list(names), 0
        for change in changes:
            change = _get(change)
            if isinstance(change, NameObject):
                if 0 <= code < 256:
                    names[code] = str(change)[1:]
                code += 1
            else:
                code = int(change)
        return {code: glyphs[name] for code, name in enumerate(names) if name in glyphs}

    def letters(self, text: bytes):
        size = self.bytes_per_code
        if len(text) % size:
            raise Unsure("a cut code")
        for at in range(0, len(text), size):
            code = text[at : at + size]
            number = int.from_bytes(code, "big")
            # Word spacing counts for the one-byte code 32 only.
            yield code, self.widths.get(number, self.default) * self.unit, code == b" "


class _State:
    """The graphics state that text depends on."""

    __slots__ = ("ctm", "font", "leading", "rise", "size", "spacing", "stretch", "word")

    def __init__(self) -> None:
        self.ctm = IDENTITY
        self.font: _Font | None = None
        self.size = self.spacing = self.word = self.leading = self.rise = 0.0
        self.stretch = 1.0

    def copy(self) -> _State:
        other = _State()
        for name in self.__slots__:
            setattr(other, name, getattr(self, name))
        return other


class Cutter:
    """Removes the letters for whose middle ``wanted(x, y)`` is true, in the page's own places."""

    def __init__(self, writer, wanted: Callable[[float, float], bool]) -> None:
        self.writer = writer
        self.wanted = wanted
        self.removed = 0
        self.operations = 0
        self.copies = 0
        self.fonts: dict[int, _Font] = {}
        # What the page's content leaves open: states it saved, and restored without saving.
        self.saved_open = self.restored_early = 0

    def page(self, page) -> bool:
        contents = page.get_contents()
        if contents is None:
            return False
        resources = _get(page.get("/Resources")) or DictionaryObject()
        done = self._content(contents, resources, _State(), 0)
        if done is None:
            return False
        content, resources = done
        page[NameObject("/Contents")] = self.writer._add_object(packed(content.get_data()))
        page[NameObject("/Resources")] = resources
        return True

    def _content(self, stream, resources, state: _State, depth: int):
        """The changed content and its resources, or None when nothing in it was wanted."""
        if depth > MAX_DEPTH:
            raise Unsure("content nested too deeply")
        content = (
            stream if isinstance(stream, ContentStream) else ContentStream(stream, self.writer)
        )
        before = self.removed
        out: list[tuple[Any, bytes]] = []
        saved: list[_State] = []
        marked: list[Any] = []
        matrix = line = IDENTITY
        own_forms: dict[str, Any] = {}

        def move(x: float, y: float) -> None:
            nonlocal matrix, line
            matrix = line = multiply((1, 0, 0, 1, x, y), line)

        def show(pieces) -> ArrayObject | None:
            nonlocal matrix
            shown, cut = self._show(pieces, state, matrix)
            matrix = shown
            if cut is not None:
                for described in marked:
                    # What stands in for the letters when they are read aloud or copied.
                    if isinstance(described, DictionaryObject):
                        for key in ("/ActualText", "/Alt", "/E"):
                            described.pop(key, None)
                    elif described is not None:
                        raise Unsure("text described elsewhere")
            return cut

        for operands, operator in content.operations:
            self.operations += 1
            if self.operations > MAX_OPERATIONS:
                raise Unsure("too much content")
            if operator == b"q":
                saved.append(state.copy())
            elif operator == b"Q":
                if saved:
                    state = saved.pop()
                elif not depth:
                    self.restored_early += 1
            elif operator == b"cm":
                state.ctm = multiply(_numbers(operands, 6), state.ctm)
            elif operator == b"BT":
                matrix = line = IDENTITY
            elif operator == b"Tf":
                state.font = self._font(resources, operands[0])
                state.size = float(operands[1])
            elif operator == b"gs":
                look = _get((_get(resources.get("/ExtGState")) or {}).get(operands[0])) or {}
                if "/Font" in look:
                    font, size = _get(look["/Font"])
                    state.font, state.size = _Font(_get(font)), float(size)
            elif operator == b"Tc":
                state.spacing = float(operands[0])
            elif operator == b"Tw":
                state.word = float(operands[0])
            elif operator == b"Tz":
                state.stretch = float(operands[0]) / 100
            elif operator == b"TL":
                state.leading = float(operands[0])
            elif operator == b"Ts":
                state.rise = float(operands[0])
            elif operator == b"Td":
                move(*_numbers(operands, 2))
            elif operator == b"TD":
                x, y = _numbers(operands, 2)
                state.leading = -y
                move(x, y)
            elif operator == b"Tm":
                matrix = line = _numbers(operands, 6)
            elif operator == b"T*":
                move(0, -state.leading)
            elif operator in (b"BMC", b"BDC"):
                marked.append(self._described(operator, operands, resources))
            elif operator == b"EMC":
                if marked:
                    marked.pop()
            elif operator in (b"Tj", b"TJ"):
                pieces = operands[0] if operator == b"TJ" else [operands[0]]
                if (cut := show(pieces)) is not None:
                    out.append(([cut], b"TJ"))
                    continue
            elif operator in (b"'", b'"'):
                if operator == b'"':
                    state.word, state.spacing = _numbers(operands[:2], 2)
                move(0, -state.leading)
                if (cut := show([operands[-1]])) is not None:
                    if operator == b'"':
                        out += [([operands[0]], b"Tw"), ([operands[1]], b"Tc")]
                    out += [([], b"T*"), ([cut], b"TJ")]
                    continue
            elif operator == b"Do":
                if (
                    name := self._form(resources, operands[0], state, depth, own_forms)
                ) is not None:
                    out.append(([name], b"Do"))
                    continue
            out.append((operands, operator))
        if not depth:
            self.saved_open = len(saved)
        if self.removed == before:
            return None
        content.operations = out
        if own_forms:
            # Other pages may use the same resources.
            resources = DictionaryObject(resources)
            forms = DictionaryObject(_get(resources.get("/XObject")) or {})
            forms.update(own_forms)
            resources[NameObject("/XObject")] = forms
        return content, resources

    def _font(self, resources, name) -> _Font:
        fonts = _get(resources.get("/Font")) or {}
        font = _get(fonts.get(name))
        if not isinstance(font, DictionaryObject):
            raise Unsure("a font that is missing")
        if id(font) not in self.fonts:
            try:
                self.fonts[id(font)] = _Font(font)
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise Unsure("a damaged font") from exc
        return self.fonts[id(font)]

    @staticmethod
    def _described(operator: bytes, operands, resources):
        if operator == b"BMC" or len(operands) < 2:
            return None
        if isinstance(operands[1], DictionaryObject):
            return operands[1]
        named = _get((_get(resources.get("/Properties")) or {}).get(operands[1])) or {}
        return "elsewhere" if {"/ActualText", "/Alt", "/E"} & set(named) else None

    def _form(self, resources, name, state: _State, depth: int, own_forms) -> NameObject | None:
        """The name of a changed copy of a form that shows wanted letters in this place."""
        form = _get((_get(resources.get("/XObject")) or {}).get(name))
        if not isinstance(form, StreamObject) or form.get("/Subtype") != "/Form":
            return None
        inside = state.copy()
        matrix = _numbers(_get(form["/Matrix"]), 6) if "/Matrix" in form else IDENTITY
        inside.ctm = multiply(matrix, state.ctm)
        below = _get(form.get("/Resources")) or resources
        done = self._content(form, below, inside, depth + 1)
        if done is None:
            return None
        content, below = done
        changed = packed(content.get_data())
        for key, value in form.items():
            if key not in ("/Length", "/Filter", "/DecodeParms", "/Resources"):
                changed[NameObject(key)] = value
        changed[NameObject("/Resources")] = below
        taken = {*(_get(resources.get("/XObject")) or {}), *own_forms}
        while (new := f"/AlysisForm{self.copies}") in taken:
            self.copies += 1
        self.copies += 1
        own_forms[NameObject(new)] = self.writer._add_object(changed)
        return NameObject(new)

    def _show(self, pieces, state: _State, matrix: Matrix):
        """Where the pen is afterwards, and the pieces without the wanted letters, if any were."""
        font, size = state.font, state.size
        if font is None:
            raise Unsure("text without a font")
        kept = ArrayObject()
        text = bytearray()
        gap = 0.0
        cut = False
        across = 0.0
        place = multiply(matrix, state.ctm)
        middle = state.rise + 0.25 * size * font.height

        def close_text() -> None:
            nonlocal gap
            if gap:
                kept.append(FloatObject(round(gap, 3)))
                gap = 0.0

        for piece in pieces:
            piece = _get(piece)
            if isinstance(piece, (int, float)):
                if text:
                    kept.append(ByteStringObject(bytes(text)))
                    text.clear()
                gap += float(piece)
                across -= float(piece) / 1000 * size * state.stretch
                continue
            raw = getattr(piece, "original_bytes", None)
            if raw is None:
                raw = bytes(piece) if isinstance(piece, bytes) else None
            if raw is None:
                raise Unsure("text that can't be read")
            for code, width, space in font.letters(raw):
                extra = state.spacing + (state.word if space else 0.0)
                x = across + width * size * state.stretch / 2
                if self.wanted(
                    x * place[0] + middle * place[2] + place[4],
                    x * place[1] + middle * place[3] + place[5],
                ):
                    if not size:
                        raise Unsure("text without a size")
                    if text:
                        kept.append(ByteStringObject(bytes(text)))
                        text.clear()
                    gap -= (width + extra / size) * 1000
                    cut = True
                    self.removed += 1
                else:
                    if not text:
                        close_text()
                    text += code
                across += (width * size + extra) * state.stretch
        if text:
            kept.append(ByteStringObject(bytes(text)))
        close_text()
        return multiply((1, 0, 0, 1, across, 0), matrix), kept if cut else None
