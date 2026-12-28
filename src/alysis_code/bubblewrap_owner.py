"""When a Bubblewrap sandbox has ended, and the names reserved for it.

A name reserved for a command may be given back only once nothing in its
sandbox runs any more: a process left behind could otherwise take the name.
The engine asks this for its foreground and background commands.

What was made for a reservation carries a date nothing else has. Writing to it
gives it another one, so an empty folder of the person's is never taken for a
reservation, not even by an engine that starts after one was killed.
"""

from __future__ import annotations

import errno
import json
import os
import select
import stat
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

Reserved = tuple[Path, int]  # a folder, and the descriptor that holds its shared lock
# Within what every file system can store, to the even second.
_RESERVED_AT = 981_173_106


def sandbox_ended(report: int, *, timeout_s: float = 5.0) -> bool:
    """Whether the sandbox that ``bwrap --info-fd`` described, and all in it, is gone.

    bwrap returns with the command's exit code, an instant before what the
    command left behind is stopped. The sandbox's first process ends only after
    every other one in it.
    """
    try:
        os.set_blocking(report, False)
        text = os.read(report, 65536)
        if not text:
            return True  # bwrap stopped before it started a sandbox
        first = int(json.loads(text)["child-pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    try:
        process = os.pidfd_open(first)
    except AttributeError:
        return False
    except OSError as exc:
        # EINVAL: it has ended, and only its number is still in use somewhere.
        return exc.errno in {errno.ESRCH, errno.EINVAL}
    try:
        return bool(select.select([process], [], [], timeout_s)[0])
    finally:
        os.close(process)


def mark_reservation(entry: int | Path) -> None:
    try:
        os.utime(entry, (_RESERVED_AT, _RESERVED_AT))
    except OSError:
        pass  # it stays when the command ends


def is_reservation(path: Path) -> bool:
    """Whether ``path`` is the empty folder an engine made there, untouched since."""
    try:
        info = path.lstat()
        return (
            stat.S_ISDIR(info.st_mode)
            and int(info.st_mtime) == _RESERVED_AT
            and not os.listdir(path)
        )
    except OSError:
        return False


@contextmanager
def folder_mark_kept(folder: Path) -> Iterator[None]:
    """An entry made or removed in a reserved folder gives the folder another date."""
    try:
        reserved = int(folder.lstat().st_mtime) == _RESERVED_AT
    except OSError:
        reserved = False
    try:
        yield
    finally:
        if reserved:
            mark_reservation(folder)


def give_back(reserved: Iterable[Reserved]) -> None:
    """Remove the reservations nothing was written to and that no other command holds."""
    import fcntl

    for path, descriptor in reserved:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not is_reservation(path):
                continue
            with folder_mark_kept(path.parent):
                path.rmdir()
            # Made only to hold this one, for example .github for .github/skills.
            if is_reservation(path.parent):
                path.parent.rmdir()
        except OSError:
            pass  # still in use, or no longer empty
