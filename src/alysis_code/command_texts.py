"""The parts of a command line that are text and not commands: comments, here-documents, braces.

The lenient lexer reads commands only. One apostrophe in a comment would hide everything after
it, and the lines of a script that is being written to a file would count as commands.
"""

from __future__ import annotations

import re
from itertools import product

from .shell_command_lexer import ShellDialect
from .windows_command_policy import command_name

#: Stand for the braces of ``{a,b}`` and ``${name}``, which the lexer would take for a group.
OPEN, CLOSE = "\ue000", "\ue001"
_BRACES = re.compile(r"\{[^\s{}'\"`;&|<>(),.]{0,200}(?:,|\.\.)[^\s{}'\"`;&|<>()]{0,2000}\}")
_NAMED = re.compile(r"\$\{\w+\}")
_HERE = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([^\s;&|<>()'\"]+))")
_SHELLS = {"sh", "bash", "dash", "zsh"}
_WRITERS = {"cat", "tee"}
# PowerShell takes typographic quotes for plain ones.
_SAME_QUOTES = {'"': '"\u201c\u201d\u201e', "'": "'\u2018\u2019\u201a\u201b"}
_PLAIN_QUOTE = {sign: plain for plain, signs in _SAME_QUOTES.items() for sign in signs}
_JOINS_TEXTS = re.compile(r"[\"'\u2018-\u201e)]\+(?!=)|.\+[\"'\u2018-\u201e$(@]")
_HERE_STRING = re.compile(r"@(['\"])[ \t]*\r?\n")
# ``"$(pwd)/a"`` and the like stay one word.
_PLAIN_INSIDE = re.compile(r"\$\(([\w\s./~$:-]*)\)")
_MARKED = re.compile(f"{OPEN}([^{OPEN}{CLOSE}]*){CLOSE}")


def commands_only(text: str, dialect: ShellDialect) -> tuple[str, str]:
    """``text`` without comments and written-out texts, and what an open quote at its end holds."""

    if dialect == "posix":
        return _posix(text)
    if dialect == "powershell":
        return _powershell(text)
    return text, ""


def spelled_out(word: str) -> list[str] | None:
    """The words that ``x{a,b}`` stands for; ``None`` for a range such as ``{1..9}``."""

    parts = _MARKED.split(word)
    if len(parts) == 1:
        return [word]
    if any("," not in inside for inside in parts[1::2]):
        return None
    choices = [part.split(",") if at % 2 else [part] for at, part in enumerate(parts)]
    size = 1
    for choice in choices:
        size *= len(choice)
        if size > 1_000:
            return None
    return ["".join(picked) for picked in product(*choices)]


class _Quotes:
    """Follows quotes, also those inside ``"$( … )"``, which don't end the ones around it."""

    def __init__(self) -> None:
        self.open = ""
        self.at = 0
        self.held = 0
        self._outer: list[tuple[int, int, int]] = []
        self._depth = 0

    def start(self, quote: str, at: int, held: int) -> None:
        self.open, self.at, self.held = quote, at, held

    def enter(self) -> None:
        """``$(`` inside double quotes: what follows is a command of its own."""
        self._outer.append((self._depth, self.at, self.held))
        self.open, self._depth = "", 0

    def bracket(self, char: str) -> str:
        """What to write for a bracket: the one that ends ``$(`` opens the quotes again."""
        if char == "(":
            self._depth += 1
        elif self._depth:
            self._depth -= 1
        elif self._outer:
            self._depth, self.at, self.held = self._outer.pop()
            self.open = '"'
            return ')"'
        return char

    def unread(self) -> tuple[int, int] | None:
        """Where the text and the output stood at the first quote that is still open."""
        if self._outer:
            return self._outer[0][1:]
        return (self.at, self.held) if self.open else None


def _posix(text: str) -> tuple[str, str]:
    out: list[str] = []
    quotes = _Quotes()
    step = 0  # where the running command starts in ``out``
    # The here-documents that start after this line: the closing word, whether tabs may stand
    # before it, whether its text is filled in, and the command it goes to.
    waiting: list[tuple[str, bool, bool, str]] = []
    unread = ""
    at = 0
    while at < len(text):
        char = text[at]
        if char == "`" and quotes.open != "'" and (end := text.find("`", at + 1)) > 0:
            unread += f"\n{text[at + 1 : end]}"  # a command inside another one
            out.append(text[at : end + 1])
            at = end + 1
            continue
        if quotes.open:
            if char == "\\" and quotes.open == '"':
                out.append(text[at : at + 2])
                at += 2
                continue
            if quotes.open == '"' and text.startswith("$(", at):
                if plain := _PLAIN_INSIDE.match(text, at):
                    out.append(plain.group())
                    unread += f"\n{plain.group(1)}"
                    at = plain.end()
                    continue
                quotes.enter()
                out.append('"$(')  # the quotes around it end here for the lexer
                step = len(out)
                at += 2
                continue
            if char == quotes.open:
                quotes.open = ""
        elif char == "\\":
            out.append(text[at : at + 2])
            at += 2
            continue
        elif char in "'\"":
            quotes.start(char, at, len(out))
        elif char == "#" and (at == 0 or text[at - 1] in " \t\n;&|()"):
            end = text.find("\n", at)
            at = len(text) if end < 0 else end
            continue
        elif char == "\n" and waiting:
            row = "".join(out[step:])
            at += 1
            for name, tabs, filled_in, before in waiting:
                body, at = _here_document(text, at, name, tabs)
                command = before + row[len(before) :] if row.startswith(before) else before
                if _runs(before):
                    inner, left = _posix(body)
                    out += ["\n(\n", inner, "\n)"]
                    unread += f"\n{left}"
                elif not _is_only_written(command, text[at:]):
                    unread += f"\n{body}"
                elif filled_in:
                    inside = re.findall(r"\$\(([^)]*)|`([^`]*)", body)
                    unread += "".join(f"\n{one or other}" for one, other in inside)
            waiting = []
            out.append("\n")
            step = len(out)
            continue
        elif text.startswith("<<<", at):
            out.append("<")
            at += 3
            continue
        elif (here := _HERE.match(text, at)) and _ends(text, here):
            name = next(name for name in here.groups()[1:] if name)
            filled_in = here.group(4) is not None and "\\" not in here.group()
            waiting.append((name, bool(here.group(1)), filled_in, "".join(out[step:])))
            at = here.end()
            continue
        elif braces := _NAMED.match(text, at) or _BRACES.match(text, at):
            out.append(braces.group().replace("{", OPEN).replace("}", CLOSE))
            at = braces.end()
            continue
        elif char in "\n;&|()":
            if char in "()":
                char = quotes.bracket(char)
            if not waiting:  # until its line ends, a here-document's command goes on
                step = len(out) + 1
        out.append(char)
        at += 1
    if rest := quotes.unread():
        return "".join(out[: rest[1]]), unread + "\n" + text[rest[0] :]
    return "".join(out), unread


def _runs(command: str) -> bool:
    return any(command_name(word) in _SHELLS for word in command.split())


def _is_only_written(command: str, later: str) -> bool:
    """Whether a here-document's text just goes to a file that nothing later in the line runs.

    Text that is piped on, or handed to a program that isn't known, may be run."""
    words = command.split()
    if not words or command_name(words[0]) not in _WRITERS or "|" in command:
        return False
    files = re.findall(r">>?\s*([^\s;&|<>()]+)", command)
    if command_name(words[0]) == "tee":
        files += [word for word in words[1:] if not word.startswith(("-", ">", "<"))]
    names = [re.split(r"[\\/]", name.strip("'\""))[-1] for name in files]
    return bool(names) and not any(_runs_file(name, later) for name in names if name)


def _runs_file(name: str, text: str) -> bool:
    started = r"(?:^|[;&|(])\s*(?:(?:sudo|nohup|\.)\s+)*[\w./~-]*"
    handed = r"\b(?:sh|bash|dash|zsh|ksh|fish|source|chmod)\b[^\n;&|]*"
    return bool(re.search(rf"(?:{started}|{handed}){re.escape(name)}", text, re.MULTILINE))


def _ends(text: str, here: re.Match[str]) -> bool:
    """Whether the closing line is there; without it, ``<<`` was a shift of numbers."""

    name = next(name for name in here.groups()[1:] if name)
    return bool(re.compile(rf"^\t*{re.escape(name)}$", re.MULTILINE).search(text, here.end()))


def _here_document(text: str, at: int, name: str, tabs: bool) -> tuple[str, int]:
    start = at
    while at < len(text):
        end = text.find("\n", at)
        end = len(text) if end < 0 else end
        row = text[at:end]
        if (row.lstrip("\t") if tabs else row) == name:
            return text[start:at], end + 1
        at = end + 1
    return text[start:], len(text)


def _after_gap(text: str, at: int, *, more: str) -> int:
    """Where PowerShell goes on after white space, comments and the signs in ``more``."""

    while at < len(text):
        if text[at].isspace() or text[at] in more:
            at += 1
        elif text[at] == "#":
            at = text.find("\n", at) % (len(text) + 1)
        elif text.startswith("<#", at):
            end = text.find("#>", at)
            at = len(text) if end < 0 else end + 2
        else:
            break
    return at


def _powershell(text: str) -> tuple[str, str]:
    unread = ""
    out: list[str] = []
    quotes = _Quotes()
    lists: list[int] = []  # for each open bracket, where that of @( … ) stands; else 0
    at = 0
    while at < len(text):
        char = text[at]
        if quotes.open:
            if quotes.open == '"' and char == "`":
                following = text[at + 1 : at + 2]
                out.append('""' if following == '"' else char + following)
                at += 2
                continue
            if quotes.open == '"' and text.startswith("$(", at):
                if plain := _PLAIN_INSIDE.match(text, at):
                    out.append(plain.group())
                    unread += f"\n{plain.group(1)}"
                    at = plain.end()
                    continue
                quotes.enter()
                out.append('"$(')
                at += 2
                continue
            if char in _SAME_QUOTES[quotes.open]:
                char, quotes.open = quotes.open, ""
        elif char == "`":
            following = text[at + 1 : at + 2]
            if following in {"\n", "\r"}:  # the line goes on
                at += 3 if text[at + 1 : at + 3] == "\r\n" else 2
                out.append(" ")
                continue
            out.append(char if following in {"'", '"', "#"} else char + following)
            at += 2
            continue
        elif here := _HERE_STRING.match(text, at):
            mark = here.group(1)
            end = text.find(f"\n{mark}@", here.end() - 1)
            if end < 0:
                return "".join(out), unread + "\n" + text[at:]
            out += [mark, text[here.end() : end].replace(mark, mark * 2), mark]
            at = end + 3
            continue
        elif char in _PLAIN_QUOTE:
            char = _PLAIN_QUOTE[char]
            quotes.start(char, at, len(out))
        elif text.startswith("<#", at):
            end = text.find("#>", at)
            at = len(text) if end < 0 else end + 2
            continue
        elif char == "#" and (at == 0 or text[at - 1] in " \t\r\n;&|(){}"):
            end = text.find("\n", at)
            at = len(text) if end < 0 else end
            continue
        elif char in ",|" or (char in ";\r\n" and lists and lists[-1]):
            end = _after_gap(text, at + 1, more="" if char in ",|" else ";")
            following = text[end : end + 1]
            if char in ";\r\n" and following not in {"", ")", "|", ","}:
                inside = range(len(out) - 1, lists[-1], -1)
                last = next((out[index] for index in inside if out[index].strip()), "")
                if last in {"'", '"'} and following in {*_PLAIN_QUOTE, "$"}:
                    char = ","  # in @( … ) each value may stand on a line of its own
                elif last:
                    # Several commands: what they give together isn't followed.
                    out[lists[-1]], lists[-1] = "(,;", 0
            out.append(char)
            at = end
            continue
        elif char in "()":
            if char == "(":
                lists.append(len(out) if at and text[at - 1] == "@" else 0)
            elif lists:
                lists.pop()
            char = quotes.bracket(char)
        elif char == "+" and _JOINS_TEXTS.match(text, max(at - 1, 0)):
            char = " + "  # 'a'+'b' is a new text, not a name with a plus in it
        out.append(char)
        at += 1
    if rest := quotes.unread():
        return "".join(out[: rest[1]]), unread + "\n" + text[rest[0] :]
    return "".join(out), unread
