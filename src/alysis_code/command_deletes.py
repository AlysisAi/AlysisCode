"""What a command would delete, for the person or reviewer who decides about it.

An approval shows the command as it is written. Not everyone can read from a script that it
deletes files, and a request for a folder says only that files there can change. So every
approval that carries a command also says that it deletes, and what, as far as that can be
known without running it.

The command is parsed (``shell_command_lexer``, lenient), like in ``critical_paths``. Deletes
are found behind shell wrappers, pipes, loops and variables that hold a plain value. A target
is then looked up on disk, so a pattern becomes the names it matches now. PowerShell filters
on names are followed too (``powershell_name_filters``). What can't be
followed is still reported as a delete, with the text it was given as. Program code passed on
the command line is only searched for the usual calls that delete.

This describes; it decides nothing and grants nothing. A script file the command starts is not
read, so an approval that says nothing about deleting is no promise that nothing is deleted.
"""

from __future__ import annotations

import fnmatch
import glob
import itertools
import os
import re
import shlex
import stat
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .command_scopes import Scopes
from .command_texts import (
    CLOSE,
    CWD_SPELLINGS,
    HOME_SPELLINGS,
    OPEN,
    commands_only,
    is_cmd_switch,
    spelled_out,
)
from .linked_folders import is_link
from .powershell_name_filters import NameFilter, simple_filter, take_name_filters
from .shell_command_lexer import (
    ShellDialect,
    SimpleCommand,
    host_dialect,
    split_simple_commands,
    unwrap_shell_payload,
)
from .windows_command_policy import command_name

MAX_LISTED = 200
_MAX_DEPTH = 4
_MAX_LOOKED_AT = 20_000
_MAX_SECONDS = 1.0
_MAX_READING_SECONDS = 2.0

_LEADING_WORDS = {
    *("builtin", "call"),
    *("if", "then", "else", "elif", "do", "while", "until", "!", "try", "finally", "&", "."),
}
# Programs that run the command after them, with their options that take a value.
_RUNNERS = {
    "sudo": (
        "ugpCThUrtDR",
        "user group prompt close-from command-timeout host other-user role type chdir chroot",
    ),
    "doas": ("uC", ""),
    "env": ("uCS", "unset chdir split-string"),
    "nice": ("n", "adjustment"),
    "ionice": ("cn", "class classdata"),
    "stdbuf": ("ioe", "input output error"),
    "timeout": ("sk", "signal kill-after"),
    "exec": ("a", ""),
    **dict.fromkeys(("command", "nohup", "time"), ("", "")),
}
# Their options that start the command in another folder.
_STARTS_ELSEWHERE = {
    "sudo": {"D", "R", "i", "chdir", "chroot", "login"},
    "env": {"C", "chdir"},
}
_REMOVE = {
    "powershell": {"remove-item", "ri", "rm", "rmdir", "rd", "del", "erase"},
    "cmd": {"del", "erase", "rd", "rmdir"},
    "posix": {"rm", "rmdir", "unlink", "shred"},
}
_DECLARE = {"export", "declare", "typeset", "readonly", "local"}
_EVALUATE = {"posix": {"eval"}, "powershell": {"invoke-expression", "iex"}, "cmd": set()}
_TO_TRASH = {"trash", "trash-put"}
_LIST = {"get-childitem", "gci", "ls", "dir"}
_GET = {"get-item", "gi", "resolve-path", "rvpa"}
_FILTER = {"where-object", "where", "?"}
_PARTS = {"select-object", "select"}
_NAME_FILTER = "AlysisNameFilter"
_KEEPS_ALL = {"sort-object", "sort", "write-output", "echo"}
_RENAME = {"mv", "move", "move-item", "mi", "ren", "rename", "rename-item", "rni"}
_EACH = {"foreach-object", "foreach", "%"}
_INTERPRETER = re.compile(
    r"(?:python[\d.]*|pypy[\d.]*|py|node|deno|bun|ruby|perl|php|osascript)", re.IGNORECASE
)
# The calls that delete files in the languages those programs run, and in .NET.
_DELETING_CODE = re.compile(
    r"\bos\.(?:remove|unlink|rmdir|removedirs)\b|\brmtree\b|\bsend2trash\b"
    r"|\.(?:unlink|unlinkSync|rmdir|rmdirSync|rmSync)\s*\(|\bfs(?:\.promises)?\.rm\s*\("
    r"|\bDeno\.remove(?:Sync)?\b|\bFileUtils\.(?:rm|remove)\w*|\b(?:File|Dir)\.(?:delete|unlink)\b"
    r"|\bunlink\s*[($]"
)
_DOTNET_DELETE = re.compile(
    r"^\[(?:system\.)?io\.(?:file|directory)\]::delete$"
    r"|^\[(?:microsoft\.visualbasic\.)?fileio\.filesystem\]::delete(?:file|directory)$",
    re.IGNORECASE,
)
_PS_SWITCHES = ("recurse", "force", "file", "directory", "hidden", "name", "whatif", "confirm")
_PS_VALUES = (
    *("path", "literalpath", "lp", "pspath", "filter", "include", "exclude", "depth"),
    *("erroraction", "ea", "errorvariable", "ev", "warningaction", "wa", "stream", "attributes"),
    *("credential", "outvariable", "ov"),
)
_VARIABLE = re.compile(rf"\$(?:[{{{OPEN}](\w+)[}}{CLOSE}]|(\w+))|%(\w+)%")
_COMMAND_STARTS = (
    r"(?:^|[;&|({]|(?<!\S)(?:sudo|xargs|env|nohup|exec|command|then|do|else|-exec|-execdir|-ok)"
    r"(?:\s+-\S+)*\s)\s*(?:\w+=\S*\s+)*\\?(?:\S*/)?"
)
_ANY_REMOVE = {
    dialect: re.compile(
        rf"{_COMMAND_STARTS}(?:{'|'.join(sorted(names))})(?=[\s/]|$)",
        re.MULTILINE | (0 if dialect == "posix" else re.IGNORECASE),
    )
    for dialect, names in _REMOVE.items()
}
# One quoted text, and @( … ) with nothing but such texts in it, as an argument of its own. A
# doubled quote, a backtick or a comma inside, or anything else in the brackets, is not such a list.
_QUOTED = r"(?:'[^',]*'|\"[^\"`,]*\")"
_PLAIN_LIST = re.compile(rf"(?<=[\s:=,])@\(\s*({_QUOTED}(?:,{_QUOTED})*)\s*\)(?=[\s;|)}}]|$)")
_SKIPPED_TEXT = re.compile(r"'[^']*'|\"(?:[^\"`]|`.)*\"|<#.*?#>|`.|(?<!\S)#[^\n]*", re.DOTALL)


# PowerShell: `$f += …`, an operator that makes a new value, and a method that changes a list.
_SETS_VARIABLE = re.compile(r"^(?:\[[\w.\[\]]+\])?\$(\w+)\s*([-+*/%]|\?\?)?=(.*)$", re.DOTALL)
_MAKES_A_VALUE = re.compile(r"\+|-(?:[ci]?(?:replace|split)|join|f)", re.IGNORECASE)
_CHANGES_LIST = re.compile(r"\$(\w+)\.(?:add|insert|remove|clear)\w*$", re.IGNORECASE)
# `i++` and `let i+=1` leave something else in the variable.
_COUNTS = {
    "posix": re.compile(r"(?:\+\+|--)\s*(\w+)|\b(\w+)\s*(?:\+\+|--|(?:[-+*/%&|^]|<<|>>)?=(?!=))"),
    "powershell": re.compile(r"\$(?:\w+:)?(\w+)\s?(?:\+ ?\+|--)|(?:\+ *\+ *|- ?-)\$(?:\w+:)?(\w+)"),
}
# What stands in a text that is put together: `eval "f=$g"`.
_SETS_IN_TEXT = re.compile(r"(?<![\w-])(\w+)\s*[-+*/%]?=(?!=)")
# PowerShell's other ways to set one: `$script:f = …` and `$f, $g = …`.
_SCOPED = r"\$(?:(?:script|global|local|private|variable):)?\w+"
_SETS_OTHERS = re.compile(
    rf"^(?:\[[\w.\[\]]+\])?({_SCOPED}(?:\s*,\s*{_SCOPED})*)\s*(?:[-+*/%]|\?\?)?=", re.IGNORECASE
)
_VARIABLE_COMMANDS = {
    *("set-variable", "sv", "set", "new-variable", "nv", "clear-variable", "clv"),
    *("remove-variable", "rv", "tee-object", "tee"),
}
_POSIX_LOOPS = {"for", "while", "until", "select"}
_FULL_PATHS = {".fullname", ".path", ".pspath", ".providerpath"}
_NET_CALL = "\0dotnet"  # among the variables: a .NET call that deletes has just been read
# `[IO.Directory]::GetFiles` and `$f.Replace`, whose brackets hold what they are given.
_METHOD = re.compile(r"(?:\]::|\.)\w+$")
# `$f.Trim`, `$f[0]`: made from a variable, unlike "$folder\\a.txt".
_MADE_FROM_VARIABLE = re.compile(r"\$\w+[.\[]")


@dataclass(frozen=True)
class SomeOf:
    """Files of which some go, picked in a way that can't be told beforehand."""

    folder: str
    #: The names the pick is made from, when they aren't all: ``*.txt``.
    pattern: str = ""
    #: How many files the pick is made from; ``None`` when unknown or when folders are among them.
    count: int | None = None

    def sentence_part(self) -> str:
        text = "some files" if self.count is None else f"some of the {self.count} files"
        if self.pattern:
            text += f" named {_printable(self.pattern)}"
        return f"{text} in {_printable(self.folder)}"


@dataclass(frozen=True)
class CommandDeletes:
    """``files`` and ``folders`` are what is known to go, ``patterns`` what could not be listed."""

    files: tuple[str, ...] = ()
    folders: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    #: Every file that goes, also inside ``folders``; ``None`` when that is not known.
    count: int | None = None
    #: Whether the recycle bin gets them; ``None`` when a part of them.
    recoverable: bool | None = False
    #: Folders of which some files go, not known which; the folders themselves aren't known to go.
    within: tuple[SomeOf, ...] = ()
    #: Whether something else goes as well that can't be named beforehand.
    others: bool = False

    def as_payload(self) -> dict[str, Any]:
        return {
            "files": list(self.files[:MAX_LISTED]),
            "folders": list(self.folders[:MAX_LISTED]),
            "patterns": list(self.patterns[:MAX_LISTED]),
            "within": list(dict.fromkeys(item.folder for item in self.within))[:MAX_LISTED],
            "within_count": self.within[0].count if len(self.within) == 1 else None,
            "count": self.count,
            "others": self.others,
            "recoverable": self.recoverable,
        }

    def sentence(self) -> str:
        """One English line for a card that shows only text, and for the reviewer."""

        known = [*self.files, *self.folders]
        elsewhere = bool(self.within or self.patterns)
        named = [_printable(item) for item in known] if elsewhere else _short_names(known)
        listed = [*named, *(_printable(item) for item in self.patterns if os.path.isabs(item))]
        # The command changes folder, and where it is by then can't be told.
        listed += [
            f"{_printable(item)} (folder not certain)"
            for item in self.patterns
            if not os.path.isabs(item)
        ]
        listed += [item.sentence_part() for item in self.within]
        shown = ", ".join(listed[:5])
        if len(listed) > 5:
            shown += f" and {len(listed) - 5} more"
        what = "files" if self.count is None else f"{self.count} files"
        verb = {True: "Moves {} to the recycle bin", None: "Deletes {}"}.get(
            self.recoverable, "Deletes {} for good"
        )
        others = ", and others that can't be told beforehand" if self.others else ""
        if len(listed) == len(self.within) == 1:
            return verb.format(shown) + f"{others}."
        text = verb.format("1 file" if self.count == 1 else what)
        if self.folders:
            text += ", with whole folders"
        if shown:
            text += f": {shown}"
            parents = {os.path.dirname(item) for item in known}
            if len(parents) == 1 and not elsewhere:
                text += f" in {_printable(parents.pop())}"
            text += others
        elif self.count is None:
            text += ", but which ones can't be told beforehand"
        return text + "."


def _printable(text: str) -> str:
    return "".join(ch if ch.isprintable() else "\ufffd" for ch in text)


def _short_names(paths: list[str]) -> list[str]:
    if len({os.path.dirname(item) for item in paths}) > 1:
        return [_printable(item) for item in paths]
    return [_printable(os.path.basename(item) or item) for item in paths]


@dataclass(frozen=True)
class _Items:
    """Files that a part of the command names: the targets, or what it only knows about them."""

    targets: tuple[_Target, ...] = ()
    #: False when a filter or something that can't be followed stands in between.
    exact: bool = True
    #: Whether more are meant than ``targets`` names.
    missing: bool = False
    #: Whether files or folders were moved before, so that a folder holds others by then.
    moved: bool = False


@dataclass(frozen=True)
class _Target:
    text: str
    literal: bool = False  # no wildcards
    children: bool = False  # what the folder holds, not the folder
    name_filter: str = ""
    deep: bool = False
    only: str = ""  # "file" or "folder"
    hidden: bool = False
    filters: tuple[NameFilter, ...] = ()
    narrowed: bool = False  # only some of these, and which ones is unknown
    #: The folder a relative ``text`` counts from; ``None`` when that isn't certain.
    folder: Path | None = None
    fixed: bool = False  # a file that was looked up, not a name: it stays the same elsewhere

    def moved_to(self, folder: Path | None) -> _Target | None:
        """The same item used in another folder; ``None`` when that can't be told."""

        if self.fixed or self.folder == folder or os.path.isabs(self.text):
            return self
        if self.children or (not self.literal and _WILDCARD.search(self.text)):
            return None  # the names were found in the folder before
        return replace(self, folder=folder)


_WILDCARD = re.compile(r"[*?\[]")
# The folder a command is in, written as a command.
_HERE = {
    "posix": re.compile(r"\$\(pwd\)|`pwd`"),
    "powershell": re.compile(
        r"\$?\((?:Get-Location|gl|pwd)\)(?:\.(?:Path|ProviderPath)\b)?|\$PWD\.(?:Path|ProviderPath)\b",
        re.IGNORECASE,
    ),
}
_UNKNOWN = _Items(exact=False, missing=True)


@dataclass
class _State:
    found: list[tuple[_Items, bool]]  # items, to the recycle bin
    may_look: Callable[[Path], bool] | None
    scopes: Scopes[_Items] = field(init=False)
    filters: list[NameFilter | str] = field(default_factory=list)
    whole: list[_Items] = field(default_factory=list)  # what goes with everything inside it
    renames: bool = False  # the command moves files or folders, so their names can be stale

    def is_there(self, folder: Path) -> bool:
        """Whether a folder is there now and nothing before this step in the command removed it."""

        path = _absolute(str(folder), None)
        if (
            path is None
            or self.renames
            or not (self.may_look is None or self.may_look(folder.parent))
        ):
            return False
        for items, _to_bin in self.found:
            for item in items.targets:
                gone = None if item.only == "file" else _absolute(item.text, item.folder)
                if gone and (_WILDCARD.search(gone) or folder.is_relative_to(gone)):
                    return False
        return os.path.isdir(path)

    @property
    def dialect(self) -> ShellDialect:
        return self.scopes.dialect

    @property
    def cwd(self) -> Path | None:
        return self.scopes.folder

    @property
    def values(self) -> dict[str, _Items]:
        return self.scopes.values

    def key(self, name: str) -> str:
        """A variable's name; only a POSIX shell tells ``$d`` from ``$D``."""

        return name if self.dialect == "posix" else name.lower()

    def expand(self, word: str) -> str | None:
        """``word`` with home and known plain values filled in; ``None`` when a part is unknown."""

        word = word.strip("\"'")
        for spelling, base in ((HOME_SPELLINGS, self.scopes.home), (CWD_SPELLINGS, self.cwd)):
            match = spelling.match(word)
            if match:
                if base is None:
                    return None
                rest = word[match.end() :].lstrip("\\/")
                word = os.path.join(base, rest) if rest else str(base)
                break
        unknown = False

        def value(match: re.Match[str]) -> str:
            nonlocal unknown
            items = self.values.get(self.key(next(name for name in match.groups() if name)))
            if items and items.exact and len(items.targets) == 1 and not items.targets[0].children:
                return items.targets[0].text
            unknown = True
            return match.group()

        word = _VARIABLE.sub(value, word)
        if unknown or "`" in word or "$" in word:
            return None
        return word

    def filled(self, text: str) -> str:
        """``text`` with the variables that are known filled in once, for a command made of them."""

        used: set[str] = set()

        def value(match: re.Match[str]) -> str:
            name = self.key(next(name for name in match.groups() if name))
            items = None if name in used else self.values.get(name)
            used.add(name)
            texts = [item.text for item in items.targets] if items else []
            return "\n".join(texts) or match.group()

        return _VARIABLE.sub(value, text)

    def named(self, words: Iterable[str], *, literal: bool = False, **more: Any) -> _Items:
        """The items a command's path arguments stand for."""

        targets: list[_Target] = []
        exact = True
        missing = False
        more.setdefault("folder", self.cwd)
        words = list(words)
        if self.dialect == "powershell" and any(map(_MAKES_A_VALUE.fullmatch, words)):
            return _UNKNOWN
        if self.dialect == "powershell":
            # "$a/x","$a/y": each has its own variables.
            apart = (re.split("(?<=.),(?=.)", raw) if "$" in raw else [raw] for raw in words)
            words = list(itertools.chain.from_iterable(apart))
        for raw in words:
            if self.dialect == "powershell" and (not raw or raw.endswith(("@", ","))):
                # What follows comes as its own command.
                exact, missing = False, True
                continue
            held = self.held(raw)
            if held is not None:
                # What a folder holds, asked of something that is a listing itself, is unclear.
                nested = more.get("children") and any(
                    item.children or item.filters or item.narrowed for item in held.targets
                )
                exact = exact and held.exact and not nested
                missing = missing or held.missing
                targets += [
                    item
                    if item.children
                    else replace(item, literal=literal, **{**more, "folder": item.folder})
                    for item in held.targets
                ]
                continue
            text = self.expand(raw)
            if text is None or re.fullmatch(r"-?\d+\.\.-?\d+", text):  # a range of numbers
                exact, missing = False, True
                continue
            words_meant = spelled_out(text)
            if words_meant is None:
                exact, missing = False, True
                continue
            if self.dialect == "posix" and text.endswith("/") and _WILDCARD.search(text):
                more = {"only": "folder", **{k: v for k, v in more.items() if v or k != "only"}}
            targets += [
                _Target(part, literal=literal, **more)
                for meant in words_meant
                for part in self.listed(meant)
            ]
        return _Items(tuple(targets), exact, missing)

    def listed(self, text: str) -> list[str]:
        """The paths in one word. PowerShell separates a list with commas, also after quotes."""

        if self.dialect != "powershell" or "," not in text:
            return [text] if text else []
        whole = _absolute(text, self.cwd)
        if whole is not None and os.path.lexists(whole):
            return [text]
        return [part.strip() for part in text.split(",") if part.strip()]

    def held(self, word: str) -> _Items | None:
        """What a variable holds when ``word`` is only that: ``$f``, ``$_.FullName``, ``%f``."""

        match = re.fullmatch(
            r"(?:\$\{?|%%?~?)(\w+)\}?(?:\.(fullname|name|path|pspath))?", word, re.IGNORECASE
        )
        if match is None:
            return None
        name = self.key(match.group(1))
        items = self.values.get("_" if name == "psitem" else name)
        if items and (match.group(2) or "").lower() == "name":
            # A name alone means the file of that name in the command's own folder.
            here = self.cwd is not None and all(
                item.children
                and not item.deep
                and _absolute(item.text, item.folder) == str(self.cwd)
                for item in items.targets
            )
            return items if here else _UNKNOWN
        if items is None:
            return None
        targets = tuple(item.moved_to(self.cwd) for item in items.targets)
        return _UNKNOWN if None in targets else replace(items, targets=targets)

    def uncertain_from(self, noted: int | None) -> None:
        """Take back the folder of the deletes since ``noted``: a loop runs them elsewhere too."""

        for index in range(noted if noted is not None else len(self.found), len(self.found)):
            items, to_bin = self.found[index]
            targets = tuple(
                item if item.fixed else replace(item, folder=None) for item in items.targets
            )
            self.found[index] = (replace(items, targets=targets, exact=False), to_bin)


def _absolute(text: str, folder: Path | None) -> str | None:
    """The full path of ``text``; ``None`` when it is unknown or must not be looked at."""

    if not os.path.isabs(text):
        if folder is None or re.match(r"^[A-Za-z]:|^\w+::|^\\\\", text):
            return None
        text = os.path.join(folder, text)
    path = os.path.normpath(text)
    # Looking at a network path can send the person's sign-in there. Windows takes either slash
    # for either of its first two, as in /\server, and reads \??\ as it reads \\?\.
    if path.startswith(("\\\\", "//", "\\??\\")):
        return None
    if os.name != "nt" and ".." in Path(text).parts:
        return _above_links(text)
    return path


def _above_links(text: str) -> str:
    """``link/../a.txt``: outside Windows, the folder above is that of the link's target."""

    path = Path(text).anchor
    for part in Path(text).parts[1:]:
        if part == "..":
            path = os.path.dirname(os.path.realpath(path) if is_link(path) else path)
        else:
            path = os.path.join(path, part)
    return path


def file_states(paths: Iterable[str]) -> dict[str, tuple[int, int, int]]:
    """What tells a file that was changed or replaced from the one that was there before."""

    states = {}
    for path in paths:
        try:
            now = os.lstat(path)
        except OSError:
            continue
        states[path] = (now.st_ino, now.st_size, now.st_mtime_ns)
    return states


def newly_deleted(
    before: CommandDeletes, states: Mapping[str, tuple[int, int, int]], now: CommandDeletes
) -> list[str]:
    """Files and folders that ``now`` names and ``before`` did not, and files changed since.

    ``states`` are those of the files ``before`` names. Inside a folder that goes as a whole
    nothing is compared: programs write there all the time, and the folder was named.
    """

    current = file_states(now.files)
    changed = [path for path, state in current.items() if states.get(path) != state]
    return [*changed, *(folder for folder in now.folders if folder not in before.folders)]


def command_deletes(
    command: str | Sequence[str],
    *,
    cwd: Path | None,
    home: Path | None = None,
    dialect: ShellDialect | None = None,
    may_look: Callable[[Path], bool] | None = None,
) -> CommandDeletes | None:
    """What ``command`` would delete, or ``None`` when no delete is found in it.

    Several commands each start in ``cwd``. ``may_look`` says whether a folder may be listed; what is in others stays a pattern.
    """

    found: list[tuple[_Items, bool]] = []
    dialect = dialect or host_dialect()
    for text in [command] if isinstance(command, str) else command:
        folder = Path(cwd) if cwd is not None else None
        state = _State(found, may_look)
        state.scopes = Scopes(dialect, folder, home or Path.home(), _UNKNOWN, state.is_there)
        _read(text, state, depth=0)
    return _Lookup(found, dialect, may_look).result() if found else None


def folders_emptied(
    command: str, *, cwd: Path, home: Path, dialect: ShellDialect
) -> list[tuple[Path | None, str]]:
    """The folders that go with everything in them, or whose whole content goes.

    Each as the folder it counts from and the text that names it there; without looking whether
    it exists. The folder is ``None`` where the command changes it in a way that isn't certain.
    """

    state = _State([], None)
    state.scopes = Scopes(dialect, cwd, home, _UNKNOWN, state.is_there)
    _read(command, state, depth=0)
    named = []
    for target in (item for items in state.whole for item in items.targets):
        picks = target.filters or target.narrowed or target.name_filter not in {"", "*", "*.*"}
        if target.only != "file" and not picks:
            named.append((target.folder, target.text))
    return named


def files_deleted(paths: Iterable[str], *, root: Path) -> CommandDeletes:
    """The same description for a tool that deletes exactly these files."""

    files = tuple(dict.fromkeys(os.path.join(root, item) for item in paths))
    return CommandDeletes(files=files, count=len(files))


# ---- reading the command ----------------------------------------------------------


def _read(command: str, state: _State, *, depth: int) -> None:
    """Note in ``state`` what the commands delete, following folders, variables and pipes."""

    if depth > _MAX_DEPTH:
        return
    source = command
    if state.dialect in _HERE:  # one word, where the lexer sees a command of its own
        command = _HERE[state.dialect].sub("$PWD", command)
    command, unread = commands_only(command, state.dialect)
    output: _Items = _UNKNOWN  # what the pipeline carries at this point
    assigned = ""  # the variable the running pipeline goes into
    brackets = 0  # how many have opened since then
    loop = ""  # a loop variable whose list comes with the next command
    array = False  # PowerShell's @( ... ): what is in it comes as the next command
    started: list[str] = []  # PowerShell's Start-Process, while its list isn't there yet
    code = False
    changes: re.Match[str] | None = None
    added: set[str] = set()  # variables the last assignment only added something to
    written = command
    if state.dialect == "powershell":
        command = take_name_filters(_plain_lists(command), _NAME_FILTER, state.filters)
    scopes = state.scopes
    outer = len(scopes.frames)
    moved = False
    before: list[str] | None = None  # the command before, for what it means for this one

    def give(name: str, value: _Items, *, after: str = "") -> None:
        scopes.assign(name, _UNKNOWN if name in added else value, after=after)

    around_it, scopes.written = scopes.written, written
    deadline = time.monotonic() + _MAX_READING_SECONDS
    stays: tuple[Path | None] | None = None  # the folder, while one command starts elsewhere
    arithmetic = False
    commands = split_simple_commands(command, dialect=state.dialect, strict=False) or []
    for at, item in enumerate(commands):
        if stays is not None:
            scopes.folder, stays = stays[0], None
        if before is not None:
            scopes.after(before, moved=moved)
        around = list(scopes.frames)
        state.uncertain_from(scopes.before(item, len(state.found)))
        if time.monotonic() > deadline:
            unread = written
            break
        for inside, frame in enumerate(reversed(scopes.frames), 1):
            if any(frame is each for each in around):
                break
            if frame.loop:
                # What the loop itself sets is something else from the second round on.
                changed = _set_in_loop(commands[at:], state.dialect, inside, scopes.setting)
                scopes.values.update(dict.fromkeys(changed & scopes.values.keys(), _UNKNOWN))
        words, elsewhere = command_words(item, state.dialect)
        before = words
        moved = False
        if elsewhere:
            # The program in front starts it in another folder, for this one command.
            stays, scopes.folder = (scopes.folder,), None
        ended = False
        for token in item.between:
            brackets += (token in {"(", "{"}) - (token in {")", "}"})
            ended = ended or (brackets <= 0 and token in {";", "\n", "&&", "||"})
        if assigned and (
            ended or (item.separator_before != "|" and _is_next_step(item, assigned, written))
        ):
            assigned = ""
        if not words:
            continue
        arithmetic = state.dialect == "posix" and _in_arithmetic(item, arithmetic)
        for name in _changed(words, state.dialect, arithmetic):
            scopes.assign(name, _UNKNOWN)
            if arithmetic:  # unlike (i=1), ((i=1)) runs in the same shell
                for frame in scopes.frames[-2:]:
                    frame.values[name] = _UNKNOWN
        if words == ["@"]:
            array = True
            continue
        if words == [","] and state.dialect == "powershell":  # @( … ) with several commands in it
            if loop:
                scopes.assign(loop, _UNKNOWN)
            assigned, loop, array, output = "", "", False, _UNKNOWN
            continue
        if (array or loop) and _is_a_command(words[0], written, state.dialect):
            # @(Get-ChildItem …): the list is what the command gives, not its words.
            assigned, loop, array = loop, "", False
            output = _one_command(words, None, _UNKNOWN, state, whole=False)
            if assigned:
                give(assigned, output)
            continue
        if array:
            array = False
            output = state.named(words)
            continue
        if loop:
            give(loop, state.named(words))
            loop = ""
            continue
        if state.dialect == "posix" and command_name(words[0]) in _DECLARE:
            for word in words[1:]:
                held, equal, value = word.partition("=")
                if equal:
                    held = held.rstrip("+")
                    now = state.named([value]) if value else _UNKNOWN
                    scopes.assign(held, now, after=item.separator_before)
            continue
        if state.dialect == "powershell":
            for changed in filter(None, map(_CHANGES_LIST.search, words)):
                scopes.assign(changed.group(1).lower(), _UNKNOWN)
            changes = _SETS_VARIABLE.match(" ".join(words[:2]))
        name, words = _assignment(words, state.dialect)
        if name:
            (added.add if changes and changes.group(2) else added.discard)(name)
            assigned, brackets = name, 0
            if words == ["@"]:  # the list follows as its own command
                loop = name
                continue
            if not words:
                scopes.assign(name, _UNKNOWN)  # what it held before is gone
                continue
        elif item.separator_before != "|" and not _is_expression(words[0]):
            assigned = ""
        piped = output if item.separator_before == "|" else None
        found = _loop_header(words, state)
        if found is not None:
            loop = found
            added.discard(loop)
            output = _UNKNOWN
            continue
        if words[-1] == "@" and command_name(words[0]) in _STARTS and not started:
            started = words[:-1]  # -ArgumentList @( … ): the list follows as its own command
            continue
        if started:
            words, started = [*started, *words], []
        words, certain = _started_program(words, state)
        unwrapped = unwrap_shell_payload(words)
        if unwrapped:
            payload, inner = unwrapped
            # A shell of its own: what it does to folder and variables ends with it. Whether the
            # shell around it filled in a variable depends on the quotes.
            known = {} if inner == "posix" else dict(scopes.values)
            state.scopes = Scopes(
                inner, scopes.folder, scopes.home, _UNKNOWN, state.is_there, known
            )
            noted = len(state.found)
            _read(payload, state, depth=depth + 1)
            state.scopes = scopes
            state.uncertain_from(None if certain else noted)
            if len(state.found) == noted and _deletes_filled_in(payload, state, inner, depth=depth):
                state.found.append((_UNKNOWN, False))  # c="rm -rf build"; bash -c "$c"
            continue
        if command_name(words[0]) in _EVALUATE[state.dialect] and len(words) > 1:
            named = state.dialect == "powershell" and re.match(r"-c\w*$", words[1], re.IGNORECASE)
            text = " ".join(words[2 if named else 1 :])
            if not re.search(r"[$`]", text):  # the same shell runs it, here
                _read(text, state, depth=depth + 1)
                output = _UNKNOWN
                continue
            # `eval "rm -rf $d"` and `eval "$c"`: how it reads then isn't known.
            if _removes(text, state.dialect) or _deletes_filled_in(
                text, state, state.dialect, depth=depth
            ):
                state.found.append((_UNKNOWN, False))
            for each in _SETS_IN_TEXT.findall(text):
                scopes.assign(state.key(each), _UNKNOWN)
        elif state.dialect == "posix" and words[0].startswith("$"):  # c="rm -rf build"; $c
            # What it is given is no command: `$GIT commit -m "Clean up; rm old notes"`.
            if _deletes_filled_in(words[0], state, "posix", given=words[1:], depth=depth):
                state.found.append((_UNKNOWN, False))
        later = _run_elsewhere(words) if state.dialect == "posix" else ""
        if later:
            state.scopes = Scopes("posix", None, scopes.home, _UNKNOWN, state.is_there)
            _read(later, state, depth=depth + 1)
            state.scopes = scopes
            continue
        moved = scopes.enter(command_name(words[0]), words[1:], state.expand)
        if moved:
            output = _UNKNOWN
            continue
        code = code or bool(_INTERPRETER.fullmatch(command_name(words[0])))
        part = words[0].lower() if item.between[-1:] == (")",) else ""
        if not part.startswith(".") or part == ".delete" or state.dialect != "powershell":
            output = _one_command(words, piped, output, state, whole=bool(name), depth=depth)
        elif part not in _FULL_PATHS or len(words) > 1:
            output = _UNKNOWN  # (Get-Item a.txt).Name, but with .FullName it is still that file
        if state.dialect == "powershell" and at and item.between[:1] == ("(",):
            called = commands[at - 1].words[-1:]
            if called and _METHOD.search(called[0]):
                output = _UNKNOWN  # what it gives is something else than what it is given
        if assigned:
            give(assigned, output, after=item.separator_before)
    if stays is not None:
        scopes.folder = stays[0]
    state.uncertain_from(scopes.finish(outer))
    scopes.written = around_it
    if (code and _DELETING_CODE.search(source)) or _removes(unread, state.dialect):
        state.found.append((_UNKNOWN, False))


def _deletes_filled_in(
    text: str,
    state: _State,
    dialect: ShellDialect,
    *,
    given: Sequence[str] = (),
    depth: int,
) -> bool:
    """Whether ``text``, once what its variables hold stands in it, is a command that deletes."""

    filled = state.filled(text)
    if filled == text:
        return False
    outer = state.scopes
    inside = _State([], state.may_look)
    inside.scopes = Scopes(
        dialect, outer.folder, outer.home, _UNKNOWN, inside.is_there, dict(outer.values)
    )
    # A loop's variable holds one command a round, and each is given the same.
    rounds = (" ".join([each, *map(shlex.quote, given)]) for each in filled.split("\n"))
    _read("\n".join(rounds), inside, depth=depth + 1)
    return bool(inside.found)


def _removes(text: str, dialect: ShellDialect) -> bool:
    """Whether a command that deletes stands in a text that couldn't be read as commands."""

    return bool(text) and _ANY_REMOVE[dialect].search(text) is not None


_STARTS = {"start-process", "saps", "start"}
_START_VALUES = (
    *("-verb", "-windowstyle", "-credential", "-environment"),
    *("-redirectstandardoutput", "-redirectstandarderror", "-redirectstandardinput"),
)
_DEL_SWITCH = re.compile(r"[pfsq]|a(?::?-?[rhsaoil])*")


def _started_program(words: list[str], state: _State) -> tuple[list[str], bool]:
    """The command that ``Start-Process cmd -ArgumentList '/c del a.txt'`` and cmd's ``start``
    run, and whether its folder and its words are certain."""

    name = command_name(words[0])
    if state.dialect == "cmd" and name == "start":
        rest = list(itertools.dropwhile(lambda word: word.startswith("/"), words[1:]))
        certain = len(rest) == len(words) - 1
        titled = rest[1:]  # the first word may be the window's title
        if titled and (not rest[0] or unwrap_shell_payload(titled)):
            return titled, certain
        return rest or words, certain
    if state.dialect != "powershell" or name not in _STARTS:
        return words, True
    given: list[str] = []
    program = passed = ""
    certain = True
    rest = words[1:]
    while rest:
        word, rest = rest[0].lower(), rest[1:]
        if not word.startswith("-") or len(word) < 2:
            given.append(words[len(words) - len(rest) - 1])
        elif "-filepath".startswith(word) and rest:
            program, rest = rest[0], rest[1:]
        elif ("-argumentlist".startswith(word) or word == "-args") and rest:
            passed, rest = rest[0], rest[1:]
        elif "-workingdirectory".startswith(word) and rest:
            certain, rest = False, rest[1:]
        elif any(each.startswith(word) for each in _START_VALUES) and rest:
            certain = certain and not word.startswith("-v")  # as administrator: another folder
            rest = rest[1:]
    program = program or (given.pop(0) if given else "")
    passed = passed or " ".join(given)
    if not program:
        return words, True
    passed = state.expand(passed) or passed
    # 'a','b' and 'a,b' look the same here.
    split = passed.replace(",", " ").split()
    return [program, *split], certain and " ".join(split) == passed


def _run_elsewhere(words: list[str]) -> str:
    """What ``trap '…' EXIT`` runs at the end, and ``su -c '…'`` for somebody else."""

    if words[0] == "trap":
        return next((word for word in words[1:] if not word.startswith("-")), "")
    if words[0] == "su" and "-c" in words[:-1]:
        return words[words.index("-c") + 1]
    return ""


def _plain_lists(command: str) -> str:
    """``command`` with ``@('a', 'b')`` written ``'a','b'``, which PowerShell reads the same."""

    result, at = "", 0
    while at < len(command):
        found = _PLAIN_LIST.match(command, at)
        skipped = None if found else _SKIPPED_TEXT.match(command, at)
        end = (found or skipped).end() if found or skipped else at + 1
        result += ",".join(re.findall(_QUOTED, found.group(1))) if found else command[at:end]
        at = end
    return result


def command_words(item: SimpleCommand, dialect: ShellDialect) -> tuple[list[str], bool]:
    """The command itself, and whether a program in front of it starts it in another folder."""

    words = list(item.words)
    elsewhere = False
    while words:
        if dialect == "cmd" and words[0].startswith("@"):  # not shown while it runs
            words = [words[0][1:], *words[1:]] if len(words[0]) > 1 else words[1:]
            continue
        glued = re.match(r"^(cd|chdir)([.\\/].*)$", words[0], re.IGNORECASE | re.DOTALL)
        if glued and dialect != "posix":  # cd.. and cd\
            return [*glued.groups(), *words[1:]], elsewhere
        glued = re.match(r"^(del|erase|rd|rmdir)((?:/[^\\/]+)+)$", words[0], re.IGNORECASE)
        if glued and dialect == "cmd":  # rd/s/q
            switches = [f"/{each}" for each in glued[2].split("/")[1:]]
            return [glued[1], *switches, *words[1:]], elsewhere
        name = command_name(words[0])
        if name == "if" and dialect == "cmd":
            words = _after_cmd_condition(words[1:])
        elif name in _LEADING_WORDS:
            words = words[1:]
        elif name in _RUNNERS and len(words) > 1:
            words, moves = _after_runner(name, words[1:])
            elsewhere = elsewhere or moves
        elif dialect == "posix" and len(words) > 1 and re.match(r"^[A-Za-z_]\w*=", words[0]):
            words = words[1:]
        else:
            break
    return words, elsewhere


def _after_cmd_condition(words: list[str]) -> list[str]:
    """``not exist a.txt del b.txt`` without the condition."""

    while words and words[0].lower() in {"/i", "not"}:
        words = words[1:]
    if not words:
        return []
    if words[0].lower() in {"exist", "defined", "errorlevel"}:
        return words[2:]
    first, equal, second = words[0].partition("==")
    if equal:
        return words[1 if second else 2 :]
    # a == b, a ==b and a EQU b
    return words[2 if len(words) > 1 and re.match(r"==.", words[1]) else 3 :]


def _after_runner(name: str, words: list[str]) -> tuple[list[str], bool]:
    """The command that ``sudo -u ana``, ``timeout 5`` and the like run, and if it runs elsewhere."""

    if name == "command" and words[0] in {"-v", "-V"}:
        return [], False  # only asks where it is
    letters, long = _RUNNERS[name]
    given: set[str] = set()
    while words and words[0].startswith("-"):
        option, words = words[0], words[1:]
        if option == "--":
            break
        value = None
        if option.startswith("--"):
            option, equal, value = option[2:].partition("=")
            takes = next((each for each in long.split() if each.startswith(option)), "")
            given.add(takes or option)
            wanted = bool(takes) and not equal
        else:
            at = next((i for i, each in enumerate(option) if i and each in letters), len(option))
            given |= set(option[1 : at + 1])
            wanted = at == len(option) - 1
            value = option[at + 1 :]
        if wanted and words:
            value, words = words[0], words[1:]
        if name == "env" and value and given & {"S", "split-string"}:
            return [*value.split(), *words], bool(given & _STARTS_ELSEWHERE[name])
    elsewhere = bool(given & _STARTS_ELSEWHERE.get(name, set()))
    return words[1:] if name == "timeout" else words, elsewhere


def _is_next_step(item: SimpleCommand, assigned: str, written: str) -> bool:
    """Whether an assignment has ended: ``if (…)``, or a line that starts with its variable."""

    if item.words and command_name(item.words[0]) in _LEADING_WORDS:
        return True
    variable = rf"\${re.escape(assigned)}\b"
    if not item.words or not re.match(variable, item.words[0], re.IGNORECASE):
        return False
    tests = re.sub(r"\b(?:if|elseif|while|until)\s*\(", ";", written, flags=re.IGNORECASE)
    return not re.search(rf"[({{]\s*{variable}", tests, re.IGNORECASE)


def _in_arithmetic(item: SimpleCommand, before: bool) -> bool:
    """Whether a command stands in ``(( … ))`` or ``$(( … ))``, where ``i++`` counts."""

    brackets = [token for token in item.between if token in "()"]
    return brackets[-2:] == ["(", "("] if brackets else before


def _changed(words: list[str], dialect: ShellDialect, arithmetic: bool) -> set[str]:
    """The variables that a command changes in another way than ``i=2``, such as ``i++``."""

    name = command_name(words[0]) if words else ""
    text = " ".join(words)
    if dialect == "posix":
        if arithmetic or name == "let":
            return {match[1] or match[2] for match in _COUNTS[dialect].finditer(text)}
        if name in {"read", "mapfile", "readarray", "getopts", "unset"}:
            return set(words[1:])
        if name == "printf" and words[1:2] == ["-v"]:
            return set(words[2:3])
    elif dialect == "powershell" and words:
        # What a command such as Write-Host is given is only text: "--- $f".
        found = _COUNTS[dialect].finditer(text) if _is_expression(words[0]) else ()
        names = {match[1] or match[2] for match in found}
        others = _SETS_OTHERS.match(text)
        if others and not _SETS_VARIABLE.match(text):
            names |= set(re.findall(r"(\w+)(?=\s*(?:,|$))", others[1]))
        positional, named = _parameters(words[1:])
        if name in _VARIABLE_COMMANDS:
            names |= {*positional, *(named[each] for each in ("name", "variable") if each in named)}
        names |= {named[each].lstrip("+") for each in ("outvariable", "ov") if each in named}
        return {each.lower() for each in names}
    return set()


def _set_in_loop(
    commands: list[SimpleCommand],
    dialect: ShellDialect,
    inside: int,
    by_function: dict[str, set[str]],
) -> set[str]:
    """The variables that a loop sets while it runs, also through the functions it calls.

    ``commands`` start with the loop's first one, which stands in ``inside`` open brackets of it.
    """

    names: set[str] = set()
    if dialect == "cmd":  # fills its variables in before the loop starts
        return names
    depth = inside if dialect == "powershell" else 0
    arithmetic = False
    for index, item in enumerate(commands):
        if dialect == "powershell" and index:
            for token in item.between:
                depth += (token in {"(", "{"}) - (token in {")", "}"})
                if depth <= 0:
                    return names
        words, _elsewhere = command_words(item, dialect)
        arithmetic = _in_arithmetic(item, arithmetic)
        names |= _changed(words, dialect, arithmetic)
        if words:
            names |= by_function.get(command_name(words[0]), set())
        if words and command_name(words[0]) in _DECLARE:
            names.update(word.partition("=")[0].rstrip("+") for word in words[1:] if "=" in word)
        elif words and dialect == "posix" and words[0] in {"for", "select"} and index:
            names.update(words[1:2])
        elif words and dialect == "powershell" and words[1:2] == ["in"]:
            names.add(words[0][1:].lower())
        elif words:
            names.add(_assignment(words, dialect)[0])
        if dialect == "posix":
            for word in item.words:
                if word not in _LEADING_WORDS | _POSIX_LOOPS | {"done", "time"}:
                    break
                depth += (word in _POSIX_LOOPS) - (word == "done")
            if depth <= 0:
                return names
    return names


def _is_a_command(word: str, written: str, dialect: ShellDialect) -> bool:
    """Whether the first word in PowerShell's ``@( … )`` runs, and isn't text in quotes."""

    if dialect != "powershell" or word.lower() not in _LIST | _GET:
        return False
    after = rf"{re.escape(word)}(?![\w-])"
    return bool(re.search(rf"\(\s*{after}", written)) and not re.search(
        rf"\(\s*['\"]{after}", written
    )


def _runs(word: str, state: _State) -> bool:
    """Whether a word alone is a PowerShell command, such as Get-Location, and not a text."""

    text = re.escape(word.partition(",")[0])
    return word[:1].isalpha() and not re.search(rf"['\"]{text}", state.scopes.written)


def _is_expression(word: str) -> bool:
    return word.startswith(("$", "-", "+", "@", "[", '"', "'"))


def _assignment(words: list[str], dialect: ShellDialect) -> tuple[str, list[str]]:
    """The variable a command sets and what it is set to."""

    if dialect == "powershell":
        apart = len(words) > 1 and "=" not in words[0]  # $f = a
        match = _SETS_VARIABLE.match(" ".join(words[: 1 + apart]))
        if match:
            rest = [match.group(3), *words[1 + apart :]]
            return match.group(1).lower(), [word for word in rest if word]
    elif dialect == "posix" and len(words) == 1:
        match = re.match(r"^([A-Za-z_]\w*)(\+?)=(.*)$", words[0], re.DOTALL)
        if match:
            value = "" if match.group(2) else match.group(3)  # += adds to what it held
            return match.group(1), [value] if value else []
    elif dialect == "cmd" and words[0].lower() == "set" and len(words) > 1:
        asks = words[1].lower() == "/p"  # the person types the value
        name, equals, value = " ".join(words[1 + asks :]).partition("=")
        value = "" if asks else value
        if equals:
            return name.strip().lower(), [value] if value else []
    return "", words


def _loop_header(words: list[str], state: _State) -> str | None:
    """Take in ``for x in …``; the name when the list is the next command, ``None`` when no loop."""

    lowered = [word.lower() for word in words]
    if lowered == ["foreach"]:
        return ""  # PowerShell: the list is in the parentheses that follow
    if state.dialect == "powershell" and words[0].startswith("$") and lowered[1:2] == ["in"]:
        name = words[0][1:].lower()
        state.scopes.assign(name, _one_command(words[2:], None, _UNKNOWN, state, whole=True))
        return ""
    if lowered[0] == "for" and "in" in lowered:
        at = lowered.index("in")
        name = state.key(words[at - 1].lstrip("%$"))
        if state.dialect == "cmd":
            if at == 2:
                return name
            state.scopes.assign(name, _UNKNOWN)
            return ""
        state.scopes.assign(name, state.named(words[at + 1 :]))
        return ""
    return None


def _one_command(
    words: list[str],
    piped: _Items | None,
    before: _Items,
    state: _State,
    *,
    whole: bool,
    depth: int = 0,
) -> _Items:
    """Note what one command deletes, and give what it passes on."""

    if not words:
        return _UNKNOWN
    name = command_name(words[0])
    arguments = words[1:]
    # In the parentheses of a .NET call, a variable alone is what the call deletes.
    held = state.held(words[0]) if not arguments and _NET_CALL not in state.values else None
    if held is not None:
        return held
    if _delete(name, words, piped, before, state):
        return _UNKNOWN
    if name == "read" and state.dialect == "posix":
        for word in arguments:
            state.scopes.assign(word, _UNKNOWN)
        return _UNKNOWN
    if name in _RENAME:
        state.renames = True
    if name in _EACH and piped is not None:
        state.values["_"] = piped
        return piped
    if name in _KEEPS_ALL and piped is not None:
        return piped
    if state.dialect == "powershell" and name in _FILTER and piped is not None:
        return _filtered(arguments, piped, state, depth=depth)
    if state.dialect == "powershell" and name in _PARTS and piped is not None:
        parts = {"-first", "-last", "-skip"}
        if len(arguments) == 2 and arguments[0].lower() in parts and arguments[1].isdigit():
            return _narrowed(piped)
    if state.dialect == "powershell" and name in _LIST | _GET:
        return _listing(arguments, state, children=name in _LIST)
    if state.dialect == "posix" and name == "ls":
        paths = [word for word in arguments if not word.startswith("-")]
        found = state.named(paths)
        full = [_absolute(item.text, item.folder) for item in found.targets]
        # What a folder holds comes without its path: elsewhere, those names mean other files.
        lists_folder = "-d" not in arguments and any(path and _names_folder(path) for path in full)
        return _UNKNOWN if lists_folder else found
    if name == "find" and state.dialect == "posix":
        return _find(arguments, state)
    if piped is not None:
        return replace(piped, exact=False)
    if state.dialect == "powershell" and (
        _MAKES_A_VALUE.fullmatch(words[0]) or (whole and words[0].startswith("["))
    ):
        return _UNKNOWN
    if whole and words[0].startswith("$"):
        made = state.dialect == "powershell" and _MADE_FROM_VARIABLE.match(words[0])
        return _UNKNOWN if made else state.named(words)
    if _is_expression(words[0]):
        # A condition inside a script block, or a plain value that is piped or assigned.
        plain = not words[0].startswith(("$", "-")) and len(words) == 1
        return state.named(words) if plain else replace(before, exact=False)
    if state.dialect == "powershell" and (len(words) > 1 or _runs(words[0], state)):
        return _UNKNOWN  # a command, such as Join-Path, or a value that is worked out
    if whole or len(words) == 1:
        return state.named(words)
    return _UNKNOWN


def _names_folder(path: str) -> bool:
    if os.path.isdir(path):
        return True
    found = list(itertools.islice(glob.iglob(path), 1_000)) if _WILDCARD.search(path) else []
    return len(found) == 1_000 or any(map(os.path.isdir, found))


def _narrowed(items: _Items) -> _Items:
    targets = tuple(replace(item, narrowed=True) for item in items.targets)
    return replace(items, targets=targets, exact=False)


def _filtered(arguments: list[str], piped: _Items, state: _State, *, depth: int) -> _Items:
    """What PowerShell's Where-Object lets through."""

    number = arguments[0].removeprefix(_NAME_FILTER) if len(arguments) == 1 else ""
    if number.isdigit() and int(number) < len(state.filters):
        found = state.filters[int(number)]
    else:
        found = simple_filter(arguments)
    if isinstance(found, str):
        state.values["_"] = piped
        _read(found, state, depth=depth + 1)
        found = None
    if found is None or not piped.exact:
        return _narrowed(piped)
    return _Items(tuple(replace(item, filters=(*item.filters, found)) for item in piped.targets))


def _parameters(arguments: list[str]) -> tuple[list[str], dict[str, str]]:
    """PowerShell arguments as positional words and parameters, abbreviations resolved."""

    positional: list[str] = []
    named: dict[str, str] = {}
    index = 0
    while index < len(arguments):
        word = arguments[index]
        index += 1
        if not re.match(r"^-[A-Za-z]", word):
            positional.append(word)
            continue
        given, colon, value = word[1:].partition(":")
        given = given.lower()
        full = next(
            (known for known in (*_PS_VALUES, *_PS_SWITCHES) if known == given),
            next((known for known in (*_PS_VALUES, *_PS_SWITCHES) if known.startswith(given)), ""),
        )
        if given == "f":  # -Force or -File or -Filter: PowerShell refuses it
            full = "force"
        if full in _PS_VALUES and not colon and index < len(arguments):
            value = arguments[index]
            index += 1
            # A list goes on after a comma: a.txt, b.txt
            while value.endswith(",") and index < len(arguments):
                value += arguments[index]
                index += 1
        # Without one here, the value stands in brackets and comes as its own command.
        named[full or given] = value or ("" if full in _PS_VALUES else "true")
    return positional, named


def _paths(positional: list[str], named: dict[str, str]) -> tuple[list[str], bool]:
    literal = next((named[key] for key in ("literalpath", "lp", "pspath") if key in named), None)
    if literal is not None:
        return [literal], True
    return [named["path"]] if "path" in named else positional, False


def _splatted(arguments: list[str], state: _State) -> set[str]:
    """PowerShell's ``@options``, which stands for the parameters in a variable, not for a file."""

    written = state.scopes.written
    given = {word for word in arguments if re.fullmatch(r"@\w+", word)}
    return {word for word in given if not re.search(rf"['\"]{word}['\"]", written)}


def _listing(arguments: list[str], state: _State, *, children: bool) -> _Items:
    if _splatted(arguments, state):
        return _UNKNOWN
    positional, named = _parameters(arguments)
    if children and "path" not in named and "literalpath" not in named and len(positional) > 1:
        named.setdefault("filter", positional.pop())
    paths, literal = _paths(positional, named)
    only = "file" if "file" in named else "folder" if "directory" in named else ""
    name_filter = (state.expand(named["filter"]) or None) if "filter" in named else ""
    items = state.named(
        paths or ["."],
        literal=literal,
        children=children,
        name_filter=name_filter or "",
        deep="recurse" in named or "depth" in named,
        only=only,
        hidden="force" in named,
        fixed=True,
    )
    if children and "name" in named:
        # It gives names without their folder, which mean the files where the command is by then.
        if not all(_lists(item, state.cwd) for item in items.targets):
            return _UNKNOWN
        items = replace(items, targets=tuple(replace(item, fixed=False) for item in items.targets))
    narrowed = name_filter is None or named.keys() & {"include", "exclude", "attributes", "depth"}
    if narrowed and items.exact and name_filter is not None:
        return _narrowed(items)
    return replace(items, exact=items.exact and not narrowed)


def _lists(item: _Target, folder: Path | None) -> bool:
    """Whether what ``item`` lists stands in ``folder``: ``.`` and ``*.txt`` there, not ``sub``."""

    path = _absolute(item.text, item.folder)
    if path is None or folder is None:
        return False
    listed, name = os.path.split(path)
    return str(folder) in ({path, listed} if _WILDCARD.search(name) else {path})


def _find(arguments: list[str], state: _State) -> _Items:
    at = next(
        (i for i, word in enumerate(arguments) if word.startswith("-") or word in {"(", "!"}),
        len(arguments),
    )
    tests = [word for word in arguments[at:] if word not in {"-print", "-print0", "-delete"}]
    pattern = ""
    only = ""
    exact = "-delete" not in arguments or bool(tests)
    while tests:
        if tests[0] == "-name" and len(tests) > 1 and not pattern:
            pattern = tests[1]
        elif tests[:2] == ["-type", "f"]:
            only = "file"
        else:
            exact = exact and tests[0] in {"-exec", "-execdir", "-ok"}
            break
        tests = tests[2:]
    items = state.named(
        arguments[:at] or ["."],
        literal=True,
        children=True,
        name_filter=pattern,
        deep=True,
        only=only,
        hidden=True,
    )
    return replace(items, exact=exact and items.exact)


def _delete(
    name: str, words: list[str], piped: _Items | None, before: _Items, state: _State
) -> bool:
    arguments = words[1:]
    lowered = [word.lower() for word in arguments]

    def note(items: _Items, *, to_bin: bool = False, whole: bool = False) -> bool:
        if whole:
            state.whole.append(items)
        if state.scopes.picked():
            many = any(item.children or _WILDCARD.search(item.text) for item in items.targets)
            items = _narrowed(items) if many else replace(items, exact=False)
        if state.scopes.in_function():
            items = replace(items, exact=False)
        if state.renames:
            items = replace(items, moved=True)
        state.found.append((items, to_bin))
        return True

    if name in _REMOVE[state.dialect]:
        if state.dialect == "powershell":
            splatted = _splatted(arguments, state)
            positional, named = _parameters([word for word in arguments if word not in splatted])
            if "whatif" in named and named["whatif"].lower() != "$false":
                return False
            paths, literal = _paths(positional, named)
            # A folder's "*" takes the subfolders along, after a question at most.
            whole = "recurse" in named or any(re.search(r"(?:^|[\\/])\*$", w) for w in paths)
            if not paths:
                return note(piped if piped is not None else _UNKNOWN, whole=whole)
            items = state.named(paths, literal=literal, hidden="force" in named)
            if "stream" in named:
                items = replace(items, exact=False)
            elif named.keys() & {"filter", "include", "exclude"} and items.exact:
                items = _narrowed(items)
                if "recurse" in named:  # it picks from what is in a folder, not the folder itself
                    targets = [
                        item if _WILDCARD.search(item.text) else replace(item, children=True)
                        for item in items.targets
                    ]
                    items = replace(items, targets=tuple(targets))
            return note(items, whole=whole)
        if state.dialect == "cmd":
            paths, switches, sure = _cmd_paths_and_switches(arguments)
            if name in {"rd", "rmdir"}:
                items = state.named(paths, literal=True)
                return note(replace(items, exact=items.exact and sure), whole="s" in switches)
            hidden = any(switch.startswith("a") for switch in switches)
            items = state.named(paths, only="file", hidden=hidden)
            if "s" in switches or not sure:  # in every folder below as well
                state.whole.append(state.named(paths))
                if sure and not hidden:
                    return note(_in_all_folders(paths, state))
                return note(replace(items, exact=False, missing=True))
            return note(replace(items, exact=items.exact and not hidden))
        if name == "shred" and not any(re.match(r"^-(?!-)\w*u|^--remove", w) for w in arguments):
            return False
        paths = [word for word in arguments if not word.startswith("-")]
        whole = name == "rmdir" or any(
            re.match(r"^-(?!-)\w*[rRd]|^--recursive", w) for w in arguments
        )
        items = state.named(paths, only="" if whole else "file")
        return note(items, whole=whole and name == "rm")
    if name in _TO_TRASH or (name == "gio" and lowered[:1] == ["trash"]):
        paths = [w for w in arguments[name == "gio" :] if not w.startswith("-")]
        return bool(paths) and note(state.named(paths), to_bin=True)
    if name == "clear-recyclebin":
        return note(_UNKNOWN)
    if name == "xargs":
        inner = next((i for i, w in enumerate(lowered) if command_name(w) in _REMOVE["posix"]), -1)
        items = piped if piped is not None else _UNKNOWN
        return inner >= 0 and note(items, whole=_has_recursive_flag(arguments[inner:]))
    if name == "find" and state.dialect == "posix":
        runs = {lowered[i + 1] for i, w in enumerate(lowered[:-1]) if w in {"-exec", "-execdir"}}
        if "-delete" in lowered or any(command_name(run) in _REMOVE["posix"] for run in runs):
            whole = "-delete" in lowered or _has_recursive_flag(arguments)
            return note(_find(arguments, state), whole=whole)
        return False
    if name == "git" and lowered[:1] == ["rm"]:
        paths = [word for word in arguments[1:] if not word.startswith("-")]
        if {"--cached", "-n", "--dry-run"} & set(lowered):
            return False
        # Only files that Git knows go, and its patterns reach into folders.
        plain = len(paths) == len(arguments) - 1 and not any(map(_WILDCARD.search, paths))
        items = state.named(paths, only="file")
        return note(replace(items, exact=items.exact and plain))
    if name == "git" and "clean" in lowered:
        options = lowered[lowered.index("clean") + 1 :]
        forced = any(re.match(r"^-\w*f|^--force$", word) for word in options)
        dry = any(re.match(r"^-\w*n|^--dry-run$", word) for word in options)
        return forced and not dry and note(_UNKNOWN)
    if name == "rsync" and any(word.startswith("--delete") for word in lowered):
        return note(replace(state.named(arguments[-1:]), exact=False))
    if name == "robocopy" and {"/mir", "/purge"} & set(lowered):
        return note(replace(state.named(arguments[1:2]), exact=False))
    if _DOTNET_DELETE.match(words[0]):
        # The path is in the parentheses, which the lexer gives as the next command.
        state.values[_NET_CALL] = _UNKNOWN
        return True
    if _NET_CALL in state.values:
        del state.values[_NET_CALL]
        if name in _GET:  # it gives the full path
            return note(_listing(arguments, state, children=False))
        path = words[0].partition(",")[0]
        made = len(words) > 1 and "," not in words[0]
        if made or _runs(path, state) or re.match(r"\[[\w.]+\]::", path):
            return note(_UNKNOWN)  # something else works the path out
        items = state.named([path], literal=True)
        # .NET keeps to the folder the shell was started in.
        started_in = state.scopes.started_in
        targets = [
            item if item.fixed else replace(item, folder=started_in) for item in items.targets
        ]
        return note(
            replace(items, targets=tuple(targets)),
            to_bin="sendtorecyclebin" in " ".join(lowered + [words[0].lower()]),
        )
    if words[0].lower() == ".delete" and state.dialect == "powershell":
        return note(before)  # (Get-Item a.txt).Delete()
    method = re.fullmatch(r"\$(\w+)\.delete", words[0], re.IGNORECASE)
    if method and state.dialect == "powershell":
        return note(state.values.get(method.group(1).lower(), _UNKNOWN))
    return False


def _has_recursive_flag(arguments: list[str]) -> bool:
    return any(
        re.match(r"^-(?!-)[a-qs-z]*[rR][a-zA-Z]*$|^--recursive$", word) for word in arguments
    )


def _in_all_folders(paths: list[str], state: _State) -> _Items:
    """``del /s old\\*.txt``: the files of that name in ``old`` and in every folder below it."""

    found = []
    for path in paths:
        text = state.expand(path)
        if text is None or state.held(path) is not None:
            return replace(state.named(paths, only="file"), exact=False, missing=True)
        whole = _absolute(text, state.cwd)
        folder, name = os.path.split(text)
        if whole is not None and _Lookup.is_folder(whole):
            folder, name = text, ""
        found.append(
            _Target(
                folder or ".",
                literal=True,
                children=True,
                name_filter=name,
                deep=True,
                only="file",
                folder=state.cwd,
            )
        )
    return _Items(tuple(found), exact=bool(found), missing=not found)


def _cmd_paths_and_switches(arguments: list[str]) -> tuple[list[str], set[str], bool]:
    """What ``del`` and ``rd`` are given, and whether that is all known.

    cmd reads switches in any order and case, several in one word and right after a name:
    ``/s/q``, ``*.txt/S``. In quotes the latter is a path, and the quotes are gone here.
    """

    paths: list[str] = []
    given: list[str] = []
    sure = True
    for word in arguments:
        if is_cmd_switch(word):
            given += word[1:].split("/")
            continue
        path, *after = word.split("/")
        behind = 0
        while behind < len(after) and _DEL_SWITCH.fullmatch(after[-1 - behind].lower()):
            behind += 1
        if path and behind:
            sure = False
            given += after[-behind:]
            word = "/".join([path, *after[:-behind]])
        paths.append(word)
    switches = {switch.lower() for switch in given}
    return paths, switches, sure and all(map(_DEL_SWITCH.fullmatch, switches))


# ---- looking the targets up ---------------------------------------------------------


class _Limit(Exception):
    pass


class _Lookup:
    def __init__(
        self,
        noted: list[tuple[_Items, bool]],
        dialect: ShellDialect,
        may_look: Callable[[Path], bool] | None,
    ) -> None:
        self.noted = noted
        self.dialect = dialect
        self.may_look = may_look
        self.deadline = time.monotonic() + _MAX_SECONDS
        self.looked_at = 0
        self.files: dict[str, None] = {}
        self.folders: dict[str, None] = {}
        self.patterns: dict[str, None] = {}
        self.within: dict[SomeOf, None] = {}
        self.known = True
        self.others = False

    def result(self) -> CommandDeletes:
        for items, _to_bin in self.noted:
            self.known = self.known and items.exact and bool(items.targets)
            self.others = self.others or items.missing or not items.targets
            for target in items.targets:
                shown = self.shown(target)
                if not items.exact:
                    self.leave(target, shown, some=target.narrowed)
                    continue
                if items.moved:
                    picks = not target.literal and _WILDCARD.search(target.text)
                    self.others = self.others or target.children or bool(picks)
                    self.known = self.known and not (picks or self.is_folder(shown))
                try:
                    if not self.look_up(target):
                        self.leave(target, shown, some=bool(target.filters))
                except (_Limit, OSError, ValueError):
                    self.patterns[shown] = None
                    self.not_only_here(target)
        prefixes = tuple(os.path.join(folder, "") for folder in self.folders)
        folders = [item for item in self.folders if not item.startswith(prefixes)]
        inside = {folder: self.files_inside(folder) for folder in folders}
        files = [item for item in self.files if not item.startswith(prefixes)]
        count = None
        if self.known and not self.patterns and not self.within and None not in inside.values():
            count = len(files) + sum(number or 0 for number in inside.values())
        bins = {to_bin for _items, to_bin in self.noted}
        return CommandDeletes(
            files=tuple(files),
            folders=tuple(folders),
            patterns=tuple(self.patterns),
            within=tuple(self.within),
            count=count,
            others=self.others,
            recoverable=bins.pop() if len(bins) == 1 else None,
        )

    def shown(self, target: _Target) -> str:
        text = _absolute(target.text, target.folder) or target.text
        if target.children:
            text = os.path.join(text, target.name_filter or "*")
        return text

    def leave(self, target: _Target, shown: str, *, some: bool) -> None:
        """Note what can't be listed: a pick from a folder, or the text the command gives."""

        picked = self.picked_from(target) if some else None
        if picked is None:
            self.patterns[shown] = None
        else:
            self.within[picked] = None

    def picked_from(self, target: _Target) -> SomeOf | None:
        """What a pick that can't be followed is made from."""

        path = _absolute(target.text, target.folder)
        if path is None:
            return None
        folder, pattern = path, target.name_filter
        if not target.children or (not pattern and _WILDCARD.search(os.path.basename(path))):
            folder, pattern = os.path.split(path)
        if _WILDCARD.search(folder):
            return None
        found: list[str] | None = []
        try:
            if not self.is_folder(folder):
                return None
            found = self.found(replace(target, filters=()))
        except (_Limit, OSError, ValueError):
            found = None
        count = None
        if found and target.only == "file":
            count = sum(not self.is_folder(item) for item in found)
        elif found and not any(self.is_folder(item) for item in found):
            count = len(found)
        return SomeOf(folder, "" if pattern == "*" else pattern, count)

    def look_up(self, target: _Target) -> bool:
        """Note what ``target`` names now; False when nothing there can be named."""

        found = self.found(target)
        if found is None:
            self.not_only_here(target)
            return False
        return self.add(found, target)

    def not_only_here(self, target: _Target) -> None:
        """A pattern alone reads as if ``del /s`` kept to one folder."""

        self.others = self.others or (target.deep and self.dialect == "cmd")

    def found(self, target: _Target) -> list[str] | None:
        path = _absolute(target.text, target.folder)
        if path is None:
            return None
        named = [path] if os.path.lexists(path) and self.allowed(os.path.dirname(path)) else []
        if not named and not target.literal and _WILDCARD.search(path):
            named = self.matching(path, hidden=target.hidden)
        if target.children:
            if not target.literal and _WILDCARD.search(target.text):
                return self.below(path, target) if target.deep else named
            named = [item for folder in named for item in self.children(folder, target)]
        elif (
            target.only == "file"
            and self.dialect == "cmd"
            and any(self.is_folder(item) for item in named)
        ):
            return None  # cmd's del on a folder empties it
        return named

    def below(self, path: str, target: _Target) -> list[str] | None:
        """``Get-ChildItem *.txt -Recurse``: the pattern picks names in every folder below."""

        folder, pattern = os.path.split(path)
        if _WILDCARD.search(folder) or target.name_filter:
            return None
        found = self.children(folder, replace(target, name_filter=pattern))
        # What it does with a folder of such a name isn't the same in every version.
        return None if any(self.is_folder(item) for item in found) else found

    def add(self, found: list[str], target: _Target) -> bool:
        picked = []
        for item in found:
            folder = self.is_folder(item)
            if target.only and folder != (target.only == "folder"):
                continue
            answers = [each.picks(os.path.basename(item), folder=folder) for each in target.filters]
            if False in answers:
                continue
            if None in answers:
                return False
            picked.append((item, folder))
        for item, folder in picked:
            (self.folders if folder else self.files)[item] = None
        return bool(picked)

    def children(self, folder: str, target: _Target) -> list[str]:
        if not self.is_folder(folder):
            return [folder]
        found: list[str] = []
        waiting = [folder]
        while waiting:
            for entry in self.entries(waiting.pop()):
                if target.deep and self.dialect == "cmd" and _leads_elsewhere(entry):
                    raise _Limit
                if not target.hidden and _is_hidden(entry, self.dialect):
                    continue
                if not target.name_filter or self.picks(entry.name, target.name_filter):
                    found.append(entry.path)
                if target.deep and entry.is_dir(follow_symlinks=False):
                    waiting.append(entry.path)
        return found

    def matching(self, path: str, *, hidden: bool) -> list[str]:
        found = [Path(path).anchor]
        for part in Path(path).parts[1:]:
            if not _WILDCARD.search(part):
                found = [os.path.join(folder, part) for folder in found]
                found = [item for item in found if os.path.lexists(item)]
                continue
            found = [
                entry.path
                for folder in found
                if self.is_folder(folder)
                for entry in self.entries(folder)
                if self.picks(entry.name, part)
                and (hidden or part.startswith(".") or not _is_hidden(entry, self.dialect))
            ]
        return found

    def picks(self, name: str, pattern: str) -> bool:
        if _matches(name, pattern, self.dialect):
            return True
        if self.dialect != "posix" and _short_name_may_match(name, pattern):
            self.others, self.known = True, False
        return False

    def files_inside(self, folder: str) -> int | None:
        number = 0
        waiting = [folder]
        try:
            while waiting:
                for entry in self.entries(waiting.pop()):
                    if entry.is_dir(follow_symlinks=False):
                        waiting.append(entry.path)
                    else:
                        number += 1
        except (_Limit, OSError):
            return None
        return number

    def allowed(self, folder: str) -> bool:
        return self.may_look is None or self.may_look(Path(folder))

    def entries(self, folder: str) -> list[os.DirEntry[str]]:
        if not self.allowed(folder):
            raise _Limit
        found = []
        with os.scandir(folder) as scan:
            for entry in scan:
                self.looked_at += 1
                if self.looked_at > _MAX_LOOKED_AT or time.monotonic() > self.deadline:
                    raise _Limit
                found.append(entry)
        return sorted(found, key=lambda entry: entry.name)

    @staticmethod
    def is_folder(path: str) -> bool:
        try:
            return stat.S_ISDIR(os.lstat(path).st_mode)
        except OSError:
            return False


def _leads_elsewhere(entry: os.DirEntry[str]) -> bool:
    """A folder of which it isn't certain that ``del /s`` goes into it: hidden, or a link."""

    if entry.is_dir(follow_symlinks=False):
        return entry.is_junction() or _is_hidden(entry, "cmd")
    return entry.is_symlink() and entry.is_dir()


def _is_hidden(entry: os.DirEntry[str], dialect: ShellDialect) -> bool:
    if dialect == "posix":
        return entry.name.startswith(".")
    try:
        attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attributes & stat.FILE_ATTRIBUTE_HIDDEN)


def _short_name_may_match(name: str, pattern: str) -> bool:
    """Whether Windows may pick ``name`` for its short form: ``*.doc`` also finds ``a.docx``.

    A file whose name doesn't fit eight letters, a dot and three more has a second name such as
    ``A~1.DOC`` on most disks. cmd's patterns and the filters of older PowerShell look at both.
    """

    if re.fullmatch(r"[\w~!#$%&'(){}@^`-]{1,8}(?:\.[\w~!#$%&'(){}@^`-]{1,3})?", name, re.ASCII):
        return False
    stem, dot, ending = name.lstrip(".").rpartition(".")
    stem, ending = (stem, ending) if dot else (ending, "")
    begins = re.sub(r"[ .]", "", stem)[:6]
    return any(
        _matches(f"{begins}~{number}.{ending[:3]}".rstrip(".").upper(), pattern.upper(), "cmd")
        for number in range(1, 10)
    )


def _matches(name: str, pattern: str, dialect: ShellDialect) -> bool:
    if dialect == "cmd":
        pattern = pattern.replace("[", "[[]")  # an ordinary letter there
    elif dialect == "posix":
        pattern = pattern.replace("[^", "[!")
    else:
        pattern = re.sub(r"\[!([^\]]+)\]", r"[\1!]", pattern)  # "not" is unknown to it
    if os.name == "nt" and pattern == "*.*":
        return True
    # A disk that ignores letter case is the rule on Windows and macOS.
    if os.name == "nt" or sys.platform == "darwin":
        name, pattern = name.casefold(), pattern.casefold()
    return fnmatch.fnmatchcase(name, pattern)
