"""An engine that is ended while the real sandbox writes a file never costs a person that file.

``test_interrupted_writes.py`` stops the worker at chosen steps, which needs a worker without its
sandbox and is not possible on Windows. Here nothing is replaced: another process runs the engine's
own file tools in the real sandbox, writes one file over and over, and is ended the hard way at many
moments. The file must then hold one of the two texts, complete, and the next engine must leave
nothing of the change behind.

On Windows this needs the sandbox of an installed Alysis::

    ALYSIS_RUN_CONTAINED_PROBES=1 python -m pytest tests/test_forced_end_during_write.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

import psutil
import pytest

from alysis_code.config import ConfigError
from alysis_code.contained_read_tools import ContainedReadTools
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.tools.fs import capture_file_precondition
from alysis_code.unfinished_changes import has_notes

pytestmark = pytest.mark.skipif(
    os.environ.get("ALYSIS_RUN_CONTAINED_PROBES") != "1" if os.name == "nt" else False,
    reason="real Windows sandbox; set ALYSIS_RUN_CONTAINED_PROBES=1 on Windows",
)

NAME = "σημειώσεις/προϋπολογισμός.txt"
OTHER = "σημειώσεις/άλλο.txt"
# Large, so that writing takes a while and a half-written file can't pass for a whole one.
SIZE = 6 * 1024 * 1024
TEXTS = {letter: (letter * 63 + "\n") * (SIZE // 64) for letter in "ab"}
ROUNDS = 6 if os.name == "nt" else 3

_ENGINE = """
import sys
from pathlib import Path
sys.path[:0] = [sys.argv[2]]
from test_forced_end_during_write import tools_for, write
root = Path(sys.argv[1])
tools = tools_for(root)
while True:
    for letter in "ba":
        write(tools, letter)
        print(letter, flush=True)
"""


def tools_for(root: Path) -> ContainedReadTools:
    settings = replace(
        ShellSandboxSettings(),
        mode="strict",
        backend="auto",
        network="off",
        filesystem_access="workspace-write",
    )
    return ContainedReadTools(settings, root)


def write(tools: ContainedReadTools, letter: str) -> None:
    condition = asdict(capture_file_precondition(root=tools.root, path=NAME))
    tools.run_write(
        "fs_write_prepared", {"path": NAME, "content": TEXTS[letter], "precondition": condition}
    )


def _held(root: Path) -> str | None:
    """Which text the file holds, or ``None`` when it is missing or not whole."""
    try:
        found = (root / NAME).read_bytes()
    except FileNotFoundError:
        return None
    return next((name for name, text in TEXTS.items() if found == text.encode()), None)


def _others(root: Path) -> set[str]:
    """Everything in the project besides the person's two files and their folder."""
    mine = {NAME, OTHER, Path(NAME).parent.as_posix()}
    return {path.relative_to(root).as_posix() for path in root.rglob("*")} - mine


def _placeholders(root: Path) -> set[str]:
    """The empty entries that the Windows sandbox makes for protected names a project lacks."""
    if os.name != "nt":
        return set()
    from alysis_code.windows_sandbox import protected_project_names

    names = {
        "/".join(parts[:end])
        for parts in protected_project_names()
        for end in range(1, len(parts) + 1)
    }

    def is_empty(name: str) -> bool:
        path = root / name
        if path.is_dir():
            return {child.relative_to(root).as_posix() for child in path.rglob("*")} <= names
        return path.is_file() and path.stat().st_size == 0

    return {name for name in names if is_empty(name)}


def _start_of_the_next_engine() -> None:
    """What every engine does as it starts (``ide.stdio_bridge``), with shorter pauses."""
    if os.name == "nt":
        from alysis_code.windows_mxc_reservations import take_back_after_ended_engines

        take_back_after_ended_engines(pauses_s=(0.5, 1.0, 2.0, 5.0))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / NAME).parent.mkdir(parents=True)
    (root / NAME).write_bytes(TEXTS["a"].encode())
    (root / OTHER).write_text("δεν αλλάζει", encoding="utf-8")
    if os.name != "nt" and sys.platform != "darwin" and shutil.which("bwrap") is None:
        pytest.skip("bubblewrap is not installed")
    try:
        write(tools_for(root), "a")
    except ConfigError as exc:
        if os.name == "nt":
            raise  # asked for by name: a sandbox that does not start is a failure
        pytest.skip(f"no sandbox works here: {exc}")
    return root


def _started_by(engine: psutil.Process) -> list[psutil.Process]:
    try:
        return engine.children(recursive=True)
    except psutil.NoSuchProcess:
        return []


def _end_when(root: Path, moment: str, wait: float, *, with_worker: bool) -> tuple[bool, bool]:
    """Run an engine and end it at ``moment``. Returns whether that came, and what it left."""
    log = root.parent / "engine.log"
    with log.open("wb") as errors:
        engine = subprocess.Popen(
            [sys.executable, "-c", _ENGINE, str(root), str(Path(__file__).parent)],
            stdout=subprocess.PIPE,
            stderr=errors,
        )
    process = psutil.Process(engine.pid)
    came = moment == "any"
    folder = (root / NAME).parent
    mine = {Path(NAME).name, Path(OTHER).name}
    try:
        assert engine.stdout is not None
        assert engine.stdout.readline(), log.read_text(encoding="utf-8", errors="replace")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and engine.poll() is None:
            names = set(os.listdir(folder))
            if (moment == "missing" and Path(NAME).name not in names) or (
                moment == "copy" and names - mine
            ):
                came = True
            if came:
                break
        time.sleep(wait)
        assert engine.poll() is None, log.read_text(encoding="utf-8", errors="replace")
    finally:
        started = _started_by(process)
        engine.kill()
        if with_worker:
            for child in started:
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
        engine.wait(30)
        assert engine.stdout is not None
        engine.stdout.close()
    half_way = set(os.listdir(folder)) != mine
    _gone, alive = psutil.wait_procs(started, timeout=60)
    assert not alive, "the sandbox went on after its engine had ended"
    return came, half_way


@pytest.mark.parametrize("with_worker", [False, True], ids=["engine", "engine-and-sandbox"])
@pytest.mark.parametrize("moment", ["any", "copy", "missing"])
def test_a_file_survives_a_forced_end(root, moment, with_worker, record_property) -> None:
    half_way = seen = 0
    for turn in range(ROUNDS):
        # From the first moment on, a little later each time.
        wait = turn * (0.15 if moment == "any" else 0.004)
        came, left_open = _end_when(root, moment, wait, with_worker=with_worker)
        seen, half_way = seen + came, half_way + left_open

        tools = tools_for(root)
        tools.finish_earlier_changes()

        assert _held(root) is not None, f"round {turn}: the file is missing or not whole"
        assert (root / OTHER).read_text(encoding="utf-8") == "δεν αλλάζει"
        # A request that was never handed over may stay; it is no copy of the person's file.
        left = {name for name in _others(root) if not name.startswith(".alysis-file-request-")}
        assert not left - _placeholders(root)
        assert not has_notes(root)
        _start_of_the_next_engine()
        left = {name for name in _others(root) if not name.startswith(".alysis-file-request-")}
        assert not left, "the sandbox's empty placeholders were not taken back"
        write(tools, "a")  # and the next change works
        assert _held(root) == "a"
    record_property("ended_half_way", half_way)
    if moment == "copy":
        assert seen == ROUNDS, "the copy beside the file was never seen"
