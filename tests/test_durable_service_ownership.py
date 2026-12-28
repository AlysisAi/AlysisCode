from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from alysis_code import durable_service_manager as dsm
from alysis_code.agent.acceptance_contract import durable_service_problem
from alysis_code.patient_wait import PatientLimit, WorkDone
from alysis_code.sandbox_settings import ShellSandboxSettings


@pytest.fixture
def manager(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "index.html").write_text("owned-service", encoding="utf-8")
    result = dsm.DurableServiceManager(
        root=root, state_dir=tmp_path / "services", settings=ShellSandboxSettings(mode="off")
    )
    yield result
    for service_id in tuple(result._popens):
        # Restore metadata in tests which intentionally change a creation token.
        popen = result._popens[service_id]
        metadata = result._read_metadata(service_id)
        if metadata and popen.poll() is None:
            metadata["pid_start_token"] = dsm._pid_start_token(popen.pid)
            result._write_metadata(metadata)
        result.stop(service_id)


def preview(manager: dsm.DurableServiceManager) -> dsm.DurableServiceStart:
    started = manager.start_preview(cwd=manager.root, access="local")
    assert started.payload["status"] == "running", started.payload
    return started


@pytest.fixture
def sleeper():
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    yield process
    process.terminate()
    process.wait(timeout=3)


def test_preview_readiness_proves_it_owns_its_listener(manager):
    readiness = preview(manager).payload["readiness"]
    assert readiness["status"] == "ready"
    assert readiness["endpoint_owned"] is True
    assert readiness["strength"] == "owned_endpoint"


@pytest.mark.parametrize("listener_visibility", ["native", "missing"])
def test_unrelated_listener_cannot_prove_a_process_owns_it(
    sleeper, monkeypatch, listener_visibility
):
    if listener_visibility == "missing":
        monkeypatch.setattr(dsm.psutil, "net_connections", lambda **_: [])
        monkeypatch.setattr(dsm, "_macos_tcp_listeners", lambda _: [])
    metadata = {"pid": sleeper.pid, "pid_start_token": dsm._pid_start_token(sleeper.pid)}
    with socket.socket() as unrelated:
        unrelated.bind(("127.0.0.1", 0))
        unrelated.listen(16)
        outcome = dsm._endpoint_ownership(metadata, peer=unrelated.getsockname(), timeout_s=0.5)
    # OS socket enumeration can omit the reachable foreign listener. Both
    # observations must fail closed; neither proves this process's ownership.
    assert outcome["endpoint_owned"] is False
    assert outcome["detail"] in {
        "endpoint is occupied by an unrelated or unidentifiable listener",
        "no owned listener was visible for the endpoint",
    }


def test_unverifiable_process_identity_never_owns_an_endpoint(sleeper):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        outcome = dsm._endpoint_ownership(
            {"pid": sleeper.pid, "pid_start_token": "process:recycled-pid"},
            peer=listener.getsockname(),
        )
    assert outcome["endpoint_owned"] is False
    assert outcome["detail"] == "service process identity cannot be verified"


@pytest.mark.parametrize("token", [None, "process:recycled-pid"])
def test_fresh_manager_refuses_unverifiable_pid_and_preserves_process(manager, token):
    started = preview(manager)
    metadata = manager._read_metadata(started.service_id)
    metadata["pid_start_token"] = token
    manager._write_metadata(metadata)
    fresh = dsm.DurableServiceManager(
        root=manager.root, state_dir=manager.state_dir, settings=manager.settings
    )
    status = fresh.status(started.service_id)
    assert status["identity_valid"] is False
    assert status["readiness"]["status"] == "failed"
    stopped = fresh.stop(started.service_id)
    assert not stopped["stopped"]
    assert stopped["failure_category"] == "stale_metadata_identity_mismatch"
    assert manager._popens[started.service_id].poll() is None


def test_missing_os_listener_visibility_fails_closed(manager, monkeypatch):
    started = preview(manager)

    def denied(*_args, **_kwargs):
        raise psutil.AccessDenied()

    monkeypatch.setattr(dsm.psutil, "net_connections", denied)
    monkeypatch.setattr(dsm, "_macos_tcp_listeners", lambda _: denied())
    result = manager._check_readiness(
        metadata=manager._read_metadata(started.service_id), timeout_s=0
    )
    assert result["status"] == "failed"
    assert "AccessDenied" in result["detail"]


@pytest.mark.skipif(sys.platform != "darwin", reason="requires the native macOS listener table")
def test_macos_process_listener_inspection_without_global_privileges(manager, monkeypatch):
    def denied(*_args, **_kwargs):
        raise psutil.AccessDenied()

    monkeypatch.setattr(dsm.psutil, "net_connections", denied)
    started = preview(manager)
    assert started.payload["readiness"]["endpoint_owned"] is True


def test_preview_metadata_write_failure_cleans_owned_candidate(manager, monkeypatch):
    original_write = manager._write_metadata
    terminated = []
    original_terminate = manager._terminate_loaded_metadata

    def write(metadata):
        if metadata.get("preview_urls"):
            raise OSError("preview metadata persistence failure")
        original_write(metadata)

    def terminate(metadata, **kwargs):
        terminated.append(dict(metadata))
        return original_terminate(metadata, **kwargs)

    monkeypatch.setattr(manager, "_write_metadata", write)
    monkeypatch.setattr(manager, "_terminate_loaded_metadata", terminate)
    with pytest.raises(OSError, match="preview metadata persistence failure"):
        manager.start_preview(cwd=manager.root, access="local")
    assert terminated and terminated[0]["preview_urls"]
    assert all(popen.poll() is not None for popen in manager._popens.values())


def test_stale_metadata_never_kills_an_unrelated_process(manager):
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    try:
        metadata = {
            "service_id": "svc_reused",
            "ownership": "DURABLE_SERVICE",
            "root": str(manager.root),
            "pid": unrelated.pid,
            "pid_start_token": "obsolete-creation-token",
            "readiness": {"type": "process_alive"},
        }
        manager._write_metadata(metadata)
        result = manager.stop("svc_reused")
        assert result["stopped"] is False
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=3)


def test_container_name_reuse_cannot_authorize_cleanup(manager, monkeypatch):
    started = preview(manager)
    metadata = manager._read_metadata(started.service_id)
    metadata.update(backend="docker", container_name="reused-name", container_id="original-id")
    manager._write_metadata(metadata)
    monkeypatch.setattr(dsm.shutil, "which", lambda _name: "docker")
    calls = []

    def run(args, **_kwargs):
        calls.append(args)
        assert args[1] == "inspect", "must not remove the unrelated container"
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "id": "different-id",
                    "service": started.service_id,
                    "running": True,
                }
            ),
        )

    monkeypatch.setattr(dsm.subprocess, "run", run)
    result = manager.stop(started.service_id)
    assert result["stopped"] is False
    assert result["failure_category"] == "service_cleanup_unverified"
    assert result["cleanup_pending"] is True
    assert manager._read_metadata(started.service_id) is not None
    assert calls
    # This test's actual process is a host preview. Restore its real backend so
    # fixture cleanup does not need a Docker engine.
    metadata["backend"] = "host-preview"
    manager._write_metadata(metadata)


@pytest.mark.parametrize("owner_header,owner", [("pid", "123"), ("process:pid", "Worker Name:123")])
def test_macos_listener_table_preserves_owner_and_wildcard_family(owner_header, owner):
    table = (
        f"Proto Recv-Q Send-Q Local Address Foreign Address (state) rhiwat shiwat {owner_header} epcb\n"
        f"tcp4 0 0 127.0.0.1.8080 *.* LISTEN 1 1 {owner} 0\n"
        f"tcp6 0 0 *.8081 *.* LISTEN 1 1 {owner} 0\n"
        f"tcp46 0 0 *.8082 *.* LISTEN 1 1 {owner} 0\n"
    )
    rows = dsm._parse_macos_tcp_listeners(table)
    assert [(r.laddr.ip, r.laddr.port, r.pid) for r in rows] == [
        ("127.0.0.1", 8080, 123),
        ("::", 8081, 123),
        ("0.0.0.0", 8082, 123),
        ("::", 8082, 123),
    ]


@pytest.mark.parametrize(
    "output", ["", "tcp4 0 0 unknown", "Proto Local Address (state) pid\ntcp4 malformed"]
)
def test_macos_listener_table_rejects_missing_or_unparseable_ownership(output):
    with pytest.raises(ValueError):
        dsm._parse_macos_tcp_listeners(output)


@pytest.fixture
def without_listener_table(monkeypatch):
    """A Mac whose netstat ends well and says nothing, as for a program without a developer's
    signature. Other systems ask their processes the same way here."""
    run = subprocess.run

    def silent(args, **kwargs):
        if args[0] != "/usr/sbin/netstat":
            return run(args, **kwargs)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(dsm.subprocess, "run", silent)
    if sys.platform != "darwin":
        monkeypatch.setattr(
            dsm.psutil, "net_connections", lambda **_: dsm._macos_tcp_listeners(10.0)
        )
        # Linux keeps some processes from their own user, macOS doesn't.
        here = psutil.Process()
        monkeypatch.setattr(
            dsm.psutil, "process_iter", lambda: iter([here, *here.children(recursive=True)])
        )


@pytest.mark.skipif(os.name == "nt", reason="Windows has no user ids")
def test_a_preview_starts_where_macos_gives_no_listener_table(manager, without_listener_table):
    readiness = preview(manager).payload["readiness"]
    assert readiness["status"] == "ready"
    assert readiness["endpoint_owned"] is True


@pytest.mark.skipif(os.name == "nt", reason="Windows has no user ids")
@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_without_a_listener_table_another_programs_listener_is_still_seen(
    sleeper, without_listener_table, host
):
    metadata = {"pid": sleeper.pid, "pid_start_token": dsm._pid_start_token(sleeper.pid)}
    with socket.socket() as unrelated:
        unrelated.bind((host, 0))
        unrelated.listen(16)
        outcome = dsm._endpoint_ownership(
            metadata, peer=("127.0.0.1", unrelated.getsockname()[1]), timeout_s=10
        )
    assert outcome["endpoint_owned"] is False
    assert outcome["detail"] == "endpoint is occupied by an unrelated or unidentifiable listener"


def _process(pid, *, user, address=None):
    def net_connections(kind):
        if address is None:
            raise psutil.AccessDenied(pid)
        return [
            SimpleNamespace(status=psutil.CONN_LISTEN, laddr=(address, 8080)),
            SimpleNamespace(status=psutil.CONN_ESTABLISHED, laddr=(address, 8081)),
            SimpleNamespace(status=psutil.CONN_LISTEN, laddr=()),
        ]

    return SimpleNamespace(
        pid=pid,
        net_connections=net_connections,
        uids=lambda: SimpleNamespace(real=501, effective=user),
    )


def test_a_process_of_this_user_that_cannot_be_read_leaves_ownership_open(monkeypatch):
    monkeypatch.setattr(dsm.os, "geteuid", lambda: 501, raising=False)
    # Another user's process, and one started by this user that runs as root.
    processes = [_process(1, user=0), _process(2, user=502), _process(3, user=501, address="::")]
    monkeypatch.setattr(dsm.psutil, "process_iter", lambda: iter(processes))
    rows = dsm._own_processes_tcp_listeners(5)
    assert [(row.laddr.ip, row.laddr.port, row.pid) for row in rows] == [
        ("0.0.0.0", 8080, 3),
        ("::", 8080, 3),
    ]
    processes.append(_process(4, user=501))
    with pytest.raises(psutil.AccessDenied):
        dsm._own_processes_tcp_listeners(5)
    with pytest.raises(subprocess.TimeoutExpired):
        dsm._own_processes_tcp_listeners(0)


@pytest.fixture
def slow_preview(monkeypatch):
    """Previews whose address can be read only once ``ready`` is set."""
    monkeypatch.setattr(dsm, "_PREVIEW_START", PatientLimit(quiet_s=0.75, longest_s=60, busy_s=60))
    read = dsm._read_preview_ready
    state = SimpleNamespace(ready=False, looks=0)

    def reads(path, **kwargs):
        if not state.ready:
            raise OSError("preview readiness file has not been created")
        return read(path, **kwargs)

    monkeypatch.setattr(dsm, "_read_preview_ready", reads)
    return state


def test_a_preview_that_is_still_starting_is_not_ended(manager, slow_preview, monkeypatch):
    def working(_pid):
        slow_preview.looks += 1
        # Three times as long as a preview may do nothing, and then until it really listens.
        slow_preview.ready = slow_preview.looks >= 45
        return WorkDone(cpu_s=0.0, transferred=slow_preview.looks)

    monkeypatch.setattr(dsm, "process_tree_work", working)
    started = manager.start_preview(cwd=manager.root, access="local")
    assert started.payload["readiness"]["status"] == "ready"


def test_a_preview_that_hangs_while_starting_is_ended(manager, slow_preview, monkeypatch):
    monkeypatch.setattr(dsm, "process_tree_work", lambda _pid: WorkDone(cpu_s=1.0))
    started = manager.start_preview(cwd=manager.root, access="local")
    assert started.payload["failure_category"] == "readiness_failed"
    assert "made no progress" in started.payload["readiness"]["detail"]
    assert manager._popens[started.service_id].poll() is not None


def test_stop_ends_the_wait_for_a_preview(manager, slow_preview):
    started = manager.start_preview(cwd=manager.root, access="local", cancel_check=lambda: True)
    assert "stopped" in started.payload["readiness"]["detail"]
    assert manager._popens[started.service_id].poll() is not None


@pytest.mark.parametrize("slow", ["address", "listeners"])
def test_a_probe_without_an_answer_does_not_call_a_preview_broken(manager, monkeypatch, slow):
    started = preview(manager)
    if slow == "address":

        def no_answer(*_args, **_kwargs):
            raise TimeoutError("timed out")

        monkeypatch.setattr(dsm.socket, "create_connection", no_answer)
    else:

        def too_slow(*_args, **_kwargs):
            raise subprocess.TimeoutExpired("netstat", 2)

        monkeypatch.setattr(dsm.psutil, "net_connections", too_slow)
        monkeypatch.setattr(dsm, "_macos_tcp_listeners", too_slow)
    status = manager.status(started.service_id, timeout_s=0)
    assert status["alive"] and status["readiness"]["status"] == "unknown"
    assert status["readiness"].get("endpoint_owned") is not True
    assert status["failure_category"] == "readiness_unknown"
    assert durable_service_problem(status) is None

    # A preview that is gone is still a fact.
    manager._popens[started.service_id].kill()
    manager._popens[started.service_id].wait(timeout=10)
    assert durable_service_problem(manager.status(started.service_id, timeout_s=0))
