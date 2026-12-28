"""The engine's own start with its modules from one file (one_file_engine)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from alysis_code import one_file_engine, one_file_modules

SOURCE = Path(one_file_engine.__file__).parent
# Runs the engine's command line, or what stands behind it, and tells at the end which modules
# came from the one file and which from their own.
PROGRAM = """
import atexit, json, sys

def tell():
    kinds = {}
    for name, module in list(sys.modules.items()):
        loader = getattr(getattr(module, "__spec__", None), "loader", None)
        kinds.setdefault(type(loader).__name__, []).append(name)
    print("LOADED" + json.dumps(kinds), file=sys.stderr)

atexit.register(tell)
sys.path.insert(0, FOLDER)
sys.argv = ["alysis", *ARGUMENTS]
import alysis_code.cli
"""


@pytest.fixture(scope="module")
def packed(tmp_path_factory):
    package = tmp_path_factory.mktemp("installed") / "alysis_code"
    shutil.copytree(SOURCE, package, ignore=shutil.ignore_patterns("__pycache__"))
    one_file_modules.write_with_own_python(package, package)
    return package


@pytest.fixture
def installed(packed, tmp_path):
    package = tmp_path / "Εγκατάσταση with 'quotes'" / "alysis_code"
    shutil.copytree(packed, package)
    return package


def _run(package, then="", arguments=("acp",), text=""):
    program = f"FOLDER, ARGUMENTS = {str(package.parent)!r}, {list(arguments)!r}\n{PROGRAM}{then}"
    done = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", program],
        input=text,
        capture_output=True,
        encoding="utf-8",
        timeout=100,
        cwd=package.parent,
    )
    assert done.returncode == 0, done.stderr
    kinds = json.loads(done.stderr.rpartition("LOADED")[2])
    ours = {name for name in kinds.get("SourceFileLoader", []) if name.startswith("alysis_code.")}
    return done.stdout, set(kinds.get("_Loader", [])), ours


OPEN = """

from alysis_code.ide.stdio_bridge import StdioBridge
import alysis_code.agent.session, alysis_code.agent.turn.core
print(StdioBridge.__name__, alysis_code.agent.session.__file__)
"""


@pytest.mark.parametrize("arguments", [["acp"], ["ide-bridge"]])
def test_the_engine_starts_from_the_one_file(installed, arguments):
    answer, from_one, own = _run(installed, OPEN, arguments)
    assert {"alysis_code.ide.stdio_bridge", "alysis_code.agent.turn.core", "logging"} <= from_one
    # Only what runs before the one file is in use.
    assert own == {"alysis_code.cli", "alysis_code.one_file_engine"}
    (installed / one_file_engine.FILE_NAME).unlink()
    today, from_one, own = _run(installed, OPEN, arguments)
    assert answer == today
    assert not from_one and "alysis_code.ide.stdio_bridge" in own


def test_other_commands_start_as_before(installed):
    _, from_one, _ = _run(installed, arguments=["--version"])
    assert not from_one


def _change(package, place):
    file = package / one_file_engine.FILE_NAME
    data = bytearray(file.read_bytes())
    data[place] ^= 1
    file.write_bytes(data)


def _index_place():
    return one_file_engine.HEAD_BYTES + 100


@pytest.mark.parametrize(
    "spoil",
    [
        lambda package: (package / one_file_engine.FILE_NAME).write_bytes(b""),
        lambda package: (package / one_file_engine.FILE_NAME).write_bytes(b"[]\n"),
        lambda package: _change(package, 0),
        lambda package: _change(package, len(one_file_engine.MARK) + 7),
        lambda package: _change(package, _index_place()),
    ],
    ids=["empty", "not ours", "other format", "length", "index"],
)
def test_a_file_that_cannot_be_used_leaves_todays_way(installed, spoil):
    spoil(installed)
    answer, from_one, own = _run(installed, OPEN)
    assert answer.startswith("StdioBridge")
    assert not from_one and "alysis_code.agent.session" in own


def test_a_file_for_another_python_is_not_used(installed, monkeypatch):
    monkeypatch.setattr(one_file_engine, "python_identity", lambda: ["another", "", ""])
    before = list(sys.meta_path)
    assert one_file_engine.use_one_file(str(installed)) is False
    assert sys.meta_path == before


def test_damaged_modules_are_loaded_from_their_own_files(installed):
    """The modules' part is cut off or changed: the index is still right, the modules aren't."""
    file = installed / one_file_engine.FILE_NAME
    data = file.read_bytes()
    file.write_bytes(data[: len(data) // 2] + bytes(len(data) - len(data) // 2 - 50))
    whole, _, _ = _run(installed, OPEN)
    assert whole.startswith("StdioBridge")


def test_a_changed_module_is_loaded_from_its_own_file(installed):
    with open(installed / "hub_apps.py", "a", encoding="utf-8") as module:
        module.write("\nADDED = 'ένα'\n")
    answer, from_one, own = _run(
        installed, "from alysis_code import hub_apps\nprint(hub_apps.ADDED)\n"
    )
    assert answer.strip() == "ένα"
    assert "alysis_code.hub_apps" in own and "alysis_code.branding" in from_one


def test_errors_name_the_real_places(installed):
    answer, _, _ = _run(
        installed,
        "import alysis_code.hub_apps as h\n"
        "print(h.__file__)\nprint(h.load_hub_catalogs.__code__.co_filename)\n",
    )
    assert answer.splitlines() == [str(installed / "hub_apps.py")] * 2


def test_a_start_writes_nothing_into_the_engine(installed):
    def state():
        return {path: path.stat().st_mtime_ns for path in installed.rglob("*")}

    before = state()
    _run(installed, OPEN)
    assert state() == before


def test_a_copy_from_source_has_no_such_file():
    assert not (SOURCE / one_file_engine.FILE_NAME).exists()
