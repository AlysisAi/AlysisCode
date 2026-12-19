"""The engine's own Python works in Bubblewrap without showing what its folder also holds."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

from alysis_code import sandbox_runner
from alysis_code.config import ConfigError

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Bubblewrap runs on Linux")

NATIVE = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("ALYSIS_RUN_BWRAP_RUNTIME_TESTS") != "1",
    reason="requires explicitly enabled native Linux Bubblewrap execution",
)
VERSION = "python" + sysconfig.get_python_version()
# How Python can be installed so that its folder, or the folder of a link that leads to it,
# is also the home folder or holds private state.
LAYOUTS = [
    "installed-beside-data",
    "environment-of-one-installed-beside-data",
    "environment-beside-data",
    "environment-in-the-home-folder",
    "linked-installation",
    "linked-program",
    "linked-inside-private-state",
    "folder-of-homes-is-a-link",
]


class Place:
    """A person's home folder, Alysis's data in it, and somewhere outside it."""

    def __init__(self, root: Path) -> None:
        self.homes, self.outside = root / "homes", root / "outside"
        self.home = self.homes / "χρήστης"
        self.home.mkdir(parents=True)
        self.outside.mkdir()
        self.workspace = self.outside / "project"
        self.workspace.mkdir()

    @property
    def local(self) -> Path:
        return self.home / ".local"

    @property
    def state(self) -> Path:
        return self.local / "share" / "alysis"


def _installation(folder: Path) -> Path:
    for path in (folder / "bin", folder / "lib" / VERSION / "site-packages", folder / "share"):
        path.mkdir(parents=True, exist_ok=True)
    (folder / "lib" / VERSION / "os.py").write_text("")
    program = folder / "bin" / "python3"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    return program


def _environment(folder: Path, program: Path) -> Path:
    for path in (folder / "bin", folder / "lib" / VERSION / "site-packages"):
        path.mkdir(parents=True, exist_ok=True)
    (folder / "pyvenv.cfg").write_text(f"home = {program.parent}\n")
    link = folder / "bin" / "python"
    link.symlink_to(program)
    return link


def _lay_out(place: Place, layout: str) -> tuple[Path, Path, Path]:
    """The executable, its environment and its installation, as Python names them."""
    if layout == "installed-beside-data":
        return _installation(place.local), place.local, place.local
    if layout == "environment-of-one-installed-beside-data":
        program = _installation(place.local)
        return _environment(place.home / "app", program), place.home / "app", place.local
    if layout == "environment-beside-data":
        base = place.outside / "python"
        return _environment(place.local, _installation(base)), place.local, base
    if layout == "environment-in-the-home-folder":
        base = place.outside / "python"
        return _environment(place.home, _installation(base)), place.home, base
    if layout == "linked-installation":
        base = place.home / "tools"
        _installation(place.outside / "python")
        base.symlink_to(place.outside / "python", target_is_directory=True)
        app = place.home / "app"
        return _environment(app, base / "bin" / "python3"), app, base
    if layout == "linked-program":
        base = place.outside / "python"
        link = place.home / "python3"
        link.symlink_to(_installation(base))
        return _environment(place.home / "app", link), place.home / "app", base
    if layout == "linked-inside-private-state":
        base = place.state / "current"
        _installation(place.state / "python-3")
        base.symlink_to("python-3", target_is_directory=True)
        app = place.home / "app"
        return _environment(app, base / "bin" / "python3"), app, base
    assert layout == "folder-of-homes-is-a-link"
    place.homes.rename(place.homes.with_name("real-homes"))
    place.homes.symlink_to("real-homes", target_is_directory=True)
    base = place.local / "share" / "python" / "3"
    app = place.local / "share" / "app"
    return _environment(app, _installation(base)), app, base


@pytest.fixture
def place(tmp_path, monkeypatch):
    place = Place(tmp_path.resolve())
    monkeypatch.setenv("HOME", str(place.home))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(place.state))
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(place.home / ".config" / "alysis"))
    monkeypatch.setenv("ALYSIS_MEMORY_HOME", str(place.state / "memory"))
    for name in ("ALYSIS_DESKTOP_CONTROL_PATHS", "ALYSIS_DESKTOP_USER_DATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ALYSIS_DESKTOP_RUNTIME_ROOTS", "[]")
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_ADDITIONAL_WORKSPACE_ROOTS", "[]")
    monkeypatch.setenv("PATH", os.defpath)
    return place


def _engine_runs_on(monkeypatch, executable: Path, environment: Path, installation: Path) -> None:
    monkeypatch.setattr(sys, "executable", str(executable))
    for name in ("prefix", "exec_prefix"):
        monkeypatch.setattr(sys, name, str(environment))
    for name in ("base_prefix", "base_exec_prefix"):
        monkeypatch.setattr(sys, name, str(installation))


def _argv(workspace: Path) -> list[str]:
    return sandbox_runner._build_bwrap_argv(
        root=workspace,
        cwd=workspace,
        cmd="true",
        network="off",
        clear_env=True,
        profile="hardened",
        unshare_cgroup=False,
    )[0]


def _seen_in_sandbox(args: list[str], name: Path) -> Path | None:
    """What ``name`` leads to for a command, or None. Follows links as Linux does."""
    shown, links = {}, {}
    for index, option in enumerate(args):
        if option in {"--ro-bind", "--bind"}:
            shown[Path(args[index + 2])] = Path(args[index + 1])
        elif option == "--symlink":
            assert Path(args[index + 2]) not in links, "bwrap refuses a second link of one name"
            links[Path(args[index + 2])] = args[index + 1]
    place, pending = Path("/"), list(reversed(name.parts[1:]))
    for _ in range(200):
        if not pending:
            break
        part = pending.pop()
        step = place.parent if part == ".." else place / part
        target = links.get(step)
        if target is None and any(step.is_relative_to(folder) for folder in shown):
            assert step not in links
            target = os.readlink(step) if step.is_symlink() else None
        if target is None:
            place = step
            continue
        pending.extend(reversed([part for part in Path(target).parts if part != "/"]))
        place = Path("/") if target.startswith("/") else place
    visible = any(place.is_relative_to(folder) for folder in shown)
    return place if visible and place.exists() else None


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("data_exists", [True, False])
def test_python_works_and_its_folder_shows_nothing_private(place, monkeypatch, layout, data_exists):
    executable, environment, installation = _lay_out(place, layout)
    _engine_runs_on(monkeypatch, executable, environment, installation)
    if data_exists:
        place.state.mkdir(parents=True, exist_ok=True)
    args = _argv(place.workspace)

    home = place.home.resolve()
    shown = {Path(args[i + 2]) for i, option in enumerate(args) if option == "--ro-bind"}
    for private in (home, home / ".local" / "share" / "alysis", home / ".config" / "alysis"):
        assert not any(private.is_relative_to(folder) for folder in shown)
    # Nor what others keep in the same folders, created before or after the sandbox.
    for neighbor in (
        ".ssh/id",
        "Documents/note",
        ".local/share/another/session",
        ".local/share/alysis/session",
    ):
        path = home / neighbor
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("private")
        assert _seen_in_sandbox(args, path) is None
        assert _seen_in_sandbox(args, place.home / neighbor) is None

    packages = Path("lib") / VERSION / "site-packages"
    for needed in (executable, environment / packages, installation / "lib" / VERSION / "os.py"):
        assert _seen_in_sandbox(args, needed) == needed.resolve(), needed
    if environment != installation:
        assert _seen_in_sandbox(args, environment / "pyvenv.cfg") is not None


def test_an_installation_of_its_own_is_still_shown_whole(place, monkeypatch):
    base = place.home / ".pythons" / "3"
    executable = _environment(place.home / "app", _installation(base))
    _engine_runs_on(monkeypatch, executable, place.home / "app", base)
    args = _argv(place.workspace)

    shown = {args[i + 2] for i, option in enumerate(args) if option == "--ro-bind"}
    assert {str(place.home / "app"), str(base)} <= shown
    assert _seen_in_sandbox(args, executable) == base / "bin" / "python3"


def test_programs_on_path_are_found_where_the_folder_of_homes_is_a_link(place, monkeypatch):
    executable, environment, installation = _lay_out(place, "folder-of-homes-is-a-link")
    _engine_runs_on(monkeypatch, executable, environment, installation)
    programs = place.local / "bin"
    programs.mkdir(parents=True)
    tool = programs / "εργαλείο"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    (programs / "python3").symlink_to(installation / "bin" / "python3")
    monkeypatch.setenv(
        "PATH", os.pathsep.join(map(str, (programs, environment / "bin", os.defpath)))
    )
    args = _argv(place.workspace)

    assert args[args.index("PATH") + 1].startswith(str(programs))
    assert _seen_in_sandbox(args, tool) == tool.resolve()
    assert _seen_in_sandbox(args, programs / "python3") == (installation / "bin/python3").resolve()
    assert _seen_in_sandbox(args, executable) == executable.resolve()


@pytest.mark.parametrize("inside", ["library", "packages"])
def test_private_data_inside_pythons_own_code_is_refused(place, monkeypatch, inside):
    executable = _installation(place.local)
    _engine_runs_on(monkeypatch, executable, place.local, place.local)
    library = place.local / "lib" / VERSION
    state = {"library": library, "packages": library / "site-packages"}[inside] / "state"
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(state))

    with pytest.raises(ConfigError, match="own virtual environment"):
        _argv(place.workspace)


_PROBE = """
import json, sys
from pathlib import Path
from alysis_code.contained_read_tools import ContainedReadTools
from alysis_code.sandbox_runner import BwrapShellRunner
from alysis_code.sandbox_settings import ShellSandboxSettings

workspace, commands = Path(sys.argv[1]), json.loads(sys.argv[2])
results = []
for network in ("off", "on"):
    runner = BwrapShellRunner(network=network)
    for command in commands:
        done = runner.run(root=workspace, cwd=workspace, cmd=command, timeout_s=60)
        results.append([done.returncode, done.stdout])
read = ContainedReadTools(ShellSandboxSettings(backend="bwrap"), workspace).run(
    "fs_read", {"path": "sample.txt"}
)
print(json.dumps([results, read]))
"""


@NATIVE
@pytest.mark.parametrize(
    "layout",
    ["environment-beside-data", "environment-in-the-home-folder", "linked-program", "linked-homes"],
)
def test_native_python_works_and_home_stays_unreadable(place, layout):
    base = Path(sys.base_prefix)
    program = base / "bin" / VERSION
    assert program.is_file()
    folder = place.home / "app"
    if layout == "environment-beside-data":
        folder = place.local
    elif layout == "environment-in-the-home-folder":
        folder = place.home
    elif layout == "linked-program":
        (place.home / "python3").symlink_to(program)
        program = place.home / "python3"
    else:
        place.homes.rename(place.homes.with_name("real-homes"))
        place.homes.symlink_to(place.homes.with_name("real-homes"), target_is_directory=True)
    executable = _environment(folder, program)
    for secret in (place.state / "canary", place.home / ".ssh" / "id"):
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text("private canary")
    (place.workspace / "sample.txt").write_text("workspace content")
    commands = [
        "cat " + shlex.quote(str(place.state / "canary")),
        "cat " + shlex.quote(str(place.home / ".ssh" / "id")),
        shlex.quote(str(executable)) + " -c 'import ssl, sqlite3; print(40 + 2)'",
    ]
    package = Path(sandbox_runner.__file__).resolve().parents[1]
    packages = [path for path in sys.path if path.endswith(("site-packages", "dist-packages"))]
    done = subprocess.run(
        [str(executable), "-c", _PROBE, str(place.workspace), json.dumps(commands)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(package), *packages])},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr
    results, read = json.loads(done.stdout)
    for canary, key, python in (results[:3], results[3:]):
        assert canary[0] != 0 and key[0] != 0
        assert "private canary" not in canary[1] + key[1]
        assert python == [0, "42\n"]
    assert "workspace content" in json.dumps(read)
