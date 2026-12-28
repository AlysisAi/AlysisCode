from __future__ import annotations

import os
import shlex
import socket
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from alysis_code.agent_loop import AgentRuntimeError, create_session
from alysis_code.config import AppConfig
from alysis_code.execution_deadline import ExecutionDeadline
from alysis_code.surface import ApprovalDecision
from alysis_code.surface.noop_surface import NoopSurface


class _LocalServiceSurface(NoopSurface):
    def request_approval(self, request):
        return ApprovalDecision(request.kind == "shell_background")


def _cfg() -> AppConfig:
    cfg = AppConfig(model="test-model")
    cfg.extra_fields = {"shell_sandbox": {"mode": "off"}}
    return cfg


def _shell_join(args: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(args)
    return shlex.join(args)


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _assert_http_ready(port: int) -> None:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as response:
        assert response.status == 200


def _create_service_session(
    root: Path,
    sessions_dir: Path,
    *,
    mode: str = "auto",
    execution_deadline: ExecutionDeadline | None = None,
) -> Any:
    return create_session(
        cfg=_cfg(),
        root=root,
        mode=mode,
        yes=True,
        max_steps=1,
        no_log=True,
        api_key_override="override-key",
        non_interactive=False,
        surface=_LocalServiceSurface(),
        session_log_dir_override=sessions_dir,
        execution_deadline=execution_deadline,
    )


def _wait_loaded_popen(session: Any, service_id: str) -> None:
    manager = session.durable_service_manager
    if manager is None:
        return
    popen = manager._popens.get(service_id)
    if popen is not None:
        popen.wait(timeout=3)


def test_a_preview_says_which_pages_a_folder_without_an_index_page_holds(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    session = _create_service_session(root, tmp_path / "sessions")

    def said() -> dict[str, Any]:
        started = session.tools["workspace_preview_start"].run({"access": "local"})
        session.tools["shell_service_stop"].run({"service_id": started["service_id"]})
        return {key: started[key] for key in ("pages", "note") if key in started}

    try:
        assert said()["pages"] == []
        (root / "πρώτη.html").write_bytes(b"1")
        assert said() == {}
        (root / "second.html").write_bytes(b"2")
        answer = said()
        assert answer["pages"] == ["second.html", "πρώτη.html"]
        assert "one of its pages" in answer["note"]
        (root / "index.htm").write_bytes(b"0")
        assert said() == {}
    finally:
        session.close()


def test_preview_survives_close_and_can_stop_from_fresh_session(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    sessions_dir = tmp_path / "sessions"
    root.mkdir()
    (root / "index.html").write_bytes(b"ready\n")
    session = _create_service_session(root, sessions_dir)
    second_session = None
    service_id = ""
    session_closed = False

    try:
        started = session.tools["workspace_preview_start"].run({"access": "local"})
        service_id = str(started["service_id"])

        assert started["ownership"] == "DURABLE_SERVICE"
        assert started["status"] == "running"
        assert started["readiness"]["status"] == "ready"
        assert started["readiness"]["endpoint_owned"] is True
        assert Path(str(started["log_paths"]["stdout"])).exists()
        assert Path(str(started["log_paths"]["stderr"])).exists()
        # What a later engine of the same chat finds it by.
        assert session.durable_service_manager.session_id == session.store.session_id

        session.close()
        session_closed = True
        with urllib.request.urlopen(started["access_url"], timeout=2) as response:
            assert response.read() == b"ready\n"
        assert any(
            event["type"] == "durable_services_left_active"
            and event["payload"]["services"][0]["service_id"] == service_id
            for event in session.store.events_snapshot()
        )

        second_session = _create_service_session(root, sessions_dir)
        status = second_session.tools["shell_service_status"].run({"service_id": service_id})
        assert status["status"] == "running"
        assert status["readiness"]["status"] == "ready"

        stopped = second_session.tools["shell_service_stop"].run({"service_id": service_id})
        assert stopped["stopped"] is True
        _wait_loaded_popen(session, service_id)
    finally:
        if second_session is not None:
            if service_id:
                second_session.durable_service_manager.stop(service_id)
            second_session.close()
        if service_id and session.durable_service_manager is not None:
            session.durable_service_manager.stop(service_id)
        if not session_closed:
            session.close()


def test_preview_deadline_denial_prevents_new_launch_and_preserves_existing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "workspace"
    sessions_dir = tmp_path / "sessions"
    root.mkdir()
    deadline = ExecutionDeadline.from_absolute(
        started_at_monotonic=0.0,
        deadline_monotonic=4.0,
        configured_duration_seconds=4.0,
        clock=lambda: 3.5,
    )
    session = _create_service_session(root, sessions_dir, execution_deadline=deadline)
    manager = session.durable_service_manager
    assert manager is not None
    existing = manager.start_preview(cwd=root, access="local")
    service_id = existing.service_id
    monkeypatch.setattr(manager, "start_preview", lambda **_: pytest.fail("new preview launched"))
    try:
        started = session.tools["workspace_preview_start"].run({"access": "local"})
        assert started["deadline_prevented_launch"] is True
        assert started["failure_category"] == "deadline"
        assert "error" in started
        assert "service_id" not in started
        assert started["deadline_start_decision"]["allowed"] is False
        assert started["deadline_start_decision"]["reason"] == "finalization_disallows_operation"
        assert manager.status(service_id)["status"] == "running"
    finally:
        if service_id and session.durable_service_manager is not None:
            session.durable_service_manager.stop(service_id)
        session.close()


def test_workspace_preview_tool_works_without_a_sandbox_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import alysis_code.sandbox_runner as sandbox_runner_mod

    # Strict mode with no usable sandbox: previews serve files and run no commands,
    # so they still work.
    monkeypatch.setattr(sandbox_runner_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_runner_mod.shutil, "which", lambda *_args, **_kwargs: None)
    root = tmp_path / "workspace"
    sessions_dir = tmp_path / "sessions"
    root.mkdir()
    (root / "index.html").write_bytes(b"preview-tool-ok\n")
    cfg = AppConfig(model="test-model")
    cfg.extra_fields = {
        "shell_sandbox": {
            "mode": "strict",
            "backend": "bwrap",
            "network": "off",
        }
    }
    session = create_session(
        cfg=cfg,
        root=root,
        mode="auto",
        yes=True,
        max_steps=1,
        no_log=True,
        api_key_override="override-key",
        non_interactive=True,
        session_log_dir_override=sessions_dir,
    )
    service_id = ""
    try:
        started = session.tools["workspace_preview_start"].run({"access": "auto"})
        service_id = str(started["service_id"])

        assert started["backend"] == "host-preview"
        assert started["status"] == "running"
        assert started["preview_access"] == "local"
        assert started["preview_port"] > 0
        with urllib.request.urlopen(started["access_url"], timeout=2) as response:
            assert response.read() == b"preview-tool-ok\n"
    finally:
        if service_id and session.durable_service_manager is not None:
            session.durable_service_manager.stop(service_id)
        session.close()


def test_workspace_preview_lan_access_requires_approval_in_noninteractive_mode(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    sessions_dir = tmp_path / "sessions"
    root.mkdir()
    cfg = _cfg()
    cfg.extra_fields["shell_sandbox"]["preview_access"] = "lan"
    session = create_session(
        cfg=cfg,
        root=root,
        mode="auto",
        yes=False,
        max_steps=1,
        no_log=True,
        api_key_override="override-key",
        non_interactive=True,
        session_log_dir_override=sessions_dir,
    )
    service_id = ""
    try:
        with pytest.raises(AgentRuntimeError, match="LAN preview exposure requires"):
            session.tools["workspace_preview_start"].run({"access": "auto"})
        started = session.tools["workspace_preview_start"].run({"access": "local"})
        service_id = str(started["service_id"])
        assert started["preview_access"] == "local"
    finally:
        if service_id and session.durable_service_manager is not None:
            session.durable_service_manager.stop(service_id)
        session.close()


def test_service_tools_hidden_in_readonly_mode(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    sessions_dir = tmp_path / "sessions"
    root.mkdir()
    session = _create_service_session(root, sessions_dir, mode="readonly")
    try:
        assert "workspace_preview_start" not in session.tools
        assert "shell_service_status" not in session.tools
        assert "shell_service_stop" not in session.tools
    finally:
        session.close()
