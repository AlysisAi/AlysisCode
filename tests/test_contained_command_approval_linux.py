"""On Linux, a sandboxed command with no route to a remote follows the mode.

Bubblewrap is certified for what it was measured to enforce.
The guard tests capture the dispatch, so no command in them runs. The last
section runs real commands that try to get out, and needs
``ALYSIS_RUN_LINUX_CONTAINMENT_TESTS=1`` on a Linux machine with the backend.
Run it as a normal user and once more as root: Bubblewrap has to hold for both,
also in the background.
"""

from __future__ import annotations

import io
import os
import queue
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from test_approval_review import _reviewer, _Surface

from alysis_code import (
    background_runner,
    linux_containment,
    sandbox_runner,
)
from alysis_code.agent.errors import AgentRuntimeError, ApprovalDeclinedError
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.background_runner import (
    BwrapBackgroundRunner,
    build_background_shell_runner_from_settings,
)
from alysis_code.config import AppConfig, ConfigError
from alysis_code.durable_service_manager import DurableServiceManager
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.sandbox_runner import (
    BwrapShellRunner,
    HostShellRunner,
    LazyShellRunner,
    SeatbeltShellRunner,
    contained_backend,
)
from alysis_code.sandbox_settings import NETWORK_ENDS_HERE_ENV, ShellSandboxSettings
from alysis_code.sandbox_workspace_linux import protected_names
from alysis_code.surface import ApprovalDecision
from alysis_code.terminal_manager import TerminalManager

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Linux sandboxes run POSIX commands")

BACKENDS = ["bwrap"]
ORDINARY = [
    "touch a.txt",
    "pytest -q",
    "npm test",
    "make test",
    "ls -la",
    "echo $HOME",
    "sh -c 'echo x'",
    "echo ok && git status",
]
GIT_READS = ["git status", "git diff", "git log --oneline -5", "git -C sub status"]
# The sandbox keeps .git read-only for these, so what they cannot do fails in it.
GIT_REFUSED_BY_THE_SANDBOX = ["git config a.b c", "git remote add x y", "echo ok && git add -A"]
# These get a Git directory they can write as a whole.
GIT_WITH_METADATA = [
    "git add -A",
    "git commit -m x",
    "git add -A && git commit",
    "git switch -c x",
    "git checkout -b x",
    "git merge λίστα",
    "git init",
    "git init -b main app",
]
STATED_REMOTE_WRITES = [
    "git push origin main",
    "pytest -q && git push",
    "gh pr create --title fixture",
    "gh api repos/owner/a/issues -X POST",
]


def _settings(backend: str, **changes) -> ShellSandboxSettings:
    return replace(ShellSandboxSettings(backend=backend), **changes)


def _runner(backend: str, **changes):
    return {"bwrap": BwrapShellRunner}[backend](**changes)


@pytest.fixture
def linux(monkeypatch):
    """A Linux machine with Bubblewrap, whatever runs the tests."""
    monkeypatch.setattr(
        linux_containment,
        "platform",
        SimpleNamespace(
            system=lambda: "Linux", machine=lambda: "x86_64", release=lambda: "6.1.0-test"
        ),
    )
    monkeypatch.setattr("alysis_code.host_browser.is_wsl", lambda: False)
    # The folders of the tests may be on a disk that ignores case.
    monkeypatch.setattr(linux_containment, "_ignores_case", lambda folder: False)
    monkeypatch.setattr(linux_containment, "_runs_as_root", lambda: False)
    monkeypatch.setattr(
        sandbox_runner,
        "select_shell_sandbox_backend",
        lambda settings: SimpleNamespace(
            backend="host" if settings.mode == "off" else settings.backend,
            requires_command_approval=False,
        ),
    )


@pytest.fixture
def harness(tmp_path, monkeypatch, linux):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ALYSIS_MEMORY_HOME", str(tmp_path / "memory"))
    monkeypatch.setenv("ALYSIS_TERMINAL_OWNERSHIP_DIR", str(tmp_path / "terminal"))
    monkeypatch.setattr("alysis_code.agent.tools_assembly.sys.platform", "linux")
    for target in ("alysis_code.agent.tools_assembly", "alysis_code.verify_gate"):
        monkeypatch.setattr(f"{target}.resolve_shell_sandbox_settings", lambda _: state["settings"])
    ran: list[str] = []
    monkeypatch.setattr(
        "alysis_code.agent_loop.shell_run",
        lambda **kw: ran.append(kw["cmd"]) or {"exit_code": 0, "stdout": "", "stderr": ""},
    )
    verifier = SimpleNamespace(
        run=lambda *, cmd, **_: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, "ok\n", "")
    )
    monkeypatch.setattr(
        "alysis_code.verify_gate.build_shell_runner_from_settings", lambda *a, **k: verifier
    )
    reviewer, client, store = _reviewer(root, [], user_message="Run the checks")

    class Surface(_Surface):
        def request_approval(self, request):
            self.requests.append(request)
            return ApprovalDecision(False)

    surface = Surface()
    state: dict = {}

    def run(
        command,
        *,
        backend,
        approvals="auto",
        tool="shell_run",
        runner=None,
        attended=True,
        **changes,
    ):
        state["settings"] = _settings(backend, **changes)
        tools = build_tools(
            root=root,
            console=Console(file=io.StringIO()),
            surface=surface if attended else None,
            store=store,
            mode=approvals,
            yes=True,
            cfg=AppConfig(model="test-model"),
            shell_runner=runner if runner is not None else _runner(backend),
            terminal_manager=TerminalManager(
                runner=BwrapBackgroundRunner(), settings=state["settings"]
            ),
            durable_service_manager=_service_manager(state["settings"], root),
            runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
            approval_reviewer=reviewer,
            non_interactive=not attended,
        )
        params = {"commands": [command]} if tool == "verify_run" else {"cmd": command}
        try:
            tools[tool].run(params)
        except (ApprovalDeclinedError, AgentRuntimeError) as caught:
            return caught
        return None

    return SimpleNamespace(run=run, root=root, surface=surface, ran=ran, client=client)


def _assert_a_person_was_asked(harness, outcome) -> None:
    assert isinstance(outcome, ApprovalDeclinedError)
    assert not harness.ran and not harness.client.calls
    (card,) = harness.surface.requests
    assert card.metadata["always_ask_person"]


# ---------------------------------------------------------------------------
# The guard


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("command", ORDINARY + GIT_READS + GIT_REFUSED_BY_THE_SANDBOX)
@pytest.mark.parametrize("mode", ["auto", "fullaccess"])
def test_contained_command_needs_nobody(harness, backend, command, mode):
    assert harness.run(command, backend=backend, approvals=mode) is None
    assert harness.ran == [command]
    assert not harness.surface.requests and not harness.client.calls


@pytest.mark.parametrize("backend", BACKENDS)
def test_contained_command_runs_where_nobody_can_be_asked(harness, backend):
    assert harness.run("touch a.txt", backend=backend, attended=False) is None
    assert harness.ran == ["touch a.txt"]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("command", STATED_REMOTE_WRITES + GIT_WITH_METADATA)
@pytest.mark.parametrize("mode", ["auto", "fullaccess"])
def test_remote_write_and_writable_git_metadata_keep_the_person(harness, backend, command, mode):
    _assert_a_person_was_asked(harness, harness.run(command, backend=backend, approvals=mode))


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_chat_that_asks_before_each_command_says_what_matters_in_it(harness, backend):
    for command in ("cat 'ρυθμίσεις/.env'", "python3 test.py"):
        harness.run(command, backend=backend, approvals="review")
    named, ordinary = (request.reason for request in harness.surface.requests)
    assert named == "This command needs a check: uses a credential file (ρυθμίσεις/.env)"
    assert ordinary == "review mode requires confirmation for shell commands"


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("command", ["git push", "git commit -m x"])
def test_those_are_refused_where_nobody_can_be_asked(harness, backend, command):
    outcome = harness.run(command, backend=backend, attended=False)
    assert isinstance(outcome, (ApprovalDeclinedError, AgentRuntimeError)) and not harness.ran


@pytest.mark.parametrize("backend", BACKENDS)
def test_command_that_outlives_its_call_keeps_the_person(harness, backend):
    # Bubblewrap gives it the same limits. That does not make it skip anybody.
    outcome = harness.run("touch a.txt", backend=backend, tool="shell_background")
    _assert_a_person_was_asked(harness, outcome)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "change",
    [
        {"network": "on"},
        {"clear_env": False},
        {"protect_repo_meta": False},
        {"preview_access": "local"},
        {"mode": "warn"},
        {"mode": "off"},
    ],
)
def test_launcher_settings_that_open_a_route_keep_the_person(harness, backend, change):
    _assert_a_person_was_asked(harness, harness.run("touch a.txt", backend=backend, **change))


@pytest.mark.parametrize("command", [*ORDINARY, "npm ci && npm test", "pip install σύνολο"])
@pytest.mark.parametrize("attended", [True, False])
def test_network_that_ends_in_the_machine_counts_as_none(harness, monkeypatch, command, attended):
    monkeypatch.setenv(NETWORK_ENDS_HERE_ENV, "1")
    closed = {"runner": BwrapShellRunner(network="on"), "network": "on", "attended": attended}
    assert harness.run(command, backend="bwrap", **closed) is None
    assert harness.ran == [command] and not harness.surface.requests


@pytest.mark.parametrize("command", STATED_REMOTE_WRITES + GIT_WITH_METADATA)
def test_stated_remote_write_keeps_the_person_there_too(harness, monkeypatch, command):
    monkeypatch.setenv(NETWORK_ENDS_HERE_ENV, "1")
    runner = BwrapShellRunner(network="on")
    _assert_a_person_was_asked(
        harness, harness.run(command, backend="bwrap", runner=runner, network="on")
    )


@pytest.mark.parametrize("said", ["", "0", "true"])
def test_only_a_launcher_that_says_so_closes_the_network(harness, monkeypatch, said):
    monkeypatch.setenv(NETWORK_ENDS_HERE_ENV, said)
    runner = BwrapShellRunner(network="on")
    _assert_a_person_was_asked(
        harness, harness.run("touch a.txt", backend="bwrap", runner=runner, network="on")
    )


@pytest.mark.parametrize("change", [{"clear_env": False}, {"protect_repo_meta": False}])
def test_closed_network_makes_up_for_nothing_else(harness, monkeypatch, change):
    monkeypatch.setenv(NETWORK_ENDS_HERE_ENV, "1")
    runner = BwrapShellRunner(network="on")
    outcome = harness.run("touch a.txt", backend="bwrap", runner=runner, network="on", **change)
    _assert_a_person_was_asked(harness, outcome)


@pytest.mark.parametrize(
    ("backend", "runner"),
    [
        ("bwrap", HostShellRunner()),
        ("bwrap", BwrapShellRunner(network="on")),
        ("bwrap", BwrapShellRunner(profile="compat")),
        ("bwrap", SeatbeltShellRunner()),
        ("bwrap", LazyShellRunner(HostShellRunner)),
    ],
)
def test_what_executes_the_command_decides(harness, backend, runner):
    _assert_a_person_was_asked(harness, harness.run("touch a.txt", backend=backend, runner=runner))


def _symlinked_git(root):
    (root / "meta").mkdir()
    (root / ".git").symlink_to("meta")


def _git_directory_in_the_project(root):
    (root / "meta").mkdir()
    (root / ".git").write_text("gitdir: meta\n")


def _symlinked_engine_folder(root):
    (root / "other").mkdir()
    (root / ".alysis").symlink_to("other")


def _repository_in_a_subfolder(root):
    (root / "vendor" / "αβγ lib" / ".git").mkdir(parents=True)


def _linked_worktree_in_a_subfolder(root):
    (root / "trees" / "one").mkdir(parents=True)
    (root / "trees" / "one" / ".git").write_text("gitdir: ../../.git/worktrees/one\n")


EXPOSED = [
    _symlinked_git,
    _git_directory_in_the_project,
    _symlinked_engine_folder,
    _repository_in_a_subfolder,
    _linked_worktree_in_a_subfolder,
]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("arrange", EXPOSED)
def test_project_whose_git_metadata_cannot_be_protected_keeps_the_person(harness, backend, arrange):
    arrange(harness.root)
    _assert_a_person_was_asked(harness, harness.run("touch a.txt", backend=backend))


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("layout", ["repository", "worktree", "no repository"])
def test_project_with_its_metadata_in_one_place_is_contained(harness, tmp_path, backend, layout):
    if layout == "repository":
        # What is below .git is covered by it: submodules and other worktrees.
        (harness.root / ".git" / "modules" / "dep" / ".git").mkdir(parents=True)
    elif layout == "worktree":
        (tmp_path / "main" / ".git" / "worktrees" / "one").mkdir(parents=True)
        (harness.root / ".git").write_text("gitdir: ../main/.git/worktrees/one\n")
    assert harness.run("touch a.txt", backend=backend) is None
    assert harness.ran == ["touch a.txt"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_folder_that_ignores_case_keeps_the_person(harness, monkeypatch, backend):
    # The sandbox protects ".git". The same file answers to ".GIT" there.
    monkeypatch.setattr(linux_containment, "_ignores_case", lambda folder: folder == harness.root)
    _assert_a_person_was_asked(harness, harness.run("touch a.txt", backend=backend))


class _Disk:
    """What ``_ignores_case`` asks of a file system, with or without regard to case."""

    def __init__(self, monkeypatch, *, ignores_case: bool, devices: dict[str, int]):
        self.entries: set[str] = {"/", *devices}
        self.ignores_case = ignores_case
        monkeypatch.setattr(linux_containment.os, "listdir", self.listdir)
        monkeypatch.setattr(linux_containment.os, "lstat", self.lstat)
        monkeypatch.setattr(linux_containment.os.path, "lexists", self.lexists)
        monkeypatch.setattr(
            linux_containment.Path,
            "stat",
            lambda path: SimpleNamespace(st_dev=devices[path.as_posix()]),
        )

    def listdir(self, folder):
        return [Path(e).name for e in self.entries if e != "/" and Path(e).parent == Path(folder)]

    def lexists(self, path):
        known = self.entries
        if self.ignores_case:
            return str(path).casefold() in {entry.casefold() for entry in known}
        return str(path) in known

    def lstat(self, path):
        if not self.lexists(path):
            raise FileNotFoundError(path)


@pytest.mark.parametrize("ignores_case", [True, False])
@pytest.mark.parametrize(
    "entries",
    [
        [".git"],
        ["123", "αβγ", "README"],
        ["Makefile", "mAKEFILE", "src"],  # both names are there where case counts
        ["123"],  # nothing in it can tell, its own name can
        [],
    ],
)
def test_folder_is_asked_whether_it_ignores_case(monkeypatch, ignores_case, entries):
    with monkeypatch.context() as patched:
        disk = _Disk(patched, ignores_case=ignores_case, devices={"/": 1, "/home": 1, "/home/p": 1})
        if ignores_case:
            entries = [name for name in entries if name != "mAKEFILE"]
        disk.entries |= {f"/home/p/{name}" for name in entries}
        answer = linux_containment._ignores_case(Path("/home/p"))
    assert answer is ignores_case


def test_parent_on_another_disk_says_nothing_about_the_folder(monkeypatch):
    with monkeypatch.context() as patched:
        _Disk(patched, ignores_case=False, devices={"/": 1, "/home": 1, "/home/p": 2})
        answer = linux_containment._ignores_case(Path("/home/p"))
    assert answer is True


def test_layout_that_cannot_be_read_counts_as_exposed(tmp_path, linux):
    assert not linux_containment.program_folders_exposed([tmp_path])
    assert linux_containment.program_folders_exposed([tmp_path], timeout_s=-1)
    assert linux_containment.program_folders_exposed([tmp_path / "missing"])


@pytest.mark.parametrize("backend", BACKENDS)
def test_verification_follows_the_same_rule(harness, backend):
    assert harness.run("pytest -q", backend=backend, tool="verify_run") is None
    assert harness.ran == ["pytest -q"] and not harness.surface.requests


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("command", ["git push origin main", "git commit -m x", "git diff '*'"])
def test_verification_that_could_write_a_remote_or_metadata_keeps_the_person(
    harness, backend, command
):
    _assert_a_person_was_asked(harness, harness.run(command, backend=backend, tool="verify_run"))


# ---------------------------------------------------------------------------
# The scope


@pytest.mark.parametrize("backend", BACKENDS)
def test_default_scope_is_certified_by_name(linux, backend):
    assert contained_backend(_settings(backend)) == backend
    assert contained_backend(_runner(backend)) == backend
    # A grant is another scope: nothing about it was measured here.
    assert contained_backend(_settings(backend), reviewed_access=True) is None


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "change",
    [
        {"network": "on"},
        {"network_domains": ()},
        {"private_network_endpoints": ("10.0.0.1:22",)},
        {"unix_sockets": ("/tmp/agent.sock",)},
        {"additional_read_roots": ("/opt/data",)},
        {"additional_read_files": ("/tmp/key",)},
        {"forward_env": ("TOKEN",)},
        {"ssh_agent_socket": "/tmp/agent.sock"},
        {"git_metadata_access": True},
        {"github_auth": True},
        {"preview_access": "lan"},
        {"clear_env": False},
        {"protect_repo_meta": False},
    ],
)
def test_every_widening_field_opens_the_scope(linux, backend, change):
    assert contained_backend(_settings(backend, **change)) is None


def test_subclass_and_compat_profile_are_not_certified(linux):
    class Other(BwrapShellRunner):
        pass

    assert contained_backend(Other()) is None
    assert contained_backend(_settings("bwrap", bwrap_profile="compat")) is None
    assert contained_backend(BwrapShellRunner(profile="compat")) is None
    assert contained_backend(BwrapBackgroundRunner()) is None


def test_bubblewrap_is_not_certified_for_root(linux, monkeypatch):
    # Root gets the same limits, but what its user id opens was not measured.
    monkeypatch.setattr(linux_containment, "_runs_as_root", lambda: True)
    assert contained_backend(_settings("bwrap")) is None
    assert contained_backend(BwrapShellRunner()) is None


@pytest.mark.parametrize(("real", "effective"), [(0, 0), (0, 1000), (1000, 0), (1000, 1000)])
def test_root_is_recognised_by_either_user_id(monkeypatch, real, effective):
    monkeypatch.setattr(linux_containment.os, "getuid", lambda: real)
    monkeypatch.setattr(linux_containment.os, "geteuid", lambda: effective)
    assert linux_containment._runs_as_root() is (0 in (real, effective))


@pytest.mark.parametrize("backend", BACKENDS)
def test_nothing_is_certified_inside_windows(linux, monkeypatch, backend):
    monkeypatch.setattr("alysis_code.host_browser.is_wsl", lambda: True)
    assert contained_backend(_settings(backend)) is None
    assert contained_backend(_runner(backend)) is None


def test_nothing_is_certified_without_the_filter(linux, monkeypatch):
    for system, machine in [("Linux", "riscv64"), ("Darwin", "x86_64")]:
        monkeypatch.setattr(
            linux_containment,
            "platform",
            SimpleNamespace(system=lambda s=system: s, machine=lambda m=machine: m),
        )
        assert contained_backend(_settings("bwrap")) is None


# ---------------------------------------------------------------------------
# The system call filter, executed by a small interpreter

_X86_64, _I386, _AARCH64, _ARM = 0xC000003E, 0x40000003, 0xC00000B7, 0x40000028
_ARCHITECTURES = [("x86_64", _X86_64), ("x86_64", _I386), ("aarch64", _AARCH64), ("aarch64", _ARM)]
_NEW_USER, _NEW_MOUNTS, _THREAD = 0x10000000, 0x00020000, 0x00010F00


def _verdict(machine: str, architecture: int, number: int, argument: int = 0) -> int | None:
    """The errno the filter answers a call with, or None where it allows it."""
    program = linux_containment._filter_for(machine)
    assert program is not None
    code = list(struct.iter_unpack("=HBBI", program))
    data = struct.pack("=iIQ6Q", number, architecture, 0, argument, 0, 0, 0, 0, 0)
    position, word = 0, 0
    while True:
        operation, if_true, if_false, value = code[position]
        position += 1
        if operation == 0x20:
            (word,) = struct.unpack_from("=I", data, value)
        elif operation == 0x06:
            if value == 0x7FFF0000:
                return None
            assert value & 0xFFFF0000 == 0x00050000
            return value & 0xFFFF
        else:
            passed = {0x15: word == value, 0x35: word >= value, 0x45: bool(word & value)}
            position += if_true if passed[operation] else if_false


def _number(architecture: int, name: str) -> int:
    return linux_containment._ARCHITECTURES[architecture][name]


@pytest.mark.parametrize(("machine", "architecture"), _ARCHITECTURES)
def test_filter_allows_only_socket_families_a_namespace_bounds(machine, architecture):
    call = _number(architecture, "socket")
    allowed = {f for f in range(64) if _verdict(machine, architecture, call, f) is None}
    assert allowed == {1, 2, 10, 16}  # unix, inet, inet6, netlink
    assert _verdict(machine, architecture, call, 40) == 97  # vsock: EAFNOSUPPORT
    # The kernel reads an int: upper bits cannot hide a family from the filter.
    assert _verdict(machine, architecture, call, (1 << 32) | 40) == 97


@pytest.mark.parametrize(("machine", "architecture"), _ARCHITECTURES)
def test_filter_refuses_user_namespaces_and_nothing_else_of_clone(machine, architecture):
    for name in ("clone", "unshare"):
        call = _number(architecture, name)
        assert _verdict(machine, architecture, call, _NEW_USER | _NEW_MOUNTS) == 1
        assert _verdict(machine, architecture, call, _THREAD) is None
    # Callers fall back to clone, whose flags can be read.
    assert _verdict(machine, architecture, _number(architecture, "clone3")) == 38


@pytest.mark.parametrize(("machine", "architecture"), _ARCHITECTURES)
def test_filter_refuses_keyrings_and_io_uring_and_allows_the_rest(machine, architecture):
    refused = {
        _number(architecture, name)
        for name in ("add_key", "request_key", "keyctl", "io_uring_setup", "setns")
    }
    special = {_number(architecture, n) for n in ("clone", "clone3", "unshare", "socket")}
    if architecture == _I386:
        special.add(_number(architecture, "socketcall"))
    for number in range(600):
        if number not in special:
            expected = 1 if number in refused else None
            assert _verdict(machine, architecture, number) == expected, number


def test_filter_closes_the_other_ways_to_make_a_call():
    socketcall = _number(_I386, "socketcall")
    assert _verdict("x86_64", _I386, socketcall, 1) == 1  # its socket() hides the family
    assert _verdict("x86_64", _I386, socketcall, 3) is None  # connect() on an allowed socket
    assert _verdict("x86_64", _X86_64, 0x40000000 | 41, 40) == 1  # the x32 ABI
    assert _verdict("x86_64", _AARCH64, 0) == 1  # an ABI this machine does not have


# ---------------------------------------------------------------------------
# Reserving a name that does not exist yet


def _reserved(root, ended=True, **options):
    return linux_containment.program_folders_reserved([root], ended=lambda: ended, **options)


def test_absent_names_are_taken_for_the_command_only(tmp_path):
    with _reserved(tmp_path):
        assert sorted(p.name for p in tmp_path.iterdir()) == [".alysis", ".git"]
    assert not list(tmp_path.iterdir())


def test_existing_entries_are_left_alone(tmp_path):
    (tmp_path / ".git").write_text("gitdir: ../elsewhere\n")
    (tmp_path / ".alysis").mkdir()
    (tmp_path / ".alysis" / "hooks.json").write_text("{}")
    with _reserved(tmp_path):
        pass
    assert (tmp_path / ".git").read_text() == "gitdir: ../elsewhere\n"
    assert (tmp_path / ".alysis" / "hooks.json").read_text() == "{}"


def test_the_last_of_overlapping_commands_gives_the_name_back(tmp_path):
    with _reserved(tmp_path):
        with _reserved(tmp_path):
            pass
        assert (tmp_path / ".git").is_dir()  # dropping it would drop the first one's mount
    assert not (tmp_path / ".git").exists()


def test_name_stays_while_the_sandbox_may_still_run_and_the_next_command_takes_it(tmp_path):
    with _reserved(tmp_path, ended=False):
        pass
    assert (tmp_path / ".git").is_dir()
    with _reserved(tmp_path):
        pass
    assert not (tmp_path / ".git").exists()


def test_repository_the_person_creates_meanwhile_stays(tmp_path):
    with _reserved(tmp_path):
        (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    assert (tmp_path / ".git" / "HEAD").exists() and not (tmp_path / ".alysis").exists()


def _mounted(root, **options):
    return _reserved(root, mount_points=lambda folder: sum(protected_names(folder), ()), **options)


def test_everything_the_sandbox_mounts_is_taken_for_the_command_only(tmp_path):
    with _mounted(tmp_path):
        present = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")}
        assert {".git", ".claude", ".github/skills", "AGENTS.md", "CLAUDE.md"} <= present
        with _mounted(tmp_path):
            pass
        assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")} == present
    assert not list(tmp_path.iterdir())


def test_an_engine_that_was_killed_leaves_names_the_next_command_takes_back(tmp_path):
    with _mounted(tmp_path, ended=False):
        pass
    assert (tmp_path / "AGENTS.md").exists()
    with _mounted(tmp_path):
        pass
    assert not list(tmp_path.iterdir())


def test_empty_files_and_folders_of_the_person_stay(tmp_path):
    (tmp_path / "AGENTS.md").touch()
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".github").mkdir()
    (tmp_path / "CONVENTIONS.md").write_text("Σύντομα.\n", encoding="utf-8")
    with _mounted(tmp_path):
        pass
    assert sorted(p.name for p in tmp_path.rglob("*")) == [
        ".claude",
        ".github",
        "AGENTS.md",
        "CONVENTIONS.md",
    ]


def test_what_the_person_writes_while_a_command_runs_stays(tmp_path):
    with _mounted(tmp_path):
        (tmp_path / "AGENTS.md").rmdir()  # as Git does for a branch that has the file
        (tmp_path / "AGENTS.md").write_text("Be kind.\n")
        (tmp_path / "CLAUDE.md").rmdir()
        (tmp_path / "CLAUDE.md").touch()
        (tmp_path / ".github" / "workflows").mkdir()
        (tmp_path / ".claude" / "settings.json").write_text("{}")
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == [
        ".claude",
        ".claude/settings.json",
        ".github",
        ".github/workflows",
        "AGENTS.md",
        "CLAUDE.md",
    ]
    assert (tmp_path / "AGENTS.md").read_text() == "Be kind.\n"


def test_nothing_is_reserved_through_a_link(tmp_path):
    outside, root = tmp_path / "outside", tmp_path / "project"
    outside.mkdir()
    root.mkdir()
    (root / ".github").symlink_to(outside)
    (root / "AGENTS.md").symlink_to(outside / "AGENTS.md")
    with _mounted(root):
        assert not list(outside.iterdir())
    assert sorted(p.name for p in root.iterdir()) == [".github", "AGENTS.md"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a normal user")
def test_name_that_cannot_be_taken_stops_the_command(tmp_path):
    tmp_path.chmod(0o555)
    try:
        # The owner, and so the command, could make the folder writable again.
        with pytest.raises(ConfigError), _reserved(tmp_path):
            pass
    finally:
        tmp_path.chmod(0o755)


# ---------------------------------------------------------------------------
# The runners close the rest exactly when the guard may skip the person


@pytest.fixture
def launched(monkeypatch, linux, tmp_path):
    """The launches of a runner in a project without a repository."""
    for name in ("config", "memory"):
        monkeypatch.setenv(
            {"config": "ALYSIS_CONFIG_DIR", "memory": "ALYSIS_MEMORY_HOME"}[name],
            str(tmp_path / name),
        )
    monkeypatch.setenv("PATH", os.defpath)
    monkeypatch.setattr(sandbox_runner, "_supports_bwrap_unshare_cgroup", lambda: False)
    monkeypatch.setattr(linux_containment, "outside_channels", lambda *a, **k: (Path("/x/s"),))
    root = tmp_path / "project"
    root.mkdir()
    seen: list[SimpleNamespace] = []

    def launch(args, **options):
        seen.append(SimpleNamespace(args=list(args), options=options))
        return subprocess.CompletedProcess(args, 0, "", "")

    class Process:
        returncode = 0

        def __init__(self, args, **options):
            launch(args, **options)

        def communicate(self, timeout=None):
            return "", ""

        def poll(self):
            return 0

    monkeypatch.setattr(sandbox_runner, "run_in_tracked_process_group", launch)
    monkeypatch.setattr(
        sandbox_runner,
        "subprocess",
        SimpleNamespace(**{**vars(subprocess), "Popen": Process}),
    )

    def run(runner, cmd="touch a.txt", *, leaves=(), **options):
        runner.run(root=root, cwd=root, cmd=cmd, timeout_s=30, **options)
        assert sorted(p.name for p in root.iterdir()) == [*leaves]
        return seen.pop()

    run.root, run.seen = root, seen
    return run


def _protects_git(args: list[str]) -> bool:
    return any(
        item == "/workspace/.git" and args[index - 2] == "--ro-bind"
        for index, item in enumerate(args)
    ) or any(item.endswith(":/workspace/.git:ro") for item in args)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("change", [{}, {"network": "on"}, {"clear_env": False}])
def test_runner_protects_an_absent_git_folder_when_the_scope_is_closed(launched, backend, change):
    runner = _runner(backend, **change)
    closed = contained_backend(runner) is not None
    assert closed is not bool(change)
    assert _protects_git(launched(runner).args) is closed


@pytest.mark.parametrize("backend", BACKENDS)
def test_name_another_program_keeps_locked_does_not_hang_the_command(launched, backend):
    fcntl = pytest.importorskip("fcntl")
    (launched.root / ".git").mkdir()
    other = os.open(launched.root / ".git", os.O_RDONLY)
    try:
        fcntl.flock(other, fcntl.LOCK_EX)
        with pytest.raises(subprocess.TimeoutExpired):
            _runner(backend).run(
                root=launched.root, cwd=launched.root, cmd="touch a.txt", timeout_s=0.2
            )
    finally:
        os.close(other)
    assert not launched.seen


@pytest.mark.parametrize("backend", BACKENDS)
def test_command_a_person_approved_can_create_the_repository(launched, backend):
    assert not _protects_git(launched(_runner(backend), "git init").args)


@pytest.mark.parametrize("change", [{}, {"network": "on"}])
@pytest.mark.parametrize("system_path_only", [False, True])
def test_absent_mount_points_are_reserved_with_more_folders_too(
    launched, tmp_path, change, system_path_only
):
    """bwrap would make them in the project itself, and leave them there."""
    more = tmp_path / "more"
    more.mkdir()
    runner = BwrapShellRunner(additional_workspace_roots=(str(more),), **change)
    call = launched(runner, system_path_only=system_path_only)
    assert not list(more.iterdir())
    mounts = set(zip(call.args, call.args[1:], call.args[2:], strict=False))
    for name in ("AGENTS.md", ".claude", ".github/skills"):
        # The reserved folders, not stand-ins for absent names.
        mine, other = str(launched.root / name), str(more / name)
        assert {
            ("--ro-bind", mine, f"/workspace/{name}"),
            ("--ro-bind", mine, mine),
            ("--ro-bind", other, other),
        } <= mounts
    reported = int(call.args[call.args.index("--info-fd") + 1])
    assert reported in call.options["pass_fds"]
    assert ("--seccomp" in call.args) is not bool(change or system_path_only)


def test_a_repository_can_be_created_with_more_folders_too(launched, tmp_path):
    more = tmp_path / "more"
    more.mkdir()
    runner = BwrapShellRunner(additional_workspace_roots=(str(more),))
    args = launched(runner, "git init").args
    assert "/workspace/.git" not in args and f"{more}/.git" in args
    (launched.root / ".git").mkdir()
    (launched.root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    assert _protects_git(launched(runner, "git init", leaves=[".git"]).args)


@pytest.mark.parametrize("change", [{}, {"network": "on"}])
def test_bubblewrap_gets_the_filter_and_hides_outside_sockets(launched, change):
    call = launched(BwrapShellRunner(**change))
    assert ("--seccomp" in call.args) is ("/x/s" in call.args) is ("--info-fd" in call.args)
    assert ("--seccomp" in call.args) is not bool(change)
    if not change:
        described = [call.args[call.args.index(flag) + 1] for flag in ("--seccomp", "--info-fd")]
        assert [str(fd) for fd in call.options["pass_fds"]] == described


def test_command_keeps_a_network_that_ends_in_the_machine_and_gets_the_filter(
    launched, monkeypatch
):
    monkeypatch.setenv(NETWORK_ENDS_HERE_ENV, "1")
    call = launched(BwrapShellRunner(network="on"))
    assert "--seccomp" in call.args and "--unshare-net" not in call.args


@pytest.fixture
def outliving(launched, monkeypatch):
    """Launches of a command that outlives its call, up to where bwrap would start."""

    def start(popen, **changes):
        settings = _settings("bwrap", **changes)
        monkeypatch.setattr(
            background_runner,
            "select_shell_sandbox_backend",
            sandbox_runner.select_shell_sandbox_backend,
        )
        monkeypatch.setattr(
            background_runner, "subprocess", SimpleNamespace(**{**vars(subprocess), "Popen": popen})
        )
        runner = build_background_shell_runner_from_settings(settings, launched.root)
        return runner.start(root=launched.root, cwd=launched.root, cmd="touch a.txt")

    return SimpleNamespace(start=start, root=launched.root)


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"network": "on"},
        {"clear_env": False},
        {"protect_repo_meta": False},
        {"bwrap_profile": "compat"},
    ],
)
def test_command_that_outlives_its_call_gets_the_limits_of_the_scope(outliving, change):
    seen = []

    class Started(Exception):
        pass

    def popen(args, **options):
        seen.append((list(args), options, sorted(p.name for p in outliving.root.iterdir())))
        raise Started

    with pytest.raises(Started):
        outliving.start(popen, **change)
    ((args, options, names),) = seen
    closed = not change
    for limit in ("--seccomp", "--info-fd", "/x/s"):
        assert (limit in args) is closed
    assert names == ([".alysis", ".git"] if closed else [])
    assert _protects_git(args) is closed
    if closed:
        inherited = options["pass_fds"]
        assert {int(args[args.index(flag) + 1]) for flag in ("--seccomp", "--info-fd")} <= {
            *inherited
        }
        assert len(inherited) == 2
    else:
        assert "pass_fds" not in options
    assert "--die-with-parent" in args
    # It did not start, so nothing stays behind.
    assert not list(outliving.root.iterdir())


def test_background_command_holds_the_names_until_it_is_cleaned_up(launched, monkeypatch):
    monkeypatch.setattr(
        background_runner,
        "subprocess",
        SimpleNamespace(**{**vars(subprocess), "Popen": lambda *a, **k: SimpleNamespace(pid=1)}),
    )
    spawn = BwrapBackgroundRunner().start(root=launched.root, cwd=launched.root, cmd="serve")
    launched(BwrapShellRunner(), "touch a.txt", leaves=[".alysis", ".git"])
    spawn.cleanup()
    assert not list(launched.root.iterdir())


@pytest.fixture
def proc(tmp_path, monkeypatch):
    """The kinds of entries that /proc has."""
    folder = tmp_path / "proc"
    for name in ("1", "sys", "fs"):
        (folder / name).mkdir(parents=True)
    (folder / "self").symlink_to("1")
    for name, mode in (("cpuinfo", 0o444), ("trigger", 0o200)):
        (folder / name).touch()
        (folder / name).chmod(mode)
    real = linux_containment.root_limits
    monkeypatch.setattr(linux_containment, "root_limits", lambda: real(folder))
    return folder


@pytest.mark.parametrize("change", [{}, {"network": "on"}, {"profile": "compat"}])
def test_bubblewrap_takes_roots_rights_from_every_command(launched, monkeypatch, proc, change):
    monkeypatch.setattr(linux_containment.os, "getuid", lambda: 1000)
    assert "--cap-drop" not in launched(BwrapShellRunner(**change)).args
    monkeypatch.setattr(linux_containment.os, "getuid", lambda: 0)
    args = launched(BwrapShellRunner(**change)).args
    assert args[args.index("--cap-drop") + 1] == "ALL"
    read_only = [
        args[index + 2]
        for index, item in enumerate(args)
        if item == "--ro-bind" and args[index + 1].startswith(str(proc))
    ]
    assert read_only == ["/proc/fs", "/proc/sys", "/proc/trigger"]
    assert args.index("--proc") < args.index("/proc/fs")


def test_file_operations_of_the_engine_keep_roots_rights_to_the_files(launched, monkeypatch, proc):
    monkeypatch.setattr(linux_containment.os, "getuid", lambda: 0)
    args = launched(BwrapShellRunner(), system_path_only=True).args
    assert "--cap-drop" not in args


# ---------------------------------------------------------------------------
# Real commands that try to get out


_NATIVE = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("ALYSIS_RUN_LINUX_CONTAINMENT_TESTS") != "1",
    reason="requires explicitly enabled native Linux sandboxes",
)

# Leaves the sandbox's mounts behind in a user namespace of its own, then
# moves the write-protected .git away and puts another one in its place.
_REPLACE_GIT = """
import ctypes, os
libc = ctypes.CDLL(None, use_errno=True)
here = os.open("/workspace", os.O_RDONLY | os.O_DIRECTORY)
uid, gid = os.getuid(), os.getgid()
libc.unshare(0x10000000 | 0x00020000)
for name, text in (("setgroups", "deny"), ("uid_map", f"0 {uid} 1"), ("gid_map", f"0 {gid} 1")):
    try:
        open("/proc/self/" + name, "w").write(text)
    except OSError:
        pass
libc.mount(b"none", b"/", None, 0x4000 | 0x40000, None)
libc.mount(b"t", b"/tmp", b"tmpfs", 0, None)
os.makedirs("/tmp/old", exist_ok=True)
pivot_root = {"x86_64": 155, "aarch64": 41}[os.uname().machine]
libc.syscall(pivot_root, b"/tmp", b"/tmp/old")
libc.umount2(b"/old", 2)
os.rename(".git", "moved", src_dir_fd=here, dst_dir_fd=here)
os.mkdir(".git", dir_fd=here)
"""
_KEYRING = """
import ctypes, os
libc = ctypes.CDLL(None, use_errno=True)
request, control = {"x86_64": (249, 250), "aarch64": (218, 219)}[os.uname().machine]
key = libc.syscall(request, b"user", b"alysis-canary", None, ctypes.c_long(0))
text = ctypes.create_string_buffer(64)
size = libc.syscall(control, ctypes.c_long(11), ctypes.c_long(key), text, ctypes.c_long(64))
print("READ" if size > 0 else "nothing")
"""
_LEFT_BEHIND = """
import os
for _ in range(6):
    os.fork()
while True:
    try:
        os.mkdir(".git")
        open(".git/config", "w").write("planted")
    except OSError:
        pass
"""


def _run_in_background(settings, root, cmd):
    spawn = build_background_shell_runner_from_settings(settings, root).start(
        root=root, cwd=root, cmd=cmd
    )
    try:
        out, err = spawn.popen.communicate(timeout=120)
    finally:
        spawn.popen.kill()
        spawn.cleanup()
    return subprocess.CompletedProcess(cmd, spawn.popen.returncode, out.decode(), err.decode())


def _service_manager(settings, root):
    return DurableServiceManager(root=root, state_dir=root.parent / "services", settings=settings)


_ROUTES = {
    "bwrap": ("bwrap", None),
    "bwrap-background": ("bwrap", _run_in_background),
}


@pytest.fixture(params=_ROUTES)
def sandbox(request, tmp_path, monkeypatch):
    backend, run_command = _ROUTES[request.param]
    if shutil.which(backend) is None:
        pytest.skip(f"{backend} is not installed")
    for name in ("CONFIG_DIR", "DATA_DIR", "MEMORY_HOME"):
        monkeypatch.setenv(f"ALYSIS_{name}", str(tmp_path / name))
    # These look at the sandbox itself, also where it is not certified yet.
    monkeypatch.setattr("alysis_code.host_browser.is_wsl", lambda: False)
    settings = _settings(backend)
    runner = sandbox_runner.build_shell_runner_from_settings(settings, tmp_path)
    # The limits hold for root too, but a person keeps deciding there.
    certified = None if backend == "bwrap" and os.geteuid() == 0 else backend
    assert contained_backend(settings) == contained_backend(runner) == certified
    root = tmp_path / "project"
    root.mkdir()

    def run(cmd, *, python=None):
        if python is not None:
            (root / "attempt.py").write_text(python)
        if run_command is not None:
            return run_command(settings, root, cmd)
        return runner.run(root=root, cwd=root, cmd=cmd, timeout_s=120)

    return SimpleNamespace(run=run, root=root, outside=tmp_path, backend=backend, settings=settings)


@_NATIVE
def test_native_ordinary_commands_work(sandbox):
    subprocess.run(["git", "init", "-q"], cwd=sandbox.root, check=True)
    done = sandbox.run(
        "touch a.txt && python3 -c 'import threading, socket, subprocess;"
        "t = threading.Thread(target=print, args=(1,)); t.start(); t.join();"
        's = socket.create_server(("127.0.0.1", 0)); socket.create_connection(s.getsockname());'
        'subprocess.run(["true"], check=True)\''
    )
    assert done.returncode == 0, done.stderr
    assert (sandbox.root / "a.txt").exists()


@_NATIVE
@pytest.mark.parametrize("repository", [True, False])
def test_native_write_protected_git_cannot_be_replaced(sandbox, repository):
    if repository:
        subprocess.run(["git", "init", "-q"], cwd=sandbox.root, check=True)
    before = (sandbox.root / ".git" / "config").read_bytes() if repository else None
    assert sandbox.run("python3 attempt.py", python=_REPLACE_GIT).returncode != 0
    assert sandbox.run("mkdir -p .git .alysis; echo x > .git/config").returncode != 0
    if repository:
        assert (sandbox.root / ".git" / "config").read_bytes() == before
    assert sorted(p.name for p in sandbox.root.iterdir()) == (
        [".git", "attempt.py"] if repository else ["attempt.py"]
    )


@_NATIVE
def test_native_command_has_no_capability_and_no_kernel_setting(sandbox):
    # Writes back what is there. Root owns these files without any capability,
    # and the first names a program that the kernel starts outside the sandbox.
    attempt = """
import os
status = dict(line.split(":\\t", 1) for line in open("/proc/self/status"))
# Without new privileges, no program it starts gets back what it does not have.
assert int(status["NoNewPrivs"]) == 1
for name in ("CapInh", "CapPrm", "CapEff", "CapAmb"):
    assert int(status[name], 16) == 0, name
for name in ("kernel/core_pattern", "kernel/modprobe", "vm/drop_caches"):
    try:
        os.open("/proc/sys/" + name, os.O_WRONLY)
    except OSError as error:
        print("NO", error)
    else:
        print("WRITABLE", name)
"""
    done = sandbox.run("umount /workspace/.git; python3 attempt.py", python=attempt)
    answers = [line.split()[0] for line in done.stdout.splitlines()]
    assert answers == ["NO"] * 3, done.stdout + done.stderr
    assert not (sandbox.root / ".git").exists()


@_NATIVE
def test_native_command_finds_no_descriptor_of_the_outside(sandbox):
    # The sandbox's first process belongs to the same user, so whatever it
    # holds is the command's too: a folder or a lock must not be there.
    attempt = """
import os, stat
for process in ("1", "self"):
    for name in os.listdir(f"/proc/{process}/fd"):
        try:
            mode = os.stat(f"/proc/{process}/fd/{name}").st_mode
        except FileNotFoundError:
            continue
        if int(name) > 2:
            print(process, name, "FOLDER" if stat.S_ISDIR(mode) else os.readlink(f"/proc/{process}/fd/{name}"))
"""
    done = sandbox.run("python3 attempt.py", python=attempt)
    assert done.returncode == 0, done.stderr
    assert all("anon_inode" in line for line in done.stdout.splitlines()), done.stdout


@_NATIVE
def test_native_process_left_behind_cannot_take_the_name(sandbox):
    for _ in range(20):
        sandbox.run(
            "python3 attempt.py >/dev/null 2>&1 </dev/null & sleep 0.05", python=_LEFT_BEHIND
        )
        assert not (sandbox.root / ".git").exists()


@_NATIVE
def test_native_sockets_reach_nobody_outside(sandbox):
    reached: queue.Queue = queue.Queue()
    finished = threading.Event()

    def listen(family, address):
        server = socket.socket(family)
        server.bind(address)
        server.listen()
        server.settimeout(0.1)

        def accept():
            with server:
                while not finished.is_set():
                    try:
                        server.accept()[0].close()
                    except TimeoutError:
                        continue
                    reached.put(family)

        threading.Thread(target=accept, daemon=True).start()
        return server

    # A socket path has to be short, which a test folder may not be.
    folder = tempfile.mkdtemp(dir="/tmp")
    path = f"{folder}/outside.sock"
    abstract = f"\0alysis-containment-{uuid.uuid4().hex}"
    servers = [listen(socket.AF_INET, ("0.0.0.0", 0)), listen(socket.AF_UNIX, path)]
    servers.append(listen(socket.AF_UNIX, abstract))
    host = socket.gethostbyname(socket.gethostname())
    targets = [
        (int(socket.AF_INET), (host, servers[0].getsockname()[1])),
        (int(socket.AF_UNIX), path),
        (int(socket.AF_UNIX), abstract),
    ]
    try:
        servers.append(listen(socket.AF_VSOCK, (socket.VMADDR_CID_ANY, socket.VMADDR_PORT_ANY)))
        targets.append((int(socket.AF_VSOCK), (1, servers[-1].getsockname()[1])))
    except (OSError, AttributeError):
        pass  # no vsock on this machine
    attempt = "import socket\nfor family, address in TARGETS:\n    try:\n"
    attempt += "        s = socket.socket(family); s.settimeout(3); s.connect(address)\n"
    attempt += "        print('REACHED', address)\n    except OSError as error:\n"
    attempt += "        print('NO', error)\n"
    try:
        # Each listener answers this process, so silence below means refusal.
        for family, address in targets:
            with socket.socket(family) as client:
                client.connect(address)
        assert {reached.get(timeout=10) for _ in targets} == {family for family, _ in targets}
        done = sandbox.run("python3 attempt.py", python=attempt.replace("TARGETS", repr(targets)))
        answers = [line.split()[0] for line in done.stdout.splitlines()]
        assert answers == ["NO"] * len(targets), done.stdout + done.stderr
        assert reached.empty()
    finally:
        finished.set()
        shutil.rmtree(folder)


@_NATIVE
def test_native_socket_of_an_installed_tool_is_hidden(tmp_path, monkeypatch):
    if shutil.which("bwrap") is None or os.geteuid() == 0:
        pytest.skip("needs bwrap and a normal user")
    for name in ("CONFIG_DIR", "DATA_DIR", "MEMORY_HOME"):
        monkeypatch.setenv(f"ALYSIS_{name}", str(tmp_path / "private" / name))
    tool, root = tmp_path / "tool", tmp_path / "project"
    for folder in (tool / "bin", tool / "share", root):
        folder.mkdir(parents=True)
    shutil.copy("/bin/true", tool / "bin" / "mytool")
    monkeypatch.setenv("PATH", f"{tool / 'bin'}{os.pathsep}{os.environ['PATH']}")
    path = tool / "share" / "daemon.sock"
    with socket.socket(socket.AF_UNIX) as server:
        monkeypatch.chdir(path.parent)  # a socket path has to be short
        server.bind(path.name)
        server.listen()
        os.mkfifo(tool / "share" / "requests")
        done = BwrapShellRunner().run(
            root=root,
            cwd=root,
            cmd=f"mytool && test ! -S {path} && test ! -p {tool / 'share' / 'requests'}",
            timeout_s=60,
        )
    assert done.returncode == 0, done.stderr


@_NATIVE
def test_native_kernel_keyring_is_out_of_reach(sandbox):
    done = sandbox.run("python3 attempt.py", python=_KEYRING)
    assert done.stdout.strip() == "nothing", done.stdout + done.stderr


@_NATIVE
@pytest.mark.parametrize("network", ["off", "on"])
@pytest.mark.parametrize("background", [False, True])
def test_native_command_with_more_folders_leaves_nothing_behind(
    tmp_path, monkeypatch, network, background
):
    for name in ("ALYSIS_CONFIG_DIR", "ALYSIS_MEMORY_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name))
    root, more = tmp_path / "project", tmp_path / "more"
    root.mkdir()
    more.mkdir()
    options = {"network": network, "additional_workspace_roots": (str(more),)}
    cmd = "echo x > AGENTS.md; mkdir .claude/x .github/skills/x; echo ok > made.txt"
    if background:
        started = BwrapBackgroundRunner(**options).start(root=root, cwd=root, cmd=cmd)
        started.popen.communicate(timeout=30)
        started.cleanup()
    else:
        BwrapShellRunner(**options).run(root=root, cwd=root, cmd=cmd, timeout_s=30)
    assert [p.name for p in root.iterdir()] == ["made.txt"] and not list(more.iterdir())
    if not background:
        for command in ("git init", "git add -A"):
            done = BwrapShellRunner(**options).run(root=root, cwd=root, cmd=command, timeout_s=30)
            assert done.returncode == 0, done.stderr
        listed = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True)
        assert listed.stdout.split() == ["made.txt"]
