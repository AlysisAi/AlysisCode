"""The engine's own Git on Windows computers without one (windows_toolchain)."""

from __future__ import annotations

import os
import shutil
import subprocess
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Lock

import pytest

from alysis_code import windows_toolchain
from alysis_code.windows_toolchain import add_bundled_git_to_path


def test_bundle_checks_are_bounded_and_revalidate_every_file(tmp_path, monkeypatch):
    from alysis_code import windows_sandbox

    files = {}
    for i in range(12):
        name = f"file-{i}"
        data = name.encode()
        (tmp_path / name).write_bytes(data)
        files[name] = sha256(data).hexdigest()

    check_path = windows_sandbox._local_path
    rendezvous = Barrier(2)
    lock = Lock()
    seen = []
    active = peak = 0

    def checked(path, *, directory):
        nonlocal active, peak
        assert directory is False
        with lock:
            seen.append(path.name)
            active += 1
            peak = max(peak, active)
        try:
            if path.name in ("file-0", "file-1"):
                rendezvous.wait(timeout=10)
            return check_path(path, directory=False)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(windows_sandbox, "_local_path", checked)
    windows_toolchain._verify_bundled_git_files(tmp_path, files)
    assert sorted(seen) == sorted(files)
    assert 2 <= peak <= 4
    assert active == 0

    (tmp_path / "file-0").write_bytes(b"changed")
    with pytest.raises(ValueError, match="integrity check failed: file-0"):
        windows_toolchain._verify_bundled_git_files(tmp_path, files)
    assert active == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows bundles its own verified Git")
def test_real_bundled_git_can_create_restore_points_without_system_git(tmp_path, monkeypatch):
    from alysis_code.ide.change_ledger import ChangeLedger

    no_git = tmp_path / "empty-path"
    no_git.mkdir()
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("original\n", encoding="utf-8")
    monkeypatch.setenv("PATH", str(no_git))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "engine-data"))
    commands = add_bundled_git_to_path()
    assert commands is not None and (commands / "git.exe").is_file()
    ledger = ChangeLedger(workspace)
    baseline = ledger.ensure_baseline("without-system-git")
    assert baseline.commit_oid
    assert ledger.head("without-system-git").checkpoint_id == baseline.checkpoint_id
    assert (workspace / "notes.txt").read_text() == "original\n"


def _bundle(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "windows-git"
    (root / "cmd").mkdir(parents=True)
    return root / "cmd" / "git.exe", root


def test_without_git_the_bundled_git_goes_last_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git, root = _bundle(tmp_path)
    monkeypatch.setattr(windows_toolchain, "installed_tools", lambda: {"git": (git, root)})
    monkeypatch.setattr(windows_toolchain.shutil, "which", lambda name, path=None: None)
    existing = str(tmp_path / "system-bin")
    env = {"PATH": existing}
    assert add_bundled_git_to_path(env, windows=True) == git.parent
    assert env["PATH"].split(os.pathsep) == [existing, str(git.parent)]


def test_an_installed_git_is_left_as_the_one_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git, root = _bundle(tmp_path)
    monkeypatch.setattr(windows_toolchain, "installed_tools", lambda: {"git": (git, root)})
    monkeypatch.setattr(
        windows_toolchain.shutil,
        "which",
        lambda name, path=None: r"C:\Program Files\Git\cmd\git.exe",
    )
    env = {"PATH": r"C:\Program Files\Git\cmd"}
    assert add_bundled_git_to_path(env, windows=True) is None
    assert env == {"PATH": r"C:\Program Files\Git\cmd"}


def test_an_empty_explicit_path_does_not_search_the_ambient_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git, root = _bundle(tmp_path)
    monkeypatch.setattr(windows_toolchain, "installed_tools", lambda: {"git": (git, root)})
    seen: list[str | None] = []

    def which(name, path=None):
        seen.append(path)
        return None if path == "" else "ambient-git"

    monkeypatch.setattr(windows_toolchain.shutil, "which", which)
    env: dict[str, str] = {}
    assert add_bundled_git_to_path(env, windows=True) == git.parent
    assert seen == [""]
    assert env["PATH"] == str(git.parent)


def test_other_systems_and_an_altered_bundle_change_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = {"PATH": "/usr/bin"}
    assert add_bundled_git_to_path(env, windows=False) is None
    assert env == {"PATH": "/usr/bin"}

    def altered() -> dict[str, tuple[Path, Path]]:
        raise ValueError("Bundled Git file integrity check failed: cmd/git.exe")

    monkeypatch.setattr(windows_toolchain, "installed_tools", altered)
    monkeypatch.setattr(windows_toolchain.shutil, "which", lambda name, path=None: None)
    env = {"PATH": r"C:\Windows"}
    assert add_bundled_git_to_path(env, windows=True) is None
    assert env == {"PATH": r"C:\Windows"}


def _files_in(folder: Path) -> dict[str, str]:
    files = {"cmd/git.exe": b"program", "usr/share/Γειά.txt": b"text", "LICENSE.txt": b"terms"}
    for name, data in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    (folder / "bundle-manifest.json").write_bytes(b"{}")
    return {name: sha256(data).hexdigest() for name, data in files.items()}


@pytest.fixture
def full_checks(monkeypatch):
    """Counts the checks that read every file, and lets go of what a test held."""
    checks = []
    verify = windows_toolchain._verify_bundled_git_files

    def counted(root, files):
        checks.append(root)
        verify(root, files)

    monkeypatch.setattr(windows_toolchain, "_verify_bundled_git_files", counted)
    monkeypatch.setattr(windows_toolchain, "_checked_git", None)
    if os.name != "nt":
        # Only Windows can keep a file unwritable. The bookkeeping around it is the same.
        monkeypatch.setattr(
            windows_toolchain, "_open_unwritable", lambda path: os.open(path, os.O_RDONLY)
        )
    yield checks
    if windows_toolchain._checked_git is not None:
        windows_toolchain._checked_git.close()


def test_held_files_are_read_once(tmp_path, full_checks):
    files = _files_in(tmp_path)
    for _ in range(3):
        windows_toolchain._admit_bundled_git_files(tmp_path, files)
    assert len(full_checks) == 1


@pytest.mark.parametrize("content", [b"program", b"another program"])
def test_a_swapped_file_is_read_again(tmp_path_factory, full_checks, content):
    tmp_path, elsewhere = tmp_path_factory.mktemp("git"), tmp_path_factory.mktemp("elsewhere")
    files = _files_in(tmp_path)
    windows_toolchain._admit_bundled_git_files(tmp_path, files)
    # The held file lives on under another name while its path leads to a different one.
    (tmp_path / "cmd/git.exe").rename(elsewhere / "git.exe")
    (tmp_path / "cmd/git.exe").write_bytes(content)
    if content == b"program":
        windows_toolchain._admit_bundled_git_files(tmp_path, files)
    else:
        with pytest.raises(ValueError, match="integrity check failed"):
            windows_toolchain._admit_bundled_git_files(tmp_path, files)
        assert windows_toolchain._checked_git is None
    assert len(full_checks) == 2


@pytest.mark.parametrize("extra", ["cmd/added.dll", "new-folder/added.dll"])
def test_an_added_file_is_refused_while_the_others_are_held(tmp_path, full_checks, extra):
    files = _files_in(tmp_path)
    windows_toolchain._admit_bundled_git_files(tmp_path, files)
    (tmp_path / extra).parent.mkdir(exist_ok=True)
    (tmp_path / extra).write_bytes(b"library")
    with pytest.raises(ValueError, match="inventory changed"):
        windows_toolchain._admit_bundled_git_files(tmp_path, files)
    (tmp_path / extra).unlink()
    windows_toolchain._admit_bundled_git_files(tmp_path, files)
    assert len(full_checks) == 1


def _link_folder(link, target):
    """A junction on Windows, which every account can make; a symbolic link elsewhere."""
    if os.name == "nt":
        command = ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)]
        subprocess.run(command, check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_a_folder_swapped_for_a_link_is_refused(tmp_path_factory, full_checks):
    tmp_path, elsewhere = tmp_path_factory.mktemp("git"), tmp_path_factory.mktemp("elsewhere")
    files = _files_in(tmp_path)
    windows_toolchain._admit_bundled_git_files(tmp_path, files)
    # Windows moves no folder that holds open files, but it moves the files one by one. The
    # pinned paths then still lead to the very files that are held, only through a link.
    folder, moved = tmp_path / "cmd", elsewhere / "cmd"
    moved.mkdir()
    for path in list(folder.iterdir()):
        path.rename(moved / path.name)
    folder.rmdir()
    _link_folder(folder, moved)
    try:
        assert windows_toolchain._checked_git is not None
        with pytest.raises(ValueError, match="contains a link"):
            windows_toolchain._admit_bundled_git_files(tmp_path, files)
    finally:
        os.unlink(folder)


def test_a_file_that_cannot_be_held_is_read_every_time(tmp_path, full_checks, monkeypatch):
    files = _files_in(tmp_path)
    hold = windows_toolchain._open_unwritable
    monkeypatch.setattr(
        windows_toolchain,
        "_open_unwritable",
        lambda path: None if path.name == "LICENSE.txt" else hold(path),
    )
    for _ in range(2):
        windows_toolchain._admit_bundled_git_files(tmp_path, files)
    assert len(full_checks) == 2
    assert windows_toolchain._checked_git is None


def test_files_are_opened_side_by_side(tmp_path, full_checks, monkeypatch):
    files = _files_in(tmp_path)
    hold = windows_toolchain._open_unwritable
    # Passes only while every file is being opened at the same moment.
    together = Barrier(len(files), timeout=10)

    def opened(path):
        together.wait()
        return hold(path)

    monkeypatch.setattr(windows_toolchain, "_open_unwritable", opened)
    windows_toolchain._admit_bundled_git_files(tmp_path, files)
    assert set(windows_toolchain._checked_git._held) == set(files)


@pytest.mark.skipif(os.name != "nt", reason="Only Windows can keep a file unwritable")
def test_windows_keeps_held_files_unwritable_by_every_name(tmp_path, full_checks):
    files = _files_in(tmp_path)
    second_name = tmp_path.with_name(tmp_path.name + "-second-name")
    os.link(tmp_path / "cmd/git.exe", second_name)
    windows_toolchain._admit_bundled_git_files(tmp_path, files)
    for name in (tmp_path / "cmd/git.exe", second_name):
        with pytest.raises(PermissionError):
            name.write_bytes(b"changed")
        assert name.read_bytes() == b"program"
    # A writer that was there first keeps the files from counting as held.
    windows_toolchain._checked_git.close()
    windows_toolchain._checked_git = None
    with open(second_name, "ab"):
        windows_toolchain._admit_bundled_git_files(tmp_path, files)
    assert windows_toolchain._checked_git is None
    # An update can replace held files, and a removal can delete their folder.
    windows_toolchain._admit_bundled_git_files(tmp_path, files)
    assert windows_toolchain._checked_git is not None
    (tmp_path / "cmd/git.exe").rename(tmp_path / "old.exe")
    shutil.rmtree(tmp_path)
    assert not tmp_path.exists()
