"""The folders of an owl's own chats, which a run of its routine may read without a card.

Every run of a routine works in an empty folder of its own, while the file its task is about usually
lies in the folder of the chat the routine was made in. The host names both with the prompt of such
a run:

    "owlRoutineFolders": {"read": ["/…/chat-1", "/…/chat-2"], "madeIn": "/…/chat-1"}

Only the engine's file tools count, only for reading, and only while every path the step names lies
in one of these folders once its links are followed. A command, a change, a file that may hold a
secret and everything the person wants to be asked about are decided as in any other turn. On Linux
no other folder can be asked for, so there these reads are all that opens
(ScopedAccess.free_read_folder).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..agent.scoped_access import (
    FILE_TOOLS,
    SandboxAccessApproval,
    asks_for_folders,
    directory_identity,
)
from ..config import ConfigError


@dataclass(frozen=True)
class RoutineFolders:
    read: tuple[str, ...]
    made_in: str = ""

    def note(self) -> str:
        """What a run is told, so that it looks for the task's files where they are."""
        if not self.made_in:
            return ""
        return (
            f"This routine was made in a chat whose files are in {self.made_in}. The folder of this "
            "run is a new, empty one. A file the task names without a full path is most likely in "
            "that chat's folder: open it there by its full path. You may read there without asking. "
            + (
                "Changing something there still needs the person's approval."
                if asks_for_folders()
                else "Nothing there can be changed from this run: what it saves stays in its own folder."
            )
        )

    def lets_read(
        self, request: Any, asked_about: Callable[[Any], bool] | None = None
    ) -> bool | str:
        """Whether this request is one of a file tool to read in these folders and nothing more.

        ``asked_about`` says whether one of the person's own-word rules may be about it. For a chat
        that doesn't exist, where a yes would open nothing, the answer is what the owl is told.
        """
        if (
            not isinstance(request, SandboxAccessApproval)
            or request.authentication
            or request.metadata.get("access") != "read"
            or request.metadata.get("tool") not in FILE_TOOLS
            or not request.files
        ):
            return False
        if all(map(self._holds, request.files)):
            return not (asked_about and asked_about(request))
        if self.made_in and any(map(self._names_no_chat, request.files)):
            return (
                "Nothing was read: no chat has that folder. The files of the chat this routine was "
                f"made in are in {self.made_in}. Copy that path exactly."
            )
        return False

    def _names_no_chat(self, file: str) -> bool:
        """Whether a path goes through a folder of a chat, or of an owl, that isn't there, as one
        with a slip in its long name does."""
        try:
            path, owl = Path(file).resolve(), Path(self.made_in).parent
            while not path.parent.exists():
                path = path.parent
            return not path.exists() and path.parent in {owl, owl.parent}
        except (OSError, RuntimeError, ValueError):
            return False

    def _holds(self, file: str) -> bool:
        try:
            path = Path(file).resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        for folder in self.read:
            if not path.is_relative_to(folder):
                continue
            try:
                # A folder that was replaced by a link leads somewhere else now.
                if path.is_relative_to(directory_identity(folder).path):
                    return True
            except (ConfigError, OSError):
                continue
        return False


def routine_folders(value: Any) -> RoutineFolders:
    """The host's ``owlRoutineFolders``. Raises ValueError for anything but the shape above."""
    if not isinstance(value, Mapping):
        raise ValueError("Expected the folders of a routine as an object.")
    read, made_in = value.get("read"), value.get("madeIn", "")
    if not isinstance(read, list) or not all(
        isinstance(folder, str) and "\0" not in folder and Path(folder).is_absolute()
        for folder in read
    ):
        raise ValueError("Expected a list of absolute folders.")
    if made_in and made_in not in read:
        raise ValueError("Expected the routine's chat among the folders.")
    return RoutineFolders(tuple(read), made_in or "")
