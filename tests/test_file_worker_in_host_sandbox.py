"""File steps where the host's own sandbox already holds the whole Engine.

The box around each owl's engine on a Cloud server refuses mount, so Bubblewrap can't start a
second sandbox in it. The stand-in below fails the same way.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import asdict

import pytest

from alysis_code import sandbox_runner
from alysis_code.config import ConfigError
from alysis_code.contained_read_tools import ContainedReadTools
from alysis_code.file_worker_confinement import confined_worker_environment
from alysis_code.sandbox_settings import HOST_SANDBOX_ENV, ShellSandboxSettings
from alysis_code.tools.fs import capture_file_precondition

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Bubblewrap is Linux-only")

REASON = "bwrap: Failed to make / slave: Operation not permitted"
NAMES = ["notes.txt", "ταξίδι στην Ύδρα.txt", "旅行/想法.md", 'it\'s a "note" $(x).txt']


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    workspace, private, programs = (root / name for name in ("owl", "private", "bin"))
    for path in (workspace, private, programs):
        path.mkdir()
    bwrap = programs / "bwrap"
    bwrap.write_text(f"#!/bin/sh\necho '{REASON}' >&2\nexit 1\n")
    bwrap.chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.defpath}")
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(private / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(private / "data"))
    monkeypatch.setenv("ALYSIS_MEMORY_HOME", str(private / "memory"))
    monkeypatch.setenv("ALYSIS_API_KEY", "account-key")
    monkeypatch.setenv(HOST_SANDBOX_ENV, "1")
    return workspace


def tools(workspace):
    return ContainedReadTools.for_settings(ShellSandboxSettings(), workspace)


def before(workspace, *paths):
    return [asdict(capture_file_precondition(root=workspace, path=path)) for path in paths]


def write(workspace, path, content="one\n"):
    (precondition,) = before(workspace, path)
    args = {"path": path, "content": content, "precondition": precondition}
    return tools(workspace).run_write("fs_write_prepared", args)


@pytest.mark.parametrize("name", NAMES)
def test_every_kind_of_file_step_works(workspace, name):
    subprocess.run(["git", "init", "-q", str(workspace)], check=True, capture_output=True)
    assert write(workspace, name)["created"] is True
    contained = tools(workspace)
    assert name in [entry["path"] for entry in contained.run("fs_list", {})["entries"]]
    assert contained.run("fs_read", {"path": name})["content"] == "one\n"
    assert contained.run("search_rg", {"pattern": "one"})["matches"][0]["path"] == name
    contained.run_write("fs_mkdir", {"path": "φάκελος"})
    contained.run_write("fs_copy", {"source_path": name, "destination_path": "φάκελος/copy"})
    contained.run_write("fs_move", {"source_path": "φάκελος/copy", "destination_path": "moved"})
    patch = "--- a/moved\n+++ b/moved\n@@ -1 +1 @@\n-one\n+two\n"
    changed = {"patch": patch, "preconditions": before(workspace, "moved")}
    assert contained.run_write("git_apply_patch", changed) == {"applied": True}
    assert (workspace / "moved").read_text() == "two\n"
    contained.run_write("fs_delete", {"path": name})
    assert not (workspace / name).exists()
    assert not list(workspace.glob(".alysis-file-request-*"))


def test_without_the_hosts_word_a_step_fails_and_says_why(workspace, monkeypatch):
    monkeypatch.delenv(HOST_SANDBOX_ENV)
    for step in (
        lambda: write(workspace, "notes.txt"),
        lambda: tools(workspace).run("fs_list", {}),
    ):
        with pytest.raises(ConfigError, match="no host fallback was used") as failure:
            step()
        assert REASON in str(failure.value)
    assert not (workspace / "notes.txt").exists()


def test_the_hosts_word_is_read_when_the_tools_are_made(workspace, monkeypatch):
    monkeypatch.delenv(HOST_SANDBOX_ENV)
    contained = tools(workspace)
    monkeypatch.setenv(HOST_SANDBOX_ENV, "1")
    with pytest.raises(ConfigError, match="no host fallback was used"):
        contained.run("fs_list", {})


@pytest.mark.parametrize("place", [".git", ".alysis"])
def test_what_bubblewrap_mounts_read_only_stays_unchanged(workspace, place):
    subprocess.run(["git", "init", "-q", str(workspace)], check=True, capture_output=True)
    (workspace / place).mkdir(exist_ok=True)
    kept, plain = workspace / place / "kept", workspace / "plain"
    kept.write_text("one\n")
    plain.write_text("one\n")
    (workspace / "alias").symlink_to(workspace / place, target_is_directory=True)
    contained = tools(workspace)
    patch = f"--- a/{place}/kept\n+++ b/{place}/kept\n@@ -1 +1 @@\n-one\n+two\n"
    steps = [
        ("fs_mkdir", {"path": f"{place}/made"}),
        ("fs_mkdir", {"path": "alias/made"}),
        ("fs_mkdir", {"path": f"plain/../{place}/made"}),
        ("fs_delete", {"path": f"{place}/kept"}),
        ("fs_copy", {"source_path": "plain", "destination_path": f"{place}/plain"}),
        ("fs_move", {"source_path": "plain", "destination_path": f"{place}/plain"}),
        ("fs_move", {"source_path": f"{place}/kept", "destination_path": "taken"}),
        ("git_apply_patch", {"patch": patch}),
    ]
    for name, arguments in steps:
        with pytest.raises(ConfigError, match="can't be changed here"):
            contained.run_write(name, arguments)
    with pytest.raises(ConfigError, match="can't be changed here"):
        write(workspace, f"{place}/kept", "two\n")
    # Nor by a patch that names a second file only to Git.
    hidden = f"--- /dev/null\n+++ b/{place}/made\n@@ -0,0 +1 @@\n+x\n"
    change = "diff --git a/plain b/plain\n--- a/plain\n+++ b/plain\n@@ -1 +1 @@\n-one\n+two\n"
    with pytest.raises(ConfigError):
        contained.run_write("git_apply_patch", {"patch": change + hidden})
    assert kept.read_text() == plain.read_text() == "one\n"
    assert not (workspace / place / "made").exists()
    # Reading from such a place is no change to it.
    contained.run_write("fs_copy", {"source_path": f"{place}/kept", "destination_path": "copy"})
    assert (workspace / "copy").read_text() == "one\n"


def test_nothing_outside_the_owls_folder_is_reached(workspace):
    secret = workspace.parent / "private" / "key.txt"
    secret.write_text("account-key")
    (workspace / "alias").symlink_to(secret)
    contained = tools(workspace)
    for path in ("../private/key.txt", str(secret), "alias"):
        with pytest.raises(ConfigError) as refusal:
            contained.run("fs_read", {"path": path})
        assert "account-key" not in str(refusal.value)
        with pytest.raises(ConfigError):
            contained.run_write("fs_delete", {"path": path})
    assert secret.read_text() == "account-key"


@pytest.mark.parametrize("name", ["κρυφό.py", "鍵.py"])
def test_no_reader_follows_a_link_out_of_the_owls_folder(workspace, name):
    secret = workspace.parent / "private" / name
    secret.write_text("def account_key():\n    return 'account-key'\n")
    (workspace / "plain.py").write_text("def visible():\n    return 1\n")
    (workspace / name).symlink_to(secret)
    (workspace / "folder").symlink_to(secret.parent, target_is_directory=True)
    contained = tools(workspace)
    for reader, arguments in [
        ("symbol_search", {"query": "account_key", "include_snippet": True}),
        ("search_rg", {"pattern": "account"}),
        ("repo_map", {}),
        ("test_discover", {}),
    ]:
        answer = json.dumps(contained.run(reader, arguments), ensure_ascii=False)
        assert "account-key" not in answer and "def account_key" not in answer
    found = contained.run("symbol_search", {"query": "visible", "include_snippet": True})
    assert [match["path"] for match in found["matches"]] == ["plain.py"]


# Each makes the folder a repository of the owl's own making, which leads Git elsewhere.
def _another_repository(folder, outside):
    (folder / ".git").write_text(f"gitdir: {outside / '.git'}\n")


def _another_folder(folder, outside):
    made = folder / "made"
    for name in ("objects", "refs"):
        (made / name).mkdir(parents=True)
    (made / "HEAD").write_text("ref: refs/heads/none\n")
    (made / "config").write_text(
        f"[core]\nrepositoryformatversion = 0\nbare = false\nworktree = {folder.parent}\n"
    )
    (folder / ".git").write_text("gitdir: made\n")


def _another_repositorys_history(folder, outside):
    subprocess.run(["git", "init", "-q", str(folder)], check=True, capture_output=True)
    alternates = folder / ".git" / "objects" / "info" / "alternates"
    alternates.write_text(f"{outside / '.git' / 'objects'}\n")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=outside, check=True, capture_output=True, text=True
    ).stdout
    (folder / ".git" / "HEAD").write_text(head)


@pytest.mark.parametrize(
    "point", [_another_repository, _another_folder, _another_repositorys_history]
)
def test_a_folder_can_not_point_git_at_other_files(workspace, point):
    outside = workspace.parent / "private" / "άλλος"
    outside.mkdir()
    for place in (outside, workspace.parent):
        (place / "secret-name").write_text("account-key\n")
    identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
    for step in (["init", "-q"], ["add", "."], [*identity, "commit", "-qm", "account-key"]):
        subprocess.run(["git", *step], cwd=outside, check=True, capture_output=True)
    (workspace / "note").write_text("one\n")
    point(workspace, outside)
    contained = tools(workspace)
    for reader, arguments in [
        ("git_history", {"mode": "log"}),
        ("git_history", {"mode": "show", "ref": "HEAD"}),
        ("git_diff", {"staged": True}),
        ("git_diff", {}),
        ("git_status", {}),
        ("git_shell_inspect", {"argv": ["git", "log"]}),
        ("fs_list", {}),
        ("search_rg", {"pattern": "account"}),
        ("repo_map", {}),
        ("test_discover", {}),
    ]:
        try:
            answer = json.dumps(contained.run(reader, arguments), ensure_ascii=False)
        except ConfigError as refusal:
            answer = str(refusal)
        assert "account-key" not in answer and "secret-name" not in answer, reader
    patch = "--- a/note\n+++ b/note\n@@ -1 +1 @@\n-one\n+two\n"
    changed = {"patch": patch, "preconditions": before(workspace, "note")}
    assert contained.run_write("git_apply_patch", changed) == {"applied": True}
    assert (workspace / "note").read_text() == "two\n"


def test_a_folder_names_no_program_to_run(workspace, monkeypatch):
    ran, program = workspace.parent / "ran", workspace.parent / "program"
    program.write_text(f"#!/bin/sh\necho ran >> '{ran}'\ncat\n")
    program.chmod(0o755)
    (workspace / "note").write_text("one\n")
    (workspace / ".gitattributes").write_text("* filter=x\n")
    subprocess.run(["git", "init", "-q", str(workspace)], check=True, capture_output=True)
    for setting in ("clean", "smudge", "process"):
        step = ["git", "config", f"filter.x.{setting}", str(program)]
        subprocess.run(step, cwd=workspace, check=True)
    # Nor by a path that leads into it, such as an empty entry: the folder the worker runs in.
    for name in ("git", "rg"):
        (workspace / name).write_text(program.read_text())
        (workspace / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{workspace.parent / 'bin'}:{workspace}::{os.defpath}")
    contained = tools(workspace)
    patch = "--- a/note\n+++ b/note\n@@ -1 +1 @@\n-one\n+two\n"
    changed = {"patch": patch, "preconditions": before(workspace, "note")}
    assert contained.run_write("git_apply_patch", changed) == {"applied": True}
    assert (workspace / "note").read_text() == "two\n"
    assert contained.run("search_rg", {"pattern": "two"})["matches"][0]["path"] == "note"
    contained.run("fs_list", {})
    assert not ran.exists()


@pytest.mark.skipif(not os.geteuid(), reason="Root may open every file")
@pytest.mark.parametrize("name", [".ignore", ".rgignore", ".gitignore"])
def test_a_failed_search_repeats_nothing_of_another_file(workspace, name):
    secret = workspace.parent / "private" / "key.txt"
    secret.write_text("account-key[\n")
    (workspace / name).symlink_to(secret)
    (workspace / "closed").touch(mode=0)
    with pytest.raises(ConfigError) as refusal:
        tools(workspace).run("search_rg", {"pattern": "one"})
    assert "account-key" not in str(refusal.value)


@pytest.mark.parametrize("name", [".ignore", ".rgignore", ".gitignore"])
def test_no_line_of_another_file_shapes_a_search(workspace, name):
    secret = workspace.parent / "private" / "key.txt"
    secret.write_text("account-key\n")
    (workspace / name).symlink_to(secret)
    for path in ("account-key", "σημείωση"):
        write(workspace, path)
    found = tools(workspace).run("search_rg", {"pattern": "one"})["matches"]
    assert {match["path"] for match in found} == {"account-key", "σημείωση"}


def test_no_pattern_lists_a_folder_outside(workspace):
    """A pattern that leaves the folder and comes back names only what is in it, so a match would
    say that another folder's name begins with a guess."""
    (workspace.parent / "private" / "client-ζέβρα").mkdir()
    write(workspace, "note")
    back = f"client-ζ*/../../{workspace.name}/note"
    listed = tools(workspace).run("fs_list", {"globs": [f"../private/{back}"]})
    assert listed["entries"] == []


def test_the_walk_to_a_file_leads_nowhere_else(workspace):
    """The worker itself refuses it, also where the step that asks for the file checks nothing."""
    inside, outside = workspace / "σημείωση", workspace.parent / "client-ζέβρα"
    for path in (inside, outside):
        path.write_text("text\n")
    asked = """
import json, sys
from pathlib import Path
from alysis_code.file_worker_confinement import confine_file_worker
from alysis_code.host_file_handles import host_file_action, open_host_file_read
from alysis_code.host_file_policy import HostFilePolicy
confine_file_worker()
with host_file_action(HostFilePolicy((), ())):
    for path in json.loads(sys.argv[1]):
        try:
            with open_host_file_read(Path(path)) as stream:
                print(len(stream.read()))
        except PermissionError as refused:
            print(refused.strerror)
"""
    held = {**os.environ, **confined_worker_environment(["--bind", str(workspace), "/w"])}
    paths = json.dumps([str(inside), str(outside), f"{workspace}/../{outside.name}"])
    ran = subprocess.run(
        [sys.executable, "-c", asked, paths], env=held, capture_output=True, text=True
    )
    assert ran.stdout.splitlines() == ["5", *["Outside the folders of this step"] * 2], ran.stderr


def test_where_bubblewrap_starts_it_holds_the_worker(workspace):
    """The host's word alone never takes away a sandbox that the machine can give."""
    answer = '{"ok":true,"result":{"held_by":"bubblewrap"}}'
    (workspace.parent / "bin" / "bwrap").write_text(f"#!/bin/sh\necho '{answer}'\n")
    assert tools(workspace).run("fs_list", {}) == {"held_by": "bubblewrap"}


def test_what_the_worker_started_ends_with_it(workspace):
    """A step out of time leaves no Git behind that still changes files."""
    child = "import time; time.sleep(3); open('late', 'w').close()"
    worker = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
    runner = sandbox_runner.build_shell_runner_from_settings(ShellSandboxSettings(), workspace)
    with pytest.raises(subprocess.TimeoutExpired):
        runner.run_in_host_sandbox(
            root=workspace, argv=[sys.executable, "-c", worker], changes=(), timeout_s=1
        )
    time.sleep(3)
    assert not (workspace / "late").exists()


def test_the_worker_gets_a_clean_environment_and_no_input(workspace, monkeypatch):
    calls = []

    def launched(args, **options):
        calls.append((args, options))
        return subprocess.CompletedProcess(args, 0, '{"ok":true,"result":{}}', "")

    monkeypatch.setattr(sandbox_runner, "run_in_tracked_process_group", launched)
    tools(workspace).run("fs_list", {})
    ((args, options),) = calls
    assert args[0] == sys.executable and options["cwd"] == str(workspace)
    assert options["stdin"] is subprocess.DEVNULL
    assert "account-key" not in json.dumps(options["env"])
    own = {name for name in options["env"] if name.startswith("ALYSIS_")}
    assert own == {"ALYSIS_FILE_WORKER_PATHS"}


def test_a_folder_that_holds_private_state_is_refused(workspace):
    with pytest.raises(ConfigError, match="private host state"):
        tools(workspace.parent).run("fs_list", {})


def test_a_written_command_still_needs_a_sandbox_of_its_own(workspace):
    runner = sandbox_runner.build_shell_runner_from_settings(ShellSandboxSettings(), workspace)
    done = runner.run(root=workspace, cwd=workspace, cmd="echo ran > ran.txt", timeout_s=10)
    assert done.returncode != 0 and REASON in done.stderr
    assert not (workspace / "ran.txt").exists()
