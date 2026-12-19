"""Each user's Bubblewrap /etc files live where no other user and no command can change them."""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from alysis_code import bwrap_etc, sandbox_runner
from alysis_code.server import worker_runner

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Bubblewrap runs only on Linux")

ETC_FILES = ("passwd", "group", "nsswitch.conf", "hosts", "resolv.conf")
NOBODY = 65534


class _OwnedBySomeoneElse:
    """The os module as bwrap_etc sees it, with some paths owned by another user."""

    def __init__(self, *paths: Path, uid: int, inside: Path | None = None) -> None:
        self.paths = {os.path.abspath(path) for path in paths}
        self.uid = uid
        # Everything made in this folder, as on NFS with root's owner changed.
        self.inside = None if inside is None else Path(os.path.abspath(inside))

    def __getattr__(self, name):
        return getattr(os, name)

    def _theirs(self, path) -> bool:
        absolute = os.path.abspath(path)
        if absolute in self.paths:
            return True
        return self.inside is not None and self.inside in Path(absolute).parents

    def lstat(self, path, *args, **kwargs):
        info = os.lstat(path, *args, **kwargs)
        if not self._theirs(path):
            return info
        fields = list(info[:10])
        fields[4] = self.uid
        return os.stat_result(fields)


@pytest.fixture(autouse=True)
def fresh_process_state(monkeypatch, tmp_path):
    monkeypatch.setattr(bwrap_etc, "_fallback_dirs", {})
    # Never the real data folder, should a test fall back to it.
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(tmp_path / "alysis-data"))


@pytest.fixture
def temp_root(monkeypatch, tmp_path):
    root = tmp_path / "tmp"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(root))
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(root)])
    return root.resolve()


def _other_uid() -> int:
    return NOBODY if os.geteuid() != NOBODY else NOBODY - 1


def _usual_base(root: Path) -> Path:
    return root / f"alysis-code-{os.geteuid()}"


def _assert_private(etc_dir: Path) -> None:
    for directory in (etc_dir, etc_dir.parent, etc_dir.parent.parent):
        info = os.lstat(directory)
        assert stat.S_ISDIR(info.st_mode)
        assert info.st_uid == os.geteuid()
        assert stat.S_IMODE(info.st_mode) == 0o700
    for name in ETC_FILES:
        info = os.lstat(etc_dir / name)
        assert stat.S_ISREG(info.st_mode)
        assert info.st_uid == os.geteuid()
        assert stat.S_IMODE(info.st_mode) == 0o644


def _plant(directory: Path, content: str = "attacker\n") -> None:
    directory.mkdir(parents=True)
    for name in ETC_FILES:
        (directory / name).write_text(content)


def _tree(directory: Path) -> dict[str, str]:
    return {
        os.fspath(path.relative_to(directory)): path.read_text()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def test_files_live_in_a_folder_only_this_user_can_change(temp_root):
    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert etc_dir == _usual_base(temp_root) / "bwrap-etc" / "off"
    _assert_private(etc_dir)
    uid, gid = os.getuid(), os.getgid()
    passwd = (etc_dir / "passwd").read_text()
    assert passwd.startswith("root:x:0:0:")
    assert (f"user:x:{uid}:{gid}:" in passwd) is (uid != 0)
    assert (etc_dir / "resolv.conf").read_text() == ""
    assert "hosts: files dns" in (etc_dir / "nsswitch.conf").read_text()


def test_unchanged_files_are_kept_and_modes_get_their_own_folder(temp_root):
    first = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())
    inode = os.lstat(first / "passwd").st_ino

    assert bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=()) == first
    assert os.lstat(first / "passwd").st_ino == inode
    online = bwrap_etc.ensure_minimal_etc_dir(network="on", sandbox_folders=())
    assert online == first.parent / "on"
    _assert_private(online)


def test_a_folder_this_user_left_open_is_tightened(temp_root):
    base = _usual_base(temp_root)
    base.mkdir(mode=0o700)
    base.chmod(0o755)

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert etc_dir.parent.parent == base
    _assert_private(etc_dir)


def test_a_folder_left_by_another_user_is_not_used(monkeypatch, temp_root):
    base = _usual_base(temp_root)
    planted = base / "bwrap-etc" / "off"
    _plant(planted)
    for directory in (base, base / "bwrap-etc", planted):
        directory.chmod(0o700)
    before = _tree(base)
    with monkeypatch.context() as patched:
        patched.setattr(bwrap_etc, "os", _OwnedBySomeoneElse(base, uid=_other_uid()))
        etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert not etc_dir.is_relative_to(base)
    assert etc_dir.parent.parent.parent == temp_root
    assert etc_dir.parent.parent.name.startswith(f"alysis-code-{os.geteuid()}-")
    _assert_private(etc_dir)
    assert "attacker" not in (etc_dir / "passwd").read_text()
    assert _tree(base) == before


def test_a_folder_others_can_write_to_is_not_used(temp_root):
    base = _usual_base(temp_root)
    planted = base / "bwrap-etc" / "off"
    _plant(planted)
    base.chmod(0o777)
    before = _tree(base)

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert not etc_dir.is_relative_to(base)
    _assert_private(etc_dir)
    assert _tree(base) == before
    assert stat.S_IMODE(base.stat().st_mode) == 0o777


@pytest.mark.parametrize("planted_as", ["symlink to a folder", "dangling symlink", "file"])
def test_something_planted_at_the_usual_path_is_not_followed(temp_root, tmp_path, planted_as):
    base = _usual_base(temp_root)
    target = tmp_path / "attacker"
    if planted_as == "symlink to a folder":
        _plant(target / "bwrap-etc" / "off")
        base.symlink_to(target, target_is_directory=True)
    elif planted_as == "dangling symlink":
        base.symlink_to(target)
    else:
        base.write_text("attacker\n")
    before = _tree(target) if target.exists() else None

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert not etc_dir.is_relative_to(base)
    assert not etc_dir.resolve().is_relative_to(target)
    _assert_private(etc_dir)
    if before is None:
        assert not target.exists()
    else:
        assert _tree(target) == before
    assert base.is_symlink() or base.read_text() == "attacker\n"


def test_a_planted_link_inside_the_folder_is_replaced_not_written_through(temp_root, tmp_path):
    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())
    outside = tmp_path / "outside-hosts"
    outside.write_text("10.0.0.1 example.com\n")
    (etc_dir / "hosts").unlink()
    (etc_dir / "hosts").symlink_to(outside)

    assert bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=()) == etc_dir

    assert outside.read_text() == "10.0.0.1 example.com\n"
    assert not (etc_dir / "hosts").is_symlink()
    assert (etc_dir / "hosts").read_text() == "127.0.0.1 localhost\n::1 localhost\n"


def test_one_replacement_folder_per_process(temp_root):
    base = _usual_base(temp_root)
    base.symlink_to(temp_root / "missing")

    first = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())
    assert bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=()) == first
    assert bwrap_etc.ensure_minimal_etc_dir(network="on", sandbox_folders=()).parent == first.parent
    assert len([p for p in temp_root.iterdir() if p.name.startswith("alysis-code-")]) == 2


def test_a_temporary_folder_others_can_change_is_skipped(monkeypatch, tmp_path):
    open_root = tmp_path / "open"
    open_root.mkdir()
    open_root.chmod(0o777)
    safe_root = tmp_path / "safe"
    safe_root.mkdir(mode=0o700)
    monkeypatch.setattr(
        bwrap_etc, "_temp_roots", lambda: [os.fspath(open_root), os.fspath(safe_root)]
    )

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert etc_dir.is_relative_to(safe_root.resolve())
    assert list(open_root.iterdir()) == []


def test_a_sticky_temporary_folder_like_tmp_is_used(monkeypatch, tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(shared)])

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert etc_dir == _usual_base(shared.resolve()) / "bwrap-etc" / "off"
    _assert_private(etc_dir)


def test_a_temporary_folder_owned_by_another_user_is_skipped(monkeypatch, tmp_path):
    theirs = tmp_path / "theirs"
    theirs.mkdir(mode=0o700)
    safe_root = tmp_path / "safe"
    safe_root.mkdir(mode=0o700)
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(theirs), os.fspath(safe_root)])
    monkeypatch.setattr(bwrap_etc, "os", _OwnedBySomeoneElse(theirs.resolve(), uid=_other_uid()))

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert etc_dir.is_relative_to(safe_root.resolve())
    assert list(theirs.iterdir()) == []


def test_the_data_folder_is_used_when_no_temporary_folder_is_safe(monkeypatch, tmp_path):
    open_root = tmp_path / "open"
    open_root.mkdir()
    open_root.chmod(0o777)
    data = tmp_path / "data"
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(open_root)])
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(data))

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert etc_dir == data.resolve() / f"alysis-code-{os.geteuid()}" / "bwrap-etc" / "off"
    _assert_private(etc_dir)


def test_no_safe_folder_is_a_clear_error(monkeypatch, tmp_path):
    open_root = tmp_path / "open"
    open_root.mkdir()
    open_root.chmod(0o777)
    data = open_root / "data"
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(open_root)])
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(data))

    with pytest.raises(PermissionError, match="Set TMPDIR"):
        bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())
    assert [p.name for p in open_root.iterdir()] == ["data"]


def test_invalid_network_mode_is_rejected(temp_root):
    with pytest.raises(ValueError):
        bwrap_etc.ensure_minimal_etc_dir(network="host", sandbox_folders=())


# Folders that sandboxed commands are given. Bubblewrap mounts the files by
# name, so a command that can change their folder could replace one with a link
# to any host file, and the next command would read that file as /etc/hosts.


@pytest.fixture
def two_temp_roots(monkeypatch, tmp_path):
    """A project with TMPDIR inside it, then a temporary folder outside every project."""
    project = tmp_path / "work" / "project"
    inside = project / ".tmp"
    inside.mkdir(parents=True, mode=0o700)
    outside = tmp_path / "tmp"
    outside.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(inside))
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(inside), os.fspath(outside)])
    return project.resolve(), inside.resolve(), outside.resolve()


@pytest.mark.parametrize(
    "given",
    ["the project", "a folder holding the project", "the project by a link"],
)
def test_a_temporary_folder_inside_a_granted_folder_is_not_used(two_temp_roots, tmp_path, given):
    project, inside, outside = two_temp_roots
    folder = {
        "the project": project,
        "a folder holding the project": project.parent,
        "the project by a link": tmp_path / "link",
    }[given]
    if given == "the project by a link":
        folder.symlink_to(project, target_is_directory=True)

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=[folder])

    assert etc_dir == _usual_base(outside) / "bwrap-etc" / "off"
    _assert_private(etc_dir)
    assert list(inside.iterdir()) == []


def test_a_replacement_folder_inside_a_granted_folder_is_not_used(two_temp_roots, tmp_path):
    project, inside, outside = two_temp_roots
    _usual_base(inside).symlink_to(tmp_path / "missing")
    first = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())
    assert first.parent.parent.parent == inside

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=[project])

    assert etc_dir == _usual_base(outside) / "bwrap-etc" / "off"


def test_the_data_folder_inside_a_granted_folder_is_not_used(monkeypatch, tmp_path):
    project = tmp_path / "project"
    inside = project / ".tmp"
    inside.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(inside)])
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(project / "data"))

    with pytest.raises(PermissionError, match="outside the folders that sandboxed commands"):
        bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=[project])
    assert list(inside.iterdir()) == []
    assert not any(project.rglob("bwrap-etc"))


def test_a_new_folder_that_is_not_private_either_is_tried_once(monkeypatch, temp_root, caplog):
    # Root on NFS with its owner changed, FAT or some FUSE file systems.
    data = temp_root.parent / "data"
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(data))
    monkeypatch.setattr(bwrap_etc, "os", _OwnedBySomeoneElse(uid=_other_uid(), inside=temp_root))
    caplog.set_level(logging.WARNING, logger=bwrap_etc.__name__)

    chosen = [
        bwrap_etc.ensure_minimal_etc_dir(network=network, sandbox_folders=())
        for network in ("off", "off", "on")
    ]

    base = data.resolve() / f"alysis-code-{os.geteuid()}" / "bwrap-etc"
    assert chosen == [base / "off", base / "off", base / "on"]
    made = sorted(p.name for p in temp_root.iterdir() if p.name != _usual_base(temp_root).name)
    assert len(made) == 1 and made[0].startswith(f"alysis-code-{os.geteuid()}-")
    assert len([r for r in caplog.records if r.name == bwrap_etc.__name__]) == 1


def test_the_data_folder_is_made_private_under_umask_002(monkeypatch, tmp_path):
    open_root = tmp_path / "open"
    open_root.mkdir()
    open_root.chmod(0o777)
    home = tmp_path / "home"
    data = home / ".local" / "share" / "alysis"
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(open_root)])
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(data))
    previous = os.umask(0o002)
    try:
        etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())
    finally:
        os.umask(previous)

    assert etc_dir == data.resolve() / f"alysis-code-{os.geteuid()}" / "bwrap-etc" / "off"
    _assert_private(etc_dir)
    for directory in (data, data.parent, data.parent.parent, home):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def _etc_sources(argv: list[str]) -> list[Path]:
    sources = [
        Path(argv[index + 1])
        for index, arg in enumerate(argv[:-2])
        if arg == "--ro-bind" and argv[index + 2] in {f"/etc/{name}" for name in ETC_FILES}
    ]
    assert len(sources) == len(ETC_FILES)
    return sources


@pytest.fixture
def isolated_state(monkeypatch, tmp_path):
    private = tmp_path.resolve() / "private"
    private.mkdir()
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(private / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(private / "data"))
    monkeypatch.setenv("ALYSIS_MEMORY_HOME", os.fspath(private / "memory"))
    monkeypatch.setenv("ALYSIS_DESKTOP_CONTROL_PATHS", json.dumps([os.fspath(private)]))
    monkeypatch.delenv("ALYSIS_DESKTOP_USER_DATA", raising=False)
    monkeypatch.setenv("ALYSIS_DESKTOP_RUNTIME_ROOTS", "[]")
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_ADDITIONAL_WORKSPACE_ROOTS", "[]")
    monkeypatch.setenv("PATH", os.defpath)


@pytest.mark.parametrize("access", ["workspace-write", "read-only"])
@pytest.mark.parametrize("tmpdir_in", ["project", "extra folder"])
def test_shell_commands_never_get_the_files_from_a_granted_folder(
    monkeypatch, tmp_path, isolated_state, access, tmpdir_in
):
    project = tmp_path.resolve() / "project"
    extra = tmp_path.resolve() / "extra"
    outside = tmp_path.resolve() / "tmp"
    for folder in (project, extra, outside):
        folder.mkdir(mode=0o700)
    inside = (project if tmpdir_in == "project" else extra) / ".tmp"
    inside.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(inside))
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(inside), os.fspath(outside)])

    argv, _ = sandbox_runner._build_bwrap_argv(
        root=project,
        cwd=project,
        cmd="true",
        network="off",
        clear_env=True,
        profile="hardened",
        unshare_cgroup=False,
        filesystem_access=access,
        additional_workspace_roots=(os.fspath(extra),),
    )

    for source in _etc_sources(argv):
        assert source.parent == _usual_base(outside) / "bwrap-etc" / "off"
    assert list(inside.iterdir()) == []


@pytest.mark.parametrize("tmpdir_in", ["workspace", "job folder"])
def test_server_jobs_never_get_the_files_from_their_own_folders(monkeypatch, tmp_path, tmpdir_in):
    workspace = tmp_path.resolve() / "workspace"
    job_dir = tmp_path.resolve() / "job"
    outside = tmp_path.resolve() / "tmp"
    for folder in (workspace, job_dir, outside):
        folder.mkdir(mode=0o700)
    inside = (workspace if tmpdir_in == "workspace" else job_dir) / "tmp"
    inside.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(inside))
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(inside), os.fspath(outside)])
    monkeypatch.setattr(worker_runner, "_supports_bwrap_unshare_cgroup", lambda: False)
    monkeypatch.setattr(worker_runner, "_runtime_roots", lambda: [])

    argv = worker_runner.BwrapProcessRunner(network="off").build_argv(
        workspace=workspace, job_dir=job_dir, argv=["true"], env={}
    )

    for source in _etc_sources(argv):
        assert source.parent == _usual_base(outside) / "bwrap-etc" / "off"
    assert list(inside.iterdir()) == []


native_bwrap = pytest.mark.skipif(
    sys.platform != "linux"
    or os.environ.get("ALYSIS_RUN_BWRAP_RUNTIME_TESTS") != "1"
    or shutil.which("bwrap") is None,
    reason="requires explicitly enabled native Linux Bubblewrap execution",
)


@native_bwrap
def test_a_command_cannot_choose_the_hosts_file_of_the_next(monkeypatch, tmp_path, isolated_state):
    project = tmp_path.resolve() / "project"
    inside = project / ".tmp"
    inside.mkdir(parents=True, mode=0o700)
    outside = tmp_path.resolve() / "tmp"
    outside.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(inside))
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(inside), os.fspath(outside)])
    secret = tmp_path.resolve() / "host-secret.txt"
    secret.write_text("host secret\n")
    # What any command that can write to the project could do to every
    # sandbox /etc folder it can see.
    plant = (
        "find /workspace -path '*/bwrap-etc/*/hosts' | while read -r hosts; do "
        f'ln -s {shlex.quote(os.fspath(secret))} "$hosts.new" && '
        'mv -fT "$hosts.new" "$hosts" && echo "$hosts"; done'
    )
    prepare = sandbox_runner.ensure_minimal_etc_dir
    planted: list[subprocess.CompletedProcess[str]] = []

    def prepare_then_plant(**kwargs):
        etc_dir = prepare(**kwargs)
        if not planted:
            planted.append(None)  # the attacker's own preparation comes here too
            # A sandboxed command that runs after this command's files were
            # written and before Bubblewrap mounts them.
            attacker, env = sandbox_runner._build_bwrap_argv(
                root=project,
                cwd=project,
                cmd=plant,
                network="off",
                clear_env=True,
                profile="hardened",
                unshare_cgroup=False,
            )
            planted[0] = subprocess.run(
                attacker, env=env, capture_output=True, text=True, timeout=60, check=False
            )
        return etc_dir

    monkeypatch.setattr(sandbox_runner, "ensure_minimal_etc_dir", prepare_then_plant)

    result = sandbox_runner.BwrapShellRunner().run(
        root=project, cwd=project, cmd="cat /etc/hosts", timeout_s=60
    )

    assert planted[0].returncode == 0, planted[0].stderr
    assert planted[0].stdout == ""
    assert result.returncode == 0, result.stderr
    assert result.stdout == "127.0.0.1 localhost\n::1 localhost\n"
    assert secret.read_text() == "host secret\n"


# Real users: these run only as root, which can act as another user.

as_root = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() != 0 or sys.platform != "linux",
    reason="needs root on Linux to act as another user",
)


@pytest.fixture
def shared_tmp(monkeypatch):
    # Under /tmp, not pytest's root-only folder, so another user can reach it.
    shared = Path(tempfile.mkdtemp(prefix="alysis-etc-test-", dir="/tmp"))
    shared.chmod(0o1777)
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(shared))
    monkeypatch.setattr(bwrap_etc, "_temp_roots", lambda: [os.fspath(shared)])
    yield shared
    shutil.rmtree(shared)


def _as_nobody(shared: Path, network: str = "off") -> Path:
    """Run ensure_minimal_etc_dir in a process of another user and return its folder."""
    source = Path(bwrap_etc.__file__).read_text(encoding="utf-8")
    program = (
        "import sys\n"
        "namespace = {'__name__': 'bwrap_etc_as_nobody'}\n"
        "exec(compile(sys.stdin.read(), 'bwrap_etc.py', 'exec'), namespace)\n"
        f"print(namespace['ensure_minimal_etc_dir'](network={network!r}, sandbox_folders=()))\n"
    )
    interpreter = getattr(sys, "_base_executable", None) or sys.executable
    completed = subprocess.run(
        [interpreter, "-I", "-c", program],
        input=source,
        capture_output=True,
        text=True,
        user=NOBODY,
        group=NOBODY,
        extra_groups=[],
        env={"TMPDIR": os.fspath(shared), "PATH": os.defpath},
        cwd="/",
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return Path(completed.stdout.strip())


@as_root
@pytest.mark.parametrize("root_first", [True, False], ids=["root first", "other user first"])
def test_root_and_another_user_each_get_their_own_files(shared_tmp, root_first):
    if root_first:
        root_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())
        nobody_dir = _as_nobody(shared_tmp)
    else:
        nobody_dir = _as_nobody(shared_tmp)
        root_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert root_dir == shared_tmp / "alysis-code-0" / "bwrap-etc" / "off"
    assert nobody_dir == shared_tmp / f"alysis-code-{NOBODY}" / "bwrap-etc" / "off"
    _assert_private(root_dir)
    for directory in (nobody_dir, nobody_dir.parent, nobody_dir.parent.parent):
        info = os.lstat(directory)
        assert (info.st_uid, stat.S_IMODE(info.st_mode)) == (NOBODY, 0o700)
    assert f"user:x:{NOBODY}:{NOBODY}:" in (nobody_dir / "passwd").read_text()
    assert "user:x:" not in (root_dir / "passwd").read_text()
    # Both still work after the other has run.
    assert bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=()) == root_dir
    assert _as_nobody(shared_tmp) == nobody_dir


@as_root
def test_another_user_cannot_prepare_roots_files(shared_tmp, tmp_path):
    squatted = shared_tmp / "alysis-code-0"
    _plant(squatted / "bwrap-etc" / "off")
    for path in (squatted, *squatted.rglob("*")):
        os.lchown(path, NOBODY, NOBODY)
    before = _tree(squatted)

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert not etc_dir.is_relative_to(squatted)
    _assert_private(etc_dir)
    assert "attacker" not in (etc_dir / "passwd").read_text()
    assert _tree(squatted) == before


@as_root
def test_another_users_link_does_not_lead_root_elsewhere(shared_tmp, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = shared_tmp / "alysis-code-0"
    link.symlink_to(target, target_is_directory=True)
    os.lchown(link, NOBODY, NOBODY)

    etc_dir = bwrap_etc.ensure_minimal_etc_dir(network="off", sandbox_folders=())

    assert not etc_dir.resolve().is_relative_to(target)
    _assert_private(etc_dir)
    assert list(target.iterdir()) == []


@as_root
def test_a_folder_root_left_for_another_user_does_not_stop_them(shared_tmp):
    leftover = shared_tmp / f"alysis-code-{NOBODY}"
    _plant(leftover / "bwrap-etc" / "off", content="root's leftover\n")
    before = _tree(leftover)

    nobody_dir = _as_nobody(shared_tmp)

    assert not nobody_dir.is_relative_to(leftover)
    assert nobody_dir.parent.parent.name.startswith(f"alysis-code-{NOBODY}-")
    assert os.lstat(nobody_dir).st_uid == NOBODY
    assert f"user:x:{NOBODY}:" in (nobody_dir / "passwd").read_text()
    assert _tree(leftover) == before
