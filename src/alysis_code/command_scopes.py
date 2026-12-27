"""The folder a command line works in and what its variables hold, one step after the other.

``rm a.txt && cd sub`` deletes in the first folder, ``(cd sub && make); rm a.txt`` too, and
after ``if …; then cd sub; fi`` nobody can say. ``Scopes`` follows the folder and the variables
through lists, pipes, groups, conditions and loops. Where the outcome depends on something that
is only known when the command runs, the folder is ``None`` and the variable is ``unknown``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .shell_command_lexer import ShellDialect, SimpleCommand
from .windows_command_policy import command_name

_ENTER = {"cd", "chdir", "set-location", "sl"}
_PUSH = {"pushd", "push-location"}
_POP = {"popd", "pop-location"}
_LOOPS = {"for", "while", "until", "select", "foreach", "foreach-object", "%", "do"}
_CLOSES = {")": "(", "}": "{", "fi": "if", "done": "loop", "esac": "case"}
_SKIPS = {"continue", "break", "return"}
# What runs the block after it later, or somewhere else.
_NAMES_A_FUNCTION = {"function", "filter"}
_RUNS_LATER = {"start-job", "start-threadjob", "invoke-command", "icm", "register-objectevent"}
_EXISTS = {"-e", "-f", "-d", "-L", "-h"}


@dataclass
class _Frame[Value]:
    kind: str
    folder: Path | None
    pushed: list[Path | None]
    values: dict[str, Value]
    loop: bool = False
    #: In a loop: past ``while …; do``.
    body: bool = False
    #: How many deletes were noted when it opened.
    noted: int = 0
    #: Whether a test, or a jump out of the round, decides about what follows.
    picks: bool = False
    #: One branch of a condition ended in another folder.
    branched: bool = False
    list_start: Path | None = None
    step_start: Path | None = None
    #: The folder counts only as long as ``&&`` leads on.
    unsure: bool = False
    #: Every step of the list so far was a change to a folder that is there.
    surely_run: bool = True
    piped: bool = False
    #: After ``||``: a step may have been left out, also when ``&&`` leads on from it.
    either: bool = False
    after_or: tuple[Path | None] | None = None
    #: What runs this block later: a function, a variable or a command such as Start-Job.
    function: str = ""

    def __post_init__(self) -> None:
        self.list_start = self.step_start = self.folder


@dataclass
class Scopes[Value]:
    dialect: ShellDialect
    folder: Path | None
    home: Path
    unknown: Value
    #: Whether a folder is there when the command comes to it.
    is_there: Callable[[Path], bool]
    values: dict[str, Value] = field(default_factory=dict)
    pushed: list[Path | None] = field(default_factory=list)
    frames: list[_Frame[Value]] = field(default_factory=list)
    #: The command line as written.
    written: str = ""
    #: Functions that change the folder when they are called.
    moving: set[str] = field(default_factory=set)
    #: The variables that a function or a kept block sets, by its name.
    setting: dict[str, set[str]] = field(default_factory=dict)
    _last: tuple[str, ...] = ()
    _header: str = ""  # a function was named, and its body hasn't come yet
    _loop_ahead: bool = False
    _test: list[str] | None = None

    def __post_init__(self) -> None:
        self.started_in = self.folder
        self._open("command")

    # ---- what the steps do ---------------------------------------------------------

    def enter(self, name: str, arguments: list[str], expand: Callable[[str], str | None]) -> bool:
        """Take in ``name`` if it changes the folder."""

        called = self._called(name, arguments)
        for each in called:
            for held in self.setting.get(each, ()):
                self.assign(held, self.unknown)
        if called & self.moving:
            self._move(None)
            return True
        if name in _POP:
            self._move(self.pushed.pop() if self.pushed and not arguments else None)
            return True
        if name not in _ENTER | _PUSH:
            return False
        paths = [word for word in arguments if not word.startswith("-") and word.lower() != "/d"]
        if not arguments and self.dialect == "cmd":
            return True  # says where it is
        if name in _PUSH:
            self.pushed.append(self.folder)
            if not arguments and self.dialect == "powershell":
                return True
        if not arguments and self.dialect == "posix" and name in _ENTER:
            self._move(self.home)
            return True
        stack = self.dialect == "powershell" and any(w.lower().startswith("-s") for w in arguments)
        target = expand(paths[0]) if len(paths) == 1 and not stack else None
        if self.dialect == "posix" and "CDPATH" in self.values and target and target[0] not in "./":
            target = None  # looked for in the folders that CDPATH names
        if target is not None and not os.path.isabs(target):
            rooted = re.match(r"^[A-Za-z]:|^[\w.]+::|^\\\\", target)
            target = os.path.join(self.folder, target) if self.folder and not rooted else None
        if target is None:
            self._move(None)
            return True
        drive = os.path.splitdrive(target)[0].casefold()
        if self.dialect == "cmd" and name in _ENTER and "/d" not in (w.lower() for w in arguments):
            # Without /d, cmd remembers the folder for that drive and stays where it is.
            if self.folder is None or os.path.splitdrive(self.folder)[0].casefold() != drive:
                self._move(None)
                return True
        parts = Path(target).parts
        above = Path(*parts[: parts.index("..")]) if ".." in parts[1:] else None
        # In a POSIX shell, ``cd missing/..`` fails and stays where it is.
        if self.dialect == "posix" and above and not self.is_there(above):
            self.frames[-1].unsure = True
        follows_links = self.dialect == "posix" and "-P" in arguments
        self._move(Path(os.path.realpath(target) if follows_links else os.path.normpath(target)))
        return True

    def _called(self, name: str, arguments: list[str]) -> set[str]:
        """The functions and kept blocks that a command runs or hands on."""

        if self.dialect == "posix":
            return {name}
        words = [name.lower(), *(word.lower() for word in arguments if word.startswith("$"))]
        return {word.split(".")[0] if word.startswith("$") else word for word in words}

    def _move(self, folder: Path | None) -> None:
        frame = self.frames[-1]
        there = folder is not None and self.is_there(folder)
        # It may fail, or not be reached: only what follows with && then runs there.
        frame.unsure = frame.unsure or not there or not frame.surely_run
        self.folder = None if frame.either or self.in_function() else folder
        self.moving |= {each.function for each in self.frames if each.function}

    def assign(self, name: str, value: Value, *, after: str = "") -> None:
        """Give a variable its value; ``after`` is what stands before the command."""

        if after in {"&&", "||"} and name in self.values and self.values[name] != value:
            value = self.unknown
        self.values[name] = value
        for frame in self.frames:
            if frame.function:
                self.setting.setdefault(frame.function, set()).add(name)

    def in_function(self) -> bool:
        """Whether this step runs only when something calls it, wherever that is."""

        return any(frame.function for frame in self.frames)

    def picked(self) -> bool:
        """Whether a loop goes on to this step only for some of what it goes through."""

        found = False
        for frame in reversed(self.frames):
            found = found or frame.picks
            if frame.loop:
                return found
        return False

    # ---- lists, pipes, groups, conditions and loops -----------------------------------

    def before(self, item: SimpleCommand, noted: int) -> int | None:
        """Follow what stands before ``item``.

        Gives the number of the first noted delete that ran in a loop which changes folder on
        every round, so that its folder isn't certain after all.
        """

        moved: list[int] = []
        last, self._last = self._last, item.words
        for at, token in enumerate(item.between):
            function = self._function(token, last, item.between[:at]) if token in "({" else ""
            if function:
                self._open(token, noted)
                self._in_function(function)
            elif token in "({":
                self._open(token, noted)
            elif token in ")}":
                moved += self._close(token)
            else:
                moved += self._separator(token)
        if len(item.words) > 1 and item.words[0].lower() in _NAMES_A_FUNCTION:
            self._header = item.words[1].lower()
        self.frames[-1].step_start = self.folder
        moved += self._keywords(item.words, noted)
        return min(moved, default=None)

    def after(self, words: list[str], *, moved: bool) -> None:
        """Note what a command that has run means for the ones after it."""

        frame = self.frames[-1]
        frame.surely_run = frame.surely_run and moved and not frame.unsure
        name = command_name(words[0]) if words else ""
        if self._test is not None:
            self._test += words
        if name in _SKIPS:
            for outer in reversed(self.frames):
                outer.picks = True
                if outer.loop:
                    break
        elif name in {"[", "[[", "test"} and not _asks_existence(words):
            # What a loop or a condition itself asks is no pick inside it.
            frame.picks = frame.picks or (frame.kind != "if" and (frame.body or not frame.loop))

    def finish(self, frames: int = 1) -> int | None:
        """Close what is still open at the end of the command, down to ``frames`` of them."""

        moved: list[int] = []
        while len(self.frames) > frames:
            moved += self._close("")
        return min(moved, default=None)

    def _open(self, kind: str, noted: int = 0) -> None:
        frame = _Frame(kind, self.folder, list(self.pushed), dict(self.values), noted=noted)
        if kind == "{":
            frame.loop, self._loop_ahead = self._loop_ahead, False
            frame.picks = self._test is not None and not _asks_existence(self._test)
            self._test = None
        self.frames.append(frame)

    def _function(self, token: str, last: tuple[str, ...], between: tuple[str, ...]) -> str:
        """The function, or the variable, whose block opens here and only runs later."""

        if between and between[-1] != "\n" and between[-1] not in "()":
            return ""
        signs = [token for token in between if token != "\n"]
        if self._header and token == "{":
            name, self._header = self._header, ""
            return name
        if not last or signs not in ([], ["(", ")"]):
            return ""
        first = last[0].lower()
        if signs:
            return last[-1].lower() if self.dialect == "posix" else ""
        if self.dialect != "powershell" or token == "(":
            return ""
        if first in _RUNS_LATER:
            return f" {first}"  # nothing calls it by that name
        kept = re.match(r"^\$[\w:]+(=?)$", first) and (first[-1] == "=" or last[1:2] == ("=",))
        return first.rstrip("=") if kept and len(last) <= 2 else ""

    def _in_function(self, name: str) -> None:
        self.frames[-1].function = name
        self.folder = self.frames[-1].step_start = self.frames[-1].list_start = None
        for held in self.values:
            # Set twice, it may hold something else by the time the function is called.
            again = re.escape(held) + (r"\+?=" if self.dialect == "posix" else r"\s*\+?=")
            if len(re.findall(rf"(?<![\w-]){again}", self.written, re.IGNORECASE)) > 1:
                self.values[held] = self.unknown

    def _close(self, token: str) -> list[int]:
        kind = _CLOSES.get(token, token)
        if len(self.frames) == 1 or (kind and all(kind != item.kind for item in self.frames)):
            return []  # such as the bracket after a pattern in ``case``
        moved: list[int] = []
        while True:
            frame = self.frames.pop()
            if frame.function:  # nothing of it has run yet
                self.folder, self.pushed = frame.folder, frame.pushed
                self._forget_values_since(frame)
            elif frame.kind == "(" and self.dialect == "posix":  # a shell of its own
                self.folder, self.values, self.pushed = frame.folder, frame.values, frame.pushed
            else:
                if self.folder != frame.folder or frame.branched:
                    self.folder = None
                    if frame.loop:
                        moved.append(frame.noted)
                if self.pushed != frame.pushed:
                    self.pushed = []
                if frame.kind != "(":
                    self._forget_values_since(frame)
            self.frames[-1].surely_run = False
            if len(self.frames) == 1 or not kind or frame.kind == kind:
                return moved

    def _forget_values_since(self, frame: _Frame[Value]) -> list[str]:
        changed = [
            name
            for name, value in self.values.items()
            if name != "_" and frame.values.get(name) != value
        ]
        self.values.update(dict.fromkeys(changed, self.unknown))
        return changed

    def _separator(self, token: str) -> list[int]:
        moved: list[int] = []
        while token == "\n" and self.frames[-1].kind == "line":
            moved += self._close("line")
        frame = self.frames[-1]
        if self.dialect == "posix" and (token == "|" or frame.piped):
            # Each part of a pipe is a shell of its own.
            self.folder = frame.step_start
        frame.piped = token == "|"
        frame.either = frame.either or token == "||"
        if token == "||" and self.folder != frame.list_start:
            # What comes now runs if the change failed; after the list, it didn't.
            frame.after_or = (None if frame.unsure else self.folder,)
            self.folder = None
        if token in {"|", "&&", "||"}:
            return moved
        if token == "&" and self.dialect == "posix":
            self.folder = frame.list_start  # the whole list went to the background
        elif frame.after_or is not None:
            self.folder = frame.after_or[0]
        elif frame.unsure:
            self.folder = None
        frame.unsure, frame.surely_run, frame.either, frame.after_or = False, True, False, None
        frame.list_start = self.folder
        return moved

    def _keywords(self, words: tuple[str, ...], noted: int) -> list[int]:
        moved: list[int] = []
        for index, word in enumerate(words):
            name = word.lower()
            if self.dialect == "cmd":
                # What a condition or a loop leads to goes on to the end of the line.
                if name in {"if", "for"}:
                    self._open("line", noted)
                    self.frames[-1].loop = name == "for"
                    asked = [each.lower() for each in words[index + 1 : index + 3]]
                    self.frames[-1].picks = name == "if" and "exist" not in asked
                if name not in {"if", "do"}:
                    break
                continue
            if self.dialect == "powershell":
                if name.startswith(":"):  # a loop's own name: `:files foreach (…) { … }`
                    continue
                named = name in _LOOPS or name.endswith(".foreach")
                self._loop_ahead = self._loop_ahead or named
                if name in {"if", "elseif", "else"}:
                    self._test = [] if name != "else" else ["else"]
                break
            if name in {"if", "case"} or (name in _LOOPS and name != "do"):
                self._open("loop" if name in _LOOPS else name, noted)
                self.frames[-1].loop = name in _LOOPS
                self.frames[-1].picks = name == "case" or (
                    name == "if" and not _asks_existence(list(words[index + 1 :]))
                )
                if name not in {"if", "while", "until"}:
                    break
            elif name in {"else", "elif"}:
                frame = self.frames[-1]
                frame.picks = True
                if self.folder != frame.folder or self.pushed != frame.pushed:
                    self.folder, self.pushed, frame.branched = None, [], True
                # Set in one branch, a value is certain in neither that nor what comes after.
                for changed in self._forget_values_since(frame):
                    frame.values.pop(changed, None)
            elif name in {"fi", "done", "esac"}:
                moved += self._close(name)
            elif name == "do":
                self.frames[-1].body = True
            elif name not in {"then", "!", "time"}:
                break
        self.frames[-1].step_start = self.folder
        return moved


def _asks_existence(test: list[str]) -> bool:
    """Whether a condition only asks if the file is there: then no other file is meant."""

    if not test:
        return False
    name = command_name(test[0])
    if name == "test-path":
        return True
    return name in {"[", "[[", "test"} and test[1:2] != [] and test[1] in _EXISTS and len(test) <= 4
