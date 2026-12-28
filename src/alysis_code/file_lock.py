"""Hold a lock file for as long as a file shared between processes is read and written again."""

from __future__ import annotations

import os
from io import BufferedRandom

if os.name == "nt":  # pragma: no cover - exercised on Windows
    import msvcrt
else:  # pragma: no cover - exercised on POSIX
    import fcntl


def acquire_file_lock(handle: BufferedRandom, *, wait: bool = True) -> None:
    """Lock the file. With ``wait=False`` a lock held elsewhere raises OSError at once."""
    if os.name == "nt":  # pragma: no cover - exercised on Windows
        # Windows locks bytes, so the file needs one.
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        return
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)


def release_file_lock(handle: BufferedRandom) -> None:
    if os.name == "nt":  # pragma: no cover - exercised on Windows
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
