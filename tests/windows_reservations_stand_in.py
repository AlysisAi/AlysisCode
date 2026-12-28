"""The Windows calls that reserving names needs, on another system's files.

For the parts of ``_windows_git_reservations`` and ``windows_mxc_reservations`` that decide
what is made, recorded and taken back. How Windows shares and locks files is not imitated.
"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

_INVALID = wintypes.HANDLE(-1).value
_DIRECTORY, _LINK = 0x10, 0x400


class _Info(SimpleNamespace):
    def identity(self) -> tuple[int, bytes]:
        return self.volume, self.index


class _Api:
    last_error = 0

    def __init__(self) -> None:
        self.paths: dict[int, Path] = {}

        def create_file(path, *_):
            try:
                return self._opened(Path(path))
            except OSError as exc:
                _Api.last_error = 2 if exc.errno == errno.ENOENT else 5
                return _INVALID

        def set_information(handle, *_):
            path = self.paths[handle]
            try:
                path.rmdir() if stat.S_ISDIR(os.fstat(handle).st_mode) else path.unlink()
            except OSError:
                _Api.last_error = 145
                return 0
            return 1

        self.kernel = SimpleNamespace(
            CreateFileW=create_file, SetFileInformationByHandle=set_information
        )

    def _opened(self, path: Path) -> int:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        self.paths[handle] = path
        return handle

    def open_relative(self, parent, name, *, directory, create, create_new=False, **_):
        path = self.paths[parent] / name
        if create:
            assert create_new
            if directory:
                path.mkdir()
            else:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return self._opened(path)

    def info(self, handle: int) -> _Info:
        info = os.fstat(handle)
        return _Info(
            attributes=_DIRECTORY if stat.S_ISDIR(info.st_mode) else 0,
            volume=info.st_dev,
            index=info.st_ino.to_bytes(16, "little"),
            size_high=0,
            size_low=info.st_size,
            links=info.st_nlink,
        )

    def stat(self, handle: int) -> os.stat_result:
        return os.fstat(handle)

    def close(self, handle: int) -> None:
        os.close(handle)
        del self.paths[handle]


class _PinnedDirectory:
    def __init__(self, api: _Api, path: Path) -> None:
        self.api, self.path, self.handles = api, path, []

    def validate(self) -> None:
        assert all(self.api.info(handle).attributes & _DIRECTORY for handle in self.handles)

    def close(self) -> None:
        for handle in reversed(self.handles):
            self.api.close(handle)
        self.handles.clear()


def install(set_item=dict.__setitem__, set_attribute=setattr) -> None:
    """Put the stand-in where the engine looks. A test passes ``monkeypatch``'s two methods."""
    set_item(
        sys.modules,
        "alysis_code._windows_managed_session",
        SimpleNamespace(_Api=_Api, _PinnedDirectory=_PinnedDirectory),
    )
    set_attribute(ctypes, "get_last_error", lambda: _Api.last_error)
