from __future__ import annotations

import errno
from pathlib import Path

import psutil
import pytest

from alysis_code import durable_service_manager as dsm
from alysis_code.sandbox_settings import ShellSandboxSettings


def manager_at(root: Path) -> dsm.DurableServiceManager:
    return dsm.DurableServiceManager(
        root=root, state_dir=root / "services", settings=ShellSandboxSettings(mode="off")
    )


class CleanupProcess:
    def __init__(self, pid: int, created: float, *, ignores_signals: bool = False):
        self.pid = pid
        self.created = created
        self.alive = True
        self.ignores_signals = ignores_signals
        self.descendants = []
        self.signals = []

    def create_time(self):
        return self.created

    def is_running(self):
        return self.alive

    def children(self, recursive=False):
        assert recursive
        return self.descendants

    def terminate(self):
        self.signals.append("terminate")
        if not self.ignores_signals:
            self.alive = False

    def kill(self):
        self.signals.append("kill")
        if not self.ignores_signals:
            self.alive = False

    def status(self):
        return psutil.STATUS_RUNNING


@pytest.fixture
def incomplete_cleanup(tmp_path, monkeypatch):
    manager = manager_at(tmp_path)
    leader = CleanupProcess(101, 100.0)
    child = CleanupProcess(102, 101.0, ignores_signals=True)
    leader.descendants = [child]
    processes = {leader.pid: leader, child.pid: child}
    metadata = {
        "service_id": "svc_pending",
        "ownership": "DURABLE_SERVICE",
        "root": str(tmp_path.resolve()),
        "backend": "host",
        "pid": leader.pid,
        "pid_start_token": "owned-leader",
        "readiness": {"type": "process_alive"},
    }
    manager._write_metadata(metadata)
    monkeypatch.setattr(dsm.psutil, "Process", lambda pid: processes[pid])
    monkeypatch.setattr(dsm, "_pid_start_token", lambda _pid: "owned-leader")
    monkeypatch.setattr(dsm, "_pid_exists", lambda pid: processes[pid].alive)
    monkeypatch.setattr(
        dsm.psutil,
        "wait_procs",
        lambda candidates, timeout: (
            [process for process in candidates if not process.alive],
            [process for process in candidates if process.alive],
        ),
    )
    return manager, leader, child, processes


def test_pending_descendant_retains_identity_and_resumed_cleanup_after_leader_exit(
    incomplete_cleanup, monkeypatch
):
    manager, leader, child, _ = incomplete_cleanup
    terminate = leader.terminate

    def observe_durable_identity_before_first_signal():
        saved = manager._read_metadata("svc_pending")
        assert saved["cleanup_pending"] is True
        assert {record["pid"] for record in saved["cleanup_processes"]} == {101, 102}
        terminate()

    monkeypatch.setattr(leader, "terminate", observe_durable_identity_before_first_signal)
    first = manager.stop("svc_pending")
    assert first["stopped"] is False
    assert first["cleanup_pending"] is True
    assert child.signals == ["terminate", "kill"]
    assert manager._read_metadata("svc_pending")["cleanup_processes"] == [
        {"pid": 102, "create_time": 101.0}
    ]
    assert leader.alive is False
    child.ignores_signals = False
    fresh = manager_at(manager.root)
    assert fresh.stop("svc_pending")["stopped"] is True
    assert child.alive is False
    assert fresh._read_metadata("svc_pending") is None


def test_resumed_cleanup_never_signals_reused_descendant_pid(incomplete_cleanup):
    manager, _, child, processes = incomplete_cleanup
    assert manager.stop("svc_pending")["stopped"] is False
    replacement = CleanupProcess(child.pid, 999.0)
    processes[child.pid] = replacement
    fresh = manager_at(manager.root)
    assert fresh.stop("svc_pending")["stopped"] is True
    assert replacement.alive is True
    assert replacement.signals == []


def test_resumed_cleanup_never_signals_reused_leader_pid(incomplete_cleanup):
    manager, leader, child, processes = incomplete_cleanup
    assert manager.stop("svc_pending")["stopped"] is False
    replacement = CleanupProcess(leader.pid, 999.0)
    processes[leader.pid] = replacement
    # Match the real creation-token mismatch for a recycled leader PID.
    original_token = dsm._pid_start_token
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            dsm,
            "_pid_start_token",
            lambda pid: "unrelated" if pid == leader.pid else original_token(pid),
        )
        child.ignores_signals = False
        assert manager_at(manager.root).stop("svc_pending")["stopped"] is True
    assert child.alive is False
    assert replacement.alive is True
    assert replacement.signals == []


def test_uninspectable_retained_descendant_keeps_cleanup_pending(incomplete_cleanup, monkeypatch):
    manager, leader, child, _ = incomplete_cleanup
    assert manager.stop("svc_pending")["stopped"] is False

    def process(pid):
        if pid == child.pid:
            raise psutil.AccessDenied(pid)
        return leader

    monkeypatch.setattr(dsm.psutil, "Process", process)
    fresh = manager_at(manager.root)
    result = fresh.stop("svc_pending")
    assert result["stopped"] is False
    assert result["cleanup_pending"] is True
    assert fresh._read_metadata("svc_pending")["cleanup_processes"] == [
        {"pid": child.pid, "create_time": child.created}
    ]


@pytest.mark.parametrize("code", [errno.EINVAL, errno.EMFILE])
def test_wait_survives_a_process_that_ends_while_it_is_looked_up(
    incomplete_cleanup, monkeypatch, code
):
    _, leader, child, _ = incomplete_cleanup
    answers = [OSError(code, "pidfd_open"), ([leader], [child])]

    def wait_procs(processes, timeout):
        answer = answers.pop(0)
        if isinstance(answer, OSError):
            raise answer
        return answer

    monkeypatch.setattr(dsm.psutil, "wait_procs", wait_procs)
    # What else goes wrong says nothing about any of them.
    expected = [child] if code == errno.EINVAL else [leader, child]
    assert dsm._wait_for_processes([leader, child], 5.0) == expected


def test_failure_to_persist_cleanup_inventory_prevents_signalling(incomplete_cleanup, monkeypatch):
    manager, leader, child, _ = incomplete_cleanup

    def disk_failure(_metadata):
        raise OSError("cleanup inventory cannot be persisted")

    monkeypatch.setattr(manager, "_write_metadata", disk_failure)
    with pytest.raises(OSError, match="cannot be persisted"):
        manager.stop("svc_pending")
    assert leader.signals == child.signals == []
    assert leader.alive and child.alive
