"""What a code review can read beside the patch: files as they are after the change, and searches.

Everything here only reads, and only what Git knows in the reviewed state. Paths that are likely
to hold secrets are refused, and what is shown has gone through the same hiding as the patch.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from .ide.protocol import redact_private_keys
from .tools.fs import classify_sensitive_path

READ_FILE = "read_file"
SEARCH_CODE = "search_code"
REVIEW_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": READ_FILE,
            "description": (
                "Read a file of the repository as it is after the change. Lines are numbered. "
                "Name a range of lines for a long file."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": "Path from the repository's root."},
                    "line_start": {"type": "integer", "minimum": 1},
                    "line_end": {"type": "integer", "minimum": 1},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": SEARCH_CODE,
            "description": (
                "Find where a text stands in the repository after the change, such as the callers "
                "of a changed function. Returns lines that hold exactly this text, and files "
                "whose path holds it."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text"],
                "properties": {
                    "text": {"type": "string", "description": "One line at most, no pattern."},
                    "path": {
                        "type": "string",
                        "description": "Search only this file or folder.",
                    },
                },
            },
        },
    },
]

_LINE_RANGE = re.compile(r"[\s\[(]*(\d{1,9})(?:\s*(?:,|-|–|:|to)\s*(\d{1,9}))?[\s\])]*")
_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_LINES_PER_READ = 400
_MAX_LINE_CHARS = 400
_MAX_MATCHES = 60
_MAX_PATHS = 20
_MAX_SEARCH_CHARS = 200
_MAX_SEARCH_BYTES = 1024 * 1024
_MAX_LIST_BYTES = 16 * 1024 * 1024


class GitOutput(Protocol):
    stdout: bytes
    returncode: int
    stdout_truncated: bool


class SourceUnavailable(ValueError):
    """What was asked for can't be shown. The text says why, for the model."""


@dataclass(slots=True)
class ReviewSources:
    """The repository in the reviewed state: a commit, or the files on disk without one."""

    workspace: Path
    revision: str | None
    run_git: Callable[..., GitOutput]
    normalize_path: Callable[[str], str]
    # Hides the secrets in a text, given with the path of its file.
    redact: Callable[..., str]
    looks_binary: Callable[[bytes], bool]
    _lines: dict[str, list[str]] = field(default_factory=dict)
    _paths: list[str] | None = None
    read_paths: set[str] = field(default_factory=set)

    def answer(self, name: str, arguments: Mapping[str, Any]) -> str:
        try:
            if name == READ_FILE:
                return self._read(arguments)
            if name == SEARCH_CODE:
                return self._search(arguments)
            raise SourceUnavailable(
                f"There is no tool with this name. Use {READ_FILE} or {SEARCH_CODE}."
            )
        except SourceUnavailable as reason:
            return f"Not available: {reason}"

    def _read(self, arguments: Mapping[str, Any]) -> str:
        path = self._path(arguments.get("path"))
        lines = self._file(path)
        self.read_paths.add(path)
        named = [*_numbers(arguments.get("line_start")), *_numbers(arguments.get("line_end"))]
        first = named[0] if named else 1
        last = named[-1] if len(named) > 1 else len(lines)
        if first > max(1, len(lines)) or last < first:
            raise SourceUnavailable(f"{path} has {len(lines)} lines.")
        end = last
        last = min(end, len(lines), first + _MAX_LINES_PER_READ - 1)
        shown = "\n".join(
            f"{number}| {_short(line)}"
            for number, line in enumerate(lines[first - 1 : last], start=first)
        )
        more = f"\n[Go on with line_start {last + 1}.]" if last < min(len(lines), end) else ""
        return f"{path}, lines {first} to {last} of {len(lines)}:\n{shown}{more}"

    def _search(self, arguments: Mapping[str, Any]) -> str:
        text = arguments.get("text")
        if not isinstance(text, str) or not text.strip() or "\n" in text or "\0" in text:
            raise SourceUnavailable("Give a text of one line.")
        if len(text) > _MAX_SEARCH_CHARS:
            raise SourceUnavailable(f"The text is longer than {_MAX_SEARCH_CHARS} characters.")
        within = self._path(arguments["path"], folder=True) if arguments.get("path") else ""
        matches, complete = self._matches(text, within)
        named = [
            path
            for path in self._all_paths()
            if text.casefold() in path.casefold() and (not within or _inside(path, within))
        ]
        parts = []
        if matches:
            count = f"{len(matches)}" if complete else f"more than {len(matches)}"
            shown = [self._shown_match(*match) for match in _spread(matches, _MAX_MATCHES)]
            parts.append(
                f"Lines with this text ({count}, {len(shown)} shown):\n" + "\n".join(shown)
            )
        if named:
            parts.append(
                f"Files with this text in their path ({len(named)}):\n"
                + "\n".join(named[:_MAX_PATHS])
            )
        return "\n\n".join(parts) or f"Nothing found for: {text}"

    def _matches(self, text: str, within: str) -> tuple[list[tuple[str, int]], bool]:
        output = self.run_git(
            [
                "grep",
                *(() if self.revision else ("--untracked",)),
                "-n",
                "-I",
                "-z",
                "--full-name",
                "--no-color",
                "-F",
                "-e",
                text,
                *((self.revision,) if self.revision else ()),
                "--",
                *((f":(literal){within}",) if within else ()),
            ],
            stdout_limit=_MAX_SEARCH_BYTES,
        )
        if output.returncode not in (0, 1) and not output.stdout:
            raise SourceUnavailable("The search failed.")
        allowed = set(self._all_paths())
        matches: list[tuple[str, int]] = []
        prefix = f"{self.revision}:" if self.revision else ""
        for record in output.stdout.split(b"\n"):
            raw_path, separator, rest = record.partition(b"\0")
            number = re.match(rb"\d+", rest)
            path = os.fsdecode(raw_path).removeprefix(prefix)
            if separator and number and path in allowed:
                matches.append((path, int(number[0])))
        return matches, not output.stdout_truncated

    def _shown_match(self, path: str, number: int) -> str:
        try:
            lines = self._file(path)
        except SourceUnavailable:
            return f"{path}:{number}"
        return (
            f"{path}:{number}| {_short(lines[number - 1].strip()) if number <= len(lines) else ''}"
        )

    def _path(self, raw: object, *, folder: bool = False) -> str:
        if not isinstance(raw, str) or not raw.strip():
            raise SourceUnavailable("Give a path from the repository's root.")
        try:
            path = self.normalize_path(raw.strip().removeprefix("./").rstrip("/"))
        except (RuntimeError, ValueError) as error:
            raise SourceUnavailable("This path is not one of the repository.") from error
        if not folder and classify_sensitive_path(path).sensitive:
            raise SourceUnavailable("This file can hold secrets, so it isn't shown.")
        if self.redact(path) != path:
            raise SourceUnavailable("This path can't be shown.")
        return path

    def _all_paths(self) -> list[str]:
        if self._paths is None:
            args = (
                ["ls-tree", "-r", "-z", "--name-only", "--full-tree", self.revision]
                if self.revision
                else ["ls-files", "-z", "--cached", "--others", "--exclude-standard"]
            )
            output = self.run_git(args, stdout_limit=_MAX_LIST_BYTES)
            names = [
                name
                for name in dict.fromkeys(os.fsdecode(output.stdout).split("\0"))
                if name and "\n" not in name and not classify_sensitive_path(name).sensitive
            ]
            hidden = self.redact("\n".join(names)).split("\n")
            self._paths = [
                name for name, shown in zip(names, hidden, strict=False) if name == shown
            ]
        return self._paths

    def _file(self, path: str) -> list[str]:
        if path not in self._lines:
            raw = self._bytes_of_commit(path) if self.revision else self._bytes_on_disk(path)
            if len(raw) > _MAX_FILE_BYTES:
                raise SourceUnavailable("The file is too large to be shown.")
            if self.looks_binary(raw):
                raise SourceUnavailable("The file is not a text.")
            text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
            # Hidden in the whole file, not in the part that is shown: a key can span many lines.
            hidden = self.redact(redact_private_keys(text, keep_lines=True), path)
            if hidden.count("\n") != text.count("\n"):
                raise SourceUnavailable("The file can't be shown without its secrets.")
            self._lines[path] = hidden.removesuffix("\n").split("\n")
        return self._lines[path]

    def _bytes_of_commit(self, path: str) -> bytes:
        output = self.run_git(
            ["cat-file", "blob", f"{self.revision}:{path}"], stdout_limit=_MAX_FILE_BYTES + 1
        )
        if output.returncode != 0 and not output.stdout_truncated:
            raise SourceUnavailable("There is no such file after the change.")
        return output.stdout

    def _bytes_on_disk(self, path: str) -> bytes:
        # A file that Git ignores is no part of the project, and often holds what is private.
        if path not in self._all_paths():
            raise SourceUnavailable("There is no such file in the project.")
        target = self.workspace / PurePosixPath(path)
        try:
            if target.resolve(strict=True) != self.workspace.resolve() / PurePosixPath(path):
                raise SourceUnavailable("The path leads somewhere else.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(target, flags | getattr(os, "O_NONBLOCK", 0)), "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise SourceUnavailable("This is not a file.")
                return file.read(_MAX_FILE_BYTES + 1)
        except OSError as error:
            raise SourceUnavailable("The file can't be read.") from error


def _spread(matches: list[tuple[str, int]], limit: int) -> list[tuple[str, int]]:
    """At most ``limit`` matches, a few of every file before many of one."""
    by_file: dict[str, list[tuple[str, int]]] = {}
    for match in matches:
        by_file.setdefault(match[0], []).append(match)
    chosen: list[tuple[str, int]] = []
    turn = 0
    while len(chosen) < min(limit, len(matches)):
        for found in by_file.values():
            if turn < len(found) and len(chosen) < limit:
                chosen.append(found[turn])
        turn += 1
    return sorted(chosen)


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(f"{folder}/")


def _short(line: str) -> str:
    return line if len(line) <= _MAX_LINE_CHARS else f"{line[:_MAX_LINE_CHARS]} […]"


def _numbers(raw: object) -> list[int]:
    """The line numbers a model named: 12, "12", [12, 40] or "12-40" all say which lines."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, list) or (isinstance(raw, int) and not isinstance(raw, bool)):
        raw = json.dumps(raw)
    numbers = _LINE_RANGE.fullmatch(raw) if isinstance(raw, str) else None
    found = [int(number) for number in numbers.groups() if number] if numbers else []
    if not found or min(found) < 1:
        raise SourceUnavailable(
            "Give line_start and line_end as one whole number each, such as 12 and 40, from 1 on."
        )
    return found
