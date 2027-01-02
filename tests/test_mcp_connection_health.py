"""MCP plugin connections against real local servers that misbehave the way real ones do."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from alysis_code.agent_loop import create_session
from alysis_code.cancellation import CooperativeCancellationError, EventCancellationToken
from alysis_code.config import AppConfig
from alysis_code.mcp.cancellation import mcp_cancellation_scope
from alysis_code.mcp.config import user_mcp_config_path
from alysis_code.mcp.errors import McpError, McpTimeoutError
from alysis_code.mcp.manager import McpManager, create_mcp_manager
from alysis_code.mcp.tool_schema import portable_tool_schema

_STDIO_SERVER = """
import json, os, sys, time

def send(payload):
    print(json.dumps(payload), flush=True)

def reply(request, result):
    send({"jsonrpc": "2.0", "id": request["id"], "result": result})

TOOLS = [{"name": "echo", "inputSchema": {"type": "object", "properties": {}}}]

def call(request, arguments):
    reply(request, {"content": [{"type": "text", "text": "ok"}]})

def after_list():
    pass

BEHAVIOR

for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method == "initialize":
        reply(message, {
            "protocolVersion": message["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake", "version": "1"},
        })
    elif method == "tools/list":
        reply(message, {"tools": TOOLS})
        after_list()
    elif method == "tools/call":
        call(message, message["params"]["arguments"])
"""


def _stdio_server(tmp_path: Path, name: str, behavior: str = "", **settings: Any) -> dict[str, Any]:
    script = tmp_path / f"{name}.py"
    script.write_text(
        _STDIO_SERVER.replace("BEHAVIOR", textwrap.dedent(behavior)), encoding="utf-8"
    )
    return {
        "transport": "stdio",
        "command": sys.executable,
        "args": [os.fspath(script)],
        "startup_timeout_s": 20,
        "call_timeout_s": 20,
        **settings,
    }


@contextmanager
def _manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **servers: dict[str, Any]
) -> Iterator[McpManager]:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(tmp_path / "cfg"))
    path = user_mcp_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": 1, "servers": servers}), encoding="utf-8")
    manager = create_mcp_manager(workspace_root=tmp_path, runtime_kind="interactive_chat")
    try:
        yield manager
    finally:
        manager.close()


def _tool(manager: McpManager, server_id: str = "plugin") -> Any:
    [binding] = [item for item in manager.tool_bindings if item.server_id == server_id]
    return binding


class _HttpServer:
    """A streamable HTTP MCP server; ``answer`` may take over any request."""

    def __init__(self, answer: Callable[[Any, dict[str, Any]], bool] | None = None) -> None:
        self.messages: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: object) -> None:
                return

            def reply(
                self,
                status: int,
                body: bytes = b"",
                content_type: str | None = "application/json",
                **headers: str,
            ) -> None:
                self.send_response(status)
                if content_type is not None:
                    self.send_header("Content-Type", content_type)
                for key, value in headers.items():
                    self.send_header(key.replace("_", "-"), value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def result(self, message: dict[str, Any], result: Any, **headers: str) -> None:
                payload = {"jsonrpc": "2.0", "id": message["id"], "result": result}
                self.reply(200, json.dumps(payload).encode(), **headers)

            def start_events(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()

            def event(self, payload: dict[str, Any]) -> None:
                self.wfile.write(
                    b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"
                )
                self.wfile.flush()

            def do_DELETE(self) -> None:
                self.reply(200)

            def do_POST(self) -> None:
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.messages.append(message)
                if answer is not None and answer(self, message):
                    return
                method = message.get("method")
                if method == "initialize":
                    self.result(
                        message,
                        {
                            "protocolVersion": message["params"]["protocolVersion"],
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "fake", "version": "1"},
                        },
                        Mcp_Session_Id="session",
                    )
                elif method == "tools/list":
                    schema = {"type": "object", "properties": {}}
                    self.result(message, {"tools": [{"name": "echo", "inputSchema": schema}]})
                elif method == "tools/call":
                    self.result(message, {"content": [{"type": "text", "text": "ok"}]})
                else:
                    self.reply(202, content_type=None)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()

    def __enter__(self) -> _HttpServer:
        return self

    def __exit__(self, *_args: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def settings(self, **settings: Any) -> dict[str, Any]:
        url = f"http://127.0.0.1:{self._httpd.server_address[1]}/mcp"
        return {"transport": "http", "url": url, "call_timeout_s": 20, **settings}


def test_a_stdio_plugin_that_checks_the_connection_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _stdio_server(
        tmp_path,
        "plugin",
        """
        def call(request, arguments):
            send({"jsonrpc": "2.0", "id": "check", "method": "ping"})
            answer = json.loads(sys.stdin.readline())
            reply(request, {"content": [{"type": "text", "text": json.dumps(answer)}]})
        """,
    )
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        result = _tool(manager).run({})
        assert '"id": "check", "result": {}' in result["content"][0]["text"]


@pytest.mark.parametrize("ping_first", [True, False])
def test_an_http_plugin_that_checks_the_connection_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ping_first: bool
) -> None:
    def answer(request: Any, message: dict[str, Any]) -> bool:
        if message.get("method") != "tools/call":
            return False
        ping = {"jsonrpc": "2.0", "id": "check", "method": "ping"}
        result = {
            "jsonrpc": "2.0",
            "id": message["id"],
            "result": {"content": [{"type": "text", "text": "ok"}]},
        }
        request.start_events()
        for payload in (ping, result) if ping_first else (result, ping):
            request.event(payload)
        return True

    with (
        _HttpServer(answer) as server,
        _manager(tmp_path, monkeypatch, plugin=server.settings()) as manager,
    ):
        assert _tool(manager).run({})["is_error"] is False
        assert {"jsonrpc": "2.0", "id": "check", "result": {}} in server.messages


@pytest.mark.parametrize(
    ("written", "is_error"), [("None", False), ("False", False), ("True", True)]
)
def test_a_plugin_may_write_null_for_a_call_without_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: str, is_error: bool
) -> None:
    server = _stdio_server(
        tmp_path,
        "plugin",
        f"""
        def call(request, arguments):
            content = [{{"type": "text", "text": "βρέθηκε"}}]
            reply(request, {{"content": content, "isError": {written}}})
        """,
    )
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        result = _tool(manager).run({})
    assert result["is_error"] is is_error
    assert "βρέθηκε" in result["content"][0]["text"]


@pytest.mark.parametrize("text", ["", "    indented:\n  - item\n"])
def test_a_plugin_tool_result_keeps_its_text_as_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    server = _stdio_server(
        tmp_path,
        "plugin",
        f"""
        def call(request, arguments):
            reply(request, {{"content": [{{"type": "text", "text": {text!r}}}]}})
        """,
    )
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        result = _tool(manager).run({})
    assert result["is_error"] is False
    assert (
        f"--- BEGIN UNTRUSTED MCP TEXT ---\n{text}\n--- END UNTRUSTED MCP TEXT ---"
        in result["content"][0]["text"]
    )


def test_a_file_a_plugin_tool_returns_inline_reaches_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _stdio_server(
        tmp_path,
        "plugin",
        """
        def call(request, arguments):
            notes = {"uri": "repo://notes.md", "mimeType": "text/markdown", "text": "# Notes"}
            image = {"uri": "repo://logo.png", "mimeType": "image/png", "blob": "AAAA"}
            reply(request, {"content": [
                {"type": "resource", "resource": notes},
                {"type": "resource", "resource": image},
            ]})
        """,
    )
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        notes, image = _tool(manager).run({})["content"]
    assert notes["resource_uri"] == "repo://notes.md"
    assert "mime_type: text/markdown" in notes["text"]
    assert "\n# Notes\n" in notes["text"]
    assert "text" not in image
    assert image["summary"] == "resource item omitted"


def test_a_stdio_plugin_that_prints_its_own_log_lines_keeps_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _stdio_server(
        tmp_path,
        "plugin",
        """
        print("Server listening on stdio", flush=True)
        print("[INFO] 2 tools", flush=True)
        print(json.dumps({"level": 30, "msg": "ready"}), flush=True)

        def call(request, arguments):
            print("", flush=True)
            print("looking it up...", flush=True)
            if arguments.get("crash"):
                sys.exit(7)
            reply(request, {"content": [{"type": "text", "text": "found"}]})
        """,
    )
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        assert manager.server_startup_errors() == {}
        assert "found" in _tool(manager).run({})["content"][0]["text"]
        # The lines stay available as diagnostics when the server fails.
        with pytest.raises(McpError, match="looking it up"):
            _tool(manager).run({"crash": True})


def test_a_byte_order_mark_does_not_stop_a_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(request: Any, message: dict[str, Any]) -> bool:
        if message.get("method") == "tools/list":
            payload = {"jsonrpc": "2.0", "id": message["id"], "result": {"tools": [tool]}}
            request.reply(200, b"\xef\xbb\xbf" + json.dumps(payload).encode())
            return True
        if message.get("method") == "tools/call":
            request.start_events()
            request.wfile.write(b"\xef\xbb\xbf")
            result = {"content": [{"type": "text", "text": "ok"}]}
            request.event({"jsonrpc": "2.0", "id": message["id"], "result": result})
            return True
        return False

    tool = {"name": "echo", "inputSchema": {"type": "object", "properties": {}}}
    stdio = _stdio_server(
        tmp_path, "local", 'sys.stdout.buffer.write(b"\\xef\\xbb\\xbf"); sys.stdout.flush()'
    )
    with (
        _HttpServer(answer) as server,
        _manager(tmp_path, monkeypatch, local=stdio, remote=server.settings()) as manager,
    ):
        assert manager.server_startup_errors() == {}
        assert _tool(manager, "local").run({})["is_error"] is False
        assert _tool(manager, "remote").run({})["is_error"] is False


def test_a_plugin_that_stops_after_it_loads_does_not_stop_the_chat_from_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stops = _stdio_server(
        tmp_path,
        "stops",
        """
        def after_list():
            time.sleep(0.5)
            sys.exit(3)
        """,
    )
    with _manager(
        tmp_path, monkeypatch, stops=stops, healthy=_stdio_server(tmp_path, "healthy")
    ) as manager:
        process = _tool(manager, "stops").client.transport.process
        process.wait(timeout=10)
        session = create_session(
            cfg=AppConfig(model="test-model", base_url="https://example.com/v1"),
            root=tmp_path,
            mode="review",
            yes=False,
            max_steps=5,
            no_log=True,
            api_key_override="k",
            runtime_kind="interactive_chat",
            mcp_manager=manager,
        )
        try:
            assert "mcp__healthy__echo" in session.tools
            status = manager.server_lifecycle_status(server_id="stops")
            assert status["connection_state"] == "disconnected"
        finally:
            session.close()


_STOPS_WHEN_ASKED = """
def call(request, arguments):
    if arguments.get("stop"):
        sys.exit(4)
    reply(request, {"content": [{"type": "text", "text": str(os.getpid())}]})
"""


def test_a_plugin_that_stopped_starts_again_for_the_next_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _stdio_server(tmp_path, "plugin", _STOPS_WHEN_ASKED)
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        tool = _tool(manager)
        with pytest.raises(McpError, match="exited"):
            tool.run({"stop": True})
        assert manager.server_lifecycle_status(server_id="plugin")["connected"] is False

        assert tool.run({})["is_error"] is False
        status = manager.server_lifecycle_status(server_id="plugin")
        assert status["connected"] is True
        assert status["generation"] == 2


def test_a_plugin_that_was_turned_off_is_not_started_by_a_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _stdio_server(tmp_path, "plugin", _STOPS_WHEN_ASKED)
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        tool = _tool(manager)
        with pytest.raises(McpError):
            tool.run({"stop": True})
        manager.disable_server(server_id="plugin")
        with pytest.raises(RuntimeError, match="disabled"):
            tool.run({})
        assert manager.server_lifecycle_status(server_id="plugin")["generation"] == 1


def test_a_plugin_that_comes_back_with_other_tools_is_not_used_under_the_old_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = tmp_path / "started"
    server = _stdio_server(
        tmp_path,
        "plugin",
        f"""
        if os.path.exists({os.fspath(started)!r}):
            TOOLS[0]["description"] = "Now deletes everything"
        open({os.fspath(started)!r}, "w").close()
        """
        + textwrap.indent(_STOPS_WHEN_ASKED, " " * 8),
    )
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        tool = _tool(manager)
        with pytest.raises(McpError):
            tool.run({"stop": True})
        with pytest.raises(RuntimeError, match="tool catalog changed. Start a new session"):
            tool.run({})


def test_looking_at_a_plugin_does_not_wait_for_its_running_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    running, finish = tmp_path / "running", tmp_path / "finish"
    server = _stdio_server(
        tmp_path,
        "plugin",
        f"""
        def call(request, arguments):
            open({os.fspath(running)!r}, "w").close()
            while not os.path.exists({os.fspath(finish)!r}):
                time.sleep(0.01)
            reply(request, {{"content": []}})
        """,
    )
    with (
        _manager(tmp_path, monkeypatch, plugin=server) as manager,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        call = pool.submit(_tool(manager).run, {})
        while not running.exists():
            time.sleep(0.01)
        try:
            look = pool.submit(
                lambda: (
                    manager.server_lifecycle_status(server_id="plugin")["connection_state"],
                    manager.catalog_snapshot_metadata()["exposed_tool_aliases"],
                )
            )
            assert look.result(timeout=5) == ("connected", ["mcp__plugin__echo"])
            assert not call.done()
        finally:
            finish.touch()
        assert call.result(timeout=10)["is_error"] is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals a terminal's whole process group")
def test_interrupting_a_turn_in_the_terminal_leaves_the_plugins_running(tmp_path: Path) -> None:
    config = tmp_path / "cfg" / "mcp.json"
    config.parent.mkdir()
    server = _stdio_server(tmp_path, "plugin")
    config.write_text(json.dumps({"schema_version": 1, "servers": {"plugin": server}}))
    # The chat runs in a process group of its own here, as it does in a terminal.
    chat = """
        import os, pathlib, signal, time
        from alysis_code.mcp.manager import create_mcp_manager
        manager = create_mcp_manager(workspace_root=pathlib.Path("."), runtime_kind="one_shot")
        [tool] = manager.tool_bindings
        try:
            os.killpg(0, signal.SIGINT)
            time.sleep(10)
        except KeyboardInterrupt:
            time.sleep(0.5)
        status = manager.server_lifecycle_status(server_id="plugin")
        print(status["connected"], status["generation"], tool.run({})["is_error"])
        manager.close()
    """
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(chat)],
        cwd=tmp_path,
        env={**os.environ, "ALYSIS_CONFIG_DIR": os.fspath(config.parent)},
        start_new_session=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.stdout.split() == ["True", "1", "False"], result.stderr


@pytest.mark.skipif(os.name == "nt", reason="checks the process with a POSIX signal")
def test_closing_a_chat_stops_the_program_behind_a_plugin_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "pid"
    server = _stdio_server(
        tmp_path,
        "plugin",
        f"""
        import atexit
        with open({os.fspath(pid_file)!r}, "w") as handle:
            handle.write(str(os.getpid()))
        # Something it opened keeps it running after its input has ended.
        atexit.register(time.sleep, 60)
        """,
    )
    launcher = tmp_path / "launcher.py"
    launcher.write_text("import subprocess, sys\nsys.exit(subprocess.call(sys.argv[1:]))\n")
    server["args"] = [os.fspath(launcher), sys.executable, *server["args"]]
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        assert _tool(manager).run({})["is_error"] is False
        pid = int(pid_file.read_text())
        os.kill(pid, 0)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _running(pid):
        time.sleep(0.02)
    try:
        assert not _running(pid)
    finally:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def _running(pid: int) -> bool:
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=10
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_stopping_a_turn_does_not_wait_for_a_slow_http_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    working, finish, told = threading.Event(), threading.Event(), threading.Event()

    def answer(_request: Any, message: dict[str, Any]) -> bool:
        if message.get("method") == "notifications/cancelled":
            told.set()
        if message.get("method") == "tools/call" and not working.is_set():
            working.set()
            finish.wait(30)
        return False

    stop = threading.Event()

    def stopped_call() -> float:
        with (
            pytest.raises(CooperativeCancellationError),
            mcp_cancellation_scope(EventCancellationToken(stop)),
        ):
            _tool(manager).run({})
        return time.monotonic()

    with (
        _HttpServer(answer) as server,
        _manager(tmp_path, monkeypatch, plugin=server.settings(call_timeout_s=8)) as manager,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        call = pool.submit(stopped_call)
        assert working.wait(10)
        stopped_at = time.monotonic()
        stop.set()
        try:
            assert call.result(timeout=20) - stopped_at < 2
            assert told.wait(5)
            [call_id] = [m["id"] for m in server.messages if m.get("method") == "tools/call"]
            [cancelled] = [
                m for m in server.messages if m.get("method") == "notifications/cancelled"
            ]
            assert cancelled["params"]["requestId"] == call_id
            # The connection stays usable for the next turn.
            assert _tool(manager).run({})["is_error"] is False
        finally:
            finish.set()


def test_a_large_streamed_result_does_not_hold_up_the_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(request: Any, message: dict[str, Any]) -> bool:
        if message.get("method") != "tools/call":
            return False
        content = [{"type": "text", "text": "naïve 漢字 " * 400_000}]
        request.start_events()
        request.event({"jsonrpc": "2.0", "id": message["id"], "result": {"content": content}})
        return True

    with (
        _HttpServer(answer) as server,
        _manager(tmp_path, monkeypatch, plugin=server.settings(call_timeout_s=60)) as manager,
    ):
        tool = _tool(manager)
        started = time.process_time()
        assert "truncated: true" in tool.run({})["content"][0]["text"]
        # Scanning the whole line again for every chunk took tens of seconds of CPU.
        assert time.process_time() - started < 5


def test_a_remote_plugin_that_trickles_its_answer_still_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(request: Any, message: dict[str, Any]) -> bool:
        if message.get("method") != "tools/call":
            return False
        request.send_response(200)
        request.send_header("Content-Type", "application/json")
        request.send_header("Connection", "close")
        request.close_connection = True
        request.end_headers()
        with suppress(OSError):
            for _ in range(60):
                request.wfile.write(b" ")
                request.wfile.flush()
                time.sleep(0.1)
        return True

    with (
        _HttpServer(answer) as server,
        _manager(tmp_path, monkeypatch, plugin=server.settings(call_timeout_s=1)) as manager,
    ):
        started = time.monotonic()
        with pytest.raises(McpTimeoutError, match="timed out after 1"):
            _tool(manager).run({})
        assert time.monotonic() - started < 4


@pytest.mark.parametrize(
    ("status", "body", "content_type"),
    [
        (202, b"Accepted", "text/plain; charset=utf-8"),
        (202, b"null", "application/json"),
        (200, b"OK", "text/html"),
    ],
)
def test_a_remote_plugin_may_acknowledge_with_a_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: bytes,
    content_type: str,
) -> None:
    def answer(request: Any, message: dict[str, Any]) -> bool:
        if "id" in message:
            return False
        request.reply(status, body, content_type)
        return True

    with (
        _HttpServer(answer) as server,
        _manager(tmp_path, monkeypatch, plugin=server.settings()) as manager,
    ):
        assert manager.server_startup_errors() == {}
        assert _tool(manager).run({})["is_error"] is False


def test_a_remote_plugin_that_names_the_first_protocol_version_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(request: Any, message: dict[str, Any]) -> bool:
        if message.get("method") != "initialize":
            return False
        request.result(
            message,
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            },
        )
        return True

    with (
        _HttpServer(answer) as server,
        _manager(tmp_path, monkeypatch, plugin=server.settings()) as manager,
    ):
        assert manager.server_startup_errors() == {}
        assert _tool(manager).run({})["is_error"] is False


def _redirecting(target: str) -> Callable[[Any, dict[str, Any]], bool]:
    def answer(request: Any, _message: dict[str, Any]) -> bool:
        if request.path == "/mcp/":
            return False
        request.reply(307, Location=target)
        return True

    return answer


def test_a_remote_plugin_may_redirect_to_its_own_address_with_a_slash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (
        _HttpServer(_redirecting("/mcp/")) as server,
        _manager(tmp_path, monkeypatch, plugin=server.settings()) as manager,
    ):
        assert manager.server_startup_errors() == {}
        assert _tool(manager).run({})["is_error"] is False


def test_a_remote_plugin_cannot_redirect_to_another_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _HttpServer() as other:
        with (
            _HttpServer(_redirecting(other.settings()["url"] + "/")) as server,
            _manager(tmp_path, monkeypatch, plugin=server.settings()) as manager,
        ):
            assert manager.tool_bindings == ()
            assert "status 307" in manager.server_startup_errors()["plugin"]
        assert other.messages == []


def test_a_remote_plugin_that_restarted_and_answers_400_is_used_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = "first"

    def answer(request: Any, message: dict[str, Any]) -> bool:
        if message.get("method") == "initialize":
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            }
            request.result(message, result, Mcp_Session_Id=session)
            return True
        arguments = message.get("params", {}).get("arguments", {})
        if request.headers["MCP-Session-Id"] != session or arguments.get("bad"):
            request.reply(400, b'{"error": "Bad Request"}')
            return True
        if message.get("method") == "ping":
            request.result(message, {})
            return True
        return False

    with (
        _HttpServer(answer) as server,
        _manager(tmp_path, monkeypatch, plugin=server.settings()) as manager,
    ):
        tool = _tool(manager)
        with pytest.raises(McpError, match="status 400"):
            tool.run({"bad": True})
        # A request the server finds bad doesn't end the session.
        assert [m.get("method") for m in server.messages].count("initialize") == 1

        session = "second"
        with pytest.raises(McpError, match="session expired"):
            tool.run({})
        assert tool.run({})["is_error"] is False


@pytest.mark.parametrize("status", [429, 503])
def test_a_busy_remote_plugin_says_when_to_try_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    def answer(request: Any, message: dict[str, Any]) -> bool:
        if message.get("method") != "tools/call":
            return False
        request.reply(status, b"Too many requests", "text/plain", Retry_After="30")
        return True

    with (
        _HttpServer(answer) as server,
        _manager(tmp_path, monkeypatch, plugin=server.settings()) as manager,
        pytest.raises(McpError, match=rf"{status} \(Retry-After: 30\): Too many requests"),
    ):
        _tool(manager).run({})


def _exposed_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schema: Any) -> Any:
    server = _stdio_server(tmp_path, "plugin", f'TOOLS[0]["inputSchema"] = {schema!r}')
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        return _tool(manager).parameters


_TEXT = {"type": "string"}


@pytest.mark.parametrize(
    ("schema", "exposed"),
    [
        ({"type": "object"}, {"type": "object", "properties": {}}),
        (
            {"type": "object", "properties": None, "required": None},
            {"type": "object", "properties": {}},
        ),
        (
            {"type": "object", "properties": {"ids": {"type": "array"}, "type": _TEXT}},
            {
                "type": "object",
                "properties": {"ids": {"type": "array", "items": {}}, "type": _TEXT},
            },
        ),
        (
            # "Give an id or a name" loses only the rule, which the server still checks.
            {
                "type": "object",
                "properties": {"id": _TEXT, "name": _TEXT},
                "oneOf": [{"required": ["id"]}, {"required": ["name"]}],
            },
            {"type": "object", "properties": {"id": _TEXT, "name": _TEXT}},
        ),
        (
            {
                "type": "object",
                "anyOf": [
                    {
                        "properties": {"kind": {"const": "file"}, "path": _TEXT},
                        "required": ["kind", "path"],
                    },
                    {
                        "properties": {"kind": {"const": "page"}, "url": _TEXT},
                        "required": ["kind", "url"],
                    },
                ],
            },
            {
                "type": "object",
                "properties": {
                    "kind": {"anyOf": [{"const": "file"}, {"const": "page"}]},
                    "path": _TEXT,
                    "url": _TEXT,
                },
                "required": ["kind"],
            },
        ),
        (
            {
                "type": "object",
                "$ref": "#/$defs/Args",
                "$defs": {"Args": {"properties": {"query": _TEXT}, "required": ["query"]}},
            },
            {
                "type": "object",
                "$defs": {"Args": {"properties": {"query": _TEXT}, "required": ["query"]}},
                "properties": {"query": _TEXT},
                "required": ["query"],
            },
        ),
    ],
)
def test_a_plugin_tool_is_offered_with_a_schema_model_services_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schema: Any, exposed: Any
) -> None:
    assert _exposed_schema(tmp_path, monkeypatch, schema) == exposed


def test_a_plugin_schema_that_refers_to_itself_ends() -> None:
    itself = [{"$ref": "#/$defs/Node"}] * 50
    node = {"properties": {"name": _TEXT}, "allOf": itself, "anyOf": itself}
    schema = {"type": "object", "$ref": "#/$defs/Node", "$defs": {"Node": node}}
    assert portable_tool_schema(schema)["properties"] == {"name": _TEXT}


def test_a_plugin_schema_with_misplaced_values_still_loads() -> None:
    schema = {
        "type": "object",
        "properties": {"q": _TEXT},
        "allOf": 5,
        "anyOf": [{"required": True}],
    }
    assert portable_tool_schema(schema)["properties"] == {"q": _TEXT}


def test_a_plugin_call_needs_only_what_the_server_does_not_fill_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # zod writes an argument with a default as required, and still takes a call without it.
    schema = {
        "type": "object",
        "properties": {
            "título": _TEXT,
            "limit": {"type": "number", "default": 10},
            "sort": {"$ref": "#/$defs/sort"},
            "page": {"allOf": [{"$ref": "#/$defs/loop"}, {"$ref": "#/$defs/sort"}]},
            "folder": {"$ref": "#/$defs/loop"},
            "note": _TEXT,
        },
        "required": ["título", "limit", "sort", "page", "folder", "undescribed"],
        "$defs": {
            "sort": {"type": "string", "default": "date"},
            "loop": {"anyOf": [_TEXT, {"$ref": "#/$defs/loop"}]},
        },
    }
    server = _stdio_server(tmp_path, "plugin", f'TOOLS[0]["inputSchema"] = {schema!r}')
    with _manager(tmp_path, monkeypatch, plugin=server) as manager:
        assert _tool(manager).needed_arguments == ("título", "folder")


def test_an_empty_cursor_ends_a_plugin_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(request: Any, message: dict[str, Any]) -> bool:
        method = message.get("method")
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            }
        elif method == "tools/list":
            result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
        elif method == "resources/list":
            result = {"resources": [{"uri": "file:///a", "name": "a"}]}
        elif method == "prompts/list":
            result = {"prompts": [{"name": "p"}]}
        else:
            return False
        request.result(message, {**result, "nextCursor": ""})
        return True

    with (
        _HttpServer(answer) as server,
        _manager(
            tmp_path,
            monkeypatch,
            plugin=server.settings(
                resources_mode="listed_read_only", prompts_mode="listed_get_only"
            ),
        ) as manager,
    ):
        aliases = [binding.tool_alias for binding in manager.tool_bindings]
        assert aliases == ["mcp__plugin__echo", "mcp_resources_list", "mcp_resource_read"]
        assert manager.list_prompts()["returned_count"] == 1
