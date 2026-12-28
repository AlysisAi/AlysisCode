"""One computer host at a time in a folder.

The app ends its computer host by closing its stdin, and starts another one when it opens again,
after an update or with a new computer image. The one that ends may still be saving its owls'
work: a host starting meanwhile would record their sessions as interrupted, delete their computers
as left over from a crash, and answer that a workspace is in use. It waits instead: the lock is the
operating system's, so a host that ended in any way holds nothing."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

LOCK = "host.lock"
_POLL_SECONDS = 0.1

if os.name == "nt":  # pragma: no cover - exercised on Windows
    import msvcrt

    def _take(handle) -> bool:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

else:
    import fcntl

    def _take(handle) -> bool:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


@contextmanager
def only_host(directory: Path) -> Iterator[None]:
    """Be this folder's only host, once the one before it has saved everything and ended."""
    with open(directory / LOCK, "a+b") as handle:
        while not _take(handle):
            time.sleep(_POLL_SECONDS)
        # Closing the file (also by ending) lets go of the lock.
        yield
