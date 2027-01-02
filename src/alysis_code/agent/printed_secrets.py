"""What a command printed of the files with keys that it names.

A tool that reads a file knows which text is the file's. A command prints anything, so the file is
read beside it, before and after, and what of it stands in the output counts.
"""

from __future__ import annotations

import os
import re
import stat
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatch, fnmatchcase
from itertools import chain, islice
from pathlib import Path
from typing import Any

from ..file_classification import CONFIG_EXTENSIONS
from ..host_file_policy import HostFilePolicy
from ..sensitive_paths import (
    in_key_folder,
    sensitive_path_category,
    wildcard_can_name_sensitive_path,
)
from ..text_file_encoding import decode_text_file
from ..tools.errors import ToolError
from .named_values import calls_a_key, named_keys_of_json
from .sensitive_output import (
    keys_in_line,
    looks_like_a_key,
    names_a_key,
    readings_of_line,
    signed_in_with,
    taints_of_text,
)

_OUTPUT_FIELDS = frozenset({"stdout", "stderr", "output", "text"})
_MAX_FILE_BYTES = 256_000
_MAX_NAMES = 200
_MAX_ENTRIES = 10_000
_MAX_FOLDERS = 20
_MAX_LOOKS = 5_000
_MAX_SEARCHED = 50_000
_MAX_LINKS = 20
_QUOTED = re.compile(r"'([^']+)'|\"([^\"]+)\"")
# One word for a shell, though only a part of it stands in quotes: "app/'.env'".
_PARTLY_QUOTED = re.compile(r"(?:[^\s'\"`=()<>|;&,@]+|'[^'\n]*'|\"[^\"\n]*\")+")
_BETWEEN_WORDS = re.compile(r"[\s'\"`=()<>|;&,@]+")
_BRACES = re.compile(r"([^\s'\"`{}]{0,200})\{([^\s{}]{1,200},[^\s{}]{0,200})\}([^\s'\"`{}]{0,200})")
_WILDCARDS = re.compile(r"[*?[]")
_ENTERS = re.compile(
    r"(?i)(?<![\w-])(?:cd|chdir|pushd|sl|set-location|push-location|-C)\s+(?:/d\s+)?"
    r"(?:'([^'\n]+)'|\"([^\"\n]+)\"|([^\s;&|)]+))"
)
# A name that a command looks for in all folders below: "find . -name .env -exec cat {} +".
_SEARCHES = re.compile(
    r"(?i)(?<![\w-])(?:--?i?name|--?include|--?i?glob|-g|--?filter)(?:\s+|=)"
    r"(?:'([^'\n]+)'|\"([^\"\n]+)\"|([^\s;&|)'\"]+))"
)
# The only variables that say where a file lies without telling anything else.
_PLACES = re.compile(
    r"(?i)\$(?:env:)?(home|userprofile|pwd)(?!\w)|\$\{(home|userprofile|pwd)\}|%(home|userprofile|cd)%"
)
_VARIABLE = re.compile(r"(?:\$(?:env:)?\{?|%)([A-Za-z_]\w*)", re.I)
# How grep, findstr and Select-String begin a line of a file: "a/.env:12:NAME=value".
_NAMED_LINE = re.compile(r"((?:[A-Za-z]:)?[^:\n]{1,400}):(?:\d+:)?(.*)")
# "12:NAME=value", and "    12  NAME=value" as cat -n writes it.
_NUMBERED = re.compile(r"\A\s*\d+(?::|\t|  )")
_SETTING = re.compile(r"(?:export |set )?[A-Za-z_][\w.-]*=\S")
# "NAME=", "name: ", '"name": "' in JSON, also in a text of it, and "'name' => '".
_BEFORE_A_VALUE = r"[=:]>?[ \t]{0,8}\\{0,3}[\"']?"
# "password: abc", "password: a b", '"password": "a b",' and "<password>abc</password>" as a line of
# its own. In a file of settings no value without quotes ends in a comma or a semicolon.
_WHOLE_SETTING = re.compile(
    r"(?:-\s+)?[\"']?(?://[^\s=]*:)?[\w.-]+[\"']?\s*(?:=>|=(?![=>])|:(?=[\s\"']))\s*"
    r"(?:(?:\"(?:\\.|[^\"\\])*\"|'[^']*'),?|(?P<plain>[^\s\"'`]+(?:[ \t]+(?!#)[^\s\"`]+)*(?<![,;({\[])))(?:\s+#.*)?"
    r"|<([\w.-]+)>[^<>]+</\2>"
)
# "str | None = None"
_SIGNS_OF_A_PROGRAM = re.compile(r"[=|&?+<>]+")
# "form.password" and "getPassword()"
_REFERENCE = re.compile(r"[\w$]+(?:\.[\w$]+)+|[\w$.]+\(.*\)")
# Capitals and digits in one long run: "AKIA…", or a line of a private key.
_LONG_KEY = re.compile(r"(?=.*[A-Z])(?=.*\d)\S{20,}")
_IN_A_COMMAND = re.compile(r"[\n;&|]")


@dataclass(slots=True)
class KeyFiles:
    """The files with keys that a command names, as they were when it was looked at."""

    lines: set[str] = field(default_factory=set)
    #: Lines of files such as ".git/COMMIT_EDITMSG", which only a pattern for their folder reaches.
    passed: set[str] = field(default_factory=set)
    #: Names that led to a file, and those that didn't: it lies in a container, or is gone.
    found: set[str] = field(default_factory=set)
    missing: set[str] = field(default_factory=set)
    #: Where the command runs.
    folders: set[Path] = field(default_factory=set)
    #: Whether it prints an older version of such a file, whose lines can't be looked at.
    older: bool = False
    #: The variables in the command. It can load them from the file and print them anywhere.
    variables: set[str] = field(default_factory=set)

    def add(self, other: KeyFiles) -> None:
        self.lines |= other.lines
        self.passed |= other.passed
        self.found |= other.found
        self.folders |= other.folders
        self.older |= other.older
        self.variables |= other.variables
        self.missing = (self.missing | other.missing) - self.found


@dataclass(slots=True)
class _Looks:
    """How much of the files on this computer a call may still look at, however long it is.

    A path counts as one look, like twenty names in a folder and a thousand signs of a file.
    """

    left: int = _MAX_LOOKS

    def take(self, looks: int = 1) -> bool:
        self.left -= looks
        return self.left >= 0


def key_files_named(commands: Iterable[str], folders: Iterable[Path]) -> KeyFiles:
    files = KeyFiles()
    looks = _Looks()
    places = list(dict.fromkeys(folders))
    policy: HostFilePolicy | None = None
    for command in commands:
        words = _words(command)
        aimed = [word for word in words if _aims_at_keys(word)]
        # "config/*" aims at no file, but it can name one.
        patterns = [word for word in words if _WILDCARDS.search(word) and word not in aimed]
        if not aimed and not patterns:
            continue
        files.variables.update(islice(_VARIABLE.findall(command), _MAX_NAMES))
        files.older = files.older or _shows_an_older_version(command)
        policy = policy or HostFilePolicy.capture()
        entered = _entered(command, places)
        files.folders.update(entered[:_MAX_FOLDERS])
        files.missing.update(filter(_names_a_file, aimed))
        # The nearest folder comes first and patterns last, in case there is too much to look at.
        aimed.sort(key=lambda word: _WILDCARDS.search(word) is not None)
        searched = _searched_names(command, aimed)
        paths = chain(
            _paths(aimed, entered, looks),
            _below(entered, searched, looks),
            (
                (path, word)
                for path, word in _paths(patterns, entered, looks)
                if _keeps_keys(path.name)
            ),
        )
        for path, word in paths:
            if os.path.isdir(path):
                files.missing.discard(word)
            elif (text := _text_of(path, policy)) is not None:
                looks.take(len(text) // 1000)
                files.found.add(word)
                by_folder = _WILDCARDS.search(_name_in(word)) and not _holds_keys(path.name)
                lines = files.passed if by_folder else files.lines
                lines.update(filter(None, map(str.strip, text.splitlines())))
    files.missing -= files.found
    return files


def printed_secrets(result: Any, files: KeyFiles) -> set[str]:
    """The values in the output that come from files with keys.

    A line of such a file counts with all it holds, like one that was read. Elsewhere in the output
    only its keys count: a test that names ".env" may well print the word "production".
    """

    printed = printed_text(result)
    if not printed.strip():
        return set()
    lines: set[str] = set()
    secret: list[str] = []
    settings: list[str] = []
    others: list[str] = []
    if files.found or files.missing:
        secret.extend(_patched_lines(printed))
    for line in printed.splitlines():
        plain = _NUMBERED.sub("", line, count=1).strip()
        lines.update((line.strip(), plain))
        named = _NAMED_LINE.match(line)
        if named and re.search(r"[=:]\s*\S|\S{16}", named[2]) and _holds_keys(named[1]):
            secret.append(named[2].strip())
        elif files.older:
            secret.extend([plain] if _SETTING.match(plain) else keys_in_line(plain))
        elif files.missing:
            # The file can't be looked at, so what looks like a setting counts as one of its lines.
            # In another line, of a YAML file or a private key, its keys count.
            (settings if _SETTING.match(plain) else others).append(plain)
    alone = {
        reading: line
        for line in files.passed | files.lines
        for reading in readings_of_line(line)
        if not lines.isdisjoint((reading, f'"{reading}"'))
    }
    # "cut -d= -f2 .env" prints values and nothing else.
    only_values = 2 * len(alone) > len(lines - {""})
    for reading, line in alone.items():
        if len(reading) < 4 and reading.isdigit():
            continue
        by_look = line in files.lines and looks_like_a_key(reading)
        if only_values or by_look or names_a_key(line):
            secret.append(reading)
    for line in files.passed | files.lines:
        if line in lines and any(map(str.isalnum, line)):
            secret.append(line)
        else:
            named = re.match(r"(?:export |set )?(\w+)=", line)
            anywhere = named is not None and named[1] in files.variables
            keys = set(keys_in_line(line, by_look=line in files.lines))
            secret.extend(key for key in keys if _is_printed(key, printed, anywhere))
    secret.extend(_keys_of_a_missing_file(others, files.folders))
    return taints_of_text(secret) | _values_of_a_missing_file(settings, files.folders)


def printed_text(result: Any) -> str:
    return "\n".join(_printed(result))


def _patched_lines(printed: str) -> Iterator[str]:
    """The lines of files with keys in a patch, which also shows what no longer stands in them."""
    in_file = is_named = False
    lines = printed.splitlines()
    for line, after in zip(lines, [*lines[1:], ""], strict=True):
        if is_named:  # "+++ b/.env"
            is_named = False
        elif line.startswith("--- ") and after.startswith("+++ "):
            is_named = True
            names = (name[4:].split("\t")[0].strip('"') for name in (line, after))
            in_file = any(map(_holds_keys, names))
        elif line and line[0] not in " +-@\\":
            in_file = False  # Another file or commit.
        elif in_file and not line.startswith("\\"):  # "\ No newline at end of file"
            # "@@ -3,2 +3,2 @@ NAME=value" may repeat a line that stands above the change.
            yield re.sub(r"\A@@+[^@]*@@+|\A[ +-]", "", line).strip()


def _values_of_a_missing_file(settings: list[str], folders: Iterable[Path]) -> set[str]:
    """What is secret in lines that may come from a file nobody can look at.

    They may as well come from anything else that the command runs: "MODE=test", "SOURCE=src/app".
    Such a line counts, but no path in it, and a short word only if its name says that it is a key.
    """
    known: set[str] = set()
    for number, line in enumerate(dict.fromkeys(settings)):
        named = names_a_key(line)
        for value in taints_of_text([line]):
            if value.strip() == line or not (
                (len(value) < 8 and not named)
                or (number < _MAX_NAMES and _is_a_path(value, folders))
            ):
                known.add(value)
    return known


def _keys_of_a_missing_file(lines: list[str], folders: Iterable[Path]) -> Iterator[str]:
    """The keys in other lines that may come from such a file: those a name tells of, and long
    ones like the lines of a private key. "test_login2" and "list2.txt" may look like keys too.

    A name tells of one only where the line is a setting and nothing else: a sentence or a program
    that says "password: " has no key behind it."""
    by_look: set[str] = set()
    for line in dict.fromkeys(lines):
        in_json = named_keys_of_json(line)
        if in_json is not None:
            named = set(in_json)
        elif _is_a_setting(line):
            # 'Expected: "password: is too short"' is a sentence in quotes. "Password=abc;" is none.
            line = line if names_a_key(line) else line.replace(": ", "; ")
            named = set(keys_in_line(line, by_look=False))
        else:
            named = {key for word in line.split() for key in signed_in_with(word)}
        yield from named
        by_look.update(set(filter(_LONG_KEY.fullmatch, keys_in_line(line))) - named)
    for number, key in enumerate(by_look):
        if number >= _MAX_NAMES or not _is_a_path(key, folders):
            yield key


def _is_a_setting(line: str) -> bool:
    match = _WHOLE_SETTING.fullmatch(line)
    if match is None:
        return False
    # "error: password: is too short" is a sentence: a value without quotes holds no second name.
    # "password = form.password" is a line of a program.
    words = (match["plain"] or "").split()
    return not any(
        (word.endswith(":") and number < len(words) - 1)
        or _SIGNS_OF_A_PROGRAM.fullmatch(word)
        or (_REFERENCE.fullmatch(word) and calls_a_key(word))
        for number, word in enumerate(words)
    )


def _is_a_path(value: str, folders: Iterable[Path]) -> bool:
    """Whether a text names a thing on this computer, or a new one in a folder that is there."""
    for folder in folders:
        path = path_on_this_computer(folder, value)
        if path is None:
            continue
        # "/9jA+b=" is no path, though its first sign is a folder too.
        is_inside = path.parent not in (folder, Path(path.anchor))
        if os.path.lexists(path) or (is_inside and os.path.isdir(path.parent)):
            return True
    return False


def _is_printed(key: str, printed: str, anywhere: bool) -> bool:
    if looks_like_a_key(key):
        return key in printed
    # A password can be an everyday word, such as "postgres". It counts where a value stands.
    before = r"(?<!\w)" if anywhere else _BEFORE_A_VALUE
    return len(key) > 1 and bool(re.search(rf"{before}{re.escape(key)}(?!\w)", printed))


def _printed(value: Any, field_name: str = "") -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _printed(item, str(key))
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _printed(item, field_name)
    elif isinstance(value, str) and field_name in _OUTPUT_FIELDS:
        yield value


def _holds_keys(path: str) -> bool:
    return sensitive_path_category(path) is not None


def _keeps_keys(name: str) -> bool:
    """Whether a file keeps keys by its name, and is no program or text about them: "secrets.py"."""
    kind = sensitive_path_category(name)
    if kind == "secret_file":
        return Path(name).suffix.casefold() in {"", *CONFIG_EXTENSIONS}
    return kind is not None


def _aims_at_keys(word: str) -> bool:
    return _holds_keys(word) or wildcard_can_name_sensitive_path(word)


def _name_in(word: str) -> str:
    return re.split(r"[/\\]", word)[-1]


def _names_a_file(word: str) -> bool:
    """Whether a word can only mean a file with keys, and no folder or everyday word: "secret"."""
    name = _name_in(word)
    return (name != word or "." in word) and not in_key_folder(name) and _aims_at_keys(name)


def _shows_an_older_version(command: str) -> bool:
    """Whether git prints a whole file with keys as it was: "git show HEAD:config/secrets.yml"."""
    for part in _IN_A_COMMAND.split(command):
        words = _BETWEEN_WORDS.split(part)
        if "git" in words and not {"show", "cat-file"}.isdisjoint(words):
            if any(":" in word and _aims_at_keys(word.rpartition(":")[2]) for word in words):
                return True
    return False


def _words(command: str) -> list[str]:
    """Every word of a command that can be a path, however its shell reads it."""
    words = [match[1] or match[2] for match in _QUOTED.finditer(command)]
    words += [
        re.sub(r"['\"]", "", word)
        for word in _PARTLY_QUOTED.findall(command)
        if re.search(r"['\"]", word)
    ]
    for match in islice(_BRACES.finditer(command), _MAX_NAMES):  # ".{env,npmrc}"
        words += [match[1] + part + match[3] for part in match[2].split(",")]
    # A space in a name, as a POSIX shell writes it.
    for word in _BETWEEN_WORDS.split(command.replace("\\ ", "\0")):
        word = word.strip("{}").replace("\0", " ")
        words.append(word)
        if ":" in word:  # "HEAD:.env", "-v ./.env:/app/.env", but also "D:\shop\.env"
            words += word.split(":")
    return list(islice(dict.fromkeys(filter(None, words)), 10 * _MAX_NAMES))


def _entered(command: str, folders: list[Path]) -> list[Path]:
    """The folders, and those the command goes into: "cd app && cat .env"."""
    places = list(folders)
    for match in islice(_ENTERS.finditer(command), 10):
        places += [
            place
            for folder in places[:_MAX_FOLDERS]
            if (place := _place(match.group(1, 2, 3), folder)) and os.path.isdir(place)
        ]
    return list(dict.fromkeys(places))


def _place(names: tuple[str | None, ...], folder: Path) -> Path | None:
    return path_on_this_computer(folder, next(filter(None, names)))


def _paths(words: list[str], folders: list[Path], looks: _Looks) -> Iterator[tuple[Path, str]]:
    seen: set[tuple[Path, str]] = set()
    for folder in folders:
        for word in words:
            path = path_on_this_computer(folder, word) if looks.take() else None
            if path is None:
                continue
            # In a shell "*" leaves hidden names out. A pattern aimed at one may be for "find".
            hidden = os.name == "nt" or _aims_at_keys(word)
            is_pattern = _WILDCARDS.search(word)
            for found in _matches(path, looks, hidden=hidden) if is_pattern else (path,):
                if (found, word) not in seen:
                    seen.add((found, word))
                    yield found, word


def path_on_this_computer(folder: Path, word: str) -> Path | None:
    """Where a word leads from a folder, or nothing where a look would reach out of this computer.

    The host looks without the command's sandbox. So no variable goes into a name but those of
    the home folder and the current one, and a network place is left alone.
    """

    def value(match: re.Match[str]) -> str:
        name = next(filter(None, match.groups())).lower()
        return str(folder) if name in {"pwd", "cd"} else os.path.expanduser("~")

    path = _PLACES.sub(value, word)
    if path == "~" or path.startswith(("~/", "~\\")):
        path = os.path.expanduser("~") + path[1:]
    if re.search(r"[$%~\0]", path) or _is_elsewhere(word) or _is_elsewhere(path):
        return None
    place = Path(os.path.normpath(folder / path))
    return None if _leads_elsewhere(place) else place


def _is_elsewhere(path: str) -> bool:
    plain = path.replace("\\", "/")
    if os.name == "nt" and plain.startswith("//?/") and not plain.lower().startswith("//?/unc"):
        plain = plain[4:]  # How Windows gives the target of an ordinary link.
    return plain.startswith(("//", "/??/")) or bool(
        re.match(r"/(?:net|network|afs|dev|proc|sys)(?:/|$)", os.path.normpath(plain), re.I)
    )


def _leads_elsewhere(path: Path) -> bool:
    """Whether a link on the way leads to a network place. No link is followed to find out."""
    try:
        for _ in range(_MAX_LINKS):
            if _is_elsewhere(str(path)):
                return True
            link = next(
                (part for part in (*reversed(path.parents), path) if part.is_symlink()), None
            )
            if link is None:
                return False
            target = os.readlink(link)
            if _is_elsewhere(target):
                return True
            path = Path(os.path.normpath(link.parent / target / path.relative_to(link)))
    except (OSError, ValueError):
        pass
    return True


def _matches(path: Path, looks: _Looks, *, hidden: bool) -> list[Path]:
    """The files with keys that a pattern names. No folder is looked into through a link that
    leads elsewhere, so each step is checked before the next one ("glob" would follow it)."""
    places = [Path(path.anchor)]
    patterns = 0
    for part in path.parts[1:]:
        inside: list[Path] = []
        listed = False
        for place in places[:_MAX_NAMES]:
            if not looks.take() or _leads_elsewhere(place):
                continue
            if os.path.lexists(place / part):  # Also a folder whose own name holds a bracket.
                inside.append(place / part)
            elif _WILDCARDS.search(part):
                listed = True
                inside += [
                    found
                    for found in _named_like(place, part, looks)
                    if hidden or part.startswith(".") or not found.name.startswith(".")
                ]
        patterns += listed
        if patterns > 2:
            return []
        places = inside
    with_keys = islice((place for place in places if _holds_keys(str(place))), _MAX_NAMES)
    return [place for place in with_keys if looks.take() and not _leads_elsewhere(place)]


def _named_like(folder: Path, pattern: str, looks: _Looks) -> list[Path]:
    try:
        with os.scandir(folder) as entries:
            names = [entry.name for entry in islice(entries, _MAX_ENTRIES)]
    except OSError:
        return []
    looks.take(len(names) // 20)
    return [folder / name for name in sorted(names) if fnmatch(name, pattern)]


def _searched_names(command: str, aimed: list[str]) -> list[str]:
    """The names of files with keys that a command looks for in every folder below."""
    names = [match[1] or match[2] or match[3] for match in _SEARCHES.finditer(command)]
    names += [parts[-1] for word in aimed if "**" in (parts := re.split(r"[/\\]", word))[:-1]]
    wanted = filter(_aims_at_keys, dict.fromkeys(names))
    return [name for name in islice(wanted, _MAX_FOLDERS) if not in_key_folder(name)]


def _below(folders: list[Path], names: list[str], looks: _Looks) -> Iterator[tuple[Path, str]]:
    """The files with keys of these names in the folders and below, the nearest ones first.

    Like "find", it follows no link. The command walks through the same folders itself.
    """
    waiting = deque(folders if names else ())
    seen: set[str] = set()
    left = _MAX_SEARCHED
    while waiting and left > 0:
        folder = waiting.popleft()
        if str(folder) in seen or _is_elsewhere(str(folder)):
            continue
        seen.add(str(folder))
        try:
            with os.scandir(folder) as entries:
                inside = [
                    (entry, entry.is_dir(follow_symlinks=False)) for entry in islice(entries, left)
                ]
        except OSError:
            continue
        left -= len(inside) + 1
        for entry, is_folder in inside:
            if is_folder:
                waiting.append(Path(entry.path))
                continue
            for name in names:
                if fnmatchcase(entry.name.casefold(), name.casefold()) and _holds_keys(entry.name):
                    if looks.take():
                        yield Path(entry.path), name


def _text_of(path: Path, policy: HostFilePolicy) -> str | None:
    """The text of an ordinary file that the file tools may read too."""
    try:
        policy.guard_read(path.parent, path.name)
        # Opening a pipe would wait for its writer, whatever stood there a moment ago.
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with open(os.open(path, flags), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return None
            return decode_text_file(file.read(_MAX_FILE_BYTES))[0]
    except (OSError, ValueError, ToolError):
        return None
