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
