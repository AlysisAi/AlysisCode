"""What CommonMark leaves as plain text in a document, and a reader expects to work.

It closes ``**`` after punctuation only when a space or more punctuation follows. Chinese, Japanese
and Korean put the next word right there (``**注意：**请先付款``), so the stars stayed in the text and
nothing was bold. An address written on its own (https://example.com) was no link. And ``<br>``, the
only way to write a line break in a cell of a table, was HTML and stayed in the text too.
"""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from markdown_it import MarkdownIt


# Full-width punctuation ends an address, which Chinese and Japanese text puts no space after.
_ADDRESS = re.compile(
    r"(?<![A-Za-z0-9_@/.])(?:https?://|www\.)[^\s<>\"，。；：！？、（）【】「」『』《》]+", re.I
)

#: The sign for a line break, with the spaces around it.
LINE_BREAK = re.compile(r"[ \t]*<br[ \t]*/?>[ \t]*", re.I)


def _is_cjk(char: str) -> bool:
    # Emoji are as wide as these characters, but are no writing.
    return (
        bool(char.strip())
        and unicodedata.east_asian_width(char) in ("W", "F", "H")
        and unicodedata.category(char) != "So"
    )


def with_cjk_emphasis(parser: MarkdownIt) -> MarkdownIt:
    """Let ``*`` beside such a character open before, and close after, anything but a space."""
    from markdown_it.rules_inline import StateInline, emphasis

    def tokenize(state: StateInline, silent: bool) -> bool:
        start, known = state.pos, len(state.delimiters)
        if not emphasis.tokenize(state, silent):
            return False
        stars = state.delimiters[known:]
        if state.src[start] == "*" and stars:
            before = state.src[start - 1 : start] or " "
            after = state.src[state.pos : state.pos + 1] or " "
            if _is_cjk(before) or _is_cjk(after):
                for star in stars:
                    star.open = bool(after.strip())
                    star.close = bool(before.strip())
        return True

    parser.inline.ruler.at("emphasis", tokenize)
    return parser


def _addresses(text: str) -> list[tuple[int, int]]:
    """Where the addresses of a text start and end, without the punctuation of its sentence."""
    found = []
    for match in _ADDRESS.finditer(text):
        address = match[0]
        while True:
            shorter = address.rstrip(".,;:!?'*_~…”’»")
            if shorter.endswith((")", "]")):
                pair = "()" if shorter[-1] == ")" else "[]"
                if shorter.count(pair[1]) > shorter.count(pair[0]):
                    shorter = shorter[:-1]
            if shorter == address:
                break
            address = shorter
        if re.search(r"\w", re.sub(r"^(?:https?://|www\.)", "", address, flags=re.I)):
            found.append((match.start(), match.start() + len(address)))
    return found


def with_line_breaks(parser: MarkdownIt) -> MarkdownIt:
    """Make ``<br>`` a line break. The break keeps in ``markup`` how it was written."""

    def line_break(state, silent: bool) -> bool:
        written = LINE_BREAK.match(state.src, state.pos)
        if state.src[state.pos] != "<" or not written:
            return False
        if not silent:
            words = state.pending.rstrip(" \t")
            before, state.pending = state.pending[len(words) :], words
            state.push("hardbreak", "br", 0).markup = before + written[0]
        state.pos = written.end()
        return True

    parser.inline.ruler.before("autolink", "line_break", line_break)
    return parser


def with_bare_links(parser: MarkdownIt) -> MarkdownIt:
    """Make an address written on its own (https://…, www.…) a link."""
    from markdown_it.token import Token

    def link(state) -> None:
        for block in state.tokens:
            if block.type != "inline" or not block.children:
                continue
            children: list[Token] = []
            inside = 0
            for token in block.children:
                inside += {"link_open": 1, "link_close": -1}.get(token.type, 0)
                places = _addresses(token.content) if token.type == "text" and not inside else []
                done = 0
                for start, end in places:
                    address = token.content[start:end]
                    if start > done:
                        children.append(Token("text", "", 0, content=token.content[done:start]))
                    href = address if "://" in address[:8] else f"http://{address}"
                    children.append(Token("link_open", "a", 1, attrs={"href": href}))
                    children.append(Token("text", "", 0, content=address))
                    children.append(Token("link_close", "a", -1))
                    done = end
                if not places:
                    children.append(token)
                elif done < len(token.content):
                    children.append(Token("text", "", 0, content=token.content[done:]))
            block.children = children

    parser.core.ruler.push("bare_links", link)
    return parser
