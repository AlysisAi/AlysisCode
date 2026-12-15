"""Retain each Windows output directory until the approved file has been verified."""

from __future__ import annotations

import ctypes
import os
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from .. import _windows_session_files as native
from ..managed_session import ManagedSessionError

_move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
_move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
_move.restype = wintypes.BOOL
_REPLACE_EXISTING = 1
_WRITE_THROUGH = 8


@dataclass(frozen=True)
class _WindowsDirectory:
    fd: int
    path: Path

    def stat(self, name):
        native.assert_same_directory(self.fd, self.path)
        return (self.path / name).lstat()

    def exists_exact(self, name):
        with os.scandir(self.path) as entries:
            return any(entry.name == name for entry in entries)

    def reader(self, name):
        fd, _ = native.open_session_leaf(self.fd, name, append=False)
        if fd is None:
            raise FileNotFoundError
        try:
            native.assert_same_regular_leaf(self.fd, name, fd)
        except Exception:
            os.close(fd)
            raise
        return fd

    def create(self, name):
        return native.create_private_file(self.fd, name)

    def remove(self, name):
        native.assert_same_directory(self.fd, self.path)
        (self.path / name).unlink()

    def commit(self, stage, name, replacing):
        # Both names are validated basenames in one retained directory. No cross-volume
        # copy or overwrite on creation. A Windows directory cannot itself be fsynced.
        native.assert_same_directory(self.fd, self.path)
        flags = _WRITE_THROUGH | (_REPLACE_EXISTING if replacing else 0)
        if not _move(str(self.path / stage), str(self.path / name), flags):
            raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def retained_folder(root, owl, day, create):
    # On Windows dir_fd operations are unavailable. Deny rename/delete sharing on
    # every directory and reject reparse points, also on the initial read and recovery.
    try:
        with ExitStack() as stack:
            path = root.absolute()
            fd = native.open_directory(path, retain_name=True)
            stack.callback(os.close, fd)
            for part in ("owl-outputs", owl, day):
                path = path / part
                if create:
                    path.mkdir(exist_ok=True)
                try:
                    fd = native.open_directory(path, retain_name=True)
                except FileNotFoundError:
                    if create:
                        raise
                    yield None
                    return
                stack.callback(os.close, fd)
                if part not in os.listdir(path.parent):
                    raise ValueError
            yield _WindowsDirectory(fd, path)
    except ManagedSessionError as exc:
        raise ValueError from exc
