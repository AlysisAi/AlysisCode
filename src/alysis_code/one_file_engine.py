"""The modules that opening a chat needs, from one file instead of some seven hundred.

A new engine reads about a thousand module files before the first question reaches the model.
On Windows, opening each of them costs more than its content. Packaging writes the bytecode of
the engine's and of Python's own modules into one file (``one_file_modules``, ``hatch_build.py``).

Each module is taken from it only if its source beside it still has the size it was made from
and its bytecode the SHA-256 that the index states. Anything else is loaded from its own file,
as Python always does. A copy from source has no such file. Nothing is written here.

This runs before nearly everything else, so it imports only what is loaded in any case.
"""

from __future__ import annotations

import _frozen_importlib_external as external
import hashlib
import marshal
import os
import sys
import threading
from _imp import _fix_co_filename

FILE_NAME = "one_file_engine.bin"
MARK = b"alysis engine modules 1\n"
# After the mark: the length of the index (8 bytes) and its SHA-256, then the index, then the
# bytecode of each module.
HEAD_BYTES = len(MARK) + 8 + 32


class _OneFile:
    def __init__(self, stream, start: int, modules: dict) -> None:
        self._stream = stream
        self._start = start
        self._lock = threading.Lock()
        self.modules = modules

    def bytecode(self, name: str) -> bytes | None:
        _, _, offset, length, digest = self.modules[name]
        try:
            with self._lock:
                self._stream.seek(self._start + offset)
                data = self._stream.read(length)
        except (OSError, ValueError):
            return None
        return data if hashlib.sha256(data).digest() == digest else None


class _Loader(external.SourceFileLoader):
    def __init__(self, name: str, path: str, file: _OneFile) -> None:
        super().__init__(name, path)
        self._file = file

    def get_code(self, name: str):
        data = self._file.bytecode(name)
        if data is None:
            return super().get_code(name)
        code = marshal.loads(data)
        _fix_co_filename(code, self.path)
        return code


class _Finder:
    def __init__(self, file: _OneFile, package: str, library: str) -> None:
        self._file = file
        self._package = package
        self._library = library
        self._sizes: dict[str, dict[str, int]] = {}

    def find_spec(self, name, path=None, target=None):
        known = self._file.modules.get(name)
        if known is None:
            return None
        first, *rest = name.split(".")
        parts = [self._package, *rest] if first == "alysis_code" else [self._library, first, *rest]
        place = os.path.join(*parts)
        inside = [place] if known[0] else None
        source = os.path.join(place, "__init__.py") if inside else place + ".py"
        if self._size(source) != known[1]:
            return None
        return external.spec_from_file_location(
            name,
            source,
            loader=_Loader(name, source, self._file),
            submodule_search_locations=inside,
        )

    def _size(self, source: str) -> int | None:
        # A folder's listing tells the sizes of all its files, on Windows without opening one.
        folder, file = os.path.split(source)
        sizes = self._sizes.get(folder)
        if sizes is None:
            sizes = {}
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if entry.name.endswith(".py"):
                            sizes[entry.name] = entry.stat().st_size
            except OSError:
                pass
            self._sizes[folder] = sizes
        return sizes.get(file)


def python_identity() -> list[str]:
    """The Python that bytecode and library sources belong to."""
    version = ".".join(map(str, sys.version_info))
    return [sys.implementation.name, external.MAGIC_NUMBER.hex(), version]


def use_one_file(package: str) -> bool:
    """Load the engine's modules from the one file in ``package`` from now on, if there is one
    for this Python."""
    if any(isinstance(finder, _Finder) for finder in sys.meta_path):
        return True
    stream = None
    try:
        # Open as long as the engine lives: later modules come from it too.
        stream = open(os.path.join(package, FILE_NAME), "rb")  # noqa: SIM115
        head = stream.read(HEAD_BYTES)
        length = int.from_bytes(head[len(MARK) : len(MARK) + 8], "little")
        if not head.startswith(MARK) or length > 16 * 1024 * 1024:
            raise ValueError("not a file with the engine's modules")
        index = stream.read(length)
        if hashlib.sha256(index).digest() != head[len(MARK) + 8 :]:
            raise ValueError("the index is damaged")
        stated = marshal.loads(index)
        if stated["python"] != python_identity():
            raise ValueError("made for another Python")
        file = _OneFile(stream, HEAD_BYTES + length, stated["modules"])
        library = os.path.dirname(os.__file__)
    except (OSError, ValueError, AttributeError):
        if stream is not None:
            stream.close()
        return False
    sys.meta_path.insert(0, _Finder(file, package, library))
    return True
