"""Alysis' own file tools reach the names a sandboxed command can't change.

A command may not write instructions or skills. The file tools may, once the approval rules let
them: also while a command runs whose sandbox holds such a name by an empty folder.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict

import pytest

from alysis_code.background_runner import BwrapBackgroundRunner
from alysis_code.bubblewrap_owner import is_reservation
from alysis_code.config import ConfigError
from alysis_code.contained_read_tools import ContainedReadTools
from alysis_code.interrupted_writes import settle, touched_files
from alysis_code.linux_containment import program_folders_reserved
from alysis_code.sandbox_runner import BwrapShellRunner
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.sandbox_workspace_linux import protected_names
from alysis_code.tools import fs

_NATIVE = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("ALYSIS_RUN_LINUX_CONTAINMENT_TESTS") != "1",
    reason="requires explicitly enabled native Linux sandboxes",
)
pytestmark = pytest.mark.skipif(os.name == "nt", reason="Linux sandboxes run POSIX commands")
NAMES = [
    "AGENTS.md",
    "CLAUDE.md",
    ".claude/skills/épreuve/SKILL.md",
    ".github/skills/δοκιμή/SKILL.md",
]


@pytest.fixture
def held(tmp_path):
    """A project whose protected names are held for a command that runs."""
    with program_folders_reserved(
        [tmp_path],
        ended=lambda: True,
        mount_points=lambda folder: sum(protected_names(folder), ()),
    ):
        assert is_reservation(tmp_path / "AGENTS.md")
        yield tmp_path


def _write(root, path, content):
    return fs.write_prepared_fs_write(
        fs.prepare_fs_write(root=root, path=path, content=content), root=root
    )


def test_a_held_name_is_read_as_absent(held):
    assert fs.capture_file_precondition(root=held, path="AGENTS.md").exists is False
    with pytest.raises(fs.FsError, match="Not found"):
        fs.fs_read(root=held, path="AGENTS.md")
    assert is_reservation(held / "AGENTS.md")


def test_a_new_file_takes_a_held_name(held):
    assert _write(held, "AGENTS.md", "Να είσαι σύντομος.\n")["created"] is True
    assert (held / "AGENTS.md").read_text(encoding="utf-8") == "Να είσαι σύντομος.\n"
    (held / "notes.md").write_text("x")
    fs.fs_copy(root=held, source_path="notes.md", destination_path="CLAUDE.md")
    fs.fs_move(root=held, source_path="notes.md", destination_path="CONVENTIONS.md")
    assert (held / "CLAUDE.md").is_file() and (held / "CONVENTIONS.md").is_file()


def test_a_folder_that_was_asked_for_stays_when_the_command_ends(tmp_path):
    with program_folders_reserved(
        [tmp_path], ended=lambda: True, mount_points=lambda _: [".claude", ".codex"]
    ):
        assert fs.fs_mkdir(root=tmp_path, path=".claude")["created"] is True
    assert [p.name for p in tmp_path.iterdir()] == [".claude"]


def test_a_folder_of_the_person_is_never_taken_for_a_held_name(tmp_path):
    (tmp_path / "AGENTS.md").mkdir()
    with pytest.raises(fs.FsError):
        _write(tmp_path, "AGENTS.md", "x")
    assert (tmp_path / "AGENTS.md").is_dir()


@pytest.mark.parametrize("tool", ["fs_write_prepared", "git_apply_patch", "fs_read"])
def test_only_the_writing_worker_is_told_apart_from_a_command(tmp_path, monkeypatch, tool):
    from alysis_code import contained_read_tools as contained
    from alysis_code.sandbox_runner import SandboxBackendChoice

    monkeypatch.setattr(
        contained, "select_shell_sandbox_backend", lambda _: SandboxBackendChoice("bwrap")
    )
    worker = ContainedReadTools(ShellSandboxSettings(backend="bwrap"), tmp_path)
    calls = []

    class Runner:
        def run(self, **kwargs):
            calls.append(kwargs)
            return subprocess.CompletedProcess([], 0, '{"ok":true,"result":{}}', "")

    worker.runner = worker.write_runner = Runner()
    if tool == "fs_read":
        worker.run(tool, {"path": "a.txt"})
    else:
        worker.run_write(tool, {})
    assert calls[-1]["file_tool"] is (tool != "fs_read")


def test_the_worker_still_holds_git_and_settings(tmp_path):
    assert protected_names(tmp_path, file_tool=True) == ((".git", ".alysis"), ())


@pytest.fixture
def project(tmp_path, monkeypatch):
    for name in ("ALYSIS_CONFIG_DIR", "ALYSIS_MEMORY_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("ALYSIS_DESKTOP_RUNTIME_ROOTS", "[]")
    root, more = tmp_path / "Projekt für λ", tmp_path / "more"
    root.mkdir()
    more.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root, {"additional_workspace_roots": (str(more),)}


@contextmanager
def _running(root, options, cmd):
    started = BwrapBackgroundRunner(**options).start(root=root, cwd=root, cmd=cmd)
    try:
        yield started
    finally:
        started.popen.kill()
        started.popen.communicate(timeout=30)
        started.cleanup()


def _worker_write(worker, root, name, content):
    prepared = asdict(fs.prepare_fs_write(root=root, path=name, content=content))
    del prepared["root_obj"], prepared["path_obj"]
    return worker.run_write("fs_write_prepared", prepared)


_NEW_FILE = (
    "diff --git a/CONVENTIONS.md b/CONVENTIONS.md\nnew file mode 100644\n"
    "--- /dev/null\n+++ b/CONVENTIONS.md\n@@ -0,0 +1 @@\n+x\n"
)
_GONE_FILE = "--- a/ordner/a.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n"


@_NATIVE
@pytest.mark.parametrize("app", [False, True])
def test_native_file_tools_write_what_commands_cannot(project, monkeypatch, app):
    root, options = project
    if not app:
        monkeypatch.delenv("ALYSIS_DESKTOP_RUNTIME_ROOTS")
    worker = ContainedReadTools(ShellSandboxSettings(backend="bwrap", **options), root)
    for content in ("eins\n", "δύο\n"):
        for name in NAMES:
            _worker_write(worker, root, name, content)
            assert (root / name).read_text(encoding="utf-8") == content
    worker.run_write("git_apply_patch", {"patch": _NEW_FILE})
    assert (root / "CONVENTIONS.md").read_text() == "x\n"
    for name in (".git/config", ".alysis/hooks.json"):
        with pytest.raises(ConfigError):
            worker.run_write("fs_mkdir", {"path": f"{name}/x"})
    runner = BwrapShellRunner(**options)
    runner.run(root=root, cwd=root, cmd="echo no > AGENTS.md; echo no > .claude/x", timeout_s=30)
    assert (root / "AGENTS.md").read_text(encoding="utf-8") == "δύο\n"
    assert not (root / ".claude" / "x").exists()
    assert sorted(p.name for p in root.iterdir()) == sorted(
        {name.split("/")[0] for name in NAMES} | {"CONVENTIONS.md", ".git"}
    )


@_NATIVE
def test_native_a_running_command_never_gets_an_instruction_file(project):
    root, options = project
    worker = ContainedReadTools(ShellSandboxSettings(backend="bwrap", **options), root)
    (root / "AGENTS.md").write_text("alt\n")
    (root / "other.md").write_text("x\n")
    tries = (
        "while :; do for name in AGENTS.md CLAUDE.md CONVENTIONS.md .claude/skills/épreuve/SKILL.md;"
        " do echo mine > $name; done; echo > ready; sleep 0.05; done 2> /dev/null"
    )
    with _running(root, options, tries):
        _wait_for(root / "ready")
        file = (root / "AGENTS.md").stat().st_ino
        _worker_write(worker, root, "AGENTS.md", "νέο\n")
        _worker_write(worker, root, ".claude/skills/épreuve/SKILL.md", "skill\n")
        assert (root / "AGENTS.md").stat().st_ino == file
        # A new file under this name, or one less, would be the command's to write.
        for tool, arguments in (
            ("fs_write_prepared", {"path": "CLAUDE.md", "content": "x", "precondition": {}}),
            ("fs_copy", {"source_path": "other.md", "destination_path": "CLAUDE.md"}),
            ("fs_move", {"source_path": "AGENTS.md", "destination_path": "moved.md"}),
            ("fs_delete", {"path": "AGENTS.md"}),
            ("git_apply_patch", {"patch": _NEW_FILE}),
        ):
            with pytest.raises(ConfigError, match="was not changed: a command that is still"):
                worker.run_write(tool, arguments)
        (root / "ready").unlink()
        _wait_for(root / "ready")
        assert (root / "AGENTS.md").read_text(encoding="utf-8") == "νέο\n"
        assert (root / ".claude/skills/épreuve/SKILL.md").read_text() == "skill\n"
        # Other files are changed as always, also by a patch that empties a folder.
        worker.run_write("fs_delete", {"path": "other.md"})
        (root / "ordner").mkdir()
        (root / "ordner" / "a.txt").write_text("a\n")
        worker.run_write("git_apply_patch", {"patch": _GONE_FILE})
        assert not (root / "ordner").exists()
    _worker_write(worker, root, "CLAUDE.md", "now\n")
    worker.run_write("fs_delete", {"path": "AGENTS.md"})
    assert sorted(p.name for p in root.iterdir()) == [".claude", ".git", "CLAUDE.md", "ready"]


def _wait_for(path):
    end = time.monotonic() + 30
    while not path.exists():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_a_text_written_into_the_same_file(tmp_path, monkeypatch):
    path = tmp_path / "AGENTS.md"
    path.write_text("ein langer alter Text\n")
    file = path.stat().st_ino
    prepared = fs.prepare_fs_write(root=tmp_path, path=path.name, content="νέο\n")
    fs.write_prepared_fs_write(prepared, root=tmp_path, in_place=True)
    assert path.read_text(encoding="utf-8") == "νέο\n" and path.stat().st_ino == file

    with pytest.raises(fs.StaleFileError):
        fs.write_prepared_fs_write(prepared, root=tmp_path, in_place=True)

    prepared = fs.prepare_fs_write(root=tmp_path, path=path.name, content="x" * 100)
    write, full = os.write, iter([True])

    def disk_full(descriptor, data):
        if next(full, False):
            write(descriptor, data[:3])
            raise OSError(28, "No space left on device")
        return write(descriptor, data)

    monkeypatch.setattr(fs.os, "write", disk_full)
    with pytest.raises(OSError, match="No space"):
        fs.write_prepared_fs_write(prepared, root=tmp_path, in_place=True)
    assert path.read_text(encoding="utf-8") == "νέο\n"
    assert [p.name for p in tmp_path.iterdir()] == ["AGENTS.md"]


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize(("old", "new"), [("alt\n" * 3, "νέο κείμενο\n"), ("α\n", "neu\n" * 9)])
def test_a_change_ended_in_the_middle_is_taken_back(tmp_path, monkeypatch, old, new, edited):
    path = tmp_path / "AGENTS.md"
    operation = "ab" * 8
    for done in range(len(new.encode()) + 1):
        path.write_text(old, encoding="utf-8")
        file = path.stat().st_ino
        prepared = fs.prepare_fs_write(root=tmp_path, path=path.name, content=new)

        class Ended(BaseException):
            pass

        def ended(descriptor, data, done=done, ended=Ended):
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.write(descriptor, data[:done])
            raise ended

        arguments = asdict(prepared)
        with monkeypatch.context() as patch, fs.file_operation(operation):
            patch.setattr(fs, "overwrite", ended)
            patch.setattr(fs.Path, "unlink", lambda *_, **__: None)
            with pytest.raises(Ended):
                fs.write_prepared_fs_write(prepared, root=tmp_path, in_place=True)
        if edited:
            path.write_text("von mir\n")
        left = settle(
            root=tmp_path,
            operation=operation,
            tool="fs_write_prepared",
            files=[asdict(file) for file in touched_files("fs_write_prepared", arguments)],
        )
        beside = sorted(p.name for p in tmp_path.iterdir() if p != path)
        if edited:
            assert path.read_text() == "von mir\n" and left["kept"] == beside
            assert (tmp_path / beside[0]).read_text(encoding="utf-8") == old
            (tmp_path / beside[0]).unlink()
        else:
            assert path.read_text(encoding="utf-8") in (old, new) and not beside
            assert left == {"kept": [], "waiting": [], "altered": []} and path.stat().st_ino == file
