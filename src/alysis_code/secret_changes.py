"""What a command prints about changed files, without the text of those that may hold secrets.

``git show``, ``git log -p``, ``git stash show -p`` and a script that calls them all print a patch
in the same form, on every system. So the patch is read, not the command: each part begins with
``diff --git`` and says how many lines belong to it.
"""

from __future__ import annotations

import re

from .diff_paths import _normalize_git_path, _unquote_path, parse_diff_git_line
from .sensitive_paths import sensitive_path_category

_COLOUR = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# ``git log --graph`` draws its lines in front of everything.
_BEGINS = re.compile(r"(?P<graph>[ |*\\/_.-]*)diff --(?P<kind>git|cc|combined) (?P<names>.+)")
_EMPTY = re.compile(r"[ |*\\/]*\r?")
_ABOUT_THE_FILE = re.compile(
    r"(?:index|mode|old mode|new mode|deleted file mode|new file mode|similarity index"
    r"|dissimilarity index|rename from|rename to|copy from|copy to|---|\+\+\+|Binary files)(?: |$)"
)
_NAMED = re.compile(r"(rename from|rename to|copy from|copy to|---|\+\+\+) (.+)")
_HUNK = re.compile(r"(@@+)((?: [-+]\d+(?:,\d+)?)+) \1")
_NEXT_COMMIT = re.compile(
    r"[ |*\\/_.-]*commit [0-9a-f]{7,64}(?: .*)?|From [0-9a-f]{40,64} Mon Sep 17 00:00:00 2001"
)
_NOT_SHOWN = (
    "(not shown up to the next file or commit: the changes of this file may hold passwords or keys)"
)


class _Part:
    """The lines about one file, from ``diff --git`` on."""

    def __init__(self, begins: re.Match[str]) -> None:
        self._graph = len(begins["graph"])
        self._header = f"diff --{begins['kind']} {begins['names']}"
        self._named: list[str] = []
        # How many lines of this hunk are left in each old file and in the new one.
        self._left: list[int] | None = None
        # A form without a sign at each line, such as --word-diff: only the next part ends it.
        self._open_end = False

    @property
    def in_its_text(self) -> bool:
        """Whether the lines from here on hold what is in the file. By then its names are known."""
        return self._open_end or self._left is not None

    def ends_at(self, begins: re.Match[str], plain: str) -> bool:
        """Whether a line that looks like the start of a part is one, and not text of this file.

        Text stands behind this part's own graph and a sign. A message is further in than what
        follows it, so a patch that is quoted there ends at the first real one.
        """
        if not self._expects_more() or len(begins["graph"]) <= self._graph:
            return True
        return plain[self._graph] not in " +-"

    def _expects_more(self) -> bool:
        return not self._open_end and self._left is not None and max(self._left) > 0

    def takes(self, plain: str) -> bool:
        """Whether this line still belongs to the file."""
        text = plain[self._graph :]
        if self._expects_more():
            self._count(text)
            return not (self._open_end and _NEXT_COMMIT.fullmatch(plain))
        if self._open_end:
            return not _NEXT_COMMIT.fullmatch(plain)
        if hunk := _HUNK.match(text):
            sizes = [part.partition(",")[2] or "1" for part in hunk[2].split()]
            self._left = [int(size) for size in sizes]
            return True
        if text.startswith("GIT binary patch"):
            self._open_end = True
            return True
        if text.startswith("\\"):  # no newline at the end of the file
            return True
        if self._left is None:
            if not _ABOUT_THE_FILE.match(text):
                return False
            if named := _NAMED.match(text):
                # Git ends a name that holds a space with a tab, and a pager may write that as spaces.
                self._named.append(named[2].split("\t", 1)[0].rstrip())
            return True
        # The count can end before the text does: --word-diff=porcelain gives one line as three,
        # and a line end of its own inside a line splits it. So nothing after a secret text is
        # shown before something that is surely not from the file.
        self._open_end = bool(self.secret_names()) and not _NEXT_COMMIT.fullmatch(plain)
        return self._open_end

    def _count(self, text: str) -> None:
        if text.startswith("\\"):
            return
        olds = len(self._left) - 1
        signs = text[:olds].ljust(olds)
        if set(signs) - set(" +-"):
            self._open_end = True
            return
        for index, sign in enumerate(signs):
            # A line that went is in the files with a minus only, any other in those without a plus.
            self._left[index] -= sign == "-" or (sign == " " and "-" not in signs)
        self._left[-1] -= "-" not in signs

    def secret_names(self) -> list[str]:
        payload = self._header.split(" ", 2)[2]
        names = [_normalize_git_path(name) for name in self._named if name != "/dev/null"]
        if not names and self._header.startswith("diff --git "):
            names = [name for name in parse_diff_git_line(self._header) if name]
            # Two names with spaces and nothing else that tells them apart.
            names = names or payload.split(" ")
        elif not names:
            names = [_unquote_path(payload)]
        return [name for name in dict.fromkeys(names) if sensitive_path_category(name)]


class _WithoutSecrets:
    """Goes through the lines of one output and says of each what is to be shown."""

    def __init__(self) -> None:
        self.names: dict[str, None] = {}
        self._part: _Part | None = None
        self._secret: list[str] | None = None  # those of the part, once its text began
        self._empty: list[str] = []

    @property
    def in_doubt(self) -> bool:
        """Whether the next line may have to be left out."""
        return self._part is not None and self._secret != []

    def line(self, line: str) -> list[str]:
        plain = _COLOUR.sub("", line).removesuffix("\r")
        begins = _BEGINS.fullmatch(plain)
        if begins and (self._part is None or self._part.ends_at(begins, plain)):
            return [*self._ended(_Part(begins)), line]
        if self._part is None:
            return [line]
        if not self._part.takes(plain):
            return [*self._ended(), line]
        if self._secret is None and self._part.in_its_text:
            self._secret = self._part.secret_names()
            if self._secret:
                self.names.update(dict.fromkeys(map(_as_text, self._secret)))
                return [_NOT_SHOWN]
        if not self._secret:
            return [line]
        # An empty line can be the one that Git puts before the next commit.
        if _EMPTY.fullmatch(plain):
            self._empty.append(line)
        else:
            self._empty.clear()
        return []

    def end(self) -> list[str]:
        return self._ended()

    def _ended(self, following: _Part | None = None) -> list[str]:
        empty, self._empty = self._empty, []
        self._part, self._secret = following, None
        return empty


def _as_text(name: str) -> str:
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def without_secret_changes(text: str) -> tuple[str, list[str]]:
    """``text`` without the changes of files that may hold secrets, and the names of these files.

    The lines about such a file stay, so that a reader sees that it changed.
    """

    if "diff --" not in text:
        return text, []
    reader = _WithoutSecrets()
    # Not splitlines(): a file may hold other signs that end a line there.
    shown = [part for line in text.split("\n") for part in reader.line(line)]
    return "\n".join([*shown, *reader.end()]), list(reader.names)


class SecretChangesFilter:
    """The same for an output that is read while the command still runs, in pieces of a line."""

    _LONGEST_KEPT = 65_536  # A line about a file, or the start of a commit, is never as long.

    def __init__(self) -> None:
        self._reader = _WithoutSecrets()
        self._begun = ""  # the line that has not ended yet, as far as it is needed
        self._given = False  # whether its beginning was shown

    @property
    def names(self) -> list[str]:
        return list(self._reader.names)

    def pieces(self, text: str) -> list[str]:
        """What of ``text`` can be shown now. ``text`` is a line or a piece of one."""
        ended = text.endswith("\n")
        piece = text.removesuffix("\n")
        self._begun = (self._begun + piece)[: self._LONGEST_KEPT]
        if not ended:
            self._given = self._given or not self._reader.in_doubt
            return [text] if self._given and text else []
        shown = self._reader.line(self._begun)
        if self._given:
            shown = [piece]
        self._begun, self._given = "", False
        return [line + "\n" for line in shown]

    def end(self) -> list[str]:
        """What was held back and can be shown, now that nothing follows."""
        held = self._begun and not self._given
        *whole, last = self._reader.line(self._begun) if held else [""]
        self._begun, self._given = "", False
        whole += self._reader.end()
        return [*(line + "\n" for line in whole), *([last] if last else [])]
