from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from alysis_code.ide import change_ledger as change_ledger_module
from alysis_code.ide.change_ledger import (
    ChangeLedger,
    ChangeLedgerBusyError,
    ChangeLedgerError,
    Checkpoint,
    LeftOut,
    StaleWorkspaceError,
    TurnFiles,
)
from alysis_code.patient_wait import PatientLimit, PatientTimeout


def _ledger(workspace: Path, storage: Path, **kwargs: object) -> ChangeLedger:
    return ChangeLedger(workspace, storage_root=storage, **kwargs)


@pytest.mark.skipif(os.name != "nt", reason="Windows Git MAX_PATH regression")
def test_deep_checkpoint_storage_keeps_snapshot_and_restore_working(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    file = workspace / "sample.txt"
    file.write_text("before", encoding="utf-8")
    # Keep Python's directories and atomic-write names below the legacy path
    # limits while Git object filenames still exceed MAX_PATH.
    storage = tmp_path / ("a" * max(1, 190 - len(str(tmp_path))))
    ledger = _ledger(workspace, storage)
    assert len(str(ledger.git_dir)) < 260
    assert len(str(ledger.git_dir / "objects" / "aa" / ("b" * 38))) >= 260
    ledger.ensure_baseline("long-path")
    file.write_text("after", encoding="utf-8")
    turn = ledger.capture("long-path", turn_id="turn-1", paths=["sample.txt"])
    ledger.revert("long-path", turn.checkpoint_id)
    assert file.read_text(encoding="utf-8") == "before"
    ledger.redo("long-path")
    assert file.read_text(encoding="utf-8") == "after"


@pytest.mark.skipif(os.name != "nt", reason="Windows Git repository path limit")
def test_oversized_git_storage_path_refuses_with_actionable_error(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    storage = tmp_path / ("a" * 60) / ("b" * 60) / ("c" * 60)
    with pytest.raises(ChangeLedgerError, match="Choose a shorter Alysis data directory"):
        _ledger(workspace, storage)


def test_checkpoint_presence_probe_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    data = tmp_path / "data"
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(data))
    assert change_ledger_module.checkpoint_storage_exists(workspace) is False
    assert not data.exists()
    ChangeLedger(workspace)
    assert change_ledger_module.checkpoint_storage_exists(workspace) is True


def test_missing_git_has_a_safe_checkpoint_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def missing_git(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("private command path must not be displayed")

    monkeypatch.setattr(subprocess, "Popen", missing_git)
    with pytest.raises(ChangeLedgerError, match="Install Git") as error:
        _ledger(workspace, tmp_path / "checkpoints")
    assert "private command path" not in str(error.value)
    assert change_ledger_module.checkpoint_storage_exists(workspace) is False


def _half_made_store(git_dir: Path) -> None:
    git_dir.mkdir(parents=True)
    (git_dir / "refs").mkdir()
    (git_dir / "HEAD.lock").write_text("ref: refs/hea", encoding="utf-8")
    (git_dir / "config.lock").write_text("", encoding="utf-8")


def test_a_storage_setup_that_was_ended_halfway_is_finished_by_the_next_chat(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("one\n", encoding="utf-8")
    storage = tmp_path / "external"
    _half_made_store(
        change_ledger_module._checkpoint_storage_directory(workspace, storage) / "objects.git"
    )

    ledger = _ledger(workspace, storage)

    assert ledger.ensure_baseline("session-1").changes


@pytest.mark.parametrize("kept", ["objects", "database"])
def test_an_unreadable_storage_that_holds_restore_points_is_never_made_again(
    tmp_path: Path, kept: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("one\n", encoding="utf-8")
    storage = tmp_path / "external"
    ledger = _ledger(workspace, storage)
    baseline = ledger.ensure_baseline("session-1")
    head = (ledger.git_dir / "HEAD").read_bytes()
    (ledger.git_dir / "HEAD").unlink()
    if kept == "objects":
        ledger.database_path.unlink()
    else:
        ledger.git_dir.rename(tmp_path / "away.git")
    before = sorted(ledger.storage_dir.rglob("objects.git/**/*"))

    with pytest.raises(ChangeLedgerError, match="left as they are"):
        _ledger(workspace, storage)

    assert sorted(ledger.storage_dir.rglob("objects.git/**/*")) == before
    if kept == "database":
        (tmp_path / "away.git").rename(ledger.git_dir)
        (ledger.git_dir / "HEAD").write_bytes(head)
        assert _ledger(workspace, storage).head("session-1") == baseline


@pytest.mark.parametrize("ended", ["read-tree", "add"])
def test_a_git_that_was_ended_for_being_slow_does_not_stop_later_restore_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("before\n", encoding="utf-8")
    storage = tmp_path / "external"
    ledger = _ledger(workspace, storage)
    ledger.ensure_baseline("session-1")
    target.write_text("after\n", encoding="utf-8")
    run = change_ledger_module.run_patiently

    def stuck(args: list[str], **kwargs: Any) -> Any:
        if ended in args:
            # What Git leaves behind when it is ended while it writes the index.
            Path(kwargs["env"]["GIT_INDEX_FILE"] + ".lock").write_bytes(b"")
            raise PatientTimeout(args, 120, "it made no progress for 120 seconds")
        return run(args, **kwargs)

    monkeypatch.setattr(change_ledger_module, "run_patiently", stuck)
    with pytest.raises(ChangeLedgerBusyError, match="busy") as error:
        ledger.capture("session-1", turn_id="turn-1", paths=("app.py",))
    assert "Install Git" not in str(error.value)
    monkeypatch.setattr(change_ledger_module, "run_patiently", run)

    turn = _ledger(workspace, storage).capture("session-1", turn_id="turn-2", paths=("app.py",))
    ledger.revert("session-1", turn.checkpoint_id)
    assert target.read_text(encoding="utf-8") == "before\n"


def test_a_slow_git_that_gets_somewhere_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    limits: list[PatientLimit] = []
    run = change_ledger_module.run_patiently

    def watched(args: list[str], *, limit: PatientLimit, **kwargs: Any) -> Any:
        limits.append(limit)
        return run(args, limit=limit, **kwargs)

    monkeypatch.setattr(change_ledger_module, "run_patiently", watched)
    limit = PatientLimit(quiet_s=60, longest_s=900)
    _ledger(workspace, tmp_path / "external", git_limit=limit).ensure_baseline("session-1")
    assert set(limits) == {limit}


def test_index_folders_are_removed_only_once_their_engine_is_gone(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    storage = tmp_path / "external"
    ledger = _ledger(workspace, storage)
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    long_ago = change_ledger_module.time.time() - 7 * 24 * 60 * 60
    folders = {}
    for name, age in (
        (f"{ended.pid}-old", long_ago),
        (f"{ended.pid}-new", None),
        (f"{os.getpid()}-old", long_ago),
    ):
        folders[name] = ledger.index_dir / name
        folders[name].mkdir()
        (folders[name] / "index").write_bytes(b"")
        if age is not None:
            os.utime(folders[name], (age, age))

    _ledger(workspace, storage).ensure_baseline("session-1")

    assert {path.name for path in ledger.index_dir.iterdir() if path.is_dir()} == {
        f"{ended.pid}-new",
        f"{os.getpid()}-old",
    }


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_local_blob_hashes_match_git_without_per_file_processes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    object_format: str,
) -> None:
    monkeypatch.setenv("GIT_DEFAULT_HASH", object_format)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ledger = _ledger(workspace, tmp_path / "external")
    samples = [b"", b"hello\n", b"windows\r\nlines\r\n", bytes(range(256)), "γειά 🌍".encode()]
    for data in samples:
        expected = (
            ledger._git(["hash-object", "--stdin"], input_bytes=data, check=True)
            .stdout.decode()
            .strip()
        )
        assert ledger._blob_oid(data) == expected
        target = workspace / "sample.bin"
        target.write_bytes(data)
        original_git = ledger._git

        def no_git(*args: object, **kwargs: object) -> None:
            pytest.fail("File identity must not spawn Git")

        with monkeypatch.context() as scoped:
            scoped.setattr(ledger, "_git", no_git)
            assert ledger._path_identity(target) == ("100644", expected)
        assert ledger._git == original_git


def test_capture_revert_redo_and_restart(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    storage = tmp_path / "external"
    workspace.mkdir()
    (workspace / "modify.txt").write_text("before\n", encoding="utf-8")
    (workspace / "delete.txt").write_text("remove me\n", encoding="utf-8")
    ledger = _ledger(workspace, storage)

    baseline = ledger.ensure_baseline("session-1")
    (workspace / "modify.txt").write_text("after\n", encoding="utf-8")
    (workspace / "create.txt").write_text("created\n", encoding="utf-8")
    (workspace / "delete.txt").unlink()
    turn = ledger.capture(
        "session-1",
        turn_id="turn-1",
        message="implement change",
        paths=("modify.txt", "create.txt", "delete.txt"),
    )

    assert turn.parent_id == baseline.checkpoint_id
    assert {(item.status, item.path) for item in turn.changes} == {
        ("A", "create.txt"),
        ("D", "delete.txt"),
        ("M", "modify.txt"),
    }
    rendered = ledger.diff("session-1", turn.checkpoint_id)
    assert "-before" in rendered["diff"]
    assert "+after" in rendered["diff"]
    assert rendered["truncated"] is False

    reverted = ledger.revert("session-1", turn.checkpoint_id)
    assert reverted.kind == "revert"
    assert (workspace / "modify.txt").read_text(encoding="utf-8") == "before\n"
    assert (workspace / "delete.txt").read_text(encoding="utf-8") == "remove me\n"
    assert not (workspace / "create.txt").exists()

    restarted = _ledger(workspace, storage)
    assert restarted.head("session-1") == reverted
    redone = restarted.redo("session-1")
    assert redone.kind == "redo"
    assert (workspace / "modify.txt").read_text(encoding="utf-8") == "after\n"
    assert (workspace / "create.txt").read_text(encoding="utf-8") == "created\n"
    assert not (workspace / "delete.txt").exists()


def test_revert_refuses_to_overwrite_newer_human_edit(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("value = 1\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    target.write_text("value = 2\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("app.py",))

    target.write_text("value = 'human'\n", encoding="utf-8")
    with pytest.raises(StaleWorkspaceError, match="refusing to overwrite"):
        ledger.revert("session-1", turn.checkpoint_id)
    assert target.read_text(encoding="utf-8") == "value = 'human'\n"


def test_revert_preserves_edit_injected_at_each_path_commit_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("value = 1\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    target.write_text("value = 2\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("app.py",))
    original_restore = ledger._restore_one
    injected = False

    def restore_after_human_edit(*args: object, **kwargs: object) -> object:
        nonlocal injected
        if not injected:
            injected = True
            target.write_text("value = 'human'\n", encoding="utf-8")
        return original_restore(*args, **kwargs)

    monkeypatch.setattr(ledger, "_restore_one", restore_after_human_edit)

    with pytest.raises(StaleWorkspaceError, match="refusing to overwrite"):
        ledger.revert("session-1", turn.checkpoint_id)

    assert target.read_text(encoding="utf-8") == "value = 'human'\n"


def test_multi_path_revert_rolls_back_prior_paths_when_later_path_races(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    first = workspace / "a.txt"
    second = workspace / "b.txt"
    first.write_text("a-before\n", encoding="utf-8")
    second.write_text("b-before\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    first.write_text("a-agent\n", encoding="utf-8")
    second.write_text("b-agent\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("a.txt", "b.txt"))
    original_restore = ledger._restore_one
    calls = 0

    def inject_on_second_restore(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 2:
            second.write_text("b-human\n", encoding="utf-8")
        return original_restore(*args, **kwargs)

    monkeypatch.setattr(ledger, "_restore_one", inject_on_second_restore)

    with pytest.raises(StaleWorkspaceError, match="refusing to overwrite"):
        ledger.revert("session-1", turn.checkpoint_id)

    assert first.read_text(encoding="utf-8") == "a-agent\n"
    assert second.read_text(encoding="utf-8") == "b-human\n"


def test_revert_detects_edit_after_per_path_identity_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    target.write_text("agent\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("app.py",))
    original_identity = ledger._path_identity
    target_identity_checks = 0

    def identity_then_inject(path: Path) -> tuple[str, str] | None:
        nonlocal target_identity_checks
        result = original_identity(path)
        if path == target:
            target_identity_checks += 1
            # First check is the operation-wide guard. The second is the final
            # per-path check immediately before the namespace transaction.
            if target_identity_checks == 2:
                target.write_text("human\n", encoding="utf-8")
        return result

    monkeypatch.setattr(ledger, "_path_identity", identity_then_inject)

    with pytest.raises(StaleWorkspaceError, match="refusing to overwrite"):
        ledger.revert("session-1", turn.checkpoint_id)

    assert target.read_text(encoding="utf-8") == "human\n"


def test_revert_deletion_detects_path_recreated_at_commit_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "created-by-agent.txt"
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    target.write_text("agent\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("created-by-agent.txt",))
    original_install = ledger._install_tree_entry_no_replace
    injected = False

    def install_after_human_create(*args: object, **kwargs: object) -> None:
        nonlocal injected
        if not injected:
            injected = True
            target.write_text("human\n", encoding="utf-8")
        original_install(*args, **kwargs)

    monkeypatch.setattr(ledger, "_install_tree_entry_no_replace", install_after_human_create)

    with pytest.raises(StaleWorkspaceError, match="refusing to overwrite"):
        ledger.revert("session-1", turn.checkpoint_id)

    assert target.read_text(encoding="utf-8") == "human\n"


def test_revert_restores_displaced_file_after_non_collision_publish_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    target.write_text("agent\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("app.py",))
    original_publish = change_ledger_module._publish_entry_no_replace

    def fail_checkpoint_publication(source: Path, destination: Path) -> bool:
        if source.suffix == ".staged":
            raise PermissionError("injected publication failure")
        return original_publish(source, destination)

    monkeypatch.setattr(
        change_ledger_module,
        "_publish_entry_no_replace",
        fail_checkpoint_publication,
    )

    with pytest.raises(ChangeLedgerError, match="Unable to restore the checkpoint safely"):
        ledger.revert("session-1", turn.checkpoint_id)

    assert target.read_text(encoding="utf-8") == "agent\n"
    assert not tuple(workspace.glob(".app.py.*.displaced"))


def test_undo_and_redo_work_on_a_drive_without_hard_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    changed, deleted, created = (workspace / name for name in ("σχέδιο.md", "old.md", "new.md"))
    changed.write_text("before\n", encoding="utf-8")
    deleted.write_text("old\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    changed.write_text("agent\n", encoding="utf-8")
    deleted.unlink()
    created.write_text("new\n", encoding="utf-8")
    names = (changed.name, deleted.name, created.name)
    turn = ledger.capture("session-1", turn_id="turn-1", paths=names)

    def no_hard_links(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))

    monkeypatch.setattr(change_ledger_module.os, "link", no_hard_links)
    ledger.revert("session-1", turn.checkpoint_id)

    assert {path.name: path.read_text(encoding="utf-8") for path in workspace.iterdir()} == {
        changed.name: "before\n",
        deleted.name: "old\n",
    }
    ledger.redo("session-1")
    assert {path.name: path.read_text(encoding="utf-8") for path in workspace.iterdir()} == {
        changed.name: "agent\n",
        created.name: "new\n",
    }
    assert not change_ledger_module._publish_entry_no_replace(changed, created)
    assert created.read_text(encoding="utf-8") == "new\n"


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps who may read a file elsewhere")
def test_undo_and_redo_leave_who_may_read_a_file(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    private, shared, script = (workspace / name for name in ("notes.md", "team.md", "run.sh"))
    for path, mode in ((private, 0o600), (shared, 0o664), (script, 0o600)):
        path.write_text("before\n", encoding="utf-8")
        path.chmod(mode)
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    for path in (private, shared, script):
        path.write_text("agent\n", encoding="utf-8")
    script.chmod(0o700)
    turn = ledger.capture(
        "session-1", turn_id="turn-1", paths=(private.name, shared.name, script.name)
    )

    def modes() -> list[int]:
        return [path.stat().st_mode & 0o777 for path in (private, shared, script)]

    ledger.revert("session-1", turn.checkpoint_id)
    assert private.read_text(encoding="utf-8") == "before\n"
    assert modes() == [0o600, 0o664, 0o600]
    ledger.redo("session-1")
    assert private.read_text(encoding="utf-8") == "agent\n"
    assert modes() == [0o600, 0o664, 0o700]


@pytest.mark.parametrize("undone", ["changed", "deleted"])
def test_an_undo_cut_off_on_a_drive_without_hard_links_leaves_no_empty_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, undone: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    page = workspace / "σχέδιο.md"
    page.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    if undone == "changed":
        page.write_text("agent\n", encoding="utf-8")
    else:
        page.unlink()
    turn = ledger.capture("session-1", turn_id="turn-1", paths=(page.name,))

    def no_hard_links(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))

    def ended(_source: object, _target: object) -> None:
        # The name is claimed, and nothing after this runs any more.
        found = {path: path.read_bytes() for path in workspace.iterdir()}
        raise _Ended(found)

    class _Ended(BaseException):
        pass

    monkeypatch.setattr(change_ledger_module.os, "link", no_hard_links)
    with monkeypatch.context() as patch:
        patch.setattr(change_ledger_module.os, "rename", ended)
        with pytest.raises(_Ended) as end:
            ledger.revert("session-1", turn.checkpoint_id)
    for path in workspace.iterdir():
        path.unlink()
    for path, content in end.value.args[0].items():
        path.write_bytes(content)
    # Windows never writes over a name that is taken, so there the undo claims none first.
    assert not page.exists() if os.name == "nt" else page.read_bytes() == b""

    ledger = _ledger(workspace, tmp_path / "external")
    assert (page.read_text(encoding="utf-8") if page.exists() else None) == (
        "agent\n" if undone == "changed" else None
    )
    ledger.revert("session-1", turn.checkpoint_id)
    assert page.read_text(encoding="utf-8") == "before\n"


@pytest.mark.skipif(os.name == "nt", reason="Windows claims no name and keeps no such rights")
@pytest.mark.parametrize(("before", "after"), [("", "agent\n"), ("before\n", "")])
def test_an_undo_cut_off_on_a_drive_without_hard_links_keeps_an_empty_files_rights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str, after: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    page = workspace / "σχέδιο.md"
    page.write_text(before, encoding="utf-8")
    page.chmod(0o664)
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    page.write_text(after, encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=(page.name,))
    at_the_end = tmp_path / "at the end"

    class _Ended(BaseException):
        pass

    def no_hard_links(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))

    def ended(_source: object, _target: object) -> None:
        # The name is claimed, and nothing after this runs any more.
        shutil.copytree(workspace, at_the_end)
        raise _Ended

    monkeypatch.setattr(change_ledger_module.os, "link", no_hard_links)
    with monkeypatch.context() as patch:
        patch.setattr(change_ledger_module.os, "rename", ended)
        with pytest.raises(_Ended):
            ledger.revert("session-1", turn.checkpoint_id)
    shutil.rmtree(workspace)
    shutil.copytree(at_the_end, workspace)
    assert page.read_bytes() == b""

    ledger = _ledger(workspace, tmp_path / "external")
    assert page.read_text(encoding="utf-8") == after
    assert stat.S_IMODE(page.stat().st_mode) == 0o664
    ledger.revert("session-1", turn.checkpoint_id)
    assert page.read_text(encoding="utf-8") == before
    assert stat.S_IMODE(page.stat().st_mode) == 0o664
    assert [path.name for path in workspace.iterdir()] == [page.name]


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps no such rights")
def test_a_deleted_file_comes_back_with_the_rights_this_persons_new_files_get(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    page = workspace / "σχέδιο.md"
    script = workspace / "φτιάξε.sh"
    usual = os.umask(0o077)  # On this computer nobody else may read a person's files.
    try:
        page.write_text("before\n", encoding="utf-8")
        script.write_text("before\n", encoding="utf-8")
        script.chmod(0o700)
        ledger = _ledger(workspace, tmp_path / "external")
        ledger.ensure_baseline("session-1")
        page.unlink()
        script.unlink()
        turn = ledger.capture("session-1", turn_id="turn-1", paths=(page.name, script.name))

        ledger.revert("session-1", turn.checkpoint_id)
    finally:
        os.umask(usual)

    assert page.read_text(encoding="utf-8") == "before\n"
    assert [stat.S_IMODE(path.stat().st_mode) for path in (page, script)] == [0o600, 0o700]


def test_an_undo_cut_off_before_it_moves_a_file_aside_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    page = workspace / "σχέδιο.md"
    page.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    page.write_text("agent\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=(page.name,))
    at_the_end = tmp_path / "at the end"

    class _Ended(BaseException):
        pass

    move = os.replace

    def ended(source: Any, target: Any) -> None:
        if not str(target).endswith(".displaced"):
            return move(source, target)
        # Nothing after this runs any more.
        shutil.copytree(workspace, at_the_end)
        raise _Ended

    with monkeypatch.context() as patch:
        patch.setattr(change_ledger_module.os, "replace", ended)
        with pytest.raises(_Ended):
            ledger.revert("session-1", turn.checkpoint_id)
    shutil.rmtree(workspace)
    shutil.copytree(at_the_end, workspace)

    ledger = _ledger(workspace, tmp_path / "external")
    assert [path.name for path in workspace.iterdir()] == [page.name]
    assert page.read_text(encoding="utf-8") == "agent\n"
    ledger.revert("session-1", turn.checkpoint_id)
    assert [path.name for path in workspace.iterdir()] == [page.name]
    assert page.read_text(encoding="utf-8") == "before\n"


def test_an_interrupted_undo_on_a_drive_without_hard_links_leaves_no_empty_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    page = workspace / "σχέδιο.md"
    page.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    page.unlink()
    turn = ledger.capture("session-1", turn_id="turn-1", paths=(page.name,))

    def no_hard_links(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))

    def interrupted(_source: object, _target: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(change_ledger_module.os, "link", no_hard_links)
    with monkeypatch.context() as patch:
        patch.setattr(change_ledger_module.os, "rename", interrupted)
        with pytest.raises(KeyboardInterrupt):
            ledger.revert("session-1", turn.checkpoint_id)
    assert list(workspace.iterdir()) == []

    _ledger(workspace, tmp_path / "external").revert("session-1", turn.checkpoint_id)
    assert page.read_text(encoding="utf-8") == "before\n"


def test_checkpoint_restore_preserves_symlink_entries(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "before.txt").write_text("before\n", encoding="utf-8")
    (workspace / "after.txt").write_text("after\n", encoding="utf-8")
    link = workspace / "current.txt"
    try:
        os.symlink("before.txt", link)
    except OSError:
        pytest.skip("The current platform account cannot create symbolic links")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    link.unlink()
    os.symlink("after.txt", link)
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("current.txt",))

    reverted = ledger.revert("session-1", turn.checkpoint_id)

    assert reverted.kind == "revert"
    assert link.is_symlink()
    assert os.readlink(link) == "before.txt"
    ledger.redo("session-1")
    assert link.is_symlink()
    assert os.readlink(link) == "after.txt"


def test_sensitive_files_are_never_stored_but_templates_are(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".aws").mkdir()
    (workspace / ".kube").mkdir()
    (workspace / "keys").mkdir()
    (workspace / ".env").write_text("TOKEN=top-secret\n", encoding="utf-8")
    (workspace / ".env.local").write_text("TOKEN=also-secret\n", encoding="utf-8")
    (workspace / ".env.example").write_text("TOKEN=replace-me\n", encoding="utf-8")
    (workspace / ".npmrc").write_text("token=npm-checkpoint-secret\n", encoding="utf-8")
    (workspace / ".aws" / "credentials").write_text(
        "secret=cloud-checkpoint-secret\n", encoding="utf-8"
    )
    (workspace / ".kube" / "config").write_text("token=kube-checkpoint-secret\n", encoding="utf-8")
    (workspace / "keys" / "deploy.ppk").write_text("ppk-checkpoint-secret\n", encoding="utf-8")
    (workspace / "secrets.yaml").write_text("token: yaml-checkpoint-secret\n", encoding="utf-8")
    (workspace / "debug.keystore").write_text("keystore-checkpoint-secret\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")

    baseline = ledger.ensure_baseline("session-1")

    assert ".env.example" in {item.path for item in baseline.changes}
    assert ".env" not in {item.path for item in baseline.changes}
    assert ".env.local" not in {item.path for item in baseline.changes}
    assert ".npmrc" not in {item.path for item in baseline.changes}
    assert ".aws/credentials" not in {item.path for item in baseline.changes}
    assert ".kube/config" not in {item.path for item in baseline.changes}
    assert "keys/deploy.ppk" not in {item.path for item in baseline.changes}
    assert "secrets.yaml" not in {item.path for item in baseline.changes}
    assert "debug.keystore" not in {item.path for item in baseline.changes}
    storage_bytes = b"".join(
        path.read_bytes()
        for path in ledger.storage_dir.rglob("*")
        if path.is_file() and path.stat().st_size < 5_000_000
    )
    assert b"top-secret" not in storage_bytes
    assert b"also-secret" not in storage_bytes
    assert b"npm-checkpoint-secret" not in storage_bytes
    assert b"cloud-checkpoint-secret" not in storage_bytes
    assert b"kube-checkpoint-secret" not in storage_bytes
    assert b"ppk-checkpoint-secret" not in storage_bytes
    assert b"yaml-checkpoint-secret" not in storage_bytes
    assert b"keystore-checkpoint-secret" not in storage_bytes


def test_storage_must_be_outside_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(ChangeLedgerError, match="outside"):
        _ledger(workspace, workspace / ".checkpoints")


def test_large_file_is_omitted_without_losing_small_changes(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "small.txt").write_text("ok", encoding="utf-8")
    (workspace / "large.bin").write_bytes(os.urandom(64))
    ledger = _ledger(
        workspace,
        tmp_path / "external",
        max_file_bytes=16,
        max_snapshot_bytes=32,
    )

    baseline = ledger.ensure_baseline("session-1")

    assert "large.bin" in baseline.omitted_paths
    assert "large.bin" in baseline.non_revertible_paths
    assert "small.txt" in {item.path for item in baseline.changes}


def test_baseline_omission_is_never_staged_or_destroyed_by_revert(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    large = workspace / "large.bin"
    safe = workspace / "safe.txt"
    large.write_bytes(b"baseline-bytes-that-cannot-be-captured")
    safe.write_text("before\n", encoding="utf-8")
    ledger = _ledger(
        workspace,
        tmp_path / "external",
        max_file_bytes=16,
        max_snapshot_bytes=32,
    )

    baseline = ledger.ensure_baseline("session-1")
    assert "large.bin" in baseline.omitted_paths
    assert "large.bin" in baseline.non_revertible_paths

    large.write_bytes(b"new")
    safe.write_text("after\n", encoding="utf-8")
    turn = ledger.capture(
        "session-1",
        turn_id="turn-1",
        paths=("large.bin", "safe.txt"),
    )

    assert "large.bin" in turn.omitted_paths
    assert "large.bin" in turn.non_revertible_paths
    assert {record.path for record in turn.changes} == {"safe.txt"}

    ledger.revert("session-1", turn.checkpoint_id)
    assert large.read_bytes() == b"new"
    assert safe.read_text(encoding="utf-8") == "before\n"
    ledger.redo("session-1")
    assert large.read_bytes() == b"new"
    assert safe.read_text(encoding="utf-8") == "after\n"


def test_sensitive_baseline_omission_stays_explicit_and_preserved(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    secret = workspace / ".env"
    safe = workspace / "safe.txt"
    secret.write_text("TOKEN=before\n", encoding="utf-8")
    safe.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")

    baseline = ledger.ensure_baseline("session-1")
    assert ".env" in baseline.omitted_paths
    assert ".env" in baseline.non_revertible_paths

    secret.write_text("TOKEN=after\n", encoding="utf-8")
    safe.write_text("after\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=(".env", "safe.txt"))
    assert ".env" in turn.omitted_paths
    assert ".env" in turn.non_revertible_paths
    assert {record.path for record in turn.changes} == {"safe.txt"}

    ledger.revert("session-1", turn.checkpoint_id)
    assert secret.read_text(encoding="utf-8") == "TOKEN=after\n"
    assert safe.read_text(encoding="utf-8") == "before\n"


def test_session_lineage_adoption_is_owned_idempotent_and_reversible(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("old-session")
    target.write_text("after\n", encoding="utf-8")
    turn = ledger.capture("old-session", turn_id="turn-1", paths=("app.py",))
    ledger.ensure_baseline("unrelated-session")

    assert ledger.adopt_session("new-session", "old-session") == "old-session"
    assert ledger.adopt_session("new-session", "old-session") == "old-session"
    assert ledger.head("new-session") == turn
    assert ledger.diff("new-session", turn.checkpoint_id)["checkpoint_id"] == turn.checkpoint_id
    with pytest.raises(ChangeLedgerError, match="not found for this session"):
        ledger.diff("unrelated-session", turn.checkpoint_id)

    ledger.revert("new-session", turn.checkpoint_id)
    assert target.read_text(encoding="utf-8") == "before\n"
    ledger.redo("new-session")
    assert target.read_text(encoding="utf-8") == "after\n"

    ledger.ensure_baseline("other-lineage")
    with pytest.raises(ChangeLedgerError, match="different checkpoint lineage"):
        ledger.adopt_session("new-session", "other-lineage")


def test_legacy_lineage_migration_disables_unsafe_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("before\n", encoding="utf-8")
    storage = tmp_path / "external"
    ledger = _ledger(workspace, storage)
    ledger.ensure_baseline("legacy-session")
    target.write_text("after\n", encoding="utf-8")
    turn = ledger.capture("legacy-session", turn_id="turn-1", paths=("app.py",))

    with sqlite3.connect(ledger.database_path) as db:
        db.execute("DELETE FROM ledger_schema WHERE key = 'omission_safety_version'")

    original_commit_metadata = ChangeLedger._commit_metadata

    def legacy_commit_metadata(
        self: ChangeLedger, commit_oid: str
    ) -> tuple[dict[str, object], str, str]:
        metadata, message, created_at = original_commit_metadata(self, commit_oid)
        metadata = dict(metadata)
        metadata["version"] = 1
        metadata.pop("non_revertible_paths", None)
        return metadata, message, created_at

    monkeypatch.setattr(ChangeLedger, "_commit_metadata", legacy_commit_metadata)
    restarted = _ledger(workspace, storage)
    recovered = restarted.head("legacy-session")
    assert recovered is not None
    assert "*" in recovered.non_revertible_paths

    with pytest.raises(ChangeLedgerError, match="non-revertible restore"):
        restarted.revert("legacy-session", turn.checkpoint_id)
    assert target.read_text(encoding="utf-8") == "after\n"


def test_scoped_checkpoint_never_absorbs_or_reverts_unrelated_human_edit(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    agent_file = workspace / "agent.txt"
    human_file = workspace / "human.txt"
    agent_file.write_text("before-agent\n", encoding="utf-8")
    human_file.write_text("before-human\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")

    agent_file.write_text("after-agent\n", encoding="utf-8")
    human_file.write_text("after-human\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("agent.txt",))

    assert {record.path for record in turn.changes} == {"agent.txt"}
    ledger.revert("session-1", turn.checkpoint_id)
    assert agent_file.read_text(encoding="utf-8") == "before-agent\n"
    assert human_file.read_text(encoding="utf-8") == "after-human\n"
    ledger.redo("session-1")
    assert agent_file.read_text(encoding="utf-8") == "after-agent\n"
    assert human_file.read_text(encoding="utf-8") == "after-human\n"


def test_capture_fails_closed_when_scoped_path_changes_while_git_stages_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    baseline = ledger.ensure_baseline("session-1")
    target.write_text("agent\n", encoding="utf-8")
    original_git = ledger._git
    injected = False

    def git_then_human_edit(args: list[str], **kwargs: object) -> object:
        nonlocal injected
        result = original_git(args, **kwargs)
        if args[:1] == ["add"] and not injected:
            injected = True
            target.write_text("human\n", encoding="utf-8")
        return result

    monkeypatch.setattr(ledger, "_git", git_then_human_edit)

    with pytest.raises(StaleWorkspaceError, match="being captured"):
        ledger.capture("session-1", turn_id="turn-1", paths=("app.py",))

    assert ledger.head("session-1") == baseline
    assert target.read_text(encoding="utf-8") == "human\n"


def test_reconcile_reads_every_session_ref_with_one_git_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    storage = tmp_path / "external"
    workspace.mkdir()
    (workspace / "app.py").write_text("one\n", encoding="utf-8")
    ledger = _ledger(workspace, storage)
    sessions = [f"session-{index}" for index in range(6)]
    for session in sessions:
        ledger.ensure_baseline(session)
    calls: list[str] = []

    def count_git(target: ChangeLedger) -> None:
        original = target._git

        def counting_git(args: list[str], **kwargs: Any) -> Any:
            calls.append(args[0])
            return original(args, **kwargs)

        monkeypatch.setattr(target, "_git", counting_git)

    count_git(ledger)
    for session in sessions:
        assert ledger.head(session) is not None
    # Each look reconciles all six sessions: one process each time, not one per session.
    assert calls == ["for-each-ref"] * len(sessions)
    calls.clear()
    restarted = _ledger(workspace, storage)
    count_git(restarted)
    assert [checkpoint.kind for checkpoint in restarted.list("session-2")] == ["baseline"]
    assert calls == ["for-each-ref"]


def test_reconcile_restores_a_session_ref_deleted_after_its_checkpoint(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    storage = tmp_path / "external"
    workspace.mkdir()
    (workspace / "app.py").write_text("one\n", encoding="utf-8")
    ledger = _ledger(workspace, storage)
    kept = ledger.ensure_baseline("session-kept")
    lost = ledger.ensure_baseline("session-lost")
    ref = "refs/heads/sessions/" + change_ledger_module._session_key("session-lost")
    ledger._git(["update-ref", "-d", ref], check=True)
    assert ledger._ref_oid(ref) is None

    restarted = _ledger(workspace, storage)
    assert restarted._ref_oid(ref) == lost.commit_oid
    assert restarted.head("session-lost") == lost
    assert restarted.head("session-kept") == kept


def test_restart_recovers_ref_published_before_sqlite_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    storage = tmp_path / "external"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, storage)
    baseline = ledger.ensure_baseline("session-1")
    target.write_text("after\n", encoding="utf-8")

    original_git = ledger._git

    def crash_after_ref(args: list[str], **kwargs: object) -> object:
        result = original_git(args, **kwargs)
        if args[0] == "update-ref":
            raise RuntimeError("simulated process death after update-ref")
        return result

    monkeypatch.setattr(ledger, "_git", crash_after_ref)
    with pytest.raises(RuntimeError, match="simulated process death"):
        ledger.capture("session-1", turn_id="turn-1", paths=("app.py",))

    restarted = _ledger(workspace, storage)
    recovered = restarted.head("session-1")
    assert recovered is not None
    assert recovered.parent_id == baseline.checkpoint_id
    assert recovered.turn_id == "turn-1"
    assert recovered.kind == "turn"
    assert {record.path for record in recovered.changes} == {"app.py"}
    assert target.read_text(encoding="utf-8") == "after\n"


def test_restart_rolls_back_partial_restore_without_touching_external_edits(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    storage = tmp_path / "external"
    workspace.mkdir()
    first = workspace / "a.txt"
    second = workspace / "b.txt"
    first.write_text("a-before\n", encoding="utf-8")
    second.write_text("b-before\n", encoding="utf-8")
    ledger = _ledger(workspace, storage)
    baseline = ledger.ensure_baseline("session-1")
    first.write_text("a-agent\n", encoding="utf-8")
    second.write_text("b-agent\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("a.txt", "b.txt"))
    pending = ledger._pending_restore_payload(
        session_id="session-1",
        action="revert",
        source=turn,
        restore_oid=baseline.commit_oid,
        paths=("a.txt", "b.txt"),
        turn_id=turn.turn_id,
        step_id=turn.step_id,
        kind="revert",
        message=f"Revert {turn.checkpoint_id}",
        reverts_id=turn.checkpoint_id,
    )
    ledger._write_pending_operation(pending)
    mutation = ledger._restore_one(
        baseline.commit_oid,
        "a.txt",
        expected_identity=ledger._tree_identity(turn.commit_oid, "a.txt"),
    )
    ledger._finalize_restore(mutation)
    second.write_text("b-human\n", encoding="utf-8")

    restarted = _ledger(workspace, storage)

    assert restarted.head("session-1") == turn
    assert first.read_text(encoding="utf-8") == "a-agent\n"
    assert second.read_text(encoding="utf-8") == "b-human\n"
    assert not restarted.pending_operation_path.exists()


def test_restart_finishes_restore_completed_before_checkpoint_metadata(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    storage = tmp_path / "external"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, storage)
    baseline = ledger.ensure_baseline("session-1")
    target.write_text("agent\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("app.py",))
    pending = ledger._pending_restore_payload(
        session_id="session-1",
        action="revert",
        source=turn,
        restore_oid=baseline.commit_oid,
        paths=("app.py",),
        turn_id=turn.turn_id,
        step_id=turn.step_id,
        kind="revert",
        message=f"Revert {turn.checkpoint_id}",
        reverts_id=turn.checkpoint_id,
    )
    ledger._write_pending_operation(pending)
    ledger._restore_paths(baseline.commit_oid, ("app.py",), rollback_oid=turn.commit_oid)

    restarted = _ledger(workspace, storage)
    recovered = restarted.head("session-1")

    assert recovered is not None
    assert recovered.checkpoint_id == pending["checkpoint_id"]
    assert recovered.kind == "revert"
    assert recovered.reverts_id == turn.checkpoint_id
    assert target.read_text(encoding="utf-8") == "before\n"
    assert not restarted.pending_operation_path.exists()


def test_restart_restores_source_displaced_before_replacement_publish(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    storage = tmp_path / "external"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, storage)
    baseline = ledger.ensure_baseline("session-1")
    target.write_text("agent\n", encoding="utf-8")
    turn = ledger.capture("session-1", turn_id="turn-1", paths=("app.py",))
    pending = ledger._pending_restore_payload(
        session_id="session-1",
        action="revert",
        source=turn,
        restore_oid=baseline.commit_oid,
        paths=("app.py",),
        turn_id=turn.turn_id,
        step_id=turn.step_id,
        kind="revert",
        message=f"Revert {turn.checkpoint_id}",
        reverts_id=turn.checkpoint_id,
    )
    ledger._write_pending_operation(pending)
    displaced = ledger._displace_matching(
        target,
        rel_path="app.py",
        expected_identity=ledger._tree_identity(turn.commit_oid, "app.py"),
    )

    assert displaced is not None
    assert not target.exists()

    restarted = _ledger(workspace, storage)

    assert restarted.head("session-1") == turn
    assert target.read_text(encoding="utf-8") == "agent\n"
    assert not tuple(workspace.glob(".app.py.*.displaced"))
    assert not restarted.pending_operation_path.exists()


@pytest.mark.parametrize("committed", [False, True])
def test_a_repository_inside_the_project_does_not_stop_checkpoints(
    tmp_path: Path, committed: bool
) -> None:
    workspace = tmp_path / "workspace"
    inner = workspace / "υλικό" / "資料"
    inner.mkdir(parents=True)
    git = ["git", "-C", os.fspath(inner), "-c", "user.name=t", "-c", "user.email=t@example.test"]
    subprocess.run([*git, "init", "-q"], check=True)
    if committed:
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "first"], check=True)
    nested = inner / "inner.txt"
    nested.write_text("inner before", encoding="utf-8")
    file = workspace / "sample.txt"
    file.write_text("before", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "storage")

    ledger.ensure_baseline("nested")
    file.write_text("after", encoding="utf-8")
    nested.write_text("inner after", encoding="utf-8")
    turn = ledger.capture("nested", turn_id="turn-1", paths=["sample.txt", "υλικό/資料/inner.txt"])

    assert [change.path for change in turn.changes] == ["sample.txt"]
    # The part Undo cannot bring back is named, not passed over in silence.
    assert "υλικό/資料/" in turn.non_revertible_paths
    assert ledger.files_left_out(turn) == LeftOut(repositories=["υλικό/資料"])
    ledger.revert("nested", turn.checkpoint_id)
    assert file.read_text(encoding="utf-8") == "before"
    assert nested.read_text(encoding="utf-8") == "inner after"


def test_two_chats_that_start_a_projects_store_at_once_both_get_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.md").write_text("one\n", encoding="utf-8")
    half_made, second_ended = threading.Event(), threading.Event()
    run = change_ledger_module.run_patiently

    def slow_init(command, *args, **kwargs):
        if "init" in command and not half_made.is_set():
            # Git makes the folder first and fills it then.
            (Path(kwargs["cwd"]) / "objects.git").mkdir()
            half_made.set()
            second_ended.wait(1.0)
        return run(command, *args, **kwargs)

    monkeypatch.setattr(change_ledger_module, "run_patiently", slow_init)
    failures: list[BaseException] = []

    def first_change(session: str) -> None:
        try:
            ChangeLedger(workspace, storage_root=tmp_path / "external").ensure_baseline(session)
        except BaseException as error:  # noqa: BLE001 - asserted below
            failures.append(error)

    first = threading.Thread(target=first_change, args=("chat-a",))
    first.start()
    assert half_made.wait(30)
    first_change("chat-b")
    second_ended.set()
    first.join(60)

    assert not first.is_alive()
    assert failures == []


def test_a_new_store_is_filled_by_one_engine_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[bool] = [False]
    written: dict[str, bool] = {}
    acquire, release = (
        change_ledger_module.acquire_file_lock,
        change_ledger_module.release_file_lock,
    )
    write = change_ledger_module._atomic_write
    monkeypatch.setattr(
        change_ledger_module,
        "acquire_file_lock",
        lambda handle: (acquire(handle), held.__setitem__(0, True)),
    )
    monkeypatch.setattr(
        change_ledger_module,
        "release_file_lock",
        lambda handle: (held.__setitem__(0, False), release(handle)),
    )
    monkeypatch.setattr(
        change_ledger_module,
        "_atomic_write",
        lambda path, *args, **kwargs: (
            written.__setitem__(path.name, held[0]),
            write(path, *args, **kwargs),
        ),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _ledger(workspace, tmp_path / "external")

    assert written == {"exclude": True, "attributes": True}


def _two_chats(tmp_path: Path) -> tuple[Path, ChangeLedger, ChangeLedger]:
    """A project where the second chat changed ``app.py`` and the first has not started."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_bytes(b"before\n")
    first = _ledger(workspace, tmp_path / "external")
    second = _ledger(workspace, tmp_path / "external")
    second.ensure_baseline("second")
    target.write_bytes(b"after\n")
    return target, first, second


def _once_before(
    monkeypatch: pytest.MonkeyPatch, ledger: ChangeLedger, command: str, action: Any
) -> list[str]:
    """Run ``action`` before the ledger's first ``command``; every such command is listed."""
    original = ledger._git
    seen: list[str] = []

    def git(args: list[str], **kwargs: Any) -> Any:
        if args[0] == command:
            seen.append(command)
            if len(seen) == 1:
                action()
        return original(args, **kwargs)

    monkeypatch.setattr(ledger, "_git", git)
    return seen


def _saved_text(ledger: ChangeLedger, checkpoint: Any, path: str) -> str:
    return ledger._git(["show", f"{checkpoint.commit_oid}:{path}"], check=True).stdout.decode()


def test_a_chat_that_reads_the_project_does_not_hold_up_the_other_chats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _target, first, second = _two_chats(tmp_path)
    monkeypatch.setattr(change_ledger_module, "_BUSY_TIMEOUT_SECONDS", 0.05)
    turns: list[Any] = []

    _once_before(
        monkeypatch,
        first,
        "add",
        lambda: turns.append(second.capture("second", turn_id="turn-1", paths=("app.py",))),
    )
    baseline = first.ensure_baseline("first")

    assert [change.path for change in turns[0].changes] == ["app.py"]
    assert first.head("first") == baseline
    assert second.head("second") == turns[0]


def test_an_undo_while_the_project_is_read_is_part_of_the_restore_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, first, second = _two_chats(tmp_path)
    turn = second.capture("second", turn_id="turn-1", paths=("app.py",))

    adds = _once_before(
        monkeypatch, first, "write-tree", lambda: second.revert("second", turn.checkpoint_id)
    )
    baseline = first.ensure_baseline("first")

    assert target.read_text(encoding="utf-8") == "before\n"
    assert _saved_text(first, baseline, "app.py") == "before\n"
    assert len(adds) == 2


@pytest.mark.parametrize("command", ["ls-files", "add"])
def test_an_undo_that_was_cut_off_leaves_no_gap_in_another_chats_restore_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    target, first, second = _two_chats(tmp_path)
    turn = second.capture("second", turn_id="turn-1", paths=("app.py",))

    class EngineEnded(BaseException):
        pass

    def end_engine(*args: object, **kwargs: object) -> None:
        raise EngineEnded

    def cut_off_undo() -> None:
        monkeypatch.setattr(second, "_install_tree_entry_no_replace", end_engine)
        with pytest.raises(EngineEnded):
            second.revert("second", turn.checkpoint_id)
        assert not target.exists()

    _once_before(monkeypatch, first, command, cut_off_undo)
    baseline = first.ensure_baseline("first")

    assert target.read_text(encoding="utf-8") == "after\n"
    assert _saved_text(first, baseline, "app.py") == "after\n"


def test_two_engines_that_prepare_the_same_chat_share_one_restore_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _target, first, second = _two_chats(tmp_path)
    other: list[Any] = []

    _once_before(
        monkeypatch, first, "write-tree", lambda: other.append(second.ensure_baseline("first"))
    )

    assert first.ensure_baseline("first") == other[0]
    assert len(first.list("first")) == 1


def test_a_database_that_another_engine_holds_is_reported_as_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _target, first, _second = _two_chats(tmp_path)
    monkeypatch.setattr(change_ledger_module, "_BUSY_TIMEOUT_SECONDS", 0.05)
    holder = sqlite3.connect(first.database_path)
    try:
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(ChangeLedgerBusyError, match="Try again"):
            first.ensure_baseline("first")
    finally:
        holder.close()
    assert first.ensure_baseline("first").kind == "baseline"


def test_a_broken_database_is_a_checkpoint_error(tmp_path: Path) -> None:
    _target, first, _second = _two_chats(tmp_path)
    for path in first.storage_dir.glob("ledger.sqlite3*"):
        path.write_bytes(b"not a database" * 100)
    with pytest.raises(ChangeLedgerError, match="unavailable"):
        first.head("second")


@pytest.mark.parametrize("action", ["revert", "redo"])
def test_an_undo_that_ends_before_its_database_entry_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    target, _first, second = _two_chats(tmp_path)
    turn = second.capture("second", turn_id="turn-1", paths=("app.py",))
    if action == "redo":
        second.revert("second", turn.checkpoint_id)
    finish = second._finish_restore_locked

    def end_engine(db: Any) -> None:
        finish(db)
        raise RuntimeError("the engine ended")

    monkeypatch.setattr(second, "_finish_restore_locked", end_engine)
    with pytest.raises(RuntimeError, match="ended"):
        second.revert("second", turn.checkpoint_id) if action == "revert" else second.redo("second")
    monkeypatch.undo()

    restarted = _ledger(target.parent, tmp_path / "external")

    assert restarted.head("second").kind == action
    assert target.read_text(encoding="utf-8") == ("before\n" if action == "revert" else "after\n")
    if action == "revert":
        restarted.redo("second")
        assert target.read_text(encoding="utf-8") == "after\n"


def _alysis_step(
    ledger: ChangeLedger, turn: TurnFiles, paths: tuple[str, ...], change: Callable[[], object]
) -> None:
    ledger.save_outside_changes("chat", turn)
    change()
    ledger.note_left("chat", turn, paths)


def _undo(ledger: ChangeLedger, turn: TurnFiles) -> Checkpoint:
    checkpoint = ledger.capture_turn("chat", turn, turn_id="turn")
    assert checkpoint is not None
    ledger.revert("chat", checkpoint.checkpoint_id)
    return checkpoint


@pytest.mark.parametrize("git", [True, False])
def test_an_undo_keeps_what_the_person_changed_between_two_messages(
    tmp_path: Path, git: bool
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if git:
        subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    notes = workspace / "σημειώσεις.txt"
    notes.write_text("one\ntwo\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")

    notes.write_text("one\ntwo\nmine\n", encoding="utf-8")
    own = workspace / "own.txt"
    own.write_text("own\n", encoding="utf-8")
    turn = TurnFiles()
    _alysis_step(
        ledger, turn, (notes.name,), lambda: notes.write_text("ONE\ntwo\nmine\n", encoding="utf-8")
    )
    _alysis_step(
        ledger, turn, ("own.txt",), lambda: own.write_text("own, changed\n", encoding="utf-8")
    )
    _undo(ledger, turn)

    assert notes.read_text(encoding="utf-8") == "one\ntwo\nmine\n"
    assert own.read_text(encoding="utf-8") == "own\n"
    ledger.redo("chat")
    assert notes.read_text(encoding="utf-8") == "ONE\ntwo\nmine\n"


def test_an_undo_keeps_what_the_person_changed_while_alysis_worked(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in ("before.txt", "after.txt", "both.txt", "last.txt", "alysis.txt"):
        (workspace / name).write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")

    def write(name: str, text: str) -> Callable[[], object]:
        return lambda: (workspace / name).write_text(text, encoding="utf-8")

    turn = TurnFiles()
    _alysis_step(ledger, turn, ("alysis.txt",), write("alysis.txt", "alysis\n"))
    _alysis_step(ledger, turn, ("both.txt",), write("both.txt", "alysis\n"))
    write("before.txt", "mine\n")()
    write("both.txt", "alysis\nmine\n")()
    _alysis_step(ledger, turn, ("before.txt",), write("before.txt", "mine\nalysis\n"))
    _alysis_step(ledger, turn, ("both.txt",), write("both.txt", "alysis\nmine\nalysis\n"))
    _alysis_step(ledger, turn, ("last.txt",), write("last.txt", "alysis\n"))
    write("last.txt", "alysis\nmine\n")()
    checkpoint = _undo(ledger, turn)

    # The person's change came first, so only Alysis's part goes.
    assert (workspace / "before.txt").read_text(encoding="utf-8") == "mine\n"
    # It came on top of Alysis's, so the file stays.
    assert (workspace / "both.txt").read_text(encoding="utf-8") == "alysis\nmine\nalysis\n"
    assert (workspace / "last.txt").read_text(encoding="utf-8") == "alysis\nmine\n"
    assert ledger.files_left_out(checkpoint) == LeftOut(["both.txt", "last.txt"], [])
    assert (workspace / "alysis.txt").read_text(encoding="utf-8") == "start\n"

    # The next undo goes back to the files as they are now.
    turn = TurnFiles()
    _alysis_step(ledger, turn, ("both.txt",), write("both.txt", "again\n"))
    _undo(ledger, turn)
    assert (workspace / "both.txt").read_text(encoding="utf-8") == "alysis\nmine\nalysis\n"


def test_a_message_that_changed_nothing_leaves_the_last_undo_in_place(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("one\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")
    turn = TurnFiles()
    _alysis_step(ledger, turn, ("app.py",), lambda: target.write_text("two\n", encoding="utf-8"))
    changed = ledger.capture_turn("chat", turn, turn_id="turn-1")

    (workspace / "own.txt").write_text("own\n", encoding="utf-8")
    turn = TurnFiles()
    _alysis_step(ledger, turn, ("app.py",), lambda: None)

    assert ledger.capture_turn("chat", turn, turn_id="turn-2") is None
    assert turn.nothing_changed is True
    assert ledger.head("chat") == changed


def test_an_undo_puts_a_moved_folder_back(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "src" / "deep").mkdir(parents=True)
    (workspace / "src" / "deep" / "a.txt").write_text("a\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")
    turn = TurnFiles()
    _alysis_step(
        ledger, turn, ("src", "lib"), lambda: (workspace / "src").rename(workspace / "lib")
    )
    ledger.save_outside_changes("chat", turn)
    _undo(ledger, turn)

    assert (workspace / "src" / "deep" / "a.txt").read_text(encoding="utf-8") == "a\n"
    assert not (workspace / "lib" / "deep" / "a.txt").exists()


def test_a_file_someone_is_writing_to_does_not_stop_the_others_from_being_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log, notes = workspace / "log.txt", workspace / "notes.txt"
    for path in (log, notes):
        path.write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")
    log.write_text("1\n", encoding="utf-8")
    notes.write_text("mine\n", encoding="utf-8")
    git = ledger._git

    def busy(args: list[str], **options: object) -> object:
        if args[0] == "add":
            with log.open("a", encoding="utf-8") as stream:
                stream.write("more\n")
        return git(args, **options)

    monkeypatch.setattr(ledger, "_git", busy)
    turn = TurnFiles()
    _alysis_step(
        ledger, turn, ("notes.txt",), lambda: notes.write_text("alysis\n", encoding="utf-8")
    )
    _undo(ledger, turn)

    assert "log.txt" in turn.shared
    assert notes.read_text(encoding="utf-8") == "mine\n"


@pytest.mark.parametrize("text", [b"a\r\nb\r\n", b"a\nb\n"])
def test_an_undo_works_whatever_the_projects_line_ending_rules_say(
    tmp_path: Path, text: bytes
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".gitattributes").write_text("* text=auto\n*.bat eol=crlf\n", encoding="utf-8")
    for name in ("a.txt", "a.bat"):
        (workspace / name).write_bytes(text)
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")
    turn = TurnFiles()

    def change() -> None:
        for name in ("a.txt", "a.bat"):
            (workspace / name).write_bytes(b"new " + text)

    _alysis_step(ledger, turn, ("a.txt", "a.bat"), change)
    _undo(ledger, turn)

    assert (workspace / "a.txt").read_bytes() == text
    assert (workspace / "a.bat").read_bytes() == text


@pytest.mark.skipif(os.name == "nt", reason="Windows allows no star in a name")
def test_a_file_name_is_never_a_pattern(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in ("*.txt", "own.txt"):
        (workspace / name).write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")
    for name in ("*.txt", "own.txt"):
        (workspace / name).write_text("changed\n", encoding="utf-8")

    turn = ledger.capture("chat", turn_id="turn", paths=("*.txt",))

    assert [record.path for record in turn.changes] == ["*.txt"]


def test_files_a_checkpoint_never_saves_are_not_called_changed_by_others(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".gitignore").write_text("build/\n", encoding="utf-8")
    (workspace / "gone.txt").write_text("gone\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external", max_file_bytes=100)
    ledger.ensure_baseline("chat")
    turn = TurnFiles()

    def change() -> None:
        (workspace / "build").mkdir()
        (workspace / "build" / "out.txt").write_text("out\n", encoding="utf-8")
        (workspace / "large.txt").write_text("x" * 200, encoding="utf-8")
        (workspace / "small.txt").write_text("small\n", encoding="utf-8")
        (workspace / "gone.txt").unlink()

    _alysis_step(ledger, turn, ("build/out.txt", "large.txt", "small.txt", "gone.txt"), change)
    checkpoint = _undo(ledger, turn)

    assert set(checkpoint.omitted_paths) >= {"build/", "large.txt"}
    assert "gone.txt" not in checkpoint.omitted_paths
    assert ledger.files_left_out(checkpoint) == LeftOut([], ["large.txt"])
    assert (workspace / "gone.txt").read_text(encoding="utf-8") == "gone\n"
    assert not (workspace / "small.txt").exists()


def test_a_file_too_large_for_a_checkpoint_is_never_read(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in ("video.bin", "φάκελος/raw.bin"):
        (workspace / name).parent.mkdir(exist_ok=True)
        (workspace / name).write_bytes(b"x" * 200)
    (workspace / "small.txt").write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external", max_file_bytes=100)
    ledger.ensure_baseline("chat")
    turn = TurnFiles()
    opened: set[str] = set()
    plain_open = Path.open

    def noted(path: Path, mode: str = "r", *args, **kwargs):
        if "r" in mode:
            opened.add(path.name)
        return plain_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", noted)

    def change() -> None:
        for name in ("video.bin", "φάκελος/raw.bin"):
            (workspace / name).write_bytes(b"y" * 300)
        (workspace / "small.txt").write_text("changed\n", encoding="utf-8")

    _alysis_step(ledger, turn, ("video.bin", "φάκελος", "small.txt"), change)
    # The person goes on with one of them.
    (workspace / "video.bin").write_bytes(b"z" * 400)
    checkpoint = _undo(ledger, turn)

    assert "small.txt" in opened and not opened & {"video.bin", "raw.bin"}
    assert turn.shared == {"video.bin"}
    assert ledger.files_left_out(checkpoint) == LeftOut([], ["video.bin", "φάκελος/raw.bin"])
    assert (workspace / "small.txt").read_text(encoding="utf-8") == "start\n"
    assert (workspace / "video.bin").read_bytes() == b"z" * 400


def test_a_large_file_is_told_apart_without_loading_it_whole(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    large = workspace / "large.bin"
    large.write_bytes(os.urandom(1024) * 20 * 1024 + b"end")
    ledger = _ledger(workspace, tmp_path / "external")

    tracemalloc.start()
    try:
        identity = ledger._path_identity(large)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert identity == ("100644", ledger._blob_oid(large.read_bytes()))
    assert peak < 5 * 1024 * 1024


def test_a_deleted_folder_stands_for_its_files_and_not_for_its_namesakes(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    for name in ("α/β/one.txt", "α/two.txt", "α.txt", "αβ/three.txt", "new/four.txt"):
        (workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (workspace / name).write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")
    turn = TurnFiles()

    def change() -> None:
        shutil.rmtree(workspace / "α")
        (workspace / "new" / "five.txt").write_text("five\n", encoding="utf-8")

    _alysis_step(ledger, turn, ("α", "new"), change)

    files = {"α", "α/β/one.txt", "α/two.txt", "new", "new/four.txt", "new/five.txt"}
    assert turn.left.keys() == files


def test_an_undo_keeps_what_another_chat_wrote_while_a_command_ran(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in ("theirs.txt", "both.txt", "ours.txt", "undone.txt"):
        (workspace / name).write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    other = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")
    other.ensure_baseline("other")

    def write(name: str, text: str) -> None:
        (workspace / name).parent.mkdir(exist_ok=True)
        (workspace / name).write_text(text, encoding="utf-8")

    def other_chat_writes(names: tuple[str, ...]) -> Checkpoint:
        theirs = TurnFiles()
        for name in names:
            other.save_outside_changes("other", theirs, paths=[name])
            write(name, "other chat\n")
            other.note_left("other", theirs, [name])
        saved = other.capture_turn("other", theirs, turn_id="turn")
        assert saved is not None
        return saved

    before = other_chat_writes(("undone.txt",))

    def command() -> None:
        other.revert("other", before.checkpoint_id)
        other_chat_writes(("theirs.txt", "both.txt", "φάκελος/new.txt"))
        write("both.txt", "other chat\ncommand\n")
        write("ours.txt", "command\n")

    turn = TurnFiles()
    changed = ("theirs.txt", "both.txt", "ours.txt", "undone.txt", "φάκελος/new.txt")
    _alysis_step(ledger, turn, changed, command)
    # Changed on top of what the other chat wrote, and known to be there: Alysis's own part.
    ledger.save_outside_changes("chat", turn, paths=["theirs.txt"])
    write("theirs.txt", "other chat\nalysis\n")
    ledger.note_left("chat", turn, ["theirs.txt"])
    checkpoint = _undo(ledger, turn)

    def text(name: str) -> str:
        return (workspace / name).read_text(encoding="utf-8")

    assert text("ours.txt") == "start\n"
    assert text("theirs.txt") == "other chat\n"
    assert text("φάκελος/new.txt") == "other chat\n"
    assert text("undone.txt") == "start\n"
    assert text("both.txt") == "other chat\ncommand\n"
    assert ledger.files_left_out(checkpoint) == LeftOut(["both.txt"], [])


def test_in_a_project_too_large_to_look_at_an_undo_leaves_what_it_cannot_tell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    names = ("command.txt", "named.txt", "named-and-mine.txt", "refused.txt")
    for name in names:
        (workspace / name).write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")
    monkeypatch.setattr(change_ledger_module, "_LOOK_SECONDS", 0.0)
    looks: list[object] = []
    look = ledger._look_at_project
    monkeypatch.setattr(
        ledger, "_look_at_project", lambda *arguments: looks.append(None) or look(*arguments)
    )

    def write(name: str, text: str) -> Callable[[], object]:
        return lambda: (workspace / name).write_text(text, encoding="utf-8")

    (workspace / "command.txt").write_text("mine\n", encoding="utf-8")
    turn = TurnFiles()
    for name in names[1:3]:
        ledger.save_outside_changes("chat", turn, paths=[name])
        write(name, "alysis\n")()
        ledger.note_left("chat", turn, [name])
    ledger.save_outside_changes("chat", turn, paths=["refused.txt"])
    write("named-and-mine.txt", "alysis\nmine\n")()
    write("refused.txt", "mine\n")()
    _alysis_step(ledger, turn, names, lambda: [write(name, "command\n")() for name in names])
    _alysis_step(ledger, turn, ("named.txt",), write("named.txt", "command again\n"))
    checkpoint = _undo(ledger, turn)

    # One look that takes too long is enough for one message.
    assert len(looks) == 1
    assert (workspace / "named.txt").read_text(encoding="utf-8") == "start\n"
    assert ledger.files_left_out(checkpoint) == LeftOut(["command.txt", "named-and-mine.txt"], [])
    assert (workspace / "refused.txt").read_text(encoding="utf-8") == "mine\n"


def test_an_undo_works_after_a_folder_became_a_link(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    folder = workspace / "σελίδες"
    folder.mkdir(parents=True)
    (folder / "one.txt").write_text("one\n", encoding="utf-8")
    notes = workspace / "notes.txt"
    notes.write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")

    moved = tmp_path / "elsewhere"
    folder.rename(moved)
    try:
        folder.symlink_to(moved, target_is_directory=True)
    except OSError:
        pytest.skip("This computer does not allow links.")
    (moved / "one.txt").write_text("one, edited\n", encoding="utf-8")
    for text in ("alysis\n", "alysis again\n"):
        turn = TurnFiles()
        ledger.save_outside_changes("chat", turn)
        _alysis_step(
            ledger, turn, ("notes.txt",), lambda text=text: notes.write_text(text, encoding="utf-8")
        )
        checkpoint = ledger.capture_turn("chat", turn, turn_id="turn-1")
    assert checkpoint is not None
    assert [change.path for change in checkpoint.changes] == ["notes.txt"]
    ledger.revert("chat", checkpoint.checkpoint_id)

    assert notes.read_text(encoding="utf-8") == "alysis\n"
    assert folder.is_symlink()
    assert (moved / "one.txt").read_text(encoding="utf-8") == "one, edited\n"


def test_an_undo_never_goes_back_to_an_older_copy_of_a_file_that_grew_too_large(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    data, notes = workspace / "data.txt", workspace / "notes.txt"
    data.write_text("small\n", encoding="utf-8")
    notes.write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external", max_file_bytes=64, max_snapshot_bytes=4096)
    ledger.ensure_baseline("chat")

    data.write_text("mine " * 20, encoding="utf-8")
    turn = TurnFiles()
    for path in (data, notes):
        _alysis_step(
            ledger,
            turn,
            (path.name,),
            lambda path=path: path.write_text("alysis\n", encoding="utf-8"),
        )
    checkpoint = _undo(ledger, turn)

    assert notes.read_text(encoding="utf-8") == "start\n"
    assert data.read_text(encoding="utf-8") == "alysis\n"
    assert "data.txt" in [name for names in ledger.files_left_out(checkpoint) for name in names]


def test_a_file_that_goes_away_while_the_project_is_saved_does_not_cost_the_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    notes, passing = workspace / "notes.txt", workspace / "passing.tmp"
    notes.write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")
    notes.write_text("mine\n", encoding="utf-8")
    passing.write_text("for a moment\n", encoding="utf-8")
    git = ledger._git

    def goes_away(args: list[str], **options: Any) -> Any:
        if args[0] == "add":
            passing.unlink(missing_ok=True)
        return git(args, **options)

    monkeypatch.setattr(ledger, "_git", goes_away)
    turn = TurnFiles()
    ledger.save_outside_changes("chat", turn)
    _alysis_step(
        ledger, turn, ("notes.txt",), lambda: notes.write_text("alysis\n", encoding="utf-8")
    )
    _undo(ledger, turn)

    assert notes.read_text(encoding="utf-8") == "mine\n"


@pytest.mark.parametrize("letter", ["a", "λ", "文"])
def test_a_name_as_long_as_the_file_system_allows_is_undone_too(
    tmp_path: Path, letter: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # Windows counts characters, the other systems bytes.
    size = 1 if os.name == "nt" else len(letter.encode())
    changed, deleted = (first + letter * (200 // size) + "x" * 40 + ".txt" for first in "cd")
    for name in (changed, deleted):
        (workspace / name).write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("session-1")
    (workspace / changed).write_text("after\n", encoding="utf-8")
    (workspace / deleted).unlink()
    turn = ledger.capture("session-1", turn_id="turn-1", message="change", paths=(changed, deleted))

    ledger.revert("session-1", turn.checkpoint_id)
    assert {p.name: p.read_text(encoding="utf-8") for p in workspace.iterdir()} == {
        changed: "before\n",
        deleted: "before\n",
    }
    ledger.redo("session-1")
    assert [p.read_text(encoding="utf-8") for p in workspace.iterdir()] == ["after\n"]


@pytest.mark.parametrize("brief", [True, False])
def test_files_that_changed_while_a_command_ran_can_be_undone_one_by_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, brief: bool
) -> None:
    if not brief:
        monkeypatch.setattr(change_ledger_module, "_BRIEF_COMMAND_NS", 0)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    names = ("named.txt", "command.txt", "worked-on.txt", "later.txt")
    for name in names:
        (workspace / name).write_text("start\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    ledger.ensure_baseline("chat")

    def write(name: str, text: str) -> None:
        (workspace / name).write_text(text, encoding="utf-8")

    def text(name: str) -> str:
        return (workspace / name).read_text(encoding="utf-8")

    def look() -> dict[str, tuple[int, int]]:
        found = {path.name: path.stat() for path in workspace.iterdir()}
        return {name: (stat.st_size, stat.st_mtime_ns) for name, stat in found.items()}

    turn = TurnFiles()
    for name in ("named.txt", "later.txt"):
        ledger.save_outside_changes("chat", turn, paths=[name])
        write(name, "alysis\n")
        ledger.note_left("chat", turn, [name])
    write("worked-on.txt", "mine\n")
    ledger.save_outside_changes("chat", turn, project=look())
    write("command.txt", "command\n")
    write("worked-on.txt", "mine\nwho knows\n")
    write("νέο.txt", "who knows\n")
    ledger.note_left("chat", turn, ["command.txt", "worked-on.txt", "νέο.txt"])
    checkpoint = ledger.capture_turn("chat", turn, turn_id="turn")
    assert checkpoint is not None
    assert ledger.changed_during_commands(checkpoint) == {
        "command.txt": not brief,
        "worked-on.txt": True,
        "νέο.txt": not brief,
    }

    # A file changed again after the message no longer stands in the way of the others.
    write("later.txt", "alysis\nmine\n")
    assert ledger.edited_since(checkpoint) == ["later.txt"]
    with pytest.raises(ChangeLedgerError, match="Choose files"):
        ledger.revert("chat", checkpoint.checkpoint_id, only=["named.txt", "other.txt"])
    undone = ledger.revert("chat", checkpoint.checkpoint_id, only=["named.txt", "command.txt"])
    assert [text(name) for name in names] == ["start\n", "start\n", "mine\nwho knows\n"] + [
        "alysis\nmine\n"
    ]
    assert text("νέο.txt") == "who knows\n"

    write("command.txt", "mine\n")
    assert ledger.edited_since(undone) == ["command.txt"]
    redone = ledger.redo("chat", only=["named.txt"])
    assert [text("named.txt"), text("command.txt")] == ["alysis\n", "mine\n"]
    ledger.revert("chat", redone.checkpoint_id)
    assert [text("named.txt"), text("command.txt")] == ["start\n", "mine\n"]
    assert text("νέο.txt") == "who knows\n"


def test_restore_points_start_git_only_as_often_as_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Starting Git takes seconds on a busy Windows computer, and nothing else runs meanwhile."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "Γειά ? σου.txt").write_text("one\n", encoding="utf-8")
    (workspace / "gone.txt").write_text("one\n", encoding="utf-8")
    started: list[str] = []
    run_git = ChangeLedger._run_git

    def counting(self: ChangeLedger, args: list[str], **kwargs: Any) -> Any:
        started.append(args[0])
        return run_git(self, args, **kwargs)

    monkeypatch.setattr(ChangeLedger, "_run_git", counting)
    ledger = _ledger(workspace, tmp_path / "external")
    assert started == ["init", "rev-parse"]
    started.clear()
    ledger.ensure_baseline("session")
    saving = ["ls-files", "ls-files", "add", "write-tree", "commit-tree", "diff-tree", "update-ref"]
    assert started == ["for-each-ref", *saving]

    (workspace / "Γειά ? σου.txt").write_text("two\n", encoding="utf-8")
    (workspace / "gone.txt").unlink()
    (workspace / "new.txt").write_text("new\n", encoding="utf-8")
    ledger = _ledger(workspace, tmp_path / "external")
    started.clear()
    changed = ledger.capture(
        "session", turn_id="turn", paths=["Γειά ? σου.txt", "gone.txt", "new.txt"]
    )
    assert started == ["for-each-ref", "read-tree", *saving[:2], "update-index", *saving[2:]]
    assert {(change.path, change.status) for change in changed.changes} == {
        ("Γειά ? σου.txt", "M"),
        ("gone.txt", "D"),
        ("new.txt", "A"),
    }
