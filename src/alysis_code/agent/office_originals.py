"""A person's own Office file keeps its original when a command loses something in it.

``document_operation`` changes one paragraph or cell and leaves the rest of the file as it is. A
script that loads a file with a library and saves it writes only what that library knows, and the
macros, text boxes or tracked changes it doesn't know are gone without an error. So the Office
files a command could write are copied before it runs, out of the person's sight. Afterwards the
files it changed are compared with their copies. Where something is missing, the copy goes beside
the file, and the model is told what is gone and where the original is.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from ..config import _data_dir
from ..office.losses import Lost, contents, family, lost
from ..unfinished_changes import _hold, _lock

# What is copied, until the turn ends: enough for a folder of documents, and never so much that a
# slow computer waits long for it. The files a command names come first, then the newest.
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_COPIED_BYTES = 500 * 1024 * 1024
MAX_COPY_SECONDS = 10.0


OFFICE_LOSS_GUIDANCE = (
    "The command wrote the whole file anew and left these out. If the person asked for exactly "
    "that, fine. Otherwise put the file back from its original and make the change another way; "
    "document_operation keeps everything else in the file. If it can't be avoided, say in the "
    "reply what the file lost and where its original is."
)


def shown_in(root: Path) -> Callable[[Path], str]:
    """How a file is named to the model: inside the workspace, or by its whole path."""
    return lambda path: (
        path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
    )


_IN_USE = "in-use"
_Signature = tuple[int, int, int]


@dataclass(slots=True)
class _Kept:
    signature: _Signature
    #: The file with this signature, or None when there was no room or time to copy it.
    copy: Path | None


@dataclass(frozen=True, slots=True)
class Loss:
    """One file that a command left with less in it."""

    file: str
    #: Its original beside it, or None if there is none.
    original: str | None
    lost: tuple[Lost, ...] = ()
    #: The file changed, and there is no copy to compare it with.
    unknown: bool = False

    def __str__(self) -> str:
        if self.unknown:
            return f"{self.file}: changed, but whether it lost anything could not be checked"
        what = (
            "lost "
            + ", ".join(f"{item.what} ({item.before}, now {item.after})" for item in self.lost)
            if self.lost
            else "can't be opened as an Office file any more"
        )
        kept = (
            f"as it was before: {self.original}"
            if self.original
            else "its original could not be kept"
        )
        return f"{self.file}: {what}; {kept}"


def _signature(path: Path) -> _Signature | None:
    """What tells one state of a file from the next, or None if no plain file is there."""
    try:
        info = path.lstat()
    except OSError:
        return None
    return (info.st_size, info.st_mtime_ns, info.st_ino) if stat.S_ISREG(info.st_mode) else None


def _held(path: Path) -> dict[str, int] | None:
    """What an Office file holds, or None if it isn't one (any more)."""
    return contents(path.read_bytes(), family(path) or "")


def _only_online(info: os.stat_result) -> bool:
    """Whether reading the file would first fetch it from OneDrive, iCloud or the like."""
    return bool(
        getattr(info, "st_file_attributes", 0) & 0x441000  # offline, recalled on open or reading
        or getattr(info, "st_flags", 0) & 0x40000000  # macOS: dataless
    )


def _beside(path: Path, copy: Path) -> Path | None:
    """The original under a free name beside the file it belongs to."""
    for number in range(1, 100):
        target = path.with_name(
            f"{path.stem} (original{f' {number}' if number > 1 else ''}){path.suffix}"
        )
        try:
            with target.open("xb") as placed, copy.open("rb") as source:
                shutil.copyfileobj(source, placed)
        except FileExistsError:
            continue
        except OSError:
            return None
        return target
    return None


class _Store:
    """A folder of this chat's copies, outside the person's folders. It is held for as long as the
    engine runs; one that nobody holds is from an engine that crashed, and the next one clears it."""

    def __init__(self) -> None:
        base = _data_dir() / "office-originals"
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        for left in base.iterdir():
            if (note := _hold(left / _IN_USE)) is not None:
                os.close(note)
                shutil.rmtree(left, ignore_errors=True)
        self.folder = Path(tempfile.mkdtemp(dir=base))
        note = os.open(self.folder / _IN_USE, os.O_RDWR | os.O_CREAT, 0o600)
        _lock(note)
        weakref.finalize(self, _clear, note, self.folder)
        self._number = 0

    def copy(self, path: Path, until: float) -> Path | None:
        """A copy of the file, or None if it can't be read (another program may keep it to
        itself) or reading it takes too long."""
        self._number += 1
        target = self.folder / f"{self._number}{path.suffix}"
        try:
            with path.open("rb") as source, target.open("xb") as copied:
                while block := source.read(1024 * 1024):
                    if monotonic() > until:
                        raise TimeoutError
                    copied.write(block)
        except OSError:
            target.unlink(missing_ok=True)
            return None
        return target


def _clear(note: int, folder: Path) -> None:
    os.close(note)
    shutil.rmtree(folder, ignore_errors=True)


@dataclass(slots=True)
class _Gap:
    """A file that a command of this turn left with less in it."""

    held: dict[str, int]
    original: Path | None
    #: The original's state if this turn placed it.
    placed: _Signature | None
    #: What the file held when it was last looked at, for one that is moved or deleted later.
    left: dict[str, int] | None = None


class OfficeOriginals:
    """The Office files of one chat as they were before a command could change them."""

    def __init__(self) -> None:
        self._kept: dict[Path, _Kept] = {}
        self._gaps: dict[Path, _Gap] = {}
        #: The original beside each file, and what it holds. One serves the whole chat.
        self._originals: dict[Path, tuple[Path, dict[str, int]]] = {}
        self._made: set[Path] = set()
        self._store: _Store | None = None

    def keep(self, files: Iterable[Path], *, command: str) -> None:
        """Copy the Office files among ``files`` that changed since their last copy."""
        named = command.casefold()
        waiting: list[tuple[bool, int, Path, _Signature]] = []
        for path in files:
            if family(path) is None or path in self._made:
                continue
            signature = _signature(path)
            known = self._kept.get(path)
            if signature is None or (known and known.signature == signature and known.copy):
                continue
            waiting.append((path.name.casefold() not in named, -signature[1], path, signature))
        if not waiting:
            return
        for *_, path, _ in waiting:
            self._forget_copy(path)
        try:
            if self._store is None:
                self._store = _Store()
            free = shutil.disk_usage(self._store.folder).free
        except OSError:
            free = 0
        taken = sum(kept.signature[0] for kept in self._kept.values() if kept.copy)
        room = min(MAX_COPIED_BYTES - taken, free // 10)
        until = monotonic() + MAX_COPY_SECONDS
        for unnamed, _, path, signature in sorted(waiting):
            copy = None
            if (
                self._store is not None
                and signature[0] <= min(room, MAX_FILE_BYTES)
                and monotonic() < until
                and not (unnamed and _only_online(path.lstat()))
            ):
                copy = self._store.copy(path, until)
            if copy is not None:
                room -= signature[0]
            self._kept[path] = _Kept(signature, copy)

    def _forget_copy(self, path: Path) -> None:
        kept = self._kept.pop(path, None)
        if kept is not None and kept.copy is not None:
            kept.copy.unlink(missing_ok=True)

    def made(self, files: Iterable[Path]) -> None:
        """New files are Alysis's own work in this chat: nobody misses an earlier state."""
        self._made.update(path for path in files if family(path) is not None)

    def written(self, path: Path) -> None:
        """``document_operation`` changed this file, and answers for everything in it itself."""
        self._forget_copy(path)

    def check(self, *, shown: Callable[[Path], str]) -> list[Loss]:
        """What the files that changed since their copy have lost, each change told once."""
        found: list[Loss] = []
        for path, kept in list(self._kept.items()):
            signature = _signature(path)
            if signature is None or signature == kept.signature:
                continue
            try:
                before = _held(kept.copy) if kept.copy is not None else None
                after = _held(path)
            except OSError:  # Another program keeps the file to itself just now.
                before, after = None, {}
            if kept.copy is None or after == {}:
                found.append(Loss(shown(path), None, unknown=True))
            elif before is not None and (losses := self._less(path, before, after)) is not None:
                gap = self._gaps.get(path)
                if gap is None:
                    gap = self._gaps[path] = self._keep_original(path, kept.copy, before)
                found.append(self._loss(path, gap, losses, shown))
            if after != {} and path in self._gaps:
                self._gaps[path].left = after
            self._forget_copy(path)
        return found

    @staticmethod
    def _less(path: Path, before: dict[str, int], after: dict[str, int] | None):
        """What is missing; empty if the file doesn't open any more, None if all is there."""
        if after is None:
            return ()
        return tuple(lost(before, after, family(path) or "")) or None

    def _keep_original(self, path: Path, copy: Path, held: dict[str, int]) -> _Gap:
        """Put the original beside the file, unless the one that lies there holds as much."""
        if (earlier := self._originals.get(path)) is not None:
            original, holds = earlier
            if original.is_file() and not lost(held, holds, family(path) or ""):
                return _Gap(held, original, None)
        original = _beside(path, copy)
        if original is None:
            return _Gap(held, None, None)
        self._originals[path] = original, held
        return _Gap(held, original, _signature(original))

    def still_lost(self, *, shown: Callable[[Path], str]) -> list[Loss]:
        """What is missing at the end of a turn, each told once. The copies go with it.

        Where a later step put everything back, the original that this turn placed beside the
        file goes again, unless somebody changed it. It stays where the file itself is gone from
        its place: it can be the only good copy."""
        found = [loss for loss in self.check(shown=shown) if loss.unknown]
        for path, gap in self._gaps.items():
            try:
                there = path.exists()
                losses = self._less(path, gap.held, _held(path) if there else gap.left)
            except OSError:
                found.append(Loss(shown(path), None, unknown=True))
                continue
            if losses is not None:
                found.append(self._loss(path, gap, losses, shown))
            elif there and gap.original and gap.placed and _signature(gap.original) == gap.placed:
                gap.original.unlink(missing_ok=True)
                del self._originals[path]
        self._gaps.clear()
        for path in list(self._kept):
            self._forget_copy(path)
        return found

    @staticmethod
    def _loss(path: Path, gap: _Gap, losses: tuple[Lost, ...], shown) -> Loss:
        return Loss(shown(path), shown(gap.original) if gap.original else None, losses)
