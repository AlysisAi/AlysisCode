"""The file worker's modules in one file (one_file_modules)."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from alysis_code import contained_read_tools, engine_program, one_file_modules

SOURCE = Path(one_file_modules.__file__).parent
# Told at the end of the program: the modules that did not come from the one file.
TELL = (
    "import atexit; atexit.register(lambda: print('LOADED', *sorted("
    "name for name, module in list(sys.modules.items()) "
    "if type(getattr(getattr(module, '__spec__', None), 'loader', None)).__name__ "
    "== 'SourceFileLoader'), file=sys.stderr)); "
)


@pytest.fixture(scope="module")
def packed(tmp_path_factory):
    """An engine as installed: its modules and the one file beside them."""
    package = tmp_path_factory.mktemp("installed") / "alysis_code"
    shutil.copytree(SOURCE, package, ignore=shutil.ignore_patterns("assets", "__pycache__"))
    one_file_modules.write_with_own_python(package, package)
    return package


@pytest.fixture
def installed(packed, tmp_path, monkeypatch):
    package = tmp_path / "Εγκατάσταση with 'quotes'" / "alysis_code"
    shutil.copytree(packed, package)
    monkeypatch.setattr(engine_program, "__file__", str(package / "engine_program.py"))
    one_file_modules._usable.cache_clear()
    yield package
    one_file_modules._usable.cache_clear()


def _step(tmp_path, tool="fs_list", **arguments):
    """One step's answer and the engine's modules that Python loaded from their own files."""
    folder = tmp_path / "project"
    folder.mkdir(exist_ok=True)
    if not (folder / "σημειώσεις.md").exists():
        (folder / "σημειώσεις.md").write_text("ένα\n", encoding="utf-8")
    argv = contained_read_tools._worker_argv()
    argv[-1] = argv[-1].replace("runpy.run_module(", TELL + "runpy.run_module(")
    request = json.dumps({"tool": tool, "arguments": arguments}).encode()
    done = subprocess.run(
        [*argv, base64.b64encode(request).decode()], cwd=folder, capture_output=True, timeout=60
    )
    answer = json.loads(done.stdout)
    assert answer["ok"], answer
    loaded = done.stderr.decode().rpartition("LOADED")[2].split()
    return answer["result"], {name for name in loaded if name.startswith("alysis_code.")}


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("fs_list", {}),
        ("fs_read", {"path": "σημειώσεις.md"}),
        ("search_rg", {"pattern": "ένα"}),
        ("symbol_search", {"query": "ένα"}),
        ("mutation_snapshot", {}),
    ],
)
def test_a_step_loads_the_engine_from_the_one_file(installed, tmp_path, tool, arguments):
    answer, loaded = _step(tmp_path, tool, **arguments)
    assert not loaded
    (installed / one_file_modules.FILE_NAME).unlink()
    one_file_modules._usable.cache_clear()
    today, loaded = _step(tmp_path, tool, **arguments)
    assert "alysis_code.project_folders" in loaded
    assert answer == today


def _without_file(package):
    (package / one_file_modules.FILE_NAME).unlink()


def _cut_short(package):
    file = package / one_file_modules.FILE_NAME
    file.write_bytes(file.read_bytes()[:-100])


def _one_byte_changed(package):
    file = package / one_file_modules.FILE_NAME
    data = bytearray(file.read_bytes())
    data[len(data) // 2] ^= 1
    file.write_bytes(data)


def _not_ours(package):
    (package / one_file_modules.FILE_NAME).write_bytes(b"[]\n")


def _stated(package, change):
    file = package / one_file_modules.FILE_NAME
    header, _, body = file.read_bytes().partition(b"\n")
    stated = json.loads(header)
    change(stated)
    file.write_bytes(json.dumps(stated).encode() + b"\n" + body)


def _for_another_python(package):
    _stated(package, lambda stated: stated["python"].__setitem__(2, "3.12.0.final.0"))


def _for_another_standard_library(package):
    _stated(package, lambda stated: stated["sizes"].__setitem__("json", 1))


def _another_engine_beside_it(package):
    with open(package / "project_folders.py", "a", encoding="utf-8") as module:
        module.write("\n# changed\n")


def _module_gone(package):
    _stated(package, lambda stated: stated["sizes"].__setitem__("alysis_code.gone", 1))


@pytest.mark.parametrize(
    "spoil",
    [
        _without_file,
        _cut_short,
        _one_byte_changed,
        _not_ours,
        _for_another_python,
        _for_another_standard_library,
        _another_engine_beside_it,
        _module_gone,
    ],
)
def test_a_file_that_cannot_be_used_leaves_todays_way(installed, tmp_path, spoil):
    spoil(installed)
    assert one_file_modules.loader_code(installed) == ""
    _, loaded = _step(tmp_path)
    assert "alysis_code.project_folders" in loaded


@pytest.mark.parametrize("spoil", [_without_file, _cut_short, _one_byte_changed])
def test_a_file_changed_after_the_engine_saw_it_is_not_used(installed, tmp_path, spoil):
    assert one_file_modules.loader_code(installed)
    spoil(installed)
    _, loaded = _step(tmp_path)
    assert "alysis_code.project_folders" in loaded


def test_a_copy_from_source_has_no_such_file():
    assert not (SOURCE / one_file_modules.FILE_NAME).exists()


def test_the_same_modules_give_the_same_file(packed, tmp_path):
    written = one_file_modules.write_with_own_python(packed, tmp_path)
    assert len(written) == 2
    for file in written:
        assert file.read_bytes() == (packed / file.name).read_bytes()


def test_steps_write_nothing_into_the_engine(installed, tmp_path):
    def state():
        return {
            path.relative_to(installed).as_posix(): path.stat().st_mtime_ns
            for path in installed.rglob("*")
        }

    before = state()
    _step(tmp_path)
    assert state() == before


def test_errors_name_the_real_places(installed, tmp_path):
    """Places inside the bytecode are the installed ones, not those of the build computer."""
    code = one_file_modules.loader_code(installed)
    code += "import json.decoder as d; print(d.__file__, d.JSONDecoder.decode.__code__.co_filename)"
    done = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, check=True
    )
    place = str(Path(os.__file__).parent / "json" / "decoder.py")
    assert done.stdout.strip() == f"{place} {place}"


def test_only_the_engine_can_need_an_outside_library(tmp_path, monkeypatch):
    """A Python whose own modules ask for something unknown, as a distribution's may, keeps
    them; an engine module that needs an outside library stays out with those that need it."""
    package, library = tmp_path / "alysis_code", tmp_path / "library"
    package.mkdir()
    library.mkdir()
    for place, text in {
        package / "__init__.py": "",
        package / "host_read_worker.py": "from . import plain, uses_outside",
        package / "plain.py": "import json",
        package / "uses_outside.py": "from . import outside",
        package / "outside.py": "import some_outside_library",
        library / "os.py": "",
        library / "json.py": "import _added_by_the_distribution",
    }.items():
        place.write_text(text, encoding="utf-8")
    monkeypatch.setattr(one_file_modules.os, "__file__", str(library / "os.py"))
    assert set(one_file_modules._worker_modules(package)) == {
        "alysis_code.host_read_worker",
        "alysis_code.plain",
        "json",
    }
