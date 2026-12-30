from __future__ import annotations

import errno
import http.cookiejar
import json
import os
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from alysis_code import durable_service_manager
from alysis_code.durable_service_manager import (
    SERVICE_METADATA,
    SERVICE_PREVIEW_TOKEN,
    DurableServiceManager,
    _pid_exists,
)
from alysis_code.sandbox_settings import ShellSandboxSettings


def _settings() -> ShellSandboxSettings:
    return ShellSandboxSettings(mode="off")


def _manager(root: Path, state_dir: Path) -> DurableServiceManager:
    return DurableServiceManager(root=root, state_dir=state_dir, settings=_settings())


def _shell_join(args: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(args)
    return shlex.join(args)


def _python_cmd(code: str) -> str:
    return _shell_join([sys.executable, "-c", code])


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _assert_http_ready(port: int) -> None:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as response:
        assert response.status == 200


def _wait_loaded_popen(manager: DurableServiceManager, service_id: str) -> None:
    popen = manager._popens.get(service_id)
    if popen is not None:
        popen.wait(timeout=3)


def test_workspace_preview_serves_loopback_without_a_sandbox_runtime(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    state_dir = tmp_path / "sessions" / "durable_services"
    root.mkdir()
    (root / "index.html").write_bytes(b"preview-ok\n")
    manager = DurableServiceManager(
        root=root,
        state_dir=state_dir,
        settings=ShellSandboxSettings(mode="strict", backend="bwrap"),
    )
    service_id = ""
    try:
        started = manager.start_preview(cwd=root)
        service_id = started.service_id

        assert started.payload["status"] == "running"
        assert started.payload["backend"] == "host-preview"
        assert started.payload["preview_access"] == "local"
        assert started.payload["preview_port"] > 0
        assert started.payload["access_url"] == started.payload["preview_url"]
        with urllib.request.urlopen(started.payload["access_url"], timeout=2) as response:
            assert response.status == 200
            assert response.read() == b"preview-ok\n"
    finally:
        if service_id:
            manager.stop(service_id)


def test_a_preview_runs_no_code_of_the_project_it_shows(tmp_path: Path) -> None:
    root = tmp_path / "έργο"
    marker = tmp_path / "ran"
    (root / "alysis_code").mkdir(parents=True)
    planted = f"open({str(marker)!r}, 'a').write(__name__ + ' ')\n"
    for name in ("http.py", "argparse.py", "alysis_code/__init__.py"):
        (root / name).write_text(planted, encoding="utf-8")
    (root / "index.html").write_bytes(b"preview-ok\n")
    manager = _manager(root, tmp_path / "services")
    started = manager.start_preview(cwd=root)
    try:
        assert started.payload["status"] == "running"
        with urllib.request.urlopen(started.payload["access_url"], timeout=2) as response:
            assert response.read() == b"preview-ok\n"
    finally:
        manager.stop(started.service_id)
    assert not marker.exists()


def test_the_one_file_build_knows_the_preview_by_its_flag(tmp_path: Path, monkeypatch) -> None:
    entry = Path(__file__).resolve().parents[1] / "scripts/release/managed_cli_entry.py"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    executable, flag = durable_service_manager.engine_program(
        "alysis_code.preview_server", "--alysis-internal-preview-server"
    )
    # What starts there is the program built from this entry point.
    monkeypatch.setattr(
        durable_service_manager, "engine_program", lambda *_: [executable, os.fspath(entry), flag]
    )
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "index.html").write_bytes(b"preview-ok\n")
    manager = _manager(root, tmp_path / "services")
    started = manager.start_preview(cwd=root)
    try:
        with urllib.request.urlopen(started.payload["access_url"], timeout=2) as response:
            assert response.read() == b"preview-ok\n"
    finally:
        manager.stop(started.service_id)


def test_workspace_preview_rejects_symlink_escape_and_directory_listing(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    state_dir = tmp_path / "sessions" / "durable_services"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"do-not-serve\n")
    try:
        (root / "escape.txt").symlink_to(outside)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege unavailable")
        raise
    (root / ".env").write_text("secret=value\n", encoding="utf-8")
    (root / "nested").mkdir()
    (root / "escaped-index").mkdir()
    (root / "escaped-index" / "index.html").symlink_to(outside)
    port = _free_tcp_port()
    manager = _manager(root, state_dir)
    service_id = ""
    try:
        started = manager.start_preview(cwd=root, port=port)
        service_id = started.service_id
        base = str(started.payload["preview_url"])

        with pytest.raises(urllib.error.HTTPError) as escape_error:
            urllib.request.urlopen(f"{base}/escape.txt", timeout=2)
        assert escape_error.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as listing_error:
            urllib.request.urlopen(f"{base}/nested/", timeout=2)
        assert listing_error.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as hidden_error:
            urllib.request.urlopen(f"{base}/.env", timeout=2)
        assert hidden_error.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as index_error:
            urllib.request.urlopen(f"{base}/escaped-index/", timeout=2)
        assert index_error.value.code == 403
    finally:
        if service_id:
            manager.stop(service_id)


def test_lan_preview_is_dynamically_addressed_and_temporarily_authenticated(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    state_dir = tmp_path / "sessions" / "durable_services"
    root.mkdir()
    (root / "index.html").write_bytes(b"lan-preview-ok\n")
    manager = _manager(root, state_dir)
    service_id = ""
    try:
        started = manager.start_preview(cwd=root, access="lan")
        service_id = started.service_id
        payload = started.payload

        assert payload["preview_access"] == "lan"
        assert payload["authentication_required"] is True
        assert payload["preview_port"] > 0
        assert "alysis_token=" not in payload["preview_url"]
        assert "alysis_token=" in payload["access_url"]
        token = parse_qs(urlsplit(payload["access_url"]).query)["alysis_token"][0]
        metadata_text = (state_dir / service_id / SERVICE_METADATA).read_text(encoding="utf-8")
        assert token not in metadata_text

        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        with pytest.raises(urllib.error.HTTPError) as unauthenticated:
            opener.open(payload["preview_url"], timeout=2)
        assert unauthenticated.value.code == 401
        with opener.open(payload["access_url"], timeout=2) as response:
            assert response.status == 200
            assert response.read() == b"lan-preview-ok\n"
            assert "alysis_token=" not in response.geturl()
        service_dir = state_dir / service_id
        assert token not in (service_dir / "stdout.log").read_text(encoding="utf-8")
        assert token not in (service_dir / "stderr.log").read_text(encoding="utf-8")

        fresh = _manager(root, state_dir)
        fresh_status = fresh.status(service_id)
        assert fresh_status["access_url"] == payload["access_url"]
        stopped = fresh.stop(service_id)
        assert stopped["stopped"] is True
        _wait_loaded_popen(manager, service_id)
        assert not (state_dir / service_id / SERVICE_PREVIEW_TOKEN).exists()
    finally:
        if service_id:
            manager.stop(service_id)


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="Linux procfs required")
def test_stale_pid_metadata_does_not_kill_unrelated_process(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    state_dir = tmp_path / "sessions" / "durable_services"
    service_dir = state_dir / "svc_fake"
    root.mkdir()
    service_dir.mkdir(parents=True)
    pgid = os.getpgid(os.getpid()) if hasattr(os, "getpgid") else None
    (service_dir / SERVICE_METADATA).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "service_id": "svc_fake",
                "ownership": "DURABLE_SERVICE",
                "status": "running",
                "pid": os.getpid(),
                "pgid": pgid,
                "pid_start_token": "linux:not-the-current-process",
                "started_at_wall": 0,
                "root": str(root),
                "cwd": str(root),
                "backend": "host",
                "cmd_sha256": "0" * 64,
                "readiness": {"type": "process_alive", "timeout_s": 1},
                "stdout_log_path": str(service_dir / "stdout.log"),
                "stderr_log_path": str(service_dir / "stderr.log"),
            }
        ),
        encoding="utf-8",
    )

    payload = _manager(root, state_dir).stop("svc_fake")

    assert payload["stopped"] is False
    assert payload["failure_category"] == "stale_metadata_identity_mismatch"


def test_preview_survives_manager_recreation_and_fresh_stop(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    state_dir = tmp_path / "sessions" / "durable_services"
    root.mkdir()
    (root / "index.html").write_bytes(b"ok\n")
    manager = _manager(root, state_dir)
    service_id = ""

    try:
        started = manager.start_preview(cwd=root, access="local")
        service_id = started.service_id

        assert started.payload["ownership"] == "DURABLE_SERVICE"
        assert started.payload["status"] == "running"
        assert started.payload["readiness"]["status"] == "ready"
        with urllib.request.urlopen(started.payload["access_url"], timeout=2) as response:
            assert response.read() == b"ok\n"

        fresh_manager = _manager(root, state_dir)
        status = fresh_manager.status(service_id)
        assert status["status"] == "running"
        assert status["readiness"]["status"] == "ready"

        stopped = fresh_manager.stop(service_id)
        _wait_loaded_popen(manager, service_id)
        assert stopped["stopped"] is True
        assert not (state_dir / service_id / SERVICE_METADATA).exists()
    finally:
        if service_id:
            manager.stop(service_id)


def test_preview_that_cannot_bind_stops_without_leak(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    state_dir = tmp_path / "sessions" / "durable_services"
    root.mkdir()
    manager = _manager(root, state_dir)

    # The preview tries every localhost address. Reserving only IPv4 leaves
    # the same port available on IPv6, and vice versa.
    with ExitStack() as listeners:
        port = 0
        seen = set()
        for family, kind, proto, _, address in socket.getaddrinfo(
            "localhost", 0, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        ):
            if family not in (socket.AF_INET, socket.AF_INET6) or (family, address) in seen:
                continue
            seen.add((family, address))
            try:
                listener = listeners.enter_context(socket.socket(family, kind, proto))
                listener.bind((address[0], port, *address[2:]))
                listener.listen(1)
            except OSError as exc:
                # The resolver can list IPv6 even when the host has disabled it.
                if exc.errno not in (
                    errno.EAFNOSUPPORT,
                    errno.EADDRNOTAVAIL,
                    errno.EPROTONOSUPPORT,
                ):
                    raise
                continue
            port = listener.getsockname()[1]
        assert port > 0, "Expected at least one usable localhost address"
        started = manager.start_preview(cwd=root, access="local", port=port)
        try:
            assert started.payload["failure_category"] == "readiness_failed"
            assert started.payload["alive"] is False
            _wait_loaded_popen(manager, started.service_id)
        finally:
            manager.stop(started.service_id)


def test_metadata_excludes_secret_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    state_dir = tmp_path / "sessions" / "durable_services"
    root.mkdir()
    secret = "ROUND2_DURABLE_SERVICE_SECRET"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    manager = _manager(root, state_dir)
    service_id = ""

    try:
        started = manager.start_preview(cwd=root, access="local")
        service_id = started.service_id
        metadata_text = (state_dir / service_id / SERVICE_METADATA).read_text(encoding="utf-8")

        assert secret not in metadata_text
        assert "OPENAI_API_KEY" not in metadata_text
        assert "cmd_sha256" in metadata_text
    finally:
        if service_id:
            manager.stop(service_id)


@pytest.mark.skipif(os.name != "nt", reason="Windows process liveness regression")
def test_windows_status_is_non_mutating_and_stop_ends_the_preview(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    state_dir = tmp_path / "sessions" / "durable_services"
    root.mkdir()
    manager = _manager(root, state_dir)
    service_id = ""

    try:
        started = manager.start_preview(cwd=root, access="local")
        service_id = started.service_id
        pid = int(started.payload["pid"])
        # Repeated status calls exercise the Windows liveness probe. They must
        # not signal the preview process.
        for _ in range(25):
            status = manager.status(service_id)
            assert status["status"] == "running"
            assert status["alive"] is True
            assert _pid_exists(pid)

        stopped = manager.stop(service_id)
        assert stopped["stopped"] is True
        deadline = time.monotonic() + 5
        while _pid_exists(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not _pid_exists(pid)
    finally:
        if service_id:
            manager.stop(service_id)
