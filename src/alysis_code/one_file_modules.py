"""The file worker's modules in one file, so that a file step doesn't open some hundred.

Every file step starts a program of its own (``host_read_worker``). On Windows, opening each
of its modules costs more than running them. Packaging therefore writes their bytecode into
one file (``hatch_build.py``). It lies in the package beside the sources, protected like them,
and nothing writes it later. The engine looks at it once, and each program compares the bytes
it read with what the engine saw. A copy from source has no such file; there, and whenever
the file is missing, damaged or made from other modules or for another Python, the program
loads its modules as Python always does.

The engine itself has a second such file for its own start (``one_file_engine``), made here too.

``hatch_build.py`` runs this module by its path, so it imports nothing of the package.
"""

from __future__ import annotations

import ast
import hashlib
import json
import marshal
import os
import subprocess
import sys
from collections.abc import Iterator
from functools import lru_cache
from importlib.util import MAGIC_NUMBER
from pathlib import Path

FILE_NAME = "one_file_modules.bin"
ENGINE_FILE_NAME = "one_file_engine.bin"
WORKER = "alysis_code.host_read_worker"
MAX_BYTES = 64 * 1024 * 1024

# Where an engine for the app starts, and what is loaded by name, so that no import shows it.
ENGINE_STARTS = (
    "alysis_code.cli",
    "alysis_code.acp.agent",
    "alysis_code.ide.stdio_bridge",
    "alysis_code.agent.turn.core",
    "alysis_code.cli_impl.commands.ide_bridge",
    "alysis_code.model_catalog",
    "alysis_code.provider_auth.status",
    "alysis_code.saved_keys",
    "alysis_code.skills.scaffold",
    "concurrent.futures.thread",
    "encodings.idna",
)
# Here functions load much of what opening a chat and answering need.
ENGINE_CHAT = ("alysis_code.acp", "alysis_code.agent", "alysis_code.ide.stdio_bridge")

# Runs in the new program before it loads anything else. ``path``, ``digest`` and ``package``
# are set in front of it. What it doesn't find in the file, Python looks for as always.
_LOADER = """
import hashlib, marshal, os, sys
import _frozen_importlib_external as external
from _imp import _fix_co_filename

class Loader(external.SourceFileLoader):
    def get_code(self, name):
        code = marshal.loads(modules[name][1])
        _fix_co_filename(code, self.path)
        return code

class Finder:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name not in modules:
            return None
        first, *rest = name.split(".")
        parts = [package, *rest] if first == "alysis_code" else [library, first, *rest]
        place = os.path.join(*parts)
        inside = [place] if modules[name][0] else None
        place = os.path.join(place, "__init__.py") if inside else place + ".py"
        return external.spec_from_file_location(
            name, place, loader=Loader(name, place), submodule_search_locations=inside
        )

try:
    with open(path, "rb") as stream:
        data = stream.read()
except OSError:
    data = b""
if hashlib.sha256(data).hexdigest() == digest:
    library = os.path.dirname(os.__file__)
    modules = marshal.loads(data.partition(b"\\n")[2])
    sys.meta_path.insert(0, Finder)
"""


def _source(name: str, package: Path, library: Path) -> tuple[Path, bool] | None:
    """A module's source and whether it is a package; None for any that isn't a ``.py`` file
    of the engine or of Python itself."""
    first, *rest = name.split(".")
    place = package.joinpath(*rest) if first == "alysis_code" else library.joinpath(first, *rest)
    if (place / "__init__.py").is_file():
        return place / "__init__.py", True
    source = place.with_name(place.name + ".py")
    return (source, False) if source.is_file() else None


def _statements(tree: ast.AST, *, in_functions: bool) -> Iterator[ast.AST]:
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            if not in_functions:
                continue
        if isinstance(node, ast.If):
            condition = ast.unparse(node.test)
            if "TYPE_CHECKING" in condition or "__main__" in condition:
                continue
        yield node
        yield from _statements(node, in_functions=in_functions)


def _imports(name: str, is_package: bool, tree: ast.AST, *, in_functions: bool) -> set[str]:
    """The modules that loading this one asks for, with ``in_functions`` also those that its
    functions load."""
    own_package = name if is_package else name.rpartition(".")[0]
    found = set()
    for node in _statements(tree, in_functions=in_functions):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parents = own_package.split(".")
                base = ".".join([*parents[: len(parents) - node.level + 1], *filter(None, [base])])
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


def _with_parents(names: set[str]) -> set[str]:
    """``a.b.c`` loads ``a`` and ``a.b`` first."""
    return {
        ".".join(parts[:end])
        for parts in (name.split(".") for name in names)
        for end in range(1, len(parts) + 1)
    }


def _worker_modules(package: Path) -> dict[str, tuple[bool, bytes]]:
    """The modules that a request can load, but none that needs a library besides Python and
    the engine: such a tool opens that library's many files in any case, so its modules would
    only make the file larger for every other step."""
    library = Path(os.__file__).parent
    found: dict[str, tuple[bool, bytes]] = {}
    asks: dict[str, set[str]] = {}
    left_out = set()
    waiting = [WORKER]
    while waiting:
        name = waiting.pop()
        if name in asks:
            continue
        asks[name] = set()
        source = _source(name, package, library)
        if source is None:
            continue
        path, is_package = source
        data = path.read_bytes()
        found[name] = (is_package, data)
        tree = ast.parse(data)
        asked = _imports(name, is_package, tree, in_functions=name == WORKER)
        if name == WORKER:
            # Each request needs some of what the worker's functions load, and one of the
            # readers it names (".tools.fs").
            asked |= {
                f"alysis_code{node.value}"
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value.startswith(".")
            }
        asks[name] = _with_parents(asked)
        if name.partition(".")[0] == "alysis_code":
            # What Python's own modules ask for is Python's, whatever a distribution added.
            left_out |= {
                asked
                for asked in asks[name]
                if asked.partition(".")[0] not in {"alysis_code", *sys.stdlib_module_names}
            }
        waiting.extend(asks[name])
    while more := {n for n in asks if n != WORKER and n not in left_out and asks[n] & left_out}:
        left_out |= more
    kept, waiting = {}, [WORKER]
    while waiting:
        name = waiting.pop()
        if name in found and name not in kept and name not in left_out:
            kept[name] = found[name]
            waiting.extend(asks[name])
    # engine_program loads the package itself.
    kept.pop("alysis_code", None)
    return dict(sorted(kept.items()))


def _engine_modules(package: Path) -> dict[str, tuple[bool, bytes]]:
    """The modules that an engine for the app loads until its first question to the model."""
    library = Path(os.__file__).parent
    found: dict[str, tuple[bool, bytes]] = {}
    waiting, seen = list(ENGINE_STARTS), set()
    while waiting:
        name = waiting.pop()
        if name in seen:
            continue
        seen.add(name)
        source = _source(name, package, library)
        if source is None:
            continue
        path, is_package = source
        found[name] = (is_package, path.read_bytes())
        chat = any(name == part or name.startswith(f"{part}.") for part in ENGINE_CHAT)
        tree = ast.parse(found[name][1])
        waiting.extend(_with_parents(_imports(name, is_package, tree, in_functions=chat)))
    found.pop("alysis_code", None)
    return dict(sorted(found.items()))


def _bytecode(name: str, is_package: bool, source: bytes) -> bytes:
    place = name.replace(".", "/") + ("/__init__.py" if is_package else ".py")
    return marshal.dumps(compile(source, place, "exec", dont_inherit=True, optimize=0))


def pack_engine(package: Path) -> bytes:
    """The one file for the start of the engine itself (read by ``one_file_engine``)."""
    # Run by its path, this module has no package to import the reader from.
    from importlib.util import module_from_spec, spec_from_file_location

    spec = spec_from_file_location("_one_file_engine", package / "one_file_engine.py")
    reader = module_from_spec(spec)
    spec.loader.exec_module(reader)
    modules, bodies, offset = {}, [], 0
    for name, (is_package, source) in _engine_modules(package).items():
        body = _bytecode(name, is_package, source)
        digest = hashlib.sha256(body).digest()
        modules[name] = (is_package, len(source), offset, len(body), digest)
        bodies.append(body)
        offset += len(body)
    index = marshal.dumps({"python": reader.python_identity(), "modules": modules})
    head = reader.MARK + len(index).to_bytes(8, "little") + hashlib.sha256(index).digest()
    return b"".join([head, index, *bodies])


def pack(package: Path) -> bytes:
    """The one file for the file worker of the engine in ``package`` and the Python that runs this."""
    modules = {}
    sizes = {}
    if _source(WORKER, package, package) is None:
        raise ValueError(f"The engine's file worker is missing: {package}")
    for name, (is_package, data) in _worker_modules(package).items():
        modules[name] = (is_package, _bytecode(name, is_package, data))
        sizes[name] = len(data)
    body = marshal.dumps(modules)
    header = {
        "python": _python(),
        "sha256": hashlib.sha256(body).hexdigest(),
        "sizes": sizes,
    }
    return json.dumps(header, separators=(",", ":")).encode() + b"\n" + body


def write_with_own_python(package: Path, folder: Path) -> list[Path]:
    """Write both files into ``folder`` in a fresh Python, where the same modules give the same
    bytes: sets in the bytecode keep their order only when Python's text hashes are the same
    each time."""
    environment = {name: value for name, value in os.environ.items() if name[:6] != "PYTHON"}
    subprocess.run(
        [sys.executable, "-B", "-P", "-s", __file__, str(package), str(folder)],
        env={**environment, "PYTHONHASHSEED": "0"},
        check=True,
    )
    return [folder / FILE_NAME, folder / ENGINE_FILE_NAME]


def _python() -> list[str]:
    return [sys.implementation.name, MAGIC_NUMBER.hex(), ".".join(map(str, sys.version_info))]


@lru_cache(maxsize=1)
def _usable(package: Path) -> str | None:
    """The file's SHA-256 if it is whole and belongs to these modules and this Python.

    Asked once in an engine's life. The modules' sizes tell another version of them without
    opening each one, which is the very cost this file avoids.
    """
    try:
        library = Path(os.__file__).parent
        with open(package / FILE_NAME, "rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        header, _, body = data.partition(b"\n")
        if len(data) > MAX_BYTES:
            return None
        stated = json.loads(header)
        if (
            stated["python"] != _python()
            or stated["sha256"] != hashlib.sha256(body).hexdigest()
            or WORKER not in stated["sizes"]
        ):
            return None
        for name, size in stated["sizes"].items():
            source = _source(name, package, library)
            if source is None or source[0].stat().st_size != size:
                return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return hashlib.sha256(data).hexdigest()


def loader_code(package: Path) -> str:
    """Python for the start of a program that lets it load its modules from the one file;
    empty where there is none that can be used."""
    digest = _usable(package)
    if digest is None:
        return ""
    names = f"path, digest, package = {str(package / FILE_NAME)!r}, {digest!r}, {str(package)!r}\n"
    # As hex, like the folder in engine_program: no quote or line end for a shell to change.
    return f"exec(bytes.fromhex({(names + _LOADER).encode().hex()!r}), {{}}); "


if __name__ == "__main__":
    engine, target = Path(sys.argv[1]), Path(sys.argv[2])
    (target / FILE_NAME).write_bytes(pack(engine))
    (target / ENGINE_FILE_NAME).write_bytes(pack_engine(engine))
