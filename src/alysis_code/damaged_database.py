"""A saved SQLite file that a crash or a failing disk damaged, moved aside so that work goes on.

Every engine opens these files before it can take a message, so one that nothing can read would
end every chat for good. The damaged file is kept beside its place under another name, never
deleted, and the engine starts a new one. A file that is only busy, locked, read-only, written by a
newer version, or on a full disk is not damaged and stays where it is.
"""

from __future__ import annotations

import glob
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from .atomic_io import replace_file
from .file_lock import acquire_file_lock, release_file_lock

logger = logging.getLogger(__name__)

_DAMAGED = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})
_SIDE_FILES = ("-wal", "-shm", "-journal")


def says_damaged(error: BaseException) -> bool:
    """Whether SQLite's own error means that the file's contents can't be read."""
    code = getattr(error, "sqlite_errorcode", None)
    # The low byte is the error; the rest only narrows it down.
    return isinstance(code, int) and (code & 0xFF) in _DAMAGED


def recover_damaged_database(path: Path) -> bool:
    """Move the file aside if it is damaged. True when a new or sound one can be opened there now.

    Close every own connection to it first: Windows doesn't move a file that is open.
    """
    try:
        with _one_at_a_time(path):
            # Another engine may have moved it already: what is there now is judged afresh.
            damaged = _is_damaged(path)
            if damaged is None:
                return False
            if damaged:
                aside = _set_aside(path)
                logger.warning("A damaged file was set aside and started anew: %s", aside)
            return True
    except OSError as error:
        logger.warning("A damaged file could not be set aside: %s (%s)", path, error)
        return False


def damaged_copies(path: Path) -> list[Path]:
    """The damaged files kept beside ``path``, for telling the person where they are."""
    return sorted(path.parent.glob(f"{glob.escape(path.stem)}.unreadable-*{path.suffix}"))


def _is_damaged(path: Path) -> bool | None:
    """Reads the whole file. None when the computer doesn't let it be read now."""
    if not path.exists():
        return False
    try:
        with closing(sqlite3.connect(path, timeout=5.0)) as db:
            return db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok"
    except sqlite3.Error as error:
        return True if says_damaged(error) else None


def _set_aside(path: Path) -> Path:
    for number in range(1, 1000):
        aside = path.with_name(f"{path.stem}.unreadable-{number}{path.suffix}")
        if aside.exists():
            continue
        replace_file(path, aside)
        # They belong to the old file: left here, SQLite would apply them to the new one.
        for side in _SIDE_FILES:
            with suppress(FileNotFoundError):
                replace_file(f"{path}{side}", f"{aside}{side}")
        return aside
    raise FileExistsError(f"Too many unreadable copies of {path.name}")


@contextmanager
def _one_at_a_time(path: Path) -> Iterator[None]:
    with path.with_name(f"{path.name}.repair.lock").open("a+b") as handle:
        acquire_file_lock(handle)
        try:
            yield
        finally:
            release_file_lock(handle)


__all__ = ["damaged_copies", "recover_damaged_database", "says_damaged"]
