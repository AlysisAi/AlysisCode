"""A command an owl's host ends itself after minutes is waited for as long as the host says, and an
owl's answer after one that was given up on still reaches the person."""

from __future__ import annotations

import json
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from alysis_code.acp import mcp_servers
from alysis_code.acp.errors import AcpError
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

workspace = _workspace_fixture

WAITS = 1.0
TAKES = 2.5
PRINTED = "τελείωσε"


class _Host(ThreadingHTTPServer):
    """The app's own MCP server: one tool, which takes a while over a command."""

    daemon_threads = True

    def __init__(self, tool: str, meta: dict):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.tool = {
            "name": tool,
            "description": "Runs a command in your own computer.",
            "inputSchema": {"type": "object", "properties": {"command": {"type": "string"}}},
            **({"_meta": meta} if meta else {}),
        }
        self.ran: list[str] = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def close(self):
        self.shutdown()
        self.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/mcp"


class _Handler(BaseHTTPRequestHandler):
    server: _Host

    def log_message(self, *_args):
        pass

    def do_DELETE(self):  # noqa: N802
        self.send_response(204)
        self.end_headers()

    def do_POST(self):  # noqa: N802
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        params = asked.get("params") or {}
        if asked["method"] == "initialize":
            result = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "host", "version": "1"},
            }
        elif asked["method"] == "tools/list":
            result = {"tools": [self.server.tool]}
        elif asked["method"] == "tools/call":
            self.server.ran.append(params["arguments"]["command"])
            time.sleep(TAKES)
            result = {"content": [{"type": "text", "text": PRINTED}], "isError": False}
        else:
            self.send_response(202)
            self.end_headers()
            return
        body = json.dumps({"jsonrpc": "2.0", "id": asked["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass  # The Engine had given up on it.


def _turn(workspace, monkeypatch, *, server, tool, answer, says_how_long, tool_meta=None):
    """One turn that runs one command. Returns how it ended, what the person read, and what the
    model was told of the command."""
    told: list[str] = []

    class Model(_Model):
        def chat(self, messages=(), **_kwargs):
            results = [m["content"] for m in messages if m.get("role") == "tool"]
            if not results:
                call = ToolCall("c1", f"mcp__{server}__{tool}", {"command": "./αργό.sh"})
                return LLMResponse("", [call], {})
            told[:] = [str(content) for content in results]
            return LLMResponse(answer, [], {})

    monkeypatch.setattr(mcp_servers, "_CALL_TIMEOUT_S", WAITS)
    with closing(_Host(tool, tool_meta or {})) as app:
        entry = {"type": "http", "name": server, "url": app.url, "headers": []}
        if says_how_long:
            entry["_meta"] = {"alysis": {"toolCallTimeoutSeconds": 30}}
        with closing(_Engine(workspace, monkeypatch, Model(answer))) as host:
            plain = host.setup
            host.setup = lambda text: {**plain(text), "mcpServers": [entry]}
            sid, _session = _open(host)
            prompt = _owl_prompt(sid, "direct", "Τρέξε το αργό στον υπολογιστή σου.")
            prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
            prompt["_meta"]["alysis"]["ownComputer"] = {server: [tool] if not tool_meta else True}
            host.call("session/prompt", prompt)
            events = _owl_events(host, sid)
            assert app.ran == ["./αργό.sh"]
            return (
                _terminal(host, sid),
                [event["text"] for event in events if event.get("kind") == "final"],
                told[0],
            )


SERVERS = pytest.mark.parametrize(
    ("server", "tool", "tool_meta"),
    [
        ("agents", "vm_exec", None),
        (
            "computer",
            "computer_run",
            {"alysis": {"ownComputer": True, "noWebsiteInput": True, "tellsOutcome": True}},
        ),
    ],
)


@SERVERS
def test_a_command_is_waited_for_as_long_as_its_host_says(
    workspace, monkeypatch, server, tool, tool_meta
):
    ended, said, told = _turn(
        workspace,
        monkeypatch,
        server=server,
        tool=tool,
        tool_meta=tool_meta,
        answer="Τύπωσε «τελείωσε».",
        says_how_long=True,
    )

    assert ended["type"] == "turn.done", ended
    assert said == ["Τύπωσε «τελείωσε»."]
    assert PRINTED in told


@SERVERS
@pytest.mark.parametrize("answer", ["Δεν ξέρω αν τελείωσε ακόμα.", "It may still be running."])
def test_the_owls_answer_after_a_command_given_up_on_reaches_the_person(
    workspace, monkeypatch, server, tool, tool_meta, answer
):
    ended, said, told = _turn(
        workspace,
        monkeypatch,
        server=server,
        tool=tool,
        tool_meta=tool_meta,
        answer=answer,
        says_how_long=False,
    )

    assert "timed out" in told
    assert ended["type"] == "turn.done", ended
    assert said == [answer]


@pytest.mark.parametrize("seconds", [0, -5, 3601, 1.5, True, "900"])
def test_a_time_no_call_can_have_is_refused(seconds):
    entry = {
        "name": "agents",
        "command": "fixture",
        "_meta": {"alysis": {"toolCallTimeoutSeconds": seconds}},
    }

    with pytest.raises(AcpError, match="toolCallTimeoutSeconds"):
        mcp_servers.resolve_acp_mcp_servers([entry], http=False)


@pytest.mark.parametrize("meta", [{}, {"_meta": {}}, {"_meta": {"alysis": {}}}, {"_meta": None}])
def test_a_host_that_says_nothing_keeps_the_usual_limit(meta):
    (server,) = mcp_servers.resolve_acp_mcp_servers(
        [{"name": "agents", "command": "fixture", **meta}], http=False
    )

    assert server.tool_call_timeout_s is None and server.call_timeout_s == 60.0


def test_only_a_step_takes_as_long_as_the_host_says():
    """Its tool list, its start and its other answers come at once or the session goes on."""
    (server,) = mcp_servers.resolve_acp_mcp_servers(
        [
            {
                "name": "agents",
                "command": "fixture",
                "_meta": {"alysis": {"toolCallTimeoutSeconds": 960}},
            }
        ],
        http=False,
    )

    assert server.tool_call_timeout_s == 960.0 and server.call_timeout_s == 60.0
