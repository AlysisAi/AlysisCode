"""Read and fill the fields of a PDF form, and draw what is filled in."""

from __future__ import annotations

from typing import NamedTuple

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from .drawing import as_form, draw_runs, line_runs, width_of
from .glyphs import _get

_READ_ONLY, _REQUIRED = 1, 2
_MULTILINE, _PASSWORD, _COMB = 1 << 12, 1 << 13, 1 << 24
_RADIO, _PUSH = 1 << 15, 1 << 16
_COMBO, _EDITABLE, _SEVERAL = 1 << 17, 1 << 18, 1 << 21
_MOST_PARENTS = 32
_MOST_FIELDS = 5000


class Field(NamedTuple):
    name: str
    kind: str  # text, check, choice, one of, signature, button
    field: DictionaryObject
    boxes: list[tuple[DictionaryObject, int]]  # Where it stands, with the page.
    flags: int


def inherited(thing: DictionaryObject, key: str):
    for _ in range(_MOST_PARENTS):
        if key in thing:
            return _get(thing[key])
        above = _get(thing.get("/Parent"))
        if not isinstance(above, DictionaryObject):
            return None
        thing = above
    return None


def _name(field: DictionaryObject) -> str:
    parts: list[str] = []
    for _ in range(_MOST_PARENTS):
        if "/T" in field:
            parts.append(str(_get(field["/T"])))
        above = _get(field.get("/Parent"))
        if not isinstance(above, DictionaryObject):
            break
        field = above
    return ".".join(reversed(parts))


def fields_of(writer) -> list[Field]:
    """The form's fields in the order they stand on the pages."""
    found: dict[int, Field] = {}
    for number, page in enumerate(writer.pages, 1):
        for reference in _get(page.get("/Annots")) or []:
            box = _get(reference)
            if not isinstance(box, DictionaryObject) or box.get("/Subtype") != "/Widget":
                continue
            field = box
            # A box without a name of its own is one of several of its field.
            while "/T" not in field and isinstance(_get(field.get("/Parent")), DictionaryObject):
                field = _get(field["/Parent"])
                if len(found) > _MOST_FIELDS:
                    break
            if id(field) in found:
                found[id(field)].boxes.append((box, number))
                continue
            flags = int(inherited(box, "/Ff") or 0)
            kind = {
                "/Tx": "text",
                "/Ch": "choice",
                "/Sig": "signature",
                "/Btn": "button" if flags & _PUSH else "one of" if flags & _RADIO else "check",
            }.get(str(inherited(box, "/FT")), "button")
            found[id(field)] = Field(_name(field), kind, field, [(box, number)], flags)
            if len(found) >= _MOST_FIELDS:
                return list(found.values())
    return list(found.values())


def _states(box: DictionaryObject) -> list[str]:
    drawn = _get((_get(box.get("/AP")) or {}).get("/N"))
    return [str(key) for key in drawn or {} if key != "/Off"] if hasattr(drawn, "keys") else []


def _options(field: Field) -> list[tuple[str, str]]:
    """Each option of a list, as it is saved and as it is shown."""
    options = []
    for option in inherited(field.field, "/Opt") or []:
        option = _get(option)
        if isinstance(option, list) and len(option) >= 2:
            options.append((str(_get(option[0])), str(_get(option[1]))))
        else:
            options.append((str(option), str(option)))
    return options


def _button_choices(field: Field) -> list[tuple[str, str]]:
    """Each option of a group of buttons: its state, and its name where the form gives one."""
    shown = [str(_get(option)) for option in inherited(field.field, "/Opt") or []]
    choices = []
    for index, (box, _) in enumerate(field.boxes):
        for state in _states(box):
            position = int(state[1:]) if state[1:].isdigit() else index
            named = shown[position] if len(shown) == len(field.boxes) > position else state[1:]
            if (state, named) not in choices:
                choices.append((state, named))
    return choices


def described(field: Field) -> dict:
    """What the model has to know to fill a field in."""
    says: dict = {"name": field.name, "type": field.kind}
    if hint := inherited(field.field, "/TU"):
        says["label"] = str(hint)
    value = inherited(field.field, "/V")
    if field.kind in ("check", "one of"):
        chosen = str(value or "/Off")
        if field.kind == "one of":
            choices = _button_choices(field)
            says["options"] = [shown for _, shown in choices]
            value = next((shown for state, shown in choices if state == chosen), None)
        else:
            value = chosen != "/Off"
    elif field.kind == "choice":
        says["options"] = [shown for _, shown in _options(field)][:200]
        if isinstance(value, list):
            value = [str(_get(item)) for item in value]
    elif field.kind == "signature":
        value = "signed" if value else None
    if value not in (None, "", "/Off"):
        says["value"] = value if isinstance(value, (bool, list)) else str(value)
    if field.flags & _REQUIRED:
        says["required"] = True
    if field.flags & _READ_ONLY:
        says["read_only"] = True
    if (most := inherited(field.field, "/MaxLen")) is not None and field.kind == "text":
        says["max_characters"] = int(most)
    if field.kind == "text" and field.flags & _MULTILINE:
        says["lines"] = "several"
    says["page"] = field.boxes[0][1]
    return says


def fill(writer: PdfWriter, values: dict) -> list[str]:
    """Fill the named fields in. Returns what the person should know."""
    form = _get(writer.root_object.get("/AcroForm"))
    fields = {field.name: field for field in fields_of(writer)}
    if not fields or form is None:
        raise ValueError(
            "This PDF has no form fields. For a printed form use write, with after set to the "
            "words before the gap, and tick for its boxes."
        )
    unknown = [name for name in values if name not in fields]
    if unknown:
        listed = ", ".join(list(fields)[:60])
        raise ValueError(f"No field is named {', '.join(map(repr, unknown))}. The fields: {listed}")
    notes = []
    for name, value in values.items():
        field = fields[name]
        if field.flags & _READ_ONLY:
            notes.append(f"{name} is marked as read-only in the form; it was filled in anyway.")
        if field.kind in ("signature", "button"):
            raise ValueError(f"{name} is a {field.kind} field, which can't be filled in here.")
        {"text": _text, "choice": _choice}.get(field.kind, _button)(writer, field, value, notes)
    if "/XFA" in form:
        # A second copy of the form that would still show the old answers.
        del form["/XFA"]
    calculated = [_name(_get(field)) for field in _get(form.get("/CO")) or []]
    if open_sums := [name for name in calculated if name and name not in values]:
        notes.append(
            f"The form calculates {', '.join(open_sums[:20])} itself, which happens only in a PDF "
            "program. Fill them in too if they must be right on paper."
        )
    empty = [
        field.name
        for field in fields.values()
        if field.flags & _REQUIRED
        and field.kind != "button"
        and inherited(field.field, "/V") in (None, "", "/Off")
    ]
    if empty:
        notes.append(f"Required and still empty: {', '.join(empty[:20])}.")
    return notes


def _text(writer, field: Field, value, notes: list[str]) -> None:
    text = value if isinstance(value, str) else str(value)
    if isinstance(value, bool) or isinstance(value, (list, dict)):
        raise ValueError(f"{field.name} is a text field: give it a text.")
    most = inherited(field.field, "/MaxLen")
    if most is not None and len(text) > int(most):
        raise ValueError(f"{field.name} takes at most {int(most)} characters, not {len(text)}.")
    if "\n" in text and not field.flags & _MULTILINE:
        raise ValueError(f"{field.name} takes one line only.")
    field.field[NameObject("/V")] = TextStringObject(text)
    field.field.pop("/RV", None)
    shown = "*" * len(text) if field.flags & _PASSWORD else text
    _draw(writer, field, shown, notes)


def _choice(writer, field: Field, value, notes: list[str]) -> None:
    options = _options(field)
    chosen = value if isinstance(value, list) else [value]
    if len(chosen) > 1 and not field.flags & _SEVERAL:
        raise ValueError(f"{field.name} takes one option only.")
    found = []
    for item in map(str, chosen):
        match = [
            option for option in options if item.casefold() in (option[0].casefold(), option[1].casefold())
        ]  # fmt: skip
        if not match and not (field.flags & _COMBO and field.flags & _EDITABLE):
            listed = ", ".join(shown for _, shown in options[:60])
            raise ValueError(f"{field.name} has no option {item!r}. Its options: {listed}")
        found.append(match[0] if match else (item, item))
    saved = [TextStringObject(option[0]) for option in found]
    field.field[NameObject("/V")] = saved[0] if len(saved) == 1 else ArrayObject(saved)
    if field.flags & _COMBO:
        field.field.pop("/I", None)
    else:
        places = sorted(options.index(option) for option in found if option in options)
        field.field[NameObject("/I")] = ArrayObject(map(NumberObject, places))
    _draw(writer, field, "\n".join(option[1] for option in found), notes)


def _button(writer, field: Field, value, notes: list[str]) -> None:
    choices = _button_choices(field)
    if field.kind == "check" and (
        isinstance(value, bool) or str(value).casefold() in ("true", "false")
    ):
        ticked = value if isinstance(value, bool) else str(value).casefold() == "true"
        state = (choices[0][0] if choices else "/Yes") if ticked else "/Off"
    else:
        wanted = str(value).casefold().removeprefix("/")
        state = next(
            (state for state, shown in choices if wanted in (state[1:].casefold(), shown.casefold())),
            "/Off" if wanted in ("off", "") else None,
        )  # fmt: skip
        if state is None:
            options = "true, false" if field.kind == "check" else ", ".join(s for _, s in choices)
            raise ValueError(f"{field.name} has no option {value!r}. Its options: {options}")
    field.field[NameObject("/V")] = NameObject(state)
    for box, _ in field.boxes:
        on = state in _states(box) or (state != "/Off" and not _states(box) and len(field.boxes) == 1)  # fmt: skip
        if on and state not in _states(box):
            _draw_tick(writer, box, state)
        box[NameObject("/AS")] = NameObject(state if on else "/Off")


def _size(box: DictionaryObject) -> tuple[float, float, int]:
    x0, y0, x1, y1 = (float(_get(value)) for value in _get(box["/Rect"]))
    turned = int(_get((_get(box.get("/MK")) or {}).get("/R", 0))) % 360
    width, height = abs(x1 - x0), abs(y1 - y0)
    return (height, width, turned) if turned in (90, 270) else (width, height, turned)


def _frame(canvas, box: DictionaryObject, width: float, height: float) -> float:
    """Draw the background and the border a field asks for. Returns the border's width."""
    look = _get(box.get("/MK")) or {}
    style = _get(box.get("/BS")) or {}
    line = float(_get(style.get("/W", 1)))
    if color := _color(look.get("/BG")):
        canvas.setFillColor(color)
        canvas.rect(0, 0, width, height, stroke=0, fill=1)
    if (color := _color(look.get("/BC"))) and line:
        canvas.setStrokeColor(color)
        canvas.setLineWidth(line)
        canvas.rect(line / 2, line / 2, width - line, height - line, stroke=1, fill=0)
        return line
    return 0.0


def _color(value):
    from reportlab.lib.colors import CMYKColor, Color

    numbers = [float(_get(number)) for number in _get(value) or []]
    if len(numbers) == 1:
        return Color(*numbers * 3)
    if len(numbers) == 3:
        return Color(*numbers)
    return CMYKColor(*numbers) if len(numbers) == 4 else None


def _asked_look(field: Field, box, form) -> tuple[float, object]:
    """The letter size (0: as fits) and the color from the field's own settings."""
    settings = str(inherited(box, "/DA") or _get((form or {}).get("/DA")) or "").split()
    size, color = 0.0, None
    for index, word in enumerate(settings):
        try:
            if word == "Tf":
                size = abs(float(settings[index - 1]))
            elif word in ("g", "rg", "k"):
                count = {"g": 1, "rg": 3, "k": 4}[word]
                color = _color([float(n) for n in settings[index - count : index]])
        except (ValueError, IndexError):
            continue
    return size, color


def _draw(writer, field: Field, text: str, notes: list[str]) -> None:
    from alysis_code.documents.__main__ import PdfContentError

    form = _get(writer.root_object.get("/AcroForm"))
    for box, _ in field.boxes:
        try:
            drawing, small = _drawn(writer, field, box, text, form)
        except (PdfContentError, ValueError):
            # The person's PDF program draws it: it has fonts and rules that are missing here.
            box.pop("/AP", None)
            form[NameObject("/NeedAppearances")] = BooleanObject(True)
            notes.append(
                f"{field.name} has letters that can't be drawn here. PDF programs show it; some "
                "previews may leave it empty."
            )
            continue
        if small:
            notes.append(f"The text for {field.name} is too long for its box and is cut off there.")
        box[NameObject("/AP")] = DictionaryObject({NameObject("/N"): writer._add_object(drawing)})


def _wrapped(text: str, size: float, room: float) -> list:
    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split(" "):
            longer = f"{line} {word}" if line else word
            if line and width_of(line_runs(longer), size) > room:
                lines.append(line)
                line = word
            else:
                line = longer
        lines.append(line)
    return [line_runs(line) for line in lines]


def _drawn(writer, field: Field, box, text: str, form):
    """The field's drawing with the text in it, and whether the text is too long for it."""
    width, height, turned = _size(box)
    size, color = _asked_look(field, box, form)
    place = int(inherited(box, "/Q") or _get((form or {}).get("/Q", 0)) or 0)
    several = field.kind == "choice" and not field.flags & _COMBO
    multiline = bool(field.flags & _MULTILINE and field.kind == "text") or several
    most = inherited(field.field, "/MaxLen")
    comb = int(most) if most and field.kind == "text" and field.flags & _COMB else 0
    edge = 2.0
    room = max(width - 2 * edge - 2, 1)
    if multiline:
        sizes = (size,) if size else (12, 11, 10, 9, 8, 7, 6, 5)
        for size in sizes:
            lines = _wrapped(text, size, room)
            if len(lines) * size * 1.15 <= height - 2 * edge:
                break
        small = len(lines) * size * 1.15 > height + 1
    else:
        lines = [line_runs(text)]
        natural = max(width_of(lines[0], 1), 0.01)
        if not size:
            size = max(4.0, min(12.0, height * 0.72, 99 if comb else room / natural))
        small = not comb and natural * size > width + 0.5

    def draw(canvas) -> None:
        from reportlab.lib.colors import black

        _frame(canvas, box, width, height)
        path = canvas.beginPath()
        path.rect(1, 1, max(width - 2, 1), max(height - 2, 1))
        canvas.clipPath(path, stroke=0, fill=0)
        canvas.setFillColor(color or black)
        if comb:
            cell = width / comb
            start = {0: 0, 1: (comb - len(text)) // 2, 2: comb - len(text)}.get(place, 0)
            for index, char in enumerate(text):
                runs = line_runs(char)
                x = (start + index + 0.5) * cell - width_of(runs, size) / 2
                draw_runs(canvas, runs, x, (height - size * 0.72) / 2, size)
            return
        y = height - edge - size * 0.95 if multiline else (height - size * 0.72) / 2
        for line in lines:
            spare = width - 2 * edge - width_of(line, size)
            x = edge + {1: spare / 2, 2: spare}.get(place, 0)
            draw_runs(canvas, line, max(x, edge) if place != 1 else x, y, size)
            y -= size * 1.15

    drawing = as_form(writer, width, height, draw)
    _turn(drawing, turned, width, height)
    return drawing, small


def _turn(drawing, turned: int, width: float, height: float) -> None:
    from pypdf.generic import FloatObject

    matrix = {
        90: (0, 1, -1, 0, height, 0),
        180: (-1, 0, 0, -1, width, height),
        270: (0, -1, 1, 0, 0, width),
    }.get(turned)
    if matrix:
        drawing[NameObject("/Matrix")] = ArrayObject(map(FloatObject, matrix))


def _draw_tick(writer, box, state: str) -> None:
    """A tick for a box that names no drawing for it."""
    width, height, turned = _size(box)

    def draw(canvas) -> None:
        _frame(canvas, box, width, height)
        canvas.setLineWidth(max(1, height / 9))
        canvas.line(width * 0.2, height * 0.5, width * 0.42, height * 0.22)
        canvas.line(width * 0.42, height * 0.22, width * 0.8, height * 0.8)

    drawing = as_form(writer, width, height, draw)
    _turn(drawing, turned, width, height)
    empty = as_form(writer, width, height, lambda canvas: _frame(canvas, box, width, height))
    states = {state: writer._add_object(drawing), "/Off": writer._add_object(empty)}
    box[NameObject("/AP")] = DictionaryObject(
        {
            NameObject("/N"): DictionaryObject(
                {NameObject(name): drawn for name, drawn in states.items()}
            )
        }
    )
