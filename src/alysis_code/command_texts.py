"""The parts of a command line that are text and not commands: comments, here-documents, braces.

The lenient lexer reads commands only. One apostrophe in a comment would hide everything after
it, and the lines of a script that is being written to a file would count as commands.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from itertools import product
from math import prod

from .shell_command_lexer import ShellDialect
from .windows_command_policy import command_name

#: Stand for the braces of ``{a,b}`` and ``${name}``, which the lexer would take for a group.
OPEN, CLOSE = "\ue000", "\ue001"
_NEXT = "\ue002"  # the comma between two items of ``{a,b}``, unlike one in quotes
_NAMED = re.compile(r"\$\{\w+\}")
# ``${name}`` that means the same as ``$name``; PowerShell also has ``${env:name}``.
_NAMED_PLAINLY = re.compile(r"\$\{((?:env:)?\w+)\}(?![\w:.\[])", re.IGNORECASE)
_HERE = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([^\s;&|<>()'\"]+))")
_SHELLS = {"sh", "bash", "dash", "zsh"}
_WRITERS = {"cat", "tee"}
#: Programs that only look at, copy or move a file they are given, and never run it.
_ONLY_LOOK = {
    "cat",
    "cmp",
    "cp",
    "diff",
    "echo",
    "file",
    "grep",
    "head",
    "less",
    "ls",
    "md5sum",
    "more",
    "mv",
    "printf",
    "readlink",
    "realpath",
    "rg",
    "sha1sum",
    "sha256sum",
    "shasum",
    "stat",
    "tail",
    "touch",
    "wc",
}
#: Programs that delete, copy or show a file they are given, beside those above.
_ONLY_HANDLE = {
    *("chmod", "chown", "copy", "copy-item", "cpi", "del", "erase", "gc", "get-content", "ln"),
    *("mi", "mkdir", "move", "move-item", "rd", "remove-item", "ren", "rename", "rename-item"),
    *("ri", "rm", "rmdir", "rni", "shred", "trash", "trash-put", "type", "unlink"),
    # PowerShell and cmd: list, look up or search files.
    *("dir", "findstr", "gci", "get-childitem", "get-filehash", "get-item", "gi"),
    *("measure-object", "select-object", "select-string", "sls", "test-path"),
}
#: ``git`` steps that run no hook.
_GIT_ONLY_LOOKS = {"add", "blame", "diff", "grep", "log", "ls-files", "show", "status"}
#: Programs that run a file they find on their own, without being given its name.
_FIND_THEIR_FILE = {"gmake", "just", "make"}
# PowerShell takes typographic quotes for plain ones.
_SAME_QUOTES = {'"': '"\u201c\u201d\u201e', "'": "'\u2018\u2019\u201a\u201b"}
_PLAIN_QUOTE = {sign: plain for plain, signs in _SAME_QUOTES.items() for sign in signs}
_JOINS_TEXTS = re.compile(r"[\"'\u2018-\u201e)]\+(?!=)|.\+[\"'\u2018-\u201e$(@]")
_HERE_STRING = re.compile(r"@(['\"])[ \t]*\r?\n")
# ``"$(pwd)/a"`` and the like stay one word.
_PLAIN_INSIDE = re.compile(r"\$\(([\w\s./~$:-]*)\)")
_MARKED = re.compile(f"{OPEN}([^{OPEN}{CLOSE}]*){CLOSE}")

# How a command writes the home folder and the folder it is in.
HOME_SPELLINGS = re.compile(
    r"^(?:~|\$home|\$\{home\}|\$env:userprofile|%userprofile%|\$env:homedrive\$env:homepath"
    r"|%homedrive%%homepath%)(?=$|[\\/])",
    re.IGNORECASE,
)
CWD_SPELLINGS = re.compile(r"^(?:\$pwd|\$\{pwd\}|%cd%|\$\(pwd\)|`pwd`)(?=$|[\\/])", re.IGNORECASE)


def commands_only(text: str, dialect: ShellDialect) -> tuple[str, str]:
    """``text`` without comments and written-out texts, and what an open quote at its end holds."""

    if dialect == "posix":
        return _posix(text)
    if dialect == "powershell":
        return _powershell(text)
    return text, ""


def spelled_out(word: str) -> list[str] | None:
    """The words that ``x{a,b}`` stands for; ``None`` for a range such as ``{1..9}``."""

    words = [word]
    while any(OPEN in each for each in words):  # a list can stand in another one
        meant: dict[str, None] = {}
        for each in words:
            parts = _MARKED.split(each)
            if any(_NEXT not in inside for inside in parts[1::2]):
                return None
            choices = [part.split(_NEXT) if at % 2 else [part] for at, part in enumerate(parts)]
            if len(meant) + prod(map(len, choices)) > 1_000:
                return None
            meant.update(dict.fromkeys(map("".join, product(*choices))))
        words = list(meant)
    return words


def _list_ends(text: str, start: int) -> tuple[dict[int, int], int]:
    """Where each list such as ``{a,b}`` in the word at ``start`` begins and ends, and the word.

    In a shell a group's brace stands apart from its words, and a list's never does.
    """

    ends: dict[int, int] = {}
    begun: list[tuple[int, bool]] = []  # each brace still open, and whether it is a list
    quote = ""
    at = start
    while at < len(text):
        char = text[at]
        if char == "\\" and quote != "'":
            at += 2
            continue
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char in " \t\n;&|<>()`":
            break
        elif char == "{":
            begun.append((at, False))
        elif char == "}" and begun:
            begin, several = begun.pop()
            if several:
                ends[begin] = at + 1
        elif begun and (char == "," or text.startswith("..", at)):
            begun[-1] = (begun[-1][0], True)
        at += 1
    return ends, at


def _marked_list(text: str) -> str:
    """A list ``{a,b}`` with its own braces and commas marked, unlike those in quotes."""

    marks = {"{": OPEN, "}": CLOSE, ",": _NEXT}
    out: list[str] = []
    quote = ""
    at = 0
    while at < len(text):
        char = text[at]
        if char == "\\" and quote != "'":
            out.append(text[at : at + 2])
            at += 2
            continue
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        else:
            char = marks.get(char, char)
        out.append(char)
        at += 1
    return "".join(out)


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
    lists: dict[int, int] = {}  # where a list in braces starts and ends, in the text up to
    looked_to = 0
    at = 0
    while at < len(text):
        char = text[at]
        if char == "`" and quotes.open != "'" and (end := text.find("`", at + 1)) > 0:
            inside = text[at + 1 : end]
            unread += f"\n{inside}"  # a command inside another one
            # What it gives is part of one word, whatever stands in it.
            out.append(f"`{inside if inside.isalpha() else ''}`")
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
                rest = row[len(before) :] if row.startswith(before) else ""
                command = before + rest
                if _runs(before):
                    inner, left = _posix(body)
                    out += ["\n(\n", inner, "\n)"]
                    unread += f"\n{left}"
                elif not _is_only_written(command, f"{rest}\n{text[at:]}"):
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
        elif plain := _NAMED_PLAINLY.match(text, at):
            out.append(f"${plain.group(1)}")
            at = plain.end()
            continue
        elif named := _NAMED.match(text, at):
            out.append(named.group().replace("{", OPEN).replace("}", CLOSE))
            at = named.end()
            continue
        elif char == "{":
            if at >= looked_to:
                lists, looked_to = _list_ends(text, at)
            if at in lists:
                out.append(_marked_list(text[at : lists[at]]))
                at = lists[at]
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
    """Whether a here-document's text just goes to a file that nothing after it may run.

    ``later`` is the rest of the document's own line, then everything after the document. Text
    that is piped on, or handed to a program that isn't known, may be run."""
    words = command.split()
    if not words or command_name(words[0]) not in _WRITERS or "|" in command:
        return False
    files = [name.strip("'\"") for name in re.findall(r">>?\s*([^\s;&|<>()]+)", command)]
    if command_name(words[0]) == "tee":
        files += [word.strip("'\"") for word in words[1:] if not word.startswith(("-", ">", "<"))]
    names = {re.split(r"[\\/]", name)[-1] for name in files} - {""}
    hook = any("hooks" in re.split(r"[\\/]", name)[:-1] for name in files)
    return bool(names) and not any(_may_run(step, names, hook) for step in _steps(later))


def _steps(text: str) -> list[list[str]]:
    """The words of each command in ``text``, without its redirections and the variables set in front."""

    steps = []
    for step in re.split(r"[\n;&|()]", text):
        words = re.sub(r"\d*[<>]+\s*[^\s;&|<>()]*", " ", step).split()
        while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
            words = words[1:]
        if words:
            steps.append(words)
    return steps


def only_handles_files(words: Sequence[str]) -> bool:
    """Whether a command just reads, copies, deletes or records the files it names.

    Comparing one with another is a check and doesn't count, and ``git bisect`` runs a program."""

    words = [word for word in words if not re.match(r"^[A-Za-z_]\w*=", word)]
    if not words:
        return False
    program = command_name(words[0])
    if program == "git":
        return "bisect" not in words
    return program in (_ONLY_LOOK | _ONLY_HANDLE) - {"cmp", "diff"}


def _may_run(words: list[str], names: set[str], hook: bool) -> bool:
    """Whether a command may run a file just written: it names it, or finds it on its own.

    Anything in front of the file counts: ``env``, ``timeout 60``, ``sudo -u ana``, ``bash``."""

    program = command_name(words[0])
    if program == "git" and len(words) > 1 and words[1] in _GIT_ONLY_LOOKS:
        return False
    if program in _FIND_THEIR_FILE or (program == "git" and hook):
        return True
    if program in _ONLY_LOOK:
        return False
    return any(re.split(r"[\\/]", word.strip("'\""))[-1] in names for word in words)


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
        elif plain := _NAMED_PLAINLY.match(text, at):
            out.append(f"${plain.group(1)}")
            at = plain.end()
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


def is_cmd_switch(argument: str) -> bool:
    return len(argument) >= 2 and argument[0] == "/" and argument[1] not in "\\/"
