"""What one file step really did to the files it names.

A file step can fail before it touches anything (the text to replace isn't there, the folder is not
the owl's to change), or part-way through a change. Its error does not say which. The record does:
the step's tool names the files it is to change and notes each change as it makes it, and a change
that broke off is settled by looking at the same places again.
"""

from __future__ import annotations

import json
import os
import posixpath
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .owl_outcome_check import MAX_FILES, UnconfirmedStep

#: The private argument that carries a call's record to its tool. Like the Stop signal's, it is an
#: object, so it never enters what the model, a log or a worker reads.
FILE_CHANGE_RECORD_ARG = object()
# Of what each step was asked, for the outcome check: of one text in it, and in all.
MAX_ASKED_TEXT_CHARS = 300
MAX_ASKED_CHARS = 1_500


def _identity(found: os.stat_result) -> tuple[int, ...]:
    return found.st_dev, found.st_ino, found.st_mode, found.st_size, found.st_mtime_ns


def _standing(root: Path, path: str) -> object:
    """What stands at ``path``, what it leads to if it is a link, and which folders above exist."""
    target = root / path
    try:
        folders = tuple(os.path.lexists(folder) for folder in target.parents)
        try:
            named = _identity(os.lstat(target))
        except (FileNotFoundError, NotADirectoryError):
            return folders, None
        try:
            reached = _identity(os.stat(target))
        except (FileNotFoundError, NotADirectoryError):
            reached = None
    except (OSError, ValueError):
        # It can't be looked at, so nothing can say that it stayed the same.
        return object()
    return folders, named, reached


class FileChangeRecord:
    """The changes one file step made, and whether every one of them is accounted for."""

    def __init__(self) -> None:
        #: Every file the step was to change.
        self.named: set[str] = set()
        #: Those whose change ran to its end.
        self.changed: set[str] = set()
        #: Those whose change broke off and left them other than they were.
        self.broken: set[str] = set()

    @property
    def settled(self) -> bool:
        return not self.broken

    @property
    def nothing_changed(self) -> bool:
        return self.settled and not self.changed

    @property
    def undone(self) -> set[str]:
        """The files that stayed as they were."""
        return self.named - self.changed - self.broken

    def names(self, paths: Iterable[str]) -> set[str]:
        """Note that the step is to change these files."""
        named = {posixpath.normpath(path) for path in paths}
        self.named |= named
        return named

    @contextmanager
    def change(self, root: Path, paths: Iterable[str]) -> Iterator[None]:
        """Run one change to ``paths`` and note how it ended."""
        named = self.names(paths)
        before = {path: _standing(root, path) for path in named}
        try:
            yield
        except BaseException:
            if {path: _standing(root, path) for path in named} != before:
                self.broken |= named
            raise
        self.changed |= named


def _brief(value: Any) -> Any:
    """``value`` with each long text cut in its middle, so that two texts still differ where they
    begin, where they end or in their length."""
    if isinstance(value, dict):
        return {key: _brief(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_brief(item) for item in value]
    if isinstance(value, str) and len(value) > MAX_ASKED_TEXT_CHARS:
        half = MAX_ASKED_TEXT_CHARS // 2
        return f"{value[:half]} [... {len(value)} characters ...] {value[-half:]}"
    return value


class OwlFileOutcomes:
    """What an owl's file steps did this turn, and those that left a file as it was.

    Only the same step again settles one that left a file as it was. Whether another change did
    what it was to do (the right text this time, another tool), or something else beside it, is the
    outcome check's to read: it gets every step in order. A file handed to the person is another
    matter: saved whole under its name, it is what an earlier try at that name was for.
    """

    def __init__(self) -> None:
        #: Each step that changed a file, or was to: what it was asked and what became of it.
        self.steps: list[dict[str, Any]] = []
        self._undone: list[tuple[dict[str, Any], UnconfirmedStep]] = []

    def record(
        self,
        *,
        call_id: str,
        tool: str,
        arguments: dict[str, Any],
        result: str,
        changes: FileChangeRecord,
        handed_over: bool = False,
    ) -> None:
        asked = {"tool": tool, **{k: v for k, v in arguments.items() if k != "description"}}
        # The shortest values first, so that a cut leaves out no path.
        brief = sorted(_brief(asked).items(), key=lambda item: len(str(item[1])))
        entry = json.dumps(dict(brief), ensure_ascii=False)[:MAX_ASKED_CHARS]
        if changes.settled:
            self._undone = [
                (earlier, step)
                for earlier, step in self._undone
                if earlier != asked
                and not (
                    handed_over and step.tool == tool and changes.changed.issuperset(step.files)
                )
            ]
        if changes.undone or changes.nothing_changed:
            step = UnconfirmedStep(
                call_id,
                tool,
                "files_not_changed",
                entry=entry,
                result=result,
                files=tuple(sorted(changes.undone)),
            )
            self._undone.append((asked, step))
        self.steps.append(
            {"id": call_id, "asked": entry, "changed": sorted(changes.changed)[:MAX_FILES]}
        )

    def undone(self) -> list[UnconfirmedStep]:
        return [step for _asked, step in self._undone]


__all__ = ["FILE_CHANGE_RECORD_ARG", "FileChangeRecord", "OwlFileOutcomes"]
