"""What a turn may still say and do with the values of a file with keys that it has read.

Every value of such a file is hidden in what is shown and stored. A tool call is another matter:
with a mark in place of a value it opens another file, or writes the mark into one. So a call runs
as the model wrote it, or not at all, and what is saved of it is masked like everything else. It
doesn't run when it would pass on a key, except into a file with keys that holds it already. A key
that the call itself brings, such as a password the person wrote, may go into every file with keys.
The file's other settings, such as the name of a second file or a number, go through. A call that
leaves this computer may tell less: no key wherever it stands, and no other setting that says more
than a plain word does.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..desktop_connections import CONNECTION_TOOLS
from ..tools.fs import classify_sensitive_path
from ..tools.registry import get_builtin_tool_metadata
from .named_values import keys_by_place, line_names_a_key, values_of_json, written_as_keys
from .printed_secrets import path_on_this_computer
from .sensitive_output import (
    PATH_ARGUMENTS,
    SensitiveToolBoundary,
    key_names_in,
    may_be_a_secret,
    names_a_key,
    paths_in_call,
    readings_of_line,
    redact_values,
    signed_in_with,
    taints_of_text,
)

NOT_PASSED_ON = {
    "error_code": "key_in_call",
    "error": (
        "Not run: this call holds a password, key or private setting of a file with keys, "
        "and those are never passed on in a call. Let the program read the file itself, or change "
        "the file the value stands in with the file tools. Never write the value in another way "
        "to get it through."
    ),
    "dispatched": False,
    "dispatch_state": "not_dispatched",
}
#: Calls that only tell somebody something. They run with the value hidden, as an answer does.
TELLS = frozenset(
    {
        "report_blocker",
        "request_user_input",
        "wait_user_input",
        "suggest_next_steps",
        "update_plan",
        "send_owl_message",
        "subagent_run",
        "subagent_spawn",
        "subagent_resume",
        "subagent_steer",
    }
)
# Files of settings, where a name says what a value is. In any other file each value can be a key.
_SETTINGS = frozenset({"environment_file", "secret_file", "printed_secret"})
_NUMBERED = re.compile(r"\d+: ?")
_ELSEWHERE = frozenset({"browser", "github", "network", "web"})
_ABOUT_APPS = frozenset(tool[1] for tool in CONNECTION_TOOLS)
_LOOPBACK = re.compile(
    r"(?:https?://)?(?:localhost|127(?:\.\d{1,3}){3}|\[::1\])(?::\d+)?(?:/[\w./-]*)?", re.I
)
_MOST_BYTES = 4_000_000
_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
# "postgres14" and "2026Z" are no keys, though they hold letters and digits.
_WORD_AND_NUMBER = re.compile(r"[^\W\d_]+\d{1,4}|\d+[^\W\d_]{1,3}")


@dataclass(slots=True)
class ValuesInCalls:
    """The keys among the values a turn has read. Its other values are ordinary settings."""

    keys: set[str] = field(default_factory=set)
    #: Keys that a call was to write into such a file, and that weren't read from one.
    given: set[str] = field(default_factory=set)
    #: What a tool declared private. It is hidden in every other tool's call, whatever it is.
    private: set[str] = field(default_factory=set)
    #: Settings that say more than a plain word does. They stay on this computer.
    telling: set[str] = field(default_factory=set)

    def learn(
        self,
        taints: Collection[str],
        boundary: SensitiveToolBoundary,
        *,
        folders: Collection[Path],
        written: str,
        printed: str = "",
        given: bool = False,
    ) -> set[str]:
        """Take in the values of one result, or of a call where they are ``given``, and return
        those to hide in what is shown. ``printed`` is what a command wrote around them.

        An ordinary setting stays readable where the person wrote it in the request, and where it
        is the name of a file: neither tells anything new."""
        if boundary.ephemeral_io:
            self.private.update(taints)
            return set(taints)
        if not set(boundary.categories) <= _SETTINGS:
            lines = {taint for taint in taints if "\n" not in taint}
            lines -= {line for line in lines if (plain := _without_number(line)) and plain in lines}
            self._note(lines, given)
            return set(taints)
        texts = _texts_among(taints)
        lines = {line for text in texts for line in _settings_in(text)}
        values = {value for line in lines for value in readings_of_line(line)}
        named = {key for line in lines for key in _named_keys(line)}
        placed = {key for text in texts for key in keys_by_place(text)}
        placed.update(set(keys_by_place(printed)).intersection(taints))
        for key in placed:
            named.update((key, *readings_of_line(f"value={key}")))
        files = {value for value in values | named if _names_a_file(value, folders)}
        # A password can be the name of a folder by chance. Written as a path, it leads there.
        found = {key for key in named if key not in files or not re.search(r"[./\\~]", key)}
        for value in values - named - files:
            found.update(filter(_looks_random, re.split(r"[\W_]+", value)))
        self._note(found, given)
        here = "\n".join(filter(_LOOPBACK.fullmatch, values))
        self.telling.update(
            value for value in values - files if value not in here and not _says_little(value)
        )
        readable = {
            value
            for value in values.intersection(taints) - found
            if value in files
            or (
                value in written
                and _stands_in(value, written)
                and not any(key in value for key in found)
            )
        }
        return set(taints) - readable

    def _note(self, found: Collection[str], given: bool) -> None:
        keys = {key for key in found if _can_be_a_key(key)}
        if given:
            self.given |= keys - self.keys
        else:
            self.keys |= keys - self.given

    def runs_as_written(
        self,
        name: str,
        arguments: Any,
        *,
        root: Path,
        folder: Path,
        written: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> bool | None:
        """Whether a call runs as the model wrote it: True, or False where it doesn't run at all.
        None is for a call that runs with the values hidden. ``folder`` is the one the session
        works in, inside its ``root``."""
        if redact_values(arguments, self.private) != arguments:
            return None
        if leaves_this_computer(name, metadata):
            return not self._tells_others(arguments, written)
        keys = _passed_on(self.keys, arguments)
        # A patch counts its names from the root, and any other call says so if it does.
        by_root = name == "git_apply_patch" or (
            isinstance(arguments, dict) and arguments.get("path_base") == "workspace_root"
        )
        start = root if by_root else folder
        if not keys and not _passed_on(self.given, arguments):
            return True
        if _hold_already(paths_in_call(name, arguments), keys, start):
            return True
        return None if name in TELLS else False

    def held_in(self, arguments: Any) -> bool:
        """Whether a call with these arguments would pass on a key."""
        return bool(_passed_on(self.keys | self.given, arguments))

    def as_kept(self, name: str, arguments: Any, hidden: Collection[str]) -> Any:
        """The arguments of a call as they are shown and saved: without the hidden values, but
        with the names of its files, unless a key stands in one."""
        kept = redact_values(arguments, hidden)
        if kept is arguments or not isinstance(kept, dict):
            return kept
        paths = {
            key: arguments[key]
            for key in PATH_ARGUMENTS & arguments.keys()
            if paths_in_call(name, {key: arguments[key]})
            and not _stand_in(self.keys | self.given | self.private, [str(arguments[key])])
        }
        return {**kept, **paths}

    def _tells_others(self, arguments: Any, written: str) -> bool:
        kept = self.keys | self.given
        kept |= {value for value in self.telling if not _stands_in(value, written)}
        return _stand_in(kept, list(_texts(arguments)))


def leaves_this_computer(name: str, metadata: Mapping[str, Any] | None) -> bool:
    """Whether a tool hands its arguments to a site, a connected app or a tool server."""
    tool = get_builtin_tool_metadata(name)
    if tool is not None:
        return name in _ABOUT_APPS or not _ELSEWHERE.isdisjoint(tool.categories)
    return str((metadata or {}).get("tool_type") or "builtin") != "builtin"


def _hold_already(paths: Collection[str], keys: Collection[str], folder: Path) -> bool:
    """Whether these are all files with keys that hold these keys already."""
    for path in paths:
        place = path_on_this_computer(folder, path)
        if place is None or not classify_sensitive_path(path).sensitive:
            return False
        text = _text_of(place)
        if not all(key in text for key in keys):
            return False
    return bool(paths)


def _text_of(place: Path) -> str:
    try:
        if not place.is_file() or place.stat().st_size > _MOST_BYTES:
            return ""
        content = place.read_bytes()
    except OSError:
        return ""
    wide = content.startswith((b"\xff\xfe", b"\xfe\xff"))
    return content.decode("utf-16" if wide else "utf-8", errors="replace")


def _without_number(line: str) -> str:
    return _NUMBERED.sub("", line, count=1) if _NUMBERED.match(line) else ""


def _texts_among(taints: Collection[str]) -> list[str]:
    """The texts that these values were taken from, without the values each of them gives."""
    left = {taint for taint in taints if "\\" not in taint or _unescaped(taint) not in taints}
    texts: list[str] = []
    for text in sorted(left, key=lambda text: ("\n" not in text, -len(text), text)):
        if text not in left:
            continue
        left -= taints_of_text([text])
        lines = [line for line in text.splitlines() if line.strip()]
        plain = [_without_number(line.lstrip()) for line in lines]
        texts.append("\n".join(plain) if all(plain) else text)
    return texts


def _settings_in(text: str) -> list[str]:
    values = values_of_json(text)
    if values is None:
        return [line.strip() for line in text.splitlines()]
    return [f"value={value}" for value in values]


def _unescaped(text: str) -> str | None:
    try:
        return str(json.loads(f'"{text}"'))
    except ValueError:
        return None


def _named_keys(line: str) -> Iterator[str]:
    """What a name, or its place in an address, calls a key in a line of a settings file."""
    for word in line.split():
        if "://" in word:
            yield from signed_in_with(word)
    yield from key_names_in(line)
    if line_names_a_key(line) and re.search(r"[=:]\s*\S", line):
        yield from readings_of_line(line)


def _can_be_a_key(value: str) -> bool:
    """A name can call a switch or a number a key: ``USE_AUTH=true``, ``TOKEN=1``."""
    return (
        any(map(str.isalnum, value))
        and may_be_a_secret(value)
        and not (value.isdigit() and len(value) < 3)
    )


def _looks_random(text: str) -> bool:
    letters, digits = any(map(str.isalpha, text)), any(map(str.isdigit, text))
    return (len(text) >= 8 and letters and digits and not _WORD_AND_NUMBER.fullmatch(text)) or (
        len(text) >= 20 and letters and text != text.lower() and text != text.upper()
    )


def _says_little(value: str) -> bool:
    """One plain word, or a short number or name such as "eu-west-1"."""
    return (
        value.isalpha()
        or (len(value) < 12 and re.fullmatch(r"\w+(?:[.:-]\w+)*", value) is not None)
        or not any(map(str.isalnum, value))
    )


def _names_a_file(value: str, folders: Collection[Path]) -> bool:
    """Whether a value leads to something on this computer. Nothing elsewhere is asked for it."""
    if len(value) > 1024 or not any(map(str.isalnum, value)):
        return False
    places = (path_on_this_computer(folder, value) for folder in folders)
    return any(place is not None and os.path.lexists(place) for place in places)


def _stands_in(value: str, text: str) -> bool:
    return re.search(rf"(?<![^\W_]){re.escape(value)}(?![^\W_])", text) is not None


def _stand_in(values: Collection[str], texts: Collection[str]) -> bool:
    """Whether one of the values stands in a text, an everyday word only as a word of its own."""
    return any(
        value in text and (not _is_everyday(value) or _stands_in(value, text))
        for value in values
        for text in texts
    )


def _is_everyday(key: str) -> bool:
    return len(key) < 4 or (key.isalpha() and len(key) < 16) or (key.isdigit() and len(key) < 8)


def _passed_on(keys: Collection[str], arguments: Any) -> set[str]:
    """The keys that these arguments hold: an everyday word only where a name calls it a key."""
    texts = list(_texts(arguments))
    held = {key for key in keys if any(key in text for text in texts)}
    everyday = {key for key in held if _is_everyday(key)}
    if not everyday:
        return held
    return (held - everyday) | written_as_keys(everyday, arguments, texts)


def _texts(arguments: Any) -> Iterator[str]:
    """Every text in the arguments, also as a program reads it that takes it for JSON."""
    for text in _written_in(arguments):
        yield text
        # A text can be JSON in JSON.
        for _ in range(3):
            if "\\" not in text:
                break
            text = _without_escapes(text)
            yield text


def _without_escapes(text: str) -> str:
    def meant(match: re.Match[str]) -> str:
        sign = match[1]
        return chr(int(sign[1:], 16)) if len(sign) == 5 else _ESCAPES.get(sign, sign)

    plain = re.sub(r"\\(u[0-9a-fA-F]{4}|.)", meant, text, flags=re.S)
    # A sign outside the first 65,536 is written as two.
    return plain.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _written_in(value: Any, name: str = "") -> Iterable[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _written_in(item, str(key))
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _written_in(item, name)
    elif value is not None and not isinstance(value, bool):
        yield f"{name}={value}" if name and names_a_key(name) else str(value)
