"""Host Git runs no hook that a project or another user of the computer supplies."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import alysis_code
from alysis_code.git_safe import build_git_cmd, build_git_process_env, resolve_disabled_hooks_dir

posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows has no /dev/null path")
NOBODY = 65534
IDENTITY = ["-c", "user.name=Alysis Test", "-c", "user.email=test@example.invalid"]
HOOK = "#!/bin/sh\necho ran > '{marker}'\nexit 1\n"


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        build_git_cmd(repo, [*IDENTITY, *args], env=env or {}),
        env=build_git_process_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _plant_hooks(directory: Path, marker: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("pre-commit", "post-checkout"):
        hook = directory / name
        hook.write_text(HOOK.format(marker=marker))
        hook.chmod(0o755)


def _old_shared_hooks_dir(temp_root: Path, repo: Path) -> Path:
    """Where earlier versions pointed Git, the same name for every user."""
    digest = hashlib.sha256(os.fspath(repo.resolve()).encode("utf-8")).hexdigest()[:16]
    return temp_root / "alysis-agent" / "hooks-disabled" / digest


@pytest.fixture
def temp_root(monkeypatch, tmp_path):
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(root))
    monkeypatch.setenv("TMPDIR", os.fspath(root))
    return root


@pytest.fixture
def repo(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", os.fspath(project)], check=True)
    return project


@posix_only
def test_git_looks_for_hooks_where_none_can_exist(temp_root, repo):
    hooks = resolve_disabled_hooks_dir(repo, {})

    assert hooks == Path(os.devnull)
    assert f"core.hooksPath={os.devnull}" in build_git_cmd(repo, ["status"], env={})
    with pytest.raises(OSError):
        (hooks / "pre-commit").write_text("#!/bin/sh\n")
    assert list(temp_root.iterdir()) == []


@posix_only
def test_the_projects_own_hooks_do_not_run(temp_root, repo, tmp_path):
    marker = tmp_path / "hook-ran"
    _plant_hooks(repo / ".git" / "hooks", marker)

    assert _git(repo, "commit", "--allow-empty", "-q", "-m", "first").returncode == 0
    assert _git(repo, "checkout", "-q", "-b", "other").returncode == 0
    assert not marker.exists()


@posix_only
@pytest.mark.parametrize("planted_as", ["folder", "symlink to a folder"])
def test_hooks_put_where_earlier_versions_looked_do_not_run(temp_root, repo, tmp_path, planted_as):
    marker = tmp_path / "hook-ran"
    shared = _old_shared_hooks_dir(temp_root, repo)
    if planted_as == "folder":
        _plant_hooks(shared, marker)
    else:
        _plant_hooks(tmp_path / "elsewhere", marker)
        shared.parent.mkdir(parents=True)
        shared.symlink_to(tmp_path / "elsewhere", target_is_directory=True)

    commit = _git(repo, "commit", "--allow-empty", "-q", "-m", "first")
    checkout = _git(repo, "checkout", "-q", "-b", "other")

    assert commit.returncode == 0, commit.stderr
    assert checkout.returncode == 0, checkout.stderr
    assert not marker.exists()


@posix_only
def test_hooks_run_again_when_turned_on(temp_root, repo, tmp_path):
    marker = tmp_path / "hook-ran"
    _plant_hooks(repo / ".git" / "hooks", marker)

    commit = _git(
        repo, "commit", "--allow-empty", "-q", "-m", "first", env={"ALYSIS_GIT_HOOKS": "1"}
    )

    assert commit.returncode != 0
    assert marker.exists()


def test_a_named_hooks_folder_is_still_used(repo, tmp_path):
    chosen = tmp_path / "chosen-hooks"

    assert resolve_disabled_hooks_dir(repo, {"ALYSIS_GIT_HOOKS_PATH": os.fspath(chosen)}) == chosen
    assert chosen.is_dir()


@pytest.mark.skipif(os.name != "nt", reason="the folder is used only on Windows")
def test_windows_uses_a_folder_in_alysis_data_without_creating_it(monkeypatch, repo, tmp_path):
    # The sandboxed file worker cannot write to the profile, and Git finds no
    # hook in a missing folder that no other user can create.
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(tmp_path / "data"))

    hooks = resolve_disabled_hooks_dir(repo, {})

    assert hooks == tmp_path / "data" / "git-hooks-disabled"
    assert not (tmp_path / "data").exists()


# Git that the engine runs through its own helpers, not only build_git_cmd's callers.

INDEX_HOOK = "#!/bin/sh\necho ran >> '{marker}'\n"


@pytest.fixture
def machine_free_git(monkeypatch, tmp_path):
    """Git configuration of this test only: no signing or hooks from the machine."""
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Alysis Test\n\temail = test@example.invalid\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.fspath(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("ALYSIS_GIT_HOOKS", "ALYSIS_GIT_HOOKS_PATH", "GIT_OPTIONAL_LOCKS"):
        monkeypatch.delenv(name, raising=False)
    return config


@pytest.fixture
def committed(machine_free_git, repo):
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    for args in (["add", "a.txt"], ["commit", "-q", "-m", "first"]):
        subprocess.run(["git", "-C", os.fspath(repo), *args], check=True)
    return repo


def _plant_index_hook(folder: Path, marker: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    hook = folder / "post-index-change"
    hook.write_text(INDEX_HOOK.format(marker=marker))
    hook.chmod(0o755)


def _hooks_folder(repo: Path, planted_in: str) -> Path:
    if planted_in == "the project's core.hooksPath":
        subprocess.run(
            ["git", "-C", os.fspath(repo), "config", "core.hooksPath", ".husky"], check=True
        )
        return repo / ".husky"
    return repo / ".git" / "hooks"


PATCH = """diff --git a/a.txt b/a.txt
--- a/a.txt
+++ b/a.txt
@@ -1 +1 @@
-one
+two
"""

where_planted = pytest.mark.parametrize(
    "planted_in", [".git/hooks", "the project's core.hooksPath"]
)


@posix_only
@where_planted
def test_git_apply_patch_on_the_host_runs_no_hook(committed, tmp_path, planted_in):
    from alysis_code.tools.git import git_apply_patch

    marker = tmp_path / "hook-ran"
    _plant_index_hook(_hooks_folder(committed, planted_in), marker)

    assert git_apply_patch(root=committed, patch=PATCH) == {"applied": True}
    assert (committed / "a.txt").read_text(encoding="utf-8") == "two\n"
    assert not marker.exists()


@posix_only
@where_planted
def test_git_apply_patch_runs_hooks_when_turned_on(committed, tmp_path, monkeypatch, planted_in):
    from alysis_code.tools.git import git_apply_patch

    marker = tmp_path / "hook-ran"
    _plant_index_hook(_hooks_folder(committed, planted_in), marker)
    monkeypatch.setenv("ALYSIS_GIT_HOOKS", "1")

    assert git_apply_patch(root=committed, patch=PATCH) == {"applied": True}
    assert (committed / "a.txt").read_text(encoding="utf-8") == "two\n"
    assert marker.exists()


def _session_dirty(root: Path) -> object:
    from alysis_code.agent.session import _git_is_dirty

    return _git_is_dirty(root)


def _startup_dirty(root: Path) -> object:
    from alysis_code.cli_impl.commands.startup import _is_git_dirty

    return _is_git_dirty(root)


def _task_scope_diff(root: Path) -> object:
    from alysis_code.task_scope import inspect_workspace_git_diff

    return inspect_workspace_git_diff(root).available


def _repo_map_changes(root: Path) -> object:
    from alysis_code.tools.repo_map import _git_changed_paths

    return _git_changed_paths(root)


def _test_discovery_changes(root: Path) -> object:
    from alysis_code.tools.test_discovery import _git_changed_paths

    return _git_changed_paths(root)


# Each one runs git status or git diff, which rewrite an index whose file
# information is out of date, and Git runs post-index-change when they do.
status_and_diff_checks = pytest.mark.parametrize(
    "check",
    [_session_dirty, _startup_dirty, _task_scope_diff, _repo_map_changes, _test_discovery_changes],
    ids=["session", "startup", "task_scope", "repo_map", "test_discovery"],
)


def _stale_index(repo: Path) -> None:
    # Same content, other file times: the next status or diff rewrites the index.
    os.utime(repo / "a.txt", (1_000_000_000, 1_000_000_000))


@posix_only
@status_and_diff_checks
def test_status_and_diff_checks_run_no_hook(committed, tmp_path, check):
    marker = tmp_path / "hook-ran"
    _plant_index_hook(committed / ".git" / "hooks", marker)
    _stale_index(committed)

    check(committed)

    assert not marker.exists()


@posix_only
@status_and_diff_checks
def test_status_and_diff_checks_run_hooks_when_turned_on(committed, tmp_path, monkeypatch, check):
    marker = tmp_path / "hook-ran"
    _plant_index_hook(committed / ".git" / "hooks", marker)
    _stale_index(committed)
    monkeypatch.setenv("ALYSIS_GIT_HOOKS", "1")

    check(committed)

    assert marker.exists()


@posix_only
@pytest.mark.parametrize("turned_on", [False, True], ids=["default", "ALYSIS_GIT_HOOKS=1"])
def test_checkpoints_run_the_projects_hooks_only_when_turned_on(
    machine_free_git, tmp_path, monkeypatch, turned_on
):
    """A relative core.hooksPath of the user's own finds hooks in the project."""
    from alysis_code.ide.change_ledger import ChangeLedger

    with machine_free_git.open("a", encoding="utf-8") as config:
        config.write("[core]\n\thooksPath = .githooks\n")
    workspace = tmp_path / "workspace"
    (workspace / ".githooks").mkdir(parents=True)
    (workspace / "a.txt").write_text("one\n", encoding="utf-8")
    marker = tmp_path / "hook-ran"
    _plant_index_hook(workspace / ".githooks", marker)
    if turned_on:
        monkeypatch.setenv("ALYSIS_GIT_HOOKS", "1")

    ledger = ChangeLedger(workspace, storage_root=tmp_path / "storage")
    ledger.ensure_baseline("session")
    (workspace / "a.txt").write_text("two\n", encoding="utf-8")
    ledger.capture("session", turn_id="turn-1", paths=["a.txt"])

    assert marker.exists() is turned_on


@posix_only
def test_checkpoint_file_list_starts_no_fsmonitor_program(committed, tmp_path):
    """git ls-files reads the index, which starts the repository's core.fsmonitor."""
    import time

    from alysis_code.agent.anytime_checkpoint import AnytimeCheckpointManager
    from alysis_code.config import AnytimeCheckpointConfig
    from alysis_code.session_artifacts import SessionArtifactLayout

    marker = tmp_path / "fsmonitor-ran"
    monitor = tmp_path / "monitor"
    monitor.write_text(INDEX_HOOK.format(marker=marker))
    monitor.chmod(0o755)
    subprocess.run(
        ["git", "-C", os.fspath(committed), "config", "core.fsmonitor", os.fspath(monitor)],
        check=True,
    )
    manager = AnytimeCheckpointManager(
        root=committed,
        layout=SessionArtifactLayout(tmp_path / "artifacts"),
        config=AnytimeCheckpointConfig(),
    )

    files, _ = manager._snapshot(time.monotonic() + 2, ["a.txt"])

    assert files["a.txt"] == b"one\n"
    assert not marker.exists()


# Real users: these run only as root, which can act as another user.

as_root = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="needs root on Linux to act as another user",
)

_AS_NOBODY = """
import subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from alysis_code.git_safe import build_git_cmd, build_git_process_env
result = subprocess.run(
    build_git_cmd(Path(sys.argv[2]), sys.argv[3:], env={}),
    env=build_git_process_env(), capture_output=True, text=True,
)
sys.stderr.write(result.stderr)
sys.exit(result.returncode)
"""


@pytest.fixture
def shared_tmp(monkeypatch):
    # Under /tmp, not pytest's root-only folder, so another user can reach it.
    shared = Path(tempfile.mkdtemp(prefix="alysis-hooks-test-", dir="/tmp"))
    shared.chmod(0o1777)
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(shared))
    monkeypatch.setenv("TMPDIR", os.fspath(shared))
    yield shared
    shutil.rmtree(shared)


def _as_nobody(shared: Path, repo: Path, *args: str) -> subprocess.CompletedProcess:
    source = Path(alysis_code.__file__).resolve().parent.parent
    return subprocess.run(
        [sys.executable, "-c", _AS_NOBODY, os.fspath(source), os.fspath(repo), *IDENTITY, *args],
        capture_output=True,
        text=True,
        user=NOBODY,
        group=NOBODY,
        extra_groups=[],
        env={"TMPDIR": os.fspath(shared), "HOME": os.fspath(shared), "PATH": os.defpath},
        cwd="/",
        timeout=60,
        check=False,
    )


def _nobody_can_run_the_engine(shared: Path) -> bool:
    source = Path(alysis_code.__file__).resolve().parent.parent
    probe = f"import sys; sys.path.insert(0, {os.fspath(source)!r}); import alysis_code.git_safe"
    return (
        subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            user=NOBODY,
            group=NOBODY,
            extra_groups=[],
            env={"TMPDIR": os.fspath(shared), "HOME": os.fspath(shared), "PATH": os.defpath},
            cwd="/",
            timeout=60,
            check=False,
        ).returncode
        == 0
    )


def _nobody_repo(shared: Path) -> Path:
    """A project of another user, made with Alysis's Git as that user."""
    repo = shared / "nobody-project"
    repo.mkdir()
    os.chown(repo, NOBODY, NOBODY)
    initialized = _as_nobody(shared, repo, "init", "-q")
    assert initialized.returncode == 0, initialized.stderr
    return repo


@as_root
def test_after_root_another_user_can_still_run_git(shared_tmp, repo):
    if not _nobody_can_run_the_engine(shared_tmp):
        pytest.skip("another user cannot run this Python and the engine's source")
    assert _git(repo, "status").returncode == 0

    nobody_repo = _nobody_repo(shared_tmp)
    result = _as_nobody(shared_tmp, nobody_repo, "commit", "--allow-empty", "-q", "-m", "first")

    assert result.returncode == 0, result.stderr


@as_root
def test_root_runs_no_hook_another_user_prepared(shared_tmp, repo, tmp_path):
    if not _nobody_can_run_the_engine(shared_tmp):
        pytest.skip("another user cannot run this Python and the engine's source")
    # The other user runs Alysis first, then adds hooks where root's Git used to look.
    _nobody_repo(shared_tmp)
    marker = tmp_path / "hook-ran"
    _plant_hooks(_old_shared_hooks_dir(shared_tmp, repo), marker)
    for path in (shared_tmp / "alysis-agent", *(shared_tmp / "alysis-agent").rglob("*")):
        os.lchown(path, NOBODY, NOBODY)

    commit = _git(repo, "commit", "--allow-empty", "-q", "-m", "first")
    checkout = _git(repo, "checkout", "-q", "-b", "other")

    assert commit.returncode == 0, commit.stderr
    assert checkout.returncode == 0, checkout.stderr
    assert not marker.exists()
