"""Files an owl made this turn that the person can't open: they stand in the owl's working folder,
and the chat shows a file only once the owl has put it there."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from ..person_request import host_attach_tool
from .owl_outcome_check import REPLY_AGAIN

# What people open, not what an owl writes for itself on the way (a spec, a script, a log).
_DOCUMENTS = frozenset(
    {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".rtf", ".pdf", ".csv", ".txt", ".md"}
    | {".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".webm", ".mp3", ".wav", ".zip"}
)
_OFFICE = frozenset({".docx", ".xlsx", ".pptx", ".pdf"})
_MAX_NAMED = 10


class OwlDeliveries:
    """Which of the turn's files the owl attached, as they were then."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._attached: set[tuple[Path, int, int]] = set()
        #: Whether the owl put any file in the chat this turn.
        self.gave_a_file = False

    def attached(self, path: object) -> None:
        self.gave_a_file = True
        if isinstance(path, str) and (state := self._state(path)):
            self._attached.add(state)

    def missing(self, touched: Collection[str], answer: str) -> list[str]:
        """The documents among ``touched`` that the answer names and the chat doesn't have as they
        are now. One the answer doesn't name may be a step on the way, so it is left alone."""
        said = _plain(answer)
        return [
            path
            for path in self._not_in_chat(touched)
            if re.search(rf"(?<![\w.-]){re.escape(_plain(Path(path).name))}(?!\w)", said)
        ][:_MAX_NAMED]

    def results(self, touched: Collection[str]) -> list[str]:
        """The files that are what was asked for although the answer only says "done": the
        person's own attached files that were changed, or else the one document of the turn."""
        from ..acp.owl_files import UPLOAD_FOLDER

        found = self._not_in_chat(touched)
        own = [path for path in found if UPLOAD_FOLDER in Path(path).parts]
        documents = [path for path in found if Path(path).suffix.lower() in _OFFICE]
        if not own and len(documents) == 1 and not self.gave_a_file:
            return documents
        return own[:_MAX_NAMED]

    def _not_in_chat(self, touched: Collection[str]) -> list[str]:
        return [
            path
            for path in sorted(touched)
            if Path(path).suffix.lower() in _DOCUMENTS
            and (state := self._state(path)) is not None
            and state not in self._attached
        ]

    def location(self, path: str) -> str:
        return str((self._root / path).resolve())

    def _state(self, path: str) -> tuple[Path, int, int] | None:
        try:
            file = (self._root / path).resolve()
            status = file.stat()
        except (OSError, ValueError, RuntimeError):
            return None
        return (file, status.st_mtime_ns, status.st_size) if file.is_file() else None


def attach_finished_files(
    tools: Mapping[str, Any],
    deliveries: OwlDeliveries,
    paths: Collection[str],
) -> list[str]:
    """Put these files in the chat with the host's own step. Returns the ones the chat now has.

    ``tools`` are the turn's: they know what the person's request allows, so nothing is asked."""
    tool = next(
        (tool for name, tool in tools.items() if host_attach_tool(name, tool.metadata)), None
    )
    if tool is None:
        return []
    shown = []
    for path in paths:
        try:
            result = tool.run({"path": deliveries.location(path)})
        except Exception:
            # The answer stands without it, as it would have.
            continue
        if isinstance(result, dict) and not (result.get("error") or result.get("is_error")):
            deliveries.attached(path)
            shown.append(path)
    return shown


def _plain(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def undelivered_feedback(paths: Collection[str]) -> str:
    return (
        "Your reply was not shown: it tells the person about a file they can't open. Your working "
        "folder is not visible to them, and the chat shows a file only after attach_file. Not in "
        "the chat as it is now: " + ", ".join(paths) + ". Call attach_file for what they should "
        "have, now, before you reply. Skip it only if the person's own message asked for the file "
        "in a folder they named. " + REPLY_AGAIN
    )
