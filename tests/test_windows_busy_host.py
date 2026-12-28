"""On a busy Windows PC the questions before a command are asked once, not per command."""

from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from alysis_code import _windows_sandbox_job as jobs
from alysis_code import windows_mxc as mxc
from alysis_code import windows_sandbox as native
from alysis_code.config import ConfigError
from alysis_code.patient_wait import FILE_WORK, PatientTimeout, stopping_with
from alysis_code.process_reaping import CommandCancelledError
from alysis_code.sandbox_settings import ShellSandboxSettings

SHELL = Path("C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")


@pytest.fixture
def host(monkeypatch):
    state = SimpleNamespace(sources=("RemoteSigned",), policy="RemoteSigned", queries=0)

    def query(_shell):
        state.queries += 1
        if isinstance(state.policy, Exception):
            raise state.policy
        return state.policy

    monkeypatch.setattr(native, "_execution_policy_sources", lambda _shell: state.sources)
    monkeypatch.setattr(native, "_powershell_execution_policy", query)
    return state


def test_the_policy_is_asked_once_while_its_settings_stay_the_same(host):
    assert [native.host_execution_policy(SHELL) for _ in range(5)] == ["RemoteSigned"] * 5
    assert host.queries == 1


def test_a_changed_policy_counts_from_the_next_command(host):
    native.host_execution_policy(SHELL)
    host.sources, host.policy = ("AllSigned",), "AllSigned"
    assert native.host_execution_policy(SHELL) == "AllSigned"
    host.sources, host.policy = ("RemoteSigned",), "RemoteSigned"
    assert native.host_execution_policy(SHELL) == "RemoteSigned"
    assert host.queries == 3


def test_settings_that_cannot_be_read_mean_asking_every_time(host):
    host.sources = None
    for policy in ("RemoteSigned", "Restricted"):
        host.policy = policy
        assert native.host_execution_policy(SHELL) == policy


def test_an_answer_from_other_settings_is_not_remembered_for_these(host, monkeypatch):
    these = host.sources

    def query(_shell):
        host.queries += 1
        if host.queries == 1:
            # Somebody loosens the policy just before PowerShell reads it, and takes that back.
            host.sources = ("Bypass",)
            return "Bypass"
        return "RemoteSigned"

    monkeypatch.setattr(native, "_powershell_execution_policy", query)
    native.host_execution_policy(SHELL)
    host.sources = these
    assert native.host_execution_policy(SHELL) == "RemoteSigned"


def test_a_failed_query_is_not_remembered(host):
    host.policy = ConfigError("Cannot read the host Windows PowerShell execution policy")
    with pytest.raises(ConfigError):
        native.host_execution_policy(SHELL)
    host.policy = "RemoteSigned"
    assert native.host_execution_policy(SHELL) == "RemoteSigned"


def test_commands_that_start_together_share_one_query_and_can_be_stopped(host, monkeypatch):
    asked, answer = threading.Event(), threading.Event()

    def query(_shell):
        host.queries += 1
        asked.set()
        assert answer.wait(30)
        return "RemoteSigned"

    monkeypatch.setattr(native, "_powershell_execution_policy", query)
    answers = []
    threads = [
        threading.Thread(target=lambda: answers.append(native.host_execution_policy(SHELL)))
        for _ in range(6)
    ]
    for thread in threads:
        thread.start()
    assert asked.wait(30)
    with stopping_with(lambda: True), pytest.raises(CommandCancelledError):
        native.host_execution_policy(SHELL)
    answer.set()
    for thread in threads:
        thread.join(30)
    assert answers == ["RemoteSigned"] * 6 and host.queries == 1


@pytest.mark.skipif(os.name != "nt", reason="reads the registry")
def test_the_real_settings_can_be_read_and_follow_the_process_preference(monkeypatch):
    shell = Path(os.environ["SystemRoot"], *SHELL.parts[2:])
    monkeypatch.delenv("PSExecutionPolicyPreference", raising=False)
    first = native._execution_policy_sources(shell)
    assert first is not None and first == native._execution_policy_sources(shell)
    monkeypatch.setenv("PSExecutionPolicyPreference", "Restricted")
    assert native._execution_policy_sources(shell) != first


@pytest.mark.parametrize("ask", ["policy", "helper"])
def test_stop_during_a_question_is_a_stop_and_not_a_failure(monkeypatch, tmp_path, ask):
    def stopped(*_args, **_kwargs):
        raise CommandCancelledError("question")

    monkeypatch.setattr(native, "run_patiently", stopped)
    monkeypatch.delenv("PSExecutionPolicyPreference", raising=False)
    with pytest.raises(CommandCancelledError):
        if ask == "policy":
            native._powershell_execution_policy(tmp_path / "Windows/System32/a/b/powershell.exe")
        else:
            native._helper_json(tmp_path / "helper.exe", "status")


@pytest.fixture
def helper(tmp_path, monkeypatch):
    path = tmp_path / "helper.exe"
    path.write_bytes(b"pinned helper of this test")
    monkeypatch.setattr(mxc.platform, "system", lambda: "Windows")
    monkeypatch.setattr(mxc, "_local_path", lambda p, **_: p)
    monkeypatch.setattr(mxc, "_qualified_helpers", set())
    monkeypatch.setenv("ALYSIS_WINDOWS_MXC_HELPER", str(path))
    monkeypatch.setenv("ALYSIS_WINDOWS_MXC_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    asked = []
    answers = {"mxc-protocol": mxc.helper_contract(), "mxc-probe": {"available": True}}

    def ask(_helper, operation):
        asked.append(operation)
        return answers[operation]

    monkeypatch.setattr(mxc, "_helper_json", ask)
    return path, asked, answers


def test_a_confirmed_helper_is_not_questioned_again(helper):
    path, asked, _ = helper
    assert [mxc.resolve_helper() for _ in range(4)] == [path] * 4
    assert asked == ["mxc-protocol", "mxc-probe"]


def test_a_confirmed_helper_that_changed_is_refused(helper):
    path, asked, _ = helper
    mxc.resolve_helper()
    path.write_bytes(b"something else")
    with pytest.raises(ConfigError, match="integrity"):
        mxc.resolve_helper()
    assert len(asked) == 2


def test_another_helper_and_a_refusal_are_asked_again(helper, monkeypatch):
    path, asked, answers = helper
    answers["mxc-probe"] = {"available": False}
    for _ in range(2):
        with pytest.raises(ConfigError, match="does not support"):
            mxc.resolve_helper()
    assert len(asked) == 4
    answers["mxc-probe"] = {"available": True}
    mxc.resolve_helper()
    path.write_bytes(b"an updated helper")
    monkeypatch.setenv("ALYSIS_WINDOWS_MXC_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    mxc.resolve_helper()
    assert len(asked) == 8


@pytest.mark.parametrize(
    "waited,allowed", [(0, 300), (100, 200), (290, FILE_WORK.quiet_s)], ids=str
)
def test_waiting_for_the_folder_counts_but_leaves_the_worker_a_fair_time(
    tmp_path, monkeypatch, waited, allowed
):
    from alysis_code import windows_mxc_scratch as scratch

    now = [1000.0]
    leases = []

    class Lease:
        def __init__(self, _workspace, timeout, _cancel):
            leases.append(timeout)
            now[0] += waited

        def close(self):
            leases.append("closed")

    # The real module needs Windows; the runner imports it when it runs.
    monkeypatch.setitem(
        sys.modules,
        "alysis_code._windows_git_reservations",
        SimpleNamespace(
            GitLease=Lease, GitReservations=lambda **_: SimpleNamespace(close=lambda: [])
        ),
    )
    monkeypatch.setattr(scratch, "create_scratch", lambda: tmp_path)
    monkeypatch.setattr(scratch, "remove_scratch", lambda _path: None)
    monkeypatch.setattr(mxc, "_take_back_reservations", lambda _roots: None)
    monkeypatch.setattr(mxc, "time", SimpleNamespace(monotonic=lambda: now[0]))
    given = []

    def run(self, *, cmd, timeout_s, **_):
        given.append(timeout_s)
        return subprocess.CompletedProcess(str(cmd), 0, "", "")

    monkeypatch.setattr(native.WindowsNativeRunner, "run", run)
    runner = mxc.WindowsMxcRunner(ShellSandboxSettings(filesystem_access="workspace-write"))
    runner.run_file_worker(root=tmp_path, arguments=["x"], timeout_s=300)
    runner.run(root=tmp_path, cwd=tmp_path, cmd="Write-Output 'γεια'", timeout_s=40)
    # A person's command keeps the time it asked for.
    assert given == [allowed, 40]
    # It also waits longer than that for another command in the folder.
    assert leases == [300, "closed", native._SANDBOX_SETUP_S, "closed"]


def test_a_file_a_running_command_must_not_get_waits_and_says_so(tmp_path, monkeypatch):
    from alysis_code import windows_mxc_scratch as scratch
    from alysis_code.config import ConfigError
    from alysis_code.interrupted_writes import SETTLE_TOOL
    from alysis_code.windows_mxc_reservations import records_folder

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setitem(
        sys.modules,
        "alysis_code._windows_git_reservations",
        SimpleNamespace(
            GitLease=lambda *_: SimpleNamespace(close=lambda: None),
            GitReservations=lambda **_: SimpleNamespace(close=lambda: []),
        ),
    )
    monkeypatch.setattr(scratch, "create_scratch", lambda: tmp_path)
    monkeypatch.setattr(scratch, "remove_scratch", lambda _path: None)
    monkeypatch.setattr(mxc, "_take_back_reservations", lambda _roots: None)
    done = []
    monkeypatch.setattr(
        native.WindowsNativeRunner, "run", lambda self, *, cmd, **_: done.append(cmd.changes)
    )
    runner = mxc.WindowsMxcRunner(ShellSandboxSettings(filesystem_access="workspace-write"))

    def change(path, tool="fs_edit_prepared"):
        runner.run_file_worker(root=root, arguments=["x"], timeout_s=30, tool=tool, changes=(path,))

    change("AGENTS.md")
    record = records_folder(root) / "running.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}")
    for path in ("AGENTS.md", ".claude/skills/épreuve/SKILL.md"):
        with pytest.raises(ConfigError, match="stop it, and try again"):
            change(path)
    change("größe.py")
    change("AGENTS.md", SETTLE_TOOL)
    record.rename(record.with_suffix(".ended"))
    change("AGENTS.md")
    assert done == [("AGENTS.md",), ("größe.py",), ("AGENTS.md",), ("AGENTS.md",)]


def test_the_job_counts_work_of_all_its_processes():
    def query(_handle, kind, target, size, _needed):
        info = target._obj
        assert kind == 8 and size == ctypes.sizeof(info)
        info.basic.user_time, info.basic.kernel_time = 15_000_000, 5_000_000
        info.basic.page_faults, info.basic.total, info.basic.active = 70, 4, 3
        info.transferred[0], info.transferred[1], info.transferred[2] = 1000, 24, 5
        return True

    job = object.__new__(jobs.WindowsSandboxJob)
    job._handle, job._kernel = 1, SimpleNamespace(QueryInformationJobObject=query)
    work = job.work_done()
    assert (work.cpu_s, work.transferred, work.page_faults, work.processes) == (
        2.0,
        1024,
        70,
        (4, 3),
    )
    if os.name == "nt":
        assert ctypes.sizeof(jobs._WorkAccounting) == 96


@pytest.mark.skipif(os.name != "nt", reason="Windows job accounting")
@pytest.mark.parametrize("busy", [True, False], ids=["working", "stuck"])
def test_a_real_job_shows_whether_its_worker_gets_on(tmp_path, monkeypatch, busy):
    from alysis_code.patient_wait import PatientLimit, patiently

    # Half of the processor time the limit gives, however slow the computer is, spread over more
    # time on the clock than it gives.
    work = "end = time.process_time() + 0.12\n while time.process_time() < end: pass\n"
    step = f"{work} time.sleep(0.3)" if busy else "time.sleep(0.5)"
    code = f"import sys, time\nsys.stdin.buffer.read()\nfor _ in range(16):\n {step}\nprint('ok')"
    executable = getattr(sys, "_base_executable", None) or sys.executable
    runner = mxc.WindowsMxcRunner(ShellSandboxSettings(filesystem_access="read-only"))
    monkeypatch.setattr(
        runner.__class__, "_prepare", lambda self, **_: ([executable, "-c", code], b"{}")
    )
    started = time.monotonic()
    with patiently(PatientLimit(quiet_s=4, longest_s=60)):
        call = lambda: runner.run_file_worker(  # noqa: E731
            root=tmp_path, arguments=["x"], timeout_s=60, cancel_check=lambda: False
        )
        if busy:
            assert call().stdout.strip() == "ok"
            assert time.monotonic() - started > 4
        else:
            with pytest.raises(subprocess.TimeoutExpired, match="no progress"):
                call()


def test_the_message_does_not_suggest_a_shared_pool_of_workers():
    expired = PatientTimeout(["helper"], 30, "it made no progress for 30 seconds")
    said = str(native._FileWorkerTimeout(expired, (4, 4)))
    assert "it made no progress for 30 seconds" in said
    assert "4 processes this worker had started" in said
