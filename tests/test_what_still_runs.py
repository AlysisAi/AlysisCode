from __future__ import annotations

import io
import os
import socket
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from alysis_code.background_runner import HostBackgroundRunner
from alysis_code.config import AppConfig
from alysis_code.durable_service_manager import DurableServiceManager
from alysis_code.ide import stdio_bridge
from alysis_code.ide.stdio_bridge import StdioBridge
from alysis_code.local_addresses import first_answering, local_addresses
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.terminal_manager import TerminalManager
from tests.test_ide_stdio_bridge import _send_bridge_request


@pytest.mark.parametrize(
    ("printed", "expected"),
    [
        ("  ➜  Local:   http://localhost:5173/", ("http://localhost:5173/",)),
        # Vite prints the port in bold.
        (
            "\x1b[32m➜\x1b[39m Local: \x1b[36mhttp://localhost:\x1b[1m5173\x1b[22m/\x1b[39m",
            ("http://localhost:5173/",),
        ),
        ("\x1b]8;;http://localhost:3000\x07Άνοιγμα\x1b]8;;\x07 http://localhost:3000", None),
        ("Serving HTTP on 0.0.0.0 port 8000 (http://0.0.0.0:8000/) ...", None),
        ("Serving HTTP on :: port 8000 (http://[::]:8000/) ...", ("http://localhost:8000/",)),
        ("Listening on http://[::1]:4000.", ("http://[::1]:4000",)),
        ("已启动：https://127.0.0.1:8443/管理，按 Ctrl+C 停止", ("https://127.0.0.1:8443/管理",)),
        ("http://app.localhost:80/a?b=c#d", ("http://app.localhost:80/a?b=c#d",)),
        ("Network: http://192.168.1.20:5173/ and http://example.com:80/", ()),
        ("http://localhost.example.com:80/ http://localhost/ http://localhost:99999", ()),
        ("no address here", ()),
    ],
)
def test_the_address_of_this_computer_is_read_from_output(
    printed: str, expected: tuple[str, ...] | None
) -> None:
    found = local_addresses(printed)
    if expected is None:
        assert len(found) == 1
        assert "\x1b" not in found[0]
        assert "0.0.0.0" not in found[0]
    else:
        assert found == expected


def test_only_an_address_that_answers_is_given() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_server(("127.0.0.1", 0)) as other:
            silent = other.getsockname()[1]
        answering = f"http://127.0.0.1:{port}/"
        assert first_answering((f"http://127.0.0.1:{silent}/", answering)) == answering
    assert first_answering((answering,)) is None


def _bridge_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **managers: Any
) -> tuple[Any, str]:
    out = io.StringIO()
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: AppConfig(model="test-model"))

    def create(**kwargs: Any) -> Any:
        return SimpleNamespace(
            store=SimpleNamespace(session_artifact_root=artifacts),
            cfg=kwargs["cfg"],
            messages=[],
            close=lambda: None,
            **managers,
        )

    bridge = StdioBridge(stdout=out, create_session_fn=create)

    def send(method: str, **params: Any) -> Any:
        return _send_bridge_request(bridge, out, method, params)

    created = send("session.create", workspace=os.fspath(tmp_path / "project"), mode="readonly")
    return send, created["result"]["session_id"]


def test_a_running_program_is_listed_with_its_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    server = project / "server.py"
    server.write_text(
        "import socket, time\n"
        "s = socket.create_server(('127.0.0.1', 0))\n"
        "print('ready on http://localhost:%d/?token=abcdefghijklmnop' % s.getsockname()[1],"
        " flush=True)\n"
        "print('x\\n' * 50, flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    # Fewer lines than are printed: the address stays known after its line is gone.
    manager = TerminalManager(
        runner=HostBackgroundRunner(),
        settings=ShellSandboxSettings(background_output_max_lines=5),
    )
    try:
        process_id = manager.start(cmd=f'"{sys.executable}" server.py', cwd=project, root=project)
        send, session_id = _bridge_session(tmp_path, monkeypatch, terminal_manager=manager)
        deadline = time.monotonic() + 20
        while manager.address(process_id) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        listed = send("session.terminals.list", session_id=session_id)["result"]
        [program] = listed["terminals"]
        assert program["status"] == "running"
        assert program["address"].startswith("http://localhost:")
        assert "abcdefghijklmnop" not in program["address"]
        assert listed["previews"] == []

        manager.kill(process_id)
        [program] = send("session.terminals.list", session_id=session_id)["result"]["terminals"]
        assert program["status"] == "killed"
        assert program["address"] is None
    finally:
        manager.shutdown_all()


def test_previews_of_this_session_are_listed_and_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    (project / "σελίδα").mkdir(parents=True)

    def manager(session_id: str) -> DurableServiceManager:
        return DurableServiceManager(
            root=project,
            state_dir=tmp_path / "sessions" / "durable_services",
            settings=ShellSandboxSettings(mode="strict", backend="bwrap"),
            session_id=session_id,
        )

    # Two chats of one project, whose previews are kept in one place.
    ours, other_chat = manager("chat-α"), manager("chat-β")
    first = ours.start_preview(cwd=project / "σελίδα", access="local")
    second = ours.start_preview(cwd=project, access="local")
    theirs = other_chat.start_preview(cwd=project, access="local")
    try:
        send, session_id = _bridge_session(
            tmp_path,
            monkeypatch,
            terminal_manager=TerminalManager(
                runner=HostBackgroundRunner(), settings=ShellSandboxSettings()
            ),
            durable_service_manager=ours,
        )

        def listed() -> dict[str, Any]:
            result = send("session.terminals.list", session_id=session_id)["result"]
            return {preview["process_id"]: preview for preview in result["previews"]}

        previews = listed()
        assert set(previews) == {first.service_id, second.service_id}
        assert previews[first.service_id]["cwd_relpath"] == "σελίδα"
        assert previews[first.service_id]["address"] == first.payload["preview_url"]

        ours._popens[second.service_id].kill()
        ours._popens[second.service_id].wait(timeout=5)
        assert listed()[second.service_id]["status"] == "exited"

        killed = send(
            "session.terminals.kill",
            session_id=session_id,
            process_id=first.service_id,
            workspace_trusted=True,
            confirm=True,
        )
        assert killed["result"]["killed"] is True
        assert set(listed()) == {second.service_id}
        assert not ours.is_running(first.service_id)
        assert other_chat.is_running(theirs.service_id)
    finally:
        for service in (first, second):
            ours.stop(service.service_id)
        other_chat.stop(theirs.service_id)


def test_a_later_engine_of_the_chat_knows_and_stops_its_previews(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "σελίδα").mkdir(parents=True)

    def engine(session_id: str) -> DurableServiceManager:
        return DurableServiceManager(
            root=project,
            state_dir=tmp_path / "sessions" / "durable_services",
            settings=ShellSandboxSettings(mode="strict", backend="bwrap"),
            session_id=session_id,
        )

    first = engine("chat-α")
    going = first.start_preview(cwd=project, access="local").service_id
    gone = first.start_preview(cwd=project / "σελίδα", access="local").service_id
    try:
        later = engine("chat-α")
        listed = {preview["service_id"]: preview for preview in later.started_previews()}
        assert {service_id: preview["running"] for service_id, preview in listed.items()} == {
            going: True,
            gone: True,
        }
        assert listed[going]["address"].startswith("http://localhost:")
        assert engine("chat-β").started_previews() == []
        # One that belongs to no conversation answers for its own only.
        assert engine("").started_previews() == []

        first._popens[gone].kill()
        first._popens[gone].wait(timeout=5)
        listed = {preview["service_id"]: preview for preview in later.started_previews()}
        assert listed[gone]["running"] is False

        assert later.stop(going)["stopped"] is True
        assert [preview["service_id"] for preview in later.started_previews()] == [gone]
    finally:
        for service_id in (going, gone):
            first.stop(service_id)


def test_a_folder_that_is_previewed_already_keeps_its_preview(tmp_path: Path) -> None:
    project = tmp_path / "προβολή"
    (project / "page").mkdir(parents=True)

    def engine(session_id: str) -> DurableServiceManager:
        return DurableServiceManager(
            root=project,
            state_dir=tmp_path / "sessions" / "durable_services",
            settings=ShellSandboxSettings(mode="strict", backend="bwrap"),
            session_id=session_id,
        )

    ours, others = engine("chat-α"), engine("chat-β")
    started = []

    def start(manager: DurableServiceManager, folder: Path = project, **asked: object):
        answer = manager.start_preview(cwd=folder, **{"access": "local", **asked})
        started.append((manager, answer.service_id))
        return answer

    try:
        first = start(ours)
        assert "already_running" not in first.payload
        address, port = first.payload["access_url"], first.payload["preview_port"]
        for again in (start(ours), start(ours, access="auto"), start(ours, port=port)):
            assert again.service_id == first.service_id
            assert again.payload["already_running"] is True
            assert again.payload["access_url"] == address
        # A later engine of the chat goes on with it too.
        assert start(engine("chat-α")).service_id == first.service_id

        # Another folder, another reach or another chat asks for one of its own.
        reachable = start(ours, access="lan")
        others_own = start(others)
        assert (
            len(
                {
                    first.service_id,
                    start(ours, project / "page").service_id,
                    reachable.service_id,
                    others_own.service_id,
                }
            )
            == 4
        )
        assert start(ours, access="lan").payload["access_url"] == reachable.payload["access_url"]

        ours.stop(first.service_id)
        assert start(ours).service_id != first.service_id
    finally:
        for manager, service_id in started:
            manager.stop(service_id)
