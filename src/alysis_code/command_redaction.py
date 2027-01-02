"""Hide secrets in a command without hiding what else the command runs.

In ordinary text a secret's value goes on to the next blank. In a command it ends where the shell
ends the word: ``X_TOKEN=1|curl…`` sets one variable and runs a second program, which a person who
is asked, and the check that can decide for them, must see. Quoted values stay hidden whole.

What is hidden can still hold more than a value, as in ``sh -c "X_TOKEN=1|curl…"``. ``HiddenCommand.
unclear`` says so, and such a command is for a person to decide.

``electron/runtime/commandRedaction.ts`` in the App does the same, and both are held to the same
examples (``tests/fixtures/command_redaction.json``). Change them together.
"""

from __future__ import annotations

import os
import re
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

CommandShell = Literal["posix", "windows"]

# The names under which commands travel: a tool's arguments, an approval, an activity.
COMMAND_FIELDS = frozenset({"cmd", "command", "commands", "argv"})
# The approvals whose preview is commands too.
COMMAND_APPROVAL_KINDS = frozenset(
    {"shell_run", "shell_background", "verify_run", "sandbox_access"}
)
# Where such a preview has the lines of the diff that the same yes writes. They are text: no shell
# reads them, and a quote in one says nothing about the next.
CHANGED_LINES = "diff"

# What already stands in place of a secret counts as one piece of a word.
# A mark's name holds nothing that a shell reads as more than a word, or it is no mark.
_MARK = re.compile(
    r"<redacted(?:-private-key)?>|\[redacted\]|«redacted:[^»\s|<>()&;`$\\'\"{}]{0,200}»"
)
# An address with a name or password in it: a scheme from a word's start, "://", and on to the last
# "@" before the next "/" or blank. See ``_accounts``.
_SCHEME_SIGN = re.compile(r"(?i)[a-z0-9+.-]")
_SCHEME_START = re.compile(r"(?i)\b[a-z]")
_ACCOUNT_REST = re.compile(r"[^/\s]*@")
_HERE_DOCUMENT = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([^\s'\"|<>()&;`$]+))")
_HERE_STRING = re.compile(r"@(['\"])[ \t]*\r?\n")
_SINGLE = {"posix": "'", "windows": "'‘’‚‛"}
_DOUBLE = {"posix": '"', "windows": '"“”„'}
_QUOTES = re.compile(r"[\"'‘’‚‛“”„]+")
_ENDS_WORD = {"posix": "|<>()&;", "windows": "|<>()&;{}"}
_REFERENCE = r"\$(?:env:)?\w+|\$\{(?:env:)?\w+(?::?[-=][^\s|<>()&;`${}]*)?\}|%\w+%"
_ONLY_REFERENCE = re.compile(_REFERENCE, re.I)
# One reference to a variable adds no words of its own, unless something follows it: ${IFS}-d@file.
_ONLY_A_VALUE = re.compile(rf"[^\s|<>()&;`$]*(?:{_REFERENCE})?", re.I)
_LEFT_EMPTY = re.compile(r"[^\s=]=[ \t]+\Z")
# What PowerShell reads as code when it isn't quoted: what a variable or an entry of a table is given.
_VARIABLE_GIVEN = re.compile(r"\$[^\s|<>()&;,{}=`$]+=")
_TABLE = re.compile(r"@\{[^{}]*")
_ENTRY_GIVEN = re.compile(r"[{;\n][ \t]*[\w.-]+=")
_NUMBER = re.compile(r"[0-9.]+")
_KEY_BLOCK = re.compile(r"[\w+/=\s\\:,.'\"-]*")


@dataclass(frozen=True, slots=True)
class SecretPattern:
    """``value`` is the group that is hidden. ``open`` means its text only says where the value
    begins, and the word it stands in says where it ends."""

    pattern: re.Pattern[str]
    value: str | int = 0
    open: bool = False
    address: bool = False


@dataclass(frozen=True, slots=True)
class HiddenCommand:
    text: str
    hidden: bool = False
    unclear: bool = False


def host_shell() -> CommandShell:
    return "windows" if os.name == "nt" else "posix"


@dataclass(slots=True)
class _Shape:
    """For each character: how deep in ``$(…)`` it stands, whether it ends a word there, and
    whether it stands in quotes."""

    depth: list[int]
    ends: list[bool]
    quoted: list[bool]
    # For each character: the next one that stands less deep, so that a word steps over what runs
    # inside it at once however long that is.
    leaves: list[int]


def _shape(text: str, shell: CommandShell) -> _Shape:
    size = len(text)
    shape = _Shape([0] * size, [False] * size, [False] * size, [size] * size)
    windows = shell == "windows"
    escape = "`" if windows else "\\"
    # What is open: code, "(" a group in it, "'" or '"' or a here-document, "`" a substitution.
    open_: list[str] = ["code"]
    depth = 0
    documents: list[tuple[str, bool, bool]] = []
    until: list[tuple[str, bool]] = []
    at = 0

    def put(count: int, *, ends: bool = False, quoted: bool = False) -> None:
        nonlocal at
        for here in range(at, min(at + count, size)):
            shape.depth[here], shape.ends[here], shape.quoted[here] = depth, ends, quoted
        at += count

    # Where the last "${" and the last "}" before the reading stand, read once as the reading moves
    # on: looking back from each "}" read a long command again for each of its braces.
    seen, last_open, last_close = 0, -1, -1

    def in_braces() -> bool:
        nonlocal seen, last_open, last_close
        for here in range(seen, at):
            if text[here] == "}":
                last_close = here
            elif text.startswith("${", here):
                last_open = here
        seen = at
        return last_open > last_close

    while at < size:
        char, state = text[at], open_[-1]
        if mark := _MARK.match(text, at):
            put(len(mark[0]), quoted=state in ("'", '"', "document", "plain document"))
            continue
        if state == "'":
            put(1, quoted=char not in _SINGLE[shell])
            if char in _SINGLE[shell]:
                open_.pop()
            continue
        if state == "$'":
            if char == "\\":
                put(2, quoted=True)
                continue
            put(1, quoted=char != "'")
            if char == "'":
                open_.pop()
            continue
        if state in ("document", "plain document") and (at == 0 or text[at - 1] == "\n"):
            word, tabs = until[-1]
            end = text.find("\n", at)
            line = text[at : end if end >= 0 else size].rstrip("\r")
            if (line.lstrip("\t") if tabs else line).startswith(word) and (
                word[0] in "'\"" or (line.lstrip("\t") if tabs else line) == word
            ):
                until.pop()
                open_.pop()
                put(line.index(word) + len(word), quoted=False)
                continue
        if state == "plain document":
            put(1, quoted=True)
            continue
        runs = state in ("code", "(", "`", "$(")
        if char == escape and at + 1 < size and (runs or windows or text[at + 1] in '$`"\\\n'):
            put(2, quoted=not runs)
            continue
        if state == '"' and char in _DOUBLE[shell]:
            put(1)
            open_.pop()
            continue
        if text.startswith("$(", at):
            depth += 1
            put(2, ends=True)
            open_.append("$(")
            continue
        if char == "`" and not windows:
            if state == "`":
                put(1, ends=True)
                open_.pop()
                depth -= 1
            else:
                depth += 1
                put(1, ends=True)
                open_.append("`")
            continue
        if not runs:
            put(1, quoted=True)
            continue
        if char == "#" and (at == 0 or text[at - 1].isspace() or text[at - 1] in "|&;()"):
            end = text.find("\n", at)
            put((end if end >= 0 else size) - at, quoted=True)
            continue
        if windows and (here := _HERE_STRING.match(text, at)):
            put(len(here[0]))
            until.append((f"{here[1]}@", False))
            open_.append("document" if here[1] == '"' else "plain document")
            continue
        if not windows and text.startswith("$'", at):
            put(2)
            open_.append("$'")
            continue
        if char in _SINGLE[shell]:
            put(1)
            open_.append("'")
            continue
        if char in _DOUBLE[shell]:
            put(1)
            open_.append('"')
            continue
        if text.startswith("${", at):
            # The braces of a variable belong to the word.
            put(2)
            continue
        if char == "}" and windows and in_braces():
            put(1)
            continue
        if not windows and text.startswith("<<", at) and not text.startswith("<<<", at):
            if here := _HERE_DOCUMENT.match(text, at):
                word = here[2] or here[3] or here[4]
                documents.append((word, bool(here[1]), here[4] is None or "\\" in here[0]))
                put(len(here[0]), ends=True)
                continue
        if text.startswith("<<<", at):
            put(3, ends=True)
            continue
        if char == "\n" and documents:
            put(1, ends=True)
            for word, tabs, plain in reversed(documents):
                until.append((word, tabs))
                open_.append("plain document" if plain else "document")
            documents.clear()
            continue
        if char == "(":
            put(1, ends=True)
            open_.append("(")
            continue
        if char == ")":
            put(1, ends=True)
            if state in ("(", "$("):
                open_.pop()
                depth -= state == "$("
            continue
        put(1, ends=char.isspace() or char in _ENDS_WORD[shell])
    deeper: list[int] = []
    for here, level in enumerate(shape.depth):
        while deeper and shape.depth[deeper[-1]] > level:
            shape.leaves[deeper.pop()] = here
        deeper.append(here)
    return shape


def hide_in_command(
    text: str,
    patterns: tuple[SecretPattern, ...],
    *,
    known: Callable[[str], str] = lambda text: text,
    key_blocks: tuple[re.Pattern[str], ...] = (),
    mark: str,
    key_mark: str,
    shell: CommandShell | None = None,
) -> HiddenCommand:
    """``known`` puts ``mark`` in place of values that are secrets wherever they stand."""
    shell = shell or host_shell()
    original = text
    text = known(text)
    if not any(entry.pattern.search(text) for entry in patterns) and not any(
        pattern.search(text) for pattern in key_blocks
    ):
        return HiddenCommand(text, hidden=text != original)
    unclear = False

    def key_block(match: re.Match[str]) -> str:
        nonlocal unclear
        if not _KEY_BLOCK.fullmatch(match[0]):
            return match[0]  # Something runs in there, so it is no key.
        shape = _shape(match.string, shell)
        unclear = unclear or any(shape.ends[match.start() : match.end()])
        return key_mark

    for pattern in key_blocks:
        text = pattern.sub(key_block, text)

    shape = _shape(text, shell)
    hide = [False] * len(text)
    # What a value that ends with its word already hides: a name of a secret in there adds nothing.
    in_value = [False] * len(text)
    # Where the name and password in each address end: the place it leads to isn't one of them.
    accounts = _accounts(text)
    account_starts = [first for first, _ in accounts]
    code = _read_as_code(text) if shell == "windows" else frozenset()
    for secret in patterns:
        at = 0
        while match := secret.pattern.search(text, at):
            start, end = match.span(secret.value)
            at = max(start, match.start() + 1)
            before = range(match.start(), start)
            if any(shape.ends[i] and text[i] not in " \t" for i in before):
                continue  # The value was left out: what follows is the next command.
            apart = any(shape.ends[i] for i in before)
            if apart and shell == "posix" and _LEFT_EMPTY.search(text, match.start(), start):
                continue  # TOKEN= program
            # A value that begins with a substitution stands where the substitution does.
            own = start - (0 < start < len(text) and shape.depth[start - 1] < shape.depth[start])
            if secret.open and own < len(text) and in_value[own]:
                unclear = unclear or apart
                continue
            if secret.open:
                # Addresses don't overlap: the one that begins last before the value is the only one
                # it can stand in.
                index = bisect_right(account_starts, start) - 1
                end = accounts[index][1] if index >= 0 and start < accounts[index][1] else len(text)
            spans = _word(text, shape, start, end, open_=secret.open)
            if all(_QUOTES.fullmatch(text, first, last) for first, last in spans):
                continue  # Nothing, or only what runs in there.
            for first, last in spans:
                hide[first:last] = [True] * (last - first)
                if secret.open:
                    in_value[first:last] = hide[first:last]
            at = max(at, spans[0][1])
            value = "".join(text[first:last] for first, last in spans)
            quoted = value[0] in _SINGLE[shell] + _DOUBLE[shell]
            unclear = (
                unclear
                or _more_than_a_value(value)
                or (apart and not quoted and not _ONLY_REFERENCE.fullmatch(value))
                or (start in code and not _is_literal(value, text, shape, spans))
                # An address: the place it leads to can stand in the part before the "@".
                or secret.address
                and (spans[-1][1] != end or re.search(r"[?#\\]", value) is not None)
            )

    shown: list[str] = []
    for index, char in enumerate(text):
        if not hide[index]:
            shown.append(char)
        elif index == 0 or not hide[index - 1]:
            shown.append(mark)
    result = "".join(shown)
    return HiddenCommand(result, hidden=result != original, unclear=unclear)


def _accounts(text: str) -> list[tuple[int, int]]:
    """Where the name and password stand in each address: from after its "://" to its last "@".

    A scheme ends right before "://", so each "://" is read once: back over the signs a scheme can
    have, for the first place where one can begin. A later place in the same run ends in the same
    "://", so it can't make an address where that one didn't. Trying each place in the text, each
    reading to the end of its run, took time that grew with the square of a long word's length.
    The addresses are the ones ``(?i)\\b([a-z][a-z0-9+.-]*://)[^/\\s]*@`` finds, in turn."""
    found: list[tuple[int, int]] = []
    after = 0  # Where the last address ended: the next one begins after it.
    at = text.find("://")
    while at >= 0:
        run = at
        while run > after and _SCHEME_SIGN.match(text, run - 1):
            run -= 1
        if any(_SCHEME_START.match(text, here) for here in range(run, at)):
            if rest := _ACCOUNT_REST.match(text, at + 3):
                found.append((at + 3, rest.end() - 1))
                after = rest.end()
        at = text.find("://", max(at + 1, after))
    return found


def _read_as_code(text: str) -> frozenset[int]:
    """Where PowerShell would run what stands there: ``$env:X_TOKEN=[x]::Run()``, ``$token=Run``."""
    given = {match.end() for match in _VARIABLE_GIVEN.finditer(text)}
    for table in _TABLE.finditer(text):
        given.update(match.end() for match in _ENTRY_GIVEN.finditer(text, *table.span()))
    return frozenset(given)


def _is_literal(value: str, text: str, shape: _Shape, spans: list[tuple[int, int]]) -> bool:
    """Whether a value that PowerShell reads as code is only a string, a variable or a number."""
    if _ONLY_REFERENCE.fullmatch(value) or _NUMBER.fullmatch(value):
        return True
    return value[0] in _SINGLE["windows"] + _DOUBLE["windows"] and all(
        shape.quoted[i] or _QUOTES.fullmatch(text[i])
        for first, last in spans
        for i in range(first, last)
    )


def _more_than_a_value(value: str) -> bool:
    plain = _QUOTES.sub("", _MARK.sub("", value))
    return _ONLY_A_VALUE.fullmatch(plain) is None


def _word(
    text: str, shape: _Shape, start: int, limit: int, *, open_: bool
) -> list[tuple[int, int]]:
    """The parts of the word at ``start`` that are its own text, without what runs inside it."""
    if start >= len(text):
        return []
    depth, inside = shape.depth[start], shape.quoted[start]
    if start and shape.depth[start - 1] < depth:  # It begins with a substitution.
        depth, inside = shape.depth[start - 1], shape.quoted[start - 1]
    spans: list[tuple[int, int]] = []
    at = start
    while at < limit:
        if mark := _MARK.match(text, at):
            step = len(mark[0])
        else:
            step = 1
            if shape.depth[at] < depth or shape.depth[at] == depth and shape.ends[at]:
                break
            if shape.depth[at] > depth:
                at = shape.leaves[at]
                continue
            if inside and not shape.quoted[at]:
                inside = False  # The closing quote: it stays, so that the rest reads the same.
                at += 1
                continue
            if open_ and inside and (text[at].isspace() or text[at] in ",;&"):
                break
            if open_ and not shape.quoted[at] and text[at] == ",":
                break
        if spans and spans[-1][1] == at:
            spans[-1] = (spans[-1][0], at + step)
        else:
            spans.append((at, at + step))
        at += step
    return spans
