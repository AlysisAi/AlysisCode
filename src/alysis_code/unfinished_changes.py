"""A note of each file change while it runs, for the next engine if this one is ended.

A change that is stopped half-way tidies up after itself (``interrupted_writes``). That
takes a moment, and an app that waits for the engine to stop may end it before then. Its
copies then stayed in the person's folder, or the file itself was still under another
name. Each change therefore leaves a note outside the project, held for as long as its
engine works on it. A note that nobody holds belongs to an engine that is gone.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import _data_dir
from .interrupted_writes import TouchedFile

_FOLDER = "unfinished-changes"
_LOCKED_BYTE = 1 << 30


def notes_folder(root: Path) -> Path:
    name = hashlib.sha256(os.path.normcase(os.path.abspath(root)).encode()).hexdigest()[:32]
    return _data_dir() / _FOLDER / name


def has_notes(root: Path) -> bool:
    return any(notes_folder(root).glob("*"))


def _lock(descriptor: int) -> None:
    """Hold an open note. The operating system lets go when the engine ends, however it ends."""
    if os.name == "nt":
        import msvcrt

        # Far behind the contents: Windows keeps others from reading what is locked.
        os.lseek(descriptor, _LOCKED_BYTE, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        finally:
            os.lseek(descriptor, 0, os.SEEK_SET)
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _hold(path: Path) -> int | None:
    """Open and hold ``path``, or ``None`` while the engine that wrote it still does."""
    try:
        descriptor = os.open(
            path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        )
    except OSError:
        return None
    try:
        _lock(descriptor)
        # Another engine may have finished with it just before.
        if os.fstat(descriptor).st_nlink == 0:
            raise FileNotFoundError(path)
        return descriptor
    except OSError:
        os.close(descriptor)
        return None


@dataclass
class ChangeNote:
    operation: str
    tool: str
    files: list[TouchedFile]
    path: Path
    _handle: int | None

    def let_go(self) -> None:
        """Keep the note for a later try."""
        if self._handle is not None:
            os.close(self._handle)
            self._handle = None

    def done(self) -> None:
        """Nothing of the change is left to tidy up."""
        if os.name == "nt":
            self.let_go()  # Windows can't delete a file that is open
        self.path.unlink(missing_ok=True)
        self.let_go()


def note_change(root: Path, operation: str, tool: str, files: list[TouchedFile]) -> ChangeNote:
    """Write the note before the change starts, and hold it."""
    folder = notes_folder(root)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{operation}{secrets.token_hex(4)}.json"
    # Windows can't rename a file that is open. Elsewhere it gets its name when it is complete.
    draft = path if os.name == "nt" else path.with_suffix(".draft")
    handle = os.open(draft, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600)
    note = ChangeNote(operation, tool, files, draft, handle)
    try:
        _lock(handle)
        contents = {
            "root": os.path.abspath(root),
            "operation": operation,
            "tool": tool,
            "files": [asdict(file) for file in files],
        }
        with os.fdopen(os.dup(handle), "wb") as stream:
            stream.write(json.dumps(contents).encode("utf-8"))
        if draft != path:
            draft.replace(path)
            note.path = path
    except BaseException:
        note.done()
        raise
    return note


def left_by_ended_engines(root: Path) -> Iterator[ChangeNote]:
    """Each note for ``root`` that no engine holds, held by the caller until it lets go."""
    try:
        # Also a draft: its engine ended before the note got its name.
        paths = sorted(notes_folder(root).glob("*"))
    except OSError:
        return
    for path in paths:
        handle = _hold(path)
        if handle is None:
            continue
        try:
            with os.fdopen(os.dup(handle), "rb") as stream:
                contents = json.loads(stream.read())
            if contents["root"] != os.path.abspath(root):
                raise ValueError("a note of another folder")
            files = [TouchedFile(**item) for item in contents["files"]]
            note = ChangeNote(contents["operation"], contents["tool"], files, path, handle)
        except (OSError, ValueError, KeyError, TypeError):
            # The engine ended while it wrote the note, so the change had not started.
            ChangeNote("", "", [], path, handle).done()
            continue
        yield note
