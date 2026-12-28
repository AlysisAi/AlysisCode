from __future__ import annotations

import errno
import json
import os
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

__all__ = [
    "atomic_write_json",
    "atomic_write_text",
    "is_disk_full",
    "is_disk_read_only",
    "replace_file",
    "retry_while_held",
    "set_aside",
    "system_reason",
]
_IGNORED_DIR_FSYNC_ERRNOS = frozenset(
    {
        errno.EINVAL,
        getattr(errno, "ENOTSUP", errno.EINVAL),
        getattr(errno, "EOPNOTSUPP", getattr(errno, "ENOTSUP", errno.EINVAL)),
    }
)


def _atomic_temp_path(path: Path) -> tuple[int, Path]:
    fd, temp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    return fd, Path(temp_name)


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        dir_fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        if exc.errno in _IGNORED_DIR_FSYNC_ERRNOS:
            return
        raise
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno in _IGNORED_DIR_FSYNC_ERRNOS:
            return
        raise
    finally:
        os.close(dir_fd)


_FULL_ERRNOS = frozenset({errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)})
# ERROR_HANDLE_DISK_FULL and ERROR_DISK_FULL.
_FULL_WINDOWS_ERRORS = frozenset({39, 112})


def _error_numbers(error: BaseException | None) -> Iterator[int]:
    """The system's number of every error in the chain: ``error`` and what is behind it."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, OSError):
            if getattr(error, "winerror", None) in _FULL_WINDOWS_ERRORS:
                yield errno.ENOSPC
            elif error.errno:
                yield error.errno
        elif isinstance(error, sqlite3.Error):
            code = getattr(error, "sqlite_errorcode", None)
            if isinstance(code, int) and code & 0xFF == sqlite3.SQLITE_FULL:
                yield errno.ENOSPC
        error = error.__cause__ or error.__context__


def is_disk_full(error: BaseException | None) -> bool:
    """Whether a full disk is behind an error, also one raised in its place."""
    return any(number in _FULL_ERRNOS for number in _error_numbers(error))


def is_disk_read_only(error: BaseException | None) -> bool:
    """Whether a disk that takes no writes at all is behind an error."""
    return errno.EROFS in _error_numbers(error)


def system_reason(error: BaseException) -> str:
    """Why the system refused, from the first system error in the chain; "" when there is none.

    From the error's number, not its text: Windows words its own text in the person's language, and
    the desktop app goes by these words.
    """
    number = next(_error_numbers(error), None)
    return "" if number is None else os.strerror(number)


# ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION and ERROR_LOCK_VIOLATION: on Windows a file can't be
# moved or replaced while a virus scanner, a backup or another program has it open.
_HELD_WINDOWS_ERRORS = frozenset({5, 32, 33})
_HELD_WAITS_SECONDS = (0.01, 0.02, 0.04, 0.08, 0.15, 0.2)


def retry_while_held(
    move: Callable[[Path, Path], None], source: str | Path, target: str | Path
) -> None:
    """Move a file with ``move``, trying again for half a second while Windows says it is in use.

    Windows gives the same error for a file that may never be moved, so the last one is raised.
    """
    source, target = Path(source), Path(target)
    for wait in _HELD_WAITS_SECONDS:
        try:
            move(source, target)
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in _HELD_WINDOWS_ERRORS:
                raise
        time.sleep(wait)
    move(source, target)


def replace_file(source: str | Path, target: str | Path) -> None:
    """``os.replace`` that waits for a program that holds either file for a moment."""
    retry_while_held(os.replace, source, target)


def set_aside(path: Path) -> None:
    """Move a file nothing can read any more out of the way, beside its place, never deleting it."""
    for number in range(1, 1000):
        aside = path.with_name(f"{path.stem}.unreadable-{number}{path.suffix}")
        if not aside.exists():
            with suppress(FileNotFoundError):
                replace_file(path, aside)
            return
    raise FileExistsError(errno.EEXIST, "Too many unreadable copies", str(path))


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing_mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        existing_mode = None
    fd, temp_path = _atomic_temp_path(path)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as handle:
            handle.write(text)
            handle.flush()
            if existing_mode is not None:
                os.chmod(temp_path, existing_mode)
            os.fsync(handle.fileno())
        replace_file(temp_path, path)
        _fsync_dir(path.parent)
    finally:
        with suppress(FileNotFoundError):
            temp_path.unlink()


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    indent: int = 2,
    sort_keys: bool = True,
    ensure_ascii: bool = False,
    encoding: str = "utf-8",
) -> None:
    atomic_write_text(
        path,
        json.dumps(
            payload,
            indent=indent,
            sort_keys=sort_keys,
            ensure_ascii=ensure_ascii,
        )
        + "\n",
        encoding=encoding,
    )
