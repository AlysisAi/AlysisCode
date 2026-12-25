"""Read visible Word text and its explicit external references without following links."""

from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from .source_links import MAX_URL, source_url

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
HYPERLINK_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
MAX_LINK_CHARACTERS = 1_000_000
M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
# Run content that stands for a character, as Word shows it.
RUN_CHARACTERS = {
    W + "tab": "\t",
    W + "ptab": "\t",
    W + "br": "\n",
    W + "cr": "\n",
    W + "noBreakHyphen": "-",
}
# Where a paragraph points to a note or comment that is kept in another part of the file.
NOTE_REFERENCES = {
    W + "footnoteReference": "footnote",
    W + "endnoteReference": "endnote",
    W + "commentReference": "comment",
}
# Symbol fonts keep pictures at the codes of ordinary letters, so a symbol's code means nothing
# without its font. These are the ones that carry meaning in a document: ticks, boxes, signs.
_SYMBOLS = {
    "wingdings": {
        0x6E: "■",
        0x6F: "□",
        0x71: "❑",
        0x72: "❒",
        0x78: "☒",
        0xA7: "▪",
        0xA8: "☐",
        0xD8: "➢",
        0xE0: "→",
        0xFB: "✗",
        0xFC: "✓",
        0xFD: "☒",
        0xFE: "☑",
    },
    "wingdings 2": {0x4F: "✗", 0x50: "✓", 0x51: "☒", 0x52: "☑", 0x53: "☒", 0x54: "☒", 0xA3: "☐"},
    "symbol": {
        0xA3: "≤",
        0xA5: "∞",
        0xAE: "→",
        0xB0: "°",
        0xB1: "±",
        0xB3: "≥",
        0xB4: "×",
        0xB7: "•",
        0xB8: "÷",
        0xB9: "≠",
        0xBB: "≈",
        0xD6: "√",
        0xE5: "∑",
        **dict(zip(range(0x61, 0x7B), "αβχδεφγηιϕκλμνοπθρστυϖωξψζ", strict=True)),
        **dict(zip(range(0x41, 0x5B), "ΑΒΧΔΕΦΓΗΙϑΚΛΜΝΟΠΘΡΣΤΥςΩΞΨΖ", strict=True)),
    },
}
# Equations keep their structure on one line: a fraction is (a)/(b), a power x^(2).
_MATH_OPEN = {
    M + "num": "(",
    M + "den": "/(",
    M + "sup": "^(",
    M + "sub": "_(",
    M + "rad": "√(",
}


def _field_url(instruction: str) -> str | None:
    """Accept a literal HYPERLINK field. Nested or unrecognised instructions stay text."""
    if len(instruction) > MAX_URL + 1024:
        return None
    try:
        tokens = shlex.split(instruction, posix=False)
    except ValueError:
        return None
    if not tokens or tokens[0].upper() != "HYPERLINK":
        return None
    address, anchor = "", ""
    args = iter(tokens[1:])
    for token in args:
        switch = token.lower()
        if switch in (r"\l", r"\o", r"\t", r"\*"):
            value = next(args, None)
            if value is None:
                return None
            if switch == r"\l":
                anchor = value.strip('"')
        elif switch in (r"\n", r"\m"):
            continue
        elif address or token.startswith("\\"):
            return None
        else:
            address = token.strip('"')
    return source_url(address, anchor)


def _symbol(node) -> str:
    """The character a w:sym shows, or a plain marker for a picture with no known meaning."""
    try:
        code = int(node.get(W + "char", ""), 16)
    except ValueError:
        return "[symbol]"
    if not 0xF000 <= code <= 0xF0FF and code > 0xFF:
        return chr(code) if code <= 0x10FFFF and chr(code).isprintable() else "[symbol]"
    known = _SYMBOLS.get(node.get(W + "font", "").casefold(), {})
    return known.get(code & 0xFF, "[symbol]")


def _form_choice(node) -> str:
    """What a form's tick box or list shows: Word draws it from these settings, not from text."""
    box = node.find(f"{W}ffData/{W}checkBox")
    if box is not None:
        ticked = box.find(W + "checked")
        if ticked is None:
            ticked = box.find(W + "default")
        off = ticked is None or ticked.get(W + "val", "1") in ("0", "false", "off")
        return "☐" if off else "☒"
    choices = node.find(f"{W}ffData/{W}ddList")
    if choices is not None:
        entries = [entry.get(W + "val", "") for entry in choices.iter(W + "listEntry")]
        chosen = choices.find(W + "result")
        if chosen is None:
            chosen = choices.find(W + "default")
        index = chosen.get(W + "val", "0") if chosen is not None else "0"
        if index.isdigit() and int(index) < len(entries):
            return entries[int(index)]
    return ""


@dataclass
class _Field:
    instruction: list[str] = field(default_factory=list)
    start: int | None = None
    nested_instruction: bool = False


@dataclass(frozen=True)
class Reference:
    start: int
    end: int
    url: str


def paragraph_sources(
    paragraph, targets: Mapping[str, str], mark: Callable[[object], str | None] | None = None
) -> tuple[str, list[Reference]]:
    """Text and non-overlapping source spans in reading order for one paragraph.

    ``mark`` gives the text to show for a reference to a note or comment kept elsewhere.
    """
    from lxml import etree

    chunks: list[str] = []
    references: list[Reference] = []
    fields: list[_Field] = []
    containers: list[tuple[int, str | None]] = []
    length = 0
    link_characters = 0

    def reference(start: int, url: str | None) -> None:
        nonlocal link_characters
        # When fields contain another link, its more specific source wins.
        if not url or start == length or (references and start < references[-1].end):
            return
        link_characters += len(url)
        if link_characters > MAX_LINK_CHARACTERS:
            raise ValueError("Word paragraph exceeds the source URL character limit")
        references.append(Reference(start, length, url))

    def add(text: str) -> None:
        nonlocal length
        chunks.append(text)
        length += len(text)

    walk = etree.iterwalk(paragraph, events=("start", "end"))
    for event, node in walk:
        tag = node.tag
        if event == "end":
            if tag in (W + "hyperlink", W + "fldSimple"):
                reference(*containers.pop())
            elif tag in _MATH_OPEN and next(node.iter(M + "t"), None) is not None:
                add(")")
            continue
        if (tag == W + "p" and node is not paragraph) or tag == W + "moveFrom":
            walk.skip_subtree()  # tracked: this text now stands where it was moved to
        elif tag == W + "hyperlink":
            url = source_url(targets.get(node.get(R + "id")), node.get(W + "anchor", ""))
            containers.append((length, url))
        elif tag == W + "fldSimple":
            containers.append((length, _field_url(node.get(W + "instr", ""))))
        elif tag == W + "fldChar":
            kind = node.get(W + "fldCharType")
            if kind == "begin":
                if fields and fields[-1].start is None:
                    fields[-1].nested_instruction = True
                fields.append(_Field())
                add(_form_choice(node))
            elif kind == "separate" and fields and fields[-1].start is None:
                fields[-1].start = length
            elif kind == "end" and fields:
                closed = fields.pop()
                if closed.start is not None and not closed.nested_instruction:
                    reference(closed.start, _field_url("".join(closed.instruction)))
        elif tag == W + "instrText" and fields and fields[-1].start is None:
            fields[-1].instruction.append(node.text or "")
        elif tag == W + "sym" and node.getparent().tag == W + "r":
            add(_symbol(node))
        elif (tag == W + "t" or tag in RUN_CHARACTERS) and node.getparent().tag == W + "r":
            add((node.text or "") if tag == W + "t" else RUN_CHARACTERS[tag])
        elif mark is not None and tag in NOTE_REFERENCES:
            add(mark(node) or "")
        elif tag == M + "t":
            add(node.text or "")
        elif tag in _MATH_OPEN and next(node.iter(M + "t"), None) is not None:
            add(_MATH_OPEN[tag])
    return "".join(chunks), references


def annotated_paragraph(
    paragraph, targets: Mapping[str, str], mark: Callable[[object], str | None] | None = None
) -> str:
    text, references = paragraph_sources(paragraph, targets, mark)
    if not references:
        return text
    chunks = []
    start = 0
    for ref in references:
        chunks.append(text[start : ref.end])
        if text[ref.start : ref.end].strip() != ref.url:
            chunks.append(f" ({ref.url})")
        start = ref.end
    chunks.append(text[start:])
    return "".join(chunks)
