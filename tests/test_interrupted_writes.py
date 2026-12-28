"""A file change whose worker is stopped half-way never loses or halves a person's file."""

from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
import time
from dataclasses import asdict
from pathlib import Path

import psutil
import pytest

import alysis_code.contained_read_tools as contained
from alysis_code.config import ConfigError
from alysis_code.interrupted_writes import TouchedFile
from alysis_code.patient_wait import PatientLimit
from alysis_code.process_reaping import CommandCancelledError, run_in_tracked_process_group
from alysis_code.sandbox_runner import SandboxBackendChoice
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.tools.fs import capture_file_precondition
from alysis_code.unfinished_changes import has_notes, left_by_ended_engines, notes_folder

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="drives the worker without the MXC launcher"
)

NAME = "σημειώσεις/προϋπολογισμός.txt"
OTHER = "σημειώσεις/αντίγραφο.txt"
OLD = "παλιό κείμενο\n"
NEW = "νέο κείμενο\n" * 50

# Runs in the worker before it starts, to stop it at a chosen step.
_STALL = """
import sys, time
def stall():
    open({ready!r}, "w").close()
    time.sleep(60)
def at(module, name, nth=1, after=False):
    original = getattr(module, name)
    seen = []
    def wrapped(*args, **kwargs):
        seen.append(1)
        if len(seen) == nth and not after:
            stall()
        result = original(*args, **kwargs)
        if len(seen) == nth and after:
            stall()
        return result
    setattr(module, name, wrapped)
import alysis_code.tools.fs as fs
import alysis_code.tools.git as git
import alysis_code.committed_edits as edits
{step}
"""


@pytest.fixture
def worker(tmp_path, monkeypatch):
    """The real worker program, started without a sandbox so that a test can stop it."""
    monkeypatch.setattr(
        contained, "select_shell_sandbox_backend", lambda _: SandboxBackendChoice("bwrap")
    )
    monkeypatch.setattr(contained, "FILE_WORK", PatientLimit(quiet_s=2, longest_s=60))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    ready = tmp_path / "ready"

    class Runner:
        step = None
        stop = False
        calls = 0

        def run(self, *, cwd, cmd, timeout_s, cancel_check, **_):
            argv = shlex.split(cmd)
            self.calls += 1
            stop = self.stop and self.calls == 1
            if self.step is not None and self.calls == 1:
                code = argv.index("-c") + 1
                assert "runpy.run_module" in argv[code]
                head, tail = argv[code].rsplit("runpy.run_module", 1)
                stall = _STALL.format(ready=str(ready), step=self.step)
                argv[code] = head.rstrip("; ") + "\n" + stall + "runpy.run_module" + tail
            return run_in_tracked_process_group(
                argv,
                cwd=str(cwd),
                timeout=timeout_s,
                cancel_check=lambda: cancel_check() or (stop and ready.exists()),
            )

    root = tmp_path / "project"
    (root / "σημειώσεις").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / NAME).write_text(OLD, encoding="utf-8")
    (root / NAME).chmod(0o640)
    tools = contained.ContainedReadTools(ShellSandboxSettings(), root)
    runner = tools.write_runner = Runner()
    return root, tools, runner


def _precondition(root, path):
    return asdict(capture_file_precondition(root=root, path=path))


def _change(root, tool):
    condition = _precondition(root, NAME)
    if tool == "fs_write_prepared":
        return {"path": NAME, "content": NEW, "precondition": condition}
    if tool == "fs_delete":
        return {"path": NAME, "precondition": condition}
    if tool in {"fs_move", "fs_copy"}:
        return {
            "source_path": NAME,
            "destination_path": OTHER,
            "overwrite": True,
            "source_precondition": condition,
            "destination_precondition": _precondition(root, OTHER),
        }
    if tool == "image_create_bytes":
        return {"path": OTHER, "payload": base64.b64encode(b"picture" * 1000).decode()}
    patch = (
        f"diff --git a/{NAME} b/{NAME}\n--- a/{NAME}\n+++ b/{NAME}\n@@ -1 +1,2 @@\n"
        f"-{OLD}+νέο κείμενο\n+δεύτερη γραμμή\n"
        f"diff --git a/{OTHER} b/{OTHER}\nnew file mode 100644\n--- /dev/null\n+++ b/{OTHER}\n"
        "@@ -0,0 +1 @@\n+καινούριο\n"
    )
    return {"patch": patch, "preconditions": [condition, _precondition(root, OTHER)]}


def _files(root):
    """Everything in the project, hidden leftovers included."""
    return {
        path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mode & 0o777)
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.parts
    }


# The original has been moved aside and nothing is under its name yet.
_ASIDE = 'at(fs, "_displace_regular_file_if_matches", after=True)'
# Git was ended between removing the old files and writing the new ones.
_GIT_HALFWAY = """
real = git._run_git_checked
def halfway(*, root, args, **kwargs):
    if "apply" in args and not {"--check", "--numstat", "--cached"} & set(args):
        import pathlib
        for path in pathlib.Path(root, "σημειώσεις").iterdir():
            path.unlink()
        pathlib.Path(root, "σημειώσεις/αντίγραφο.txt").write_text("καινο", encoding="utf-8")
        stall()
    return real(root=root, args=args, **kwargs)
git._run_git_checked = halfway
"""
_HALFWAY = {
    "fs_write_prepared": _ASIDE,
    "fs_delete": _ASIDE,
    "fs_move": _ASIDE,
    "fs_copy": 'at(fs, "_stage_bytes_sibling", after=True)',
    "image_create_bytes": 'at(fs, "_publish_regular_file_no_replace")',
    "git_apply_patch": _GIT_HALFWAY,
}


@pytest.mark.parametrize("pressed_stop", [False, True], ids=["stuck", "stopped-by-the-person"])
@pytest.mark.parametrize("tool", list(_HALFWAY))
def test_a_change_stopped_half_way_leaves_every_file_as_it_was(worker, tool, pressed_stop):
    root, tools, runner = worker
    before = _files(root)
    runner.step, runner.stop = _HALFWAY[tool], pressed_stop
    kind = CommandCancelledError if pressed_stop else ConfigError
    with pytest.raises(kind) as caught:
        tools.run_write(tool, _change(root, tool))
    assert _files(root) == before
    said = "\n".join([str(caught.value), *getattr(caught.value, "__notes__", [])])
    assert "Nothing was saved" in said
    if not pressed_stop:
        assert "did not finish" in said and "no progress" in said


def test_an_overwriting_move_gives_both_files_back(worker):
    root, tools, runner = worker
    (root / OTHER).write_text("ο στόχος", encoding="utf-8")
    before = _files(root)
    runner.step = 'at(fs, "_displace_regular_file_if_matches", nth=2, after=True)'
    with pytest.raises(ConfigError, match="Nothing was saved"):
        tools.run_write("fs_move", _change(root, "fs_move"))
    assert _files(root) == before


def test_a_move_ended_while_the_file_had_two_names_is_finished(worker):
    root, tools, runner = worker
    runner.step = 'at(fs.os, "link", after=True)'
    with pytest.raises(ConfigError, match="is complete, although the step was stopped"):
        tools.run_write("fs_move", _change(root, "fs_move"))
    assert {name: data for name, (data, _) in _files(root).items()} == {OTHER: OLD.encode()}


def test_a_finished_write_without_an_answer_is_an_error_that_says_what_is_there(worker):
    root, tools, runner = worker
    runner.step = 'at(edits, "committed")'
    with pytest.raises(ConfigError) as caught:
        tools.run_write("fs_write_prepared", _change(root, "fs_write_prepared"))
    assert "did not finish" in str(caught.value)
    assert f"The change to {NAME} is complete" in str(caught.value)
    assert _files(root) == {NAME: (NEW.encode(), 0o640)}


def test_a_worker_that_dies_gives_the_file_back_too(worker):
    root, tools, runner = worker
    before = _files(root)
    runner.step = "import os\nstall = lambda: os._exit(9)\n" + _ASIDE
    with pytest.raises(ConfigError, match="ended without an answer.*Nothing was saved"):
        tools.run_write("fs_write_prepared", _change(root, "fs_write_prepared"))
    assert _files(root) == before


def test_an_edit_made_meanwhile_by_somebody_else_is_kept(worker, monkeypatch):
    root, tools, runner = worker
    runner.step = _ASIDE
    settle = tools._settle

    def someone_writes_first(*args):
        (root / NAME).write_text("από άλλον", encoding="utf-8")
        return settle(*args)

    monkeypatch.setattr(tools, "_settle", someone_writes_first)
    with pytest.raises(ConfigError, match=f"Read {NAME} before going on") as told:
        tools.run_write("fs_write_prepared", _change(root, "fs_write_prepared"))
    # What was there before both is not lost either: it lies beside the file, and is named.
    assert (root / NAME).read_text(encoding="utf-8") == "από άλλον"
    [kept] = set(_files(root)) - {NAME}
    assert (root / kept).read_text(encoding="utf-8") == OLD
    assert os.path.basename(kept) in str(told.value)


def test_when_cleaning_up_fails_the_message_names_where_the_original_is(worker):
    root, tools, runner = worker
    run = runner.run

    def only_once(**kwargs):
        if runner.calls:
            raise ConfigError("no sandbox")
        return run(**kwargs)

    runner.run = only_once
    runner.step = _ASIDE
    with pytest.raises(ConfigError) as caught:
        tools.run_write("fs_write_prepared", _change(root, "fs_write_prepared"))
    (aside,) = [path for path in root.rglob("*.displaced")]
    assert aside.read_text(encoding="utf-8") == OLD
    assert aside.name in str(caught.value) and "Nothing was saved" not in str(caught.value)


def test_leftovers_of_another_change_are_not_touched(worker):
    root, tools, runner = worker
    foreign = root / "σημειώσεις" / ".προϋπολογισμός.txt.0123456789abcdef0123456789abcdef.displaced"
    foreign.write_text("άλλου", encoding="utf-8")
    runner.step = _ASIDE
    with pytest.raises(ConfigError):
        tools.run_write("fs_write_prepared", _change(root, "fs_write_prepared"))
    assert foreign.read_text(encoding="utf-8") == "άλλου"
    assert (root / NAME).read_text(encoding="utf-8") == OLD


def test_the_longest_file_name_is_given_back(worker):
    root, tools, runner = worker
    long = "α" * 125 + ".txt"
    (root / long).write_text(OLD, encoding="utf-8")
    before = _files(root)
    runner.step = _ASIDE
    change = {"path": long, "content": NEW, "precondition": _precondition(root, long)}
    with pytest.raises(ConfigError, match="Nothing was saved"):
        tools.run_write("fs_write_prepared", change)
    assert _files(root) == before


def test_a_write_that_could_not_start_says_so(worker):
    root, tools, runner = worker
    before = _files(root)

    def busy(**_):
        raise TimeoutError("Another command is still working in this folder; nothing was started")

    runner.run = busy
    with pytest.raises(ConfigError, match="another command was still working.*Nothing was saved"):
        tools.run_write("fs_write_prepared", _change(root, "fs_write_prepared"))
    assert _files(root) == before


def test_a_reader_that_is_stuck_says_why_without_its_command(worker):
    _, tools, runner = worker
    tools.runner = runner
    runner.step = 'at(fs, "fs_list")'
    with pytest.raises(ConfigError) as caught:
        tools.run("fs_list", {})
    assert "fs_list did not finish: it made no progress for 2 seconds" in str(caught.value)
    assert "runpy" not in str(caught.value)


def test_a_slow_worker_is_waited_for(worker, monkeypatch):
    root, tools, runner = worker
    monkeypatch.setattr("alysis_code.patient_wait._WORKED_CPU_S", 0.005)
    # Longer than the quiet time, with a little work now and then.
    runner.step = """
def stall():
    for _ in range(12):
        sum(range(300_000)); time.sleep(0.4)
at(fs, "_publish_regular_file_no_replace")
"""
    result = tools.run_write("fs_write_prepared", _change(root, "fs_write_prepared"))
    assert result["created"] is False
    assert _files(root) == {NAME: (NEW.encode(), 0o640)}


def test_git_that_runs_out_of_time_inside_the_worker_is_taken_back(tmp_path, monkeypatch):
    from alysis_code.tools import git

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "σημειώσεις").mkdir()
    (tmp_path / NAME).write_text(OLD, encoding="utf-8")
    real = git._run_git_checked

    def ended(*, root, args, **kwargs):
        if "apply" in args and not {"--check", "--numstat", "--cached"} & set(args):
            (tmp_path / NAME).unlink()
            (tmp_path / OTHER).write_text("καινο", encoding="utf-8")
            raise git.GitTimeoutError("git command timed out")
        return real(root=root, args=args, **kwargs)

    monkeypatch.setattr(git, "_run_git_checked", ended)
    with pytest.raises(git.GitTimeoutError):
        git.git_apply_patch(root=tmp_path, patch=_change(tmp_path, "git_apply_patch")["patch"])
    assert (tmp_path / NAME).read_text(encoding="utf-8") == OLD
    assert not (tmp_path / OTHER).exists()


def test_settling_refuses_an_identity_it_did_not_make(tmp_path):
    from alysis_code.interrupted_writes import settle

    for identity in ("", "*", "../0123456789abc", "0123456789ABCDEF"):
        with pytest.raises(ValueError, match="identity"):
            settle(root=tmp_path, operation=identity, tool="fs_delete", files=[])


def test_the_worker_gets_the_identity_from_its_request_file():
    from alysis_code.interrupted_writes import operation_of_packet

    assert operation_of_packet(f".alysis-file-request-{'ab' * 16}.json") == "ab" * 8
    assert operation_of_packet("input.json") is None


def _end_engine_half_way(worker, tool):
    """Make the change in another engine process, and end that engine and its worker."""
    root, tools, runner = worker
    if tool in {"fs_move", "fs_copy"}:
        (root / OTHER).write_text("το αντίγραφο", encoding="utf-8")
    change = _change(root, tool)
    before = _files(root)
    ready = root.parent / "ready"
    runner.step = _HALFWAY[tool]
    engine = os.fork()
    if engine == 0:
        try:
            tools.run_write(tool, change)
        finally:
            os._exit(1)
    deadline = time.monotonic() + 30
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready.exists()
    # While that engine works on the file, another one leaves its change alone.
    assert list(left_by_ended_engines(root)) == []
    started = psutil.Process(engine).children(recursive=True)
    for process in [psutil.Process(engine), *started]:
        process.kill()
    os.waitpid(engine, 0)
    psutil.wait_procs(started, timeout=10)
    runner.step = None
    return before


@pytest.mark.parametrize("next_step", ["read", "edit"])
@pytest.mark.parametrize("tool", list(_HALFWAY))
def test_the_next_engine_tidies_up_after_one_that_was_ended(worker, tool, next_step):
    root, tools, runner = worker
    before = _end_engine_half_way(worker, tool)
    assert _files(root) != before
    if next_step == "read":
        assert tools.run("fs_read", {"path": NAME})["content"].count("παλιό κείμενο") == 1
        assert _files(root) == before
    else:
        change = {"path": NAME, "content": NEW, "precondition": None}
        tools.finish_earlier_changes()
        change["precondition"] = _precondition(root, NAME)
        tools.run_write("fs_write_prepared", change)
        assert (root / NAME).read_text(encoding="utf-8") == NEW
        assert set(_files(root)) == set(before)
    assert not has_notes(root)


def test_a_new_session_tidies_up_before_its_first_step(worker):
    root, tools, _ = worker
    before = _end_engine_half_way(worker, "fs_write_prepared")
    tools.finish_earlier_changes_soon()
    deadline = time.monotonic() + 30
    while has_notes(root) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _files(root) == before


def test_a_file_someone_saved_after_the_engine_was_ended_is_kept(worker):
    root, tools, _ = worker
    _end_engine_half_way(worker, "fs_write_prepared")
    (root / NAME).write_text("γράφτηκε μετά", encoding="utf-8")
    result = tools.run("fs_read", {"path": NAME})
    assert "γράφτηκε μετά" in result["content"]
    [kept] = set(_files(root)) - {NAME}
    assert (root / kept).read_text(encoding="utf-8") == OLD
    assert NAME in result["earlier_change"]
    assert os.path.basename(kept) in result["earlier_change"]
    assert "earlier_change" not in tools.run("fs_read", {"path": NAME})
    assert not has_notes(root)


def test_work_saved_after_an_ended_patch_is_never_taken_back(worker):
    root, tools, _ = worker
    _end_engine_half_way(worker, "git_apply_patch")
    (root / NAME).write_text("νέο κείμενο\nδουλειά ωρών\n", encoding="utf-8")
    (root / OTHER).write_text("καινούριο\nδικές μου σημειώσεις\n", encoding="utf-8")
    result = tools.run("fs_read", {"path": NAME})
    assert "δουλειά ωρών" in result["content"]
    assert (root / OTHER).read_text(encoding="utf-8") == "καινούριο\nδικές μου σημειώσεις\n"
    [kept] = set(_files(root)) - {NAME, OTHER}
    assert _files(root)[kept] == (OLD.encode(), 0o640)
    assert os.path.basename(kept) in result["earlier_change"]
    assert not has_notes(root)


def test_a_patch_that_git_finished_stays_when_the_engine_ends_right_after(worker, monkeypatch):
    root, tools, _ = worker
    monkeypatch.setitem(_HALFWAY, "git_apply_patch", "import shutil\nat(shutil, 'rmtree')")
    _end_engine_half_way(worker, "git_apply_patch")
    (root / NAME).write_text("νέο κείμενο\nδουλειά ωρών\n", encoding="utf-8")
    result = tools.run("fs_read", {"path": NAME})
    assert "δουλειά ωρών" in result["content"] and "earlier_change" not in result
    assert set(_files(root)) == {NAME, OTHER}


def test_a_file_that_is_in_use_waits_and_is_put_back_by_a_later_engine(worker, monkeypatch):
    root, tools, runner = worker
    before = _end_engine_half_way(worker, "fs_write_prepared")
    runner.calls = 0
    # As on Windows while another program holds the file.
    runner.step = "def refuse(*_): raise PermissionError('in use')\nfs._publish_regular_file_no_replace = refuse"
    tools.finish_earlier_changes()
    [waiting] = _files(root)
    assert _files(root)[waiting] == before[NAME]
    result = tools.run("fs_read", {"path": waiting})
    assert os.path.basename(waiting) in result["earlier_change"]
    assert has_notes(root)
    runner.step = None
    later = contained.ContainedReadTools(ShellSandboxSettings(), root)
    later.write_runner = runner
    later.finish_earlier_changes()
    assert _files(root) == before and not has_notes(root)


def test_every_original_of_a_patch_is_kept_until_it_is_back(tmp_path, monkeypatch):
    """One file that can't be written must not cost the others, nor its own content."""
    from alysis_code.tools import fs, git

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    names = ["α.txt", "β.txt"]
    for name in names:
        (tmp_path / name).write_text(OLD, encoding="utf-8")
    patch = "".join(
        f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-{OLD}+νέο\n"
        for name in names
    )
    real, replace_bytes = git._run_git_checked, fs._atomic_replace_bytes

    def disk_full(*, root, args, **kwargs):
        if "apply" in args and not {"--check", "--numstat", "--cached"} & set(args):
            (tmp_path / names[0]).unlink()
            (tmp_path / names[1]).write_text("ν", encoding="utf-8")
            raise git.GitError("fatal: unable to write file: No space left on device")
        return real(root=root, args=args, **kwargs)

    def in_use(target, *args, **kwargs):
        if target.name == names[0]:
            raise PermissionError("in use")
        return replace_bytes(target, *args, **kwargs)

    monkeypatch.setattr(git, "_run_git_checked", disk_full)
    with monkeypatch.context() as only_now:
        only_now.setattr(fs, "_atomic_replace_bytes", in_use)
        with pytest.raises(git.GitError, match="could not be put back") as told:
            git.git_apply_patch(root=tmp_path, patch=patch, isolated_object_store=True)
    assert "No space left" in str(told.value) and names[0] in str(told.value)
    assert (tmp_path / names[1]).read_text(encoding="utf-8") == OLD
    [work] = tmp_path.glob(f"{fs.PATCH_WORK_PREFIX}*")
    assert (work / "originals" / "0").read_text(encoding="utf-8") == OLD
    # Without the obstacle a failed patch leaves everything as it was.
    (tmp_path / names[0]).write_text(OLD, encoding="utf-8")
    with pytest.raises(git.GitError, match="No space left"):
        git.git_apply_patch(root=tmp_path, patch=patch, isolated_object_store=True)
    assert [(tmp_path / name).read_text(encoding="utf-8") for name in names] == [OLD, OLD]
    assert list(tmp_path.glob(f"{fs.PATCH_WORK_PREFIX}*")) == [work]


@pytest.mark.parametrize("since", ["νέο\n", "δικό μου\n", None])
def test_a_file_that_is_back_is_left_alone_while_another_one_waits(tmp_path, monkeypatch, since):
    from alysis_code import interrupted_writes
    from alysis_code.tools import fs

    names = ["α.txt", "β.txt"]
    for name in names:
        (tmp_path / name).write_text(OLD, encoding="utf-8")
    operation = "0123456789abcdef"
    work = tmp_path / f"{fs.PATCH_WORK_PREFIX}{operation}-x"
    work.mkdir()
    files = [fs.capture_file_precondition(root=tmp_path, path=name) for name in names]
    interrupted_writes.keep_originals(tmp_path, work, files, dict.fromkeys(names, "νέο\n".encode()))
    for name in names:
        (tmp_path / name).write_text("νέο\n", encoding="utf-8")
    replace_bytes = fs._atomic_replace_bytes

    def in_use(target, *args, **kwargs):
        if target.name == names[1]:
            raise PermissionError("in use")
        return replace_bytes(target, *args, **kwargs)

    def settle():
        return interrupted_writes.settle(
            root=tmp_path,
            operation=operation,
            tool="git_apply_patch",
            files=[
                asdict(TouchedFile(file.path, file.content_sha256, file.mode, None, False))
                for file in files
            ],
        )

    with monkeypatch.context() as only_now:
        only_now.setattr(fs, "_atomic_replace_bytes", in_use)
        assert len(settle()["waiting"]) == 1
        first = tmp_path / names[0]
        assert first.read_text(encoding="utf-8") == OLD
        # Then somebody goes on working with the file, also with the very same change.
        first.unlink() if since is None else first.write_text(since, encoding="utf-8")
        assert len(settle()["waiting"]) == 1
    assert settle() == {"kept": [], "waiting": [], "altered": []}
    assert (first.read_text(encoding="utf-8") if first.exists() else None) == since
    assert (tmp_path / names[1]).read_text(encoding="utf-8") == OLD
    assert not work.exists() and not list(tmp_path.glob("*.displaced"))


def test_a_full_disk_costs_no_file_of_a_patch_that_is_taken_back(tmp_path, monkeypatch):
    from alysis_code.tools import git

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    names = ["α.txt", "β.txt"]
    for name in names:
        (tmp_path / name).write_text(OLD, encoding="utf-8")
    patch = "".join(f"--- a/{n}\n+++ b/{n}\n@@ -1 +1 @@\n-{OLD}+νέο\n" for n in names)
    real, write_text = git._run_git_checked, Path.write_text
    full = []

    def disk_full(*, root, args, **kwargs):
        if "apply" in args and not {"--check", "--numstat", "--cached"} & set(args):
            for name in names:
                (tmp_path / name).unlink()
            full.append(True)
            raise git.GitError("fatal: unable to write file: No space left on device")
        return real(root=root, args=args, **kwargs)

    def no_room(path, *args, **kwargs):
        if full:
            raise OSError(28, "No space left on device")
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(git, "_run_git_checked", disk_full)
    monkeypatch.setattr(Path, "write_text", no_room)
    with pytest.raises(git.GitError, match="No space left"):
        git.git_apply_patch(root=tmp_path, patch=patch, isolated_object_store=True)
    assert [(tmp_path / name).read_text(encoding="utf-8") for name in names] == [OLD, OLD]


def test_a_patch_of_many_files_starts_no_program_for_each(tmp_path, monkeypatch):
    from alysis_code.tools import git

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitattributes").write_text("*.crlf text eol=crlf\n", encoding="utf-8")
    old = [OLD, "", "χωρίς τέλος", "\n\n"]
    names = [f"αρχείο {n}{end}" for n in range(12) for end in (".txt", ".crlf")]
    for n, name in enumerate(names):
        (tmp_path / name).write_bytes(old[n % 4].encode())
    patch = "".join(
        f"--- /dev/null\n+++ b/νέο {name}\n@@ -0,0 +1 @@\n+γραμμή {name}\n" for name in names
    )
    started, seen = [], {}
    run, after = git._run_git, git._contents_after_patch
    monkeypatch.setattr(git, "_run_git", lambda *a, **k: started.append(a[1]) or run(*a, **k))
    monkeypatch.setattr(
        git, "_contents_after_patch", lambda *a: seen.update(after(*a) or {}) or seen
    )
    git.git_apply_patch(root=tmp_path, patch=patch, isolated_object_store=True)
    assert len(started) < 12
    assert seen == {f"νέο {name}": (tmp_path / f"νέο {name}").read_bytes() for name in names}


def test_what_git_writes_is_known_with_the_line_endings_of_the_folder(tmp_path):
    from alysis_code.tools import git

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitattributes").write_text("*.txt text eol=crlf\n", encoding="utf-8")
    (tmp_path / "α β.txt").write_bytes(OLD.encode())
    seen = {}
    real = git._contents_after_patch

    def note(*args):
        seen.update(real(*args))
        return seen

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(git, "_contents_after_patch", note)
        git.git_apply_patch(
            root=tmp_path,
            patch=f"--- a/α β.txt\n+++ b/α β.txt\n@@ -1 +1,2 @@\n {OLD}+γραμμή\n",
            isolated_object_store=True,
        )
    assert seen == {"α β.txt": (tmp_path / "α β.txt").read_bytes()}
    assert seen["α β.txt"].endswith("γραμμή\r\n".encode())


def test_the_request_file_of_a_new_folder_does_not_stay(worker, monkeypatch):
    root, tools, _ = worker
    monkeypatch.setitem(_HALFWAY, "fs_mkdir", 'at(fs, "mkdir_host_path")')
    change = {"path": "νέος φάκελος"}
    monkeypatch.setitem(globals(), "_change", lambda _root, _tool: change)
    _end_engine_half_way(worker, "fs_mkdir")
    assert len(_files(root)) == 2
    tools.finish_earlier_changes()
    assert set(_files(root)) == {NAME} and not has_notes(root)


def test_leftovers_that_cannot_be_tidied_up_wait_for_a_later_engine(worker, monkeypatch):
    root, tools, runner = worker
    before = _end_engine_half_way(worker, "fs_write_prepared")

    def refuse(*_args, **_kwargs):
        raise ConfigError("Δεν επιτρέπεται")

    with monkeypatch.context() as patch:
        patch.setattr(tools, "_settle_files", refuse)
        tools.finish_earlier_changes()
    assert has_notes(root)
    # Tried once per engine, so a step never waits for the same failure again.
    tools.finish_earlier_changes(again=True)
    assert has_notes(root)
    later = contained.ContainedReadTools(ShellSandboxSettings(), root)
    later.write_runner = runner
    later.finish_earlier_changes()
    assert _files(root) == before
    assert not has_notes(root)


def test_a_change_that_ends_by_itself_leaves_no_note(worker):
    root, tools, _ = worker
    tools.run_write("fs_write_prepared", _change(root, "fs_write_prepared"))
    assert not has_notes(root)


def test_a_change_is_made_when_no_note_can_be_written(worker, monkeypatch):
    root, tools, _ = worker

    def full(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(contained, "note_change", full)
    tools.run_write("fs_write_prepared", _change(root, "fs_write_prepared"))
    assert (root / NAME).read_text(encoding="utf-8") == NEW


def test_a_broken_note_or_one_of_another_folder_is_dropped(worker):
    root, tools, _ = worker
    folder = notes_folder(root)
    folder.mkdir(parents=True)
    (folder / "a.json").write_text("{", encoding="utf-8")
    (folder / "b.json").write_text(
        json.dumps({"root": "/elsewhere", "operation": "0" * 16, "tool": "fs_delete", "files": []})
    )
    assert list(left_by_ended_engines(root)) == []
    assert not has_notes(root)
