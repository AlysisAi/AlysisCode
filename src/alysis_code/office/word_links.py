"""Read visible Word text and its explicit external references without following links."""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from dataclasses import dataclass, field

from .source_links import MAX_URL, source_url

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
HYPERLINK_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
MAX_LINK_CHARACTERS = 1_000_000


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


def paragraph_sources(paragraph, targets: Mapping[str, str]) -> tuple[str, list[Reference]]:
    """Text and non-overlapping source spans in reading order for one paragraph."""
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

    walk = etree.iterwalk(paragraph, events=("start", "end"))
    for event, node in walk:
        tag = node.tag
        if event == "end":
            if tag in (W + "hyperlink", W + "fldSimple"):
                reference(*containers.pop())
            continue
        if tag == W + "p" and node is not paragraph:
            walk.skip_subtree()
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
            elif kind == "separate" and fields and fields[-1].start is None:
                fields[-1].start = length
            elif kind == "end" and fields:
                closed = fields.pop()
                if closed.start is not None and not closed.nested_instruction:
                    reference(closed.start, _field_url("".join(closed.instruction)))
        elif tag == W + "instrText" and fields and fields[-1].start is None:
            fields[-1].instruction.append(node.text or "")
        elif tag in (W + "t", W + "tab", W + "br", W + "cr") and node.getparent().tag == W + "r":
            text = (node.text or "") if tag == W + "t" else "\t" if tag == W + "tab" else "\n"
            chunks.append(text)
            length += len(text)
    return "".join(chunks), references


def annotated_paragraph(paragraph, targets: Mapping[str, str]) -> str:
    text, references = paragraph_sources(paragraph, targets)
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
