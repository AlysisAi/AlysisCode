"""``alysis acp`` end to end: an ACP host on one side, the engine's real IDE bridge on the other.

Only the model is replaced: each test's fake session plays a turn through the same surface a
real session uses (messages, tools, approvals, cancellation).
"""

from __future__ import annotations

import io
import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from alysis_code import cli as cli_mod
from alysis_code.acp.agent import AcpAgent
from alysis_code.cli_impl.chat import loop as chat_loop_mod
from alysis_code.cli_impl.commands import welcome as welcome_mod
from alysis_code.config import AppConfig
from alysis_code.ide import stdio_bridge
from alysis_code.surface.types import ApprovalRequest

Turn = Callable[["_FakeSession", str, Any], int]


class _Lines(io.TextIOBase):
    """The host's end of the agent's stdout: every message, in order."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[dict[str, Any]] = []
        self._partial = ""
        self._changed = threading.Condition()

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        with self._changed:
            self._partial += text
            while "\n" in self._partial:
                line, self._partial = self._partial.split("\n", 1)
                if line.strip():
                    self.messages.append(json.loads(line))
            self._changed.notify_all()
        return len(text)

    def flush(self) -> None:
        return None

    def wait_for(self, matches: Callable[[dict[str, Any]], bool], timeout: float = 15.0):
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                for message in self.messages:
                    if matches(message):
                        return message
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"No matching message among {self.messages!r}")
                self._changed.wait(remaining)


class _Usage:
    def __init__(self) -> None:
        self.prompt = 0
        self.completion = 0
        self.cost = 0.0

    def totals(self) -> dict[str, Any]:
        return {
            "calls": 1 if self.prompt else 0,
            "prompt_tokens": self.prompt,
            "completion_tokens": self.completion,
            "total_tokens": self.prompt + self.completion,
            "cached_prompt_tokens": 0,
            "cost_usd": self.cost if self.prompt else None,
        }

    def by_model_rows(self) -> list[Any]:
        return []

    def records(self) -> list[Any]:
        return []


class _FakeSession:
    def __init__(self, turn: Turn, artifact_root: Path, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.cfg = kwargs["cfg"]
        self.mode = kwargs["mode"]
        self.surface = kwargs["surface"]
        self.messages: list[dict[str, Any]] = []
        self.usage_summary = _Usage()
        self.store = type("Store", (), {"session_artifact_root": artifact_root})()
        self._turn = turn

    def run_turn(
        self,
        message: str,
        *,
        cancellation_token: Any,
        image_paths: list[str] | None = None,
        ephemeral_user_messages: list[str] | None = None,
    ) -> int:
        self.image_paths = image_paths
        self.context_messages = ephemeral_user_messages
        return self._turn(self, message, cancellation_token)

    def close(self) -> None:
        return None


class _Host:
    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turn: Turn, **agent: Any
    ) -> None:
        monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(tmp_path / "config"))
        monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(tmp_path.parent / f"{tmp_path.name}-data"))
        monkeypatch.setattr(stdio_bridge, "load_config", lambda: AppConfig(model="model-a"))
        # The fake sessions have no tools to rebuild. The chat loop reaches the rebuild through
        # the CLI facade's copy, which an earlier test may already have loaded, so patch every
        # place it is looked up, not only where it is defined.
        for module in (welcome_mod, cli_mod, chat_loop_mod):
            monkeypatch.setattr(
                module,
                "_rebuild_session_tools_for_mode",
                lambda *, session, mode: None,
                raising=False,
            )
        self.workspace = tmp_path / "work"
        self.workspace.mkdir()
        (self.workspace / "pyproject.toml").write_text("[project]\nname='w'\n", encoding="utf-8")
        artifact_root = tmp_path / "artifacts"
        artifact_root.mkdir()
        self.sessions: list[_FakeSession] = []

        def create(**kwargs: Any) -> _FakeSession:
            session = _FakeSession(turn, artifact_root, **kwargs)
            self.sessions.append(session)
            return session

        read_end, write_end = os.pipe()
        self._to_agent = open(write_end, "w", encoding="utf-8")
        self.out = _Lines()
        self.agent = AcpAgent(
            stdin=open(read_end, encoding="utf-8"),
            stdout=self.out,
            create_session_fn=create,
            model_catalog=lambda: ("model-a", "model-b"),
            job_poll_seconds=0.05,
            **agent,
        )
        self._thread = threading.Thread(target=self.agent.run, daemon=True)
        self._thread.start()
        self._ids = 0

    def send(self, message: dict[str, Any]) -> None:
        self._to_agent.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self._to_agent.flush()

    def request(self, method: str, params: dict[str, Any]) -> int:
        self._ids += 1
        self.send({"id": self._ids, "method": method, "params": params})
        return self._ids

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = self.request(method, params)
        reply = self.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)
        assert "error" not in reply, reply
        return reply["result"]

    def new_session(self, servers: list[dict[str, Any]] | None = None) -> str:
        self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        created = self.call(
            "session/new", {"cwd": os.fspath(self.workspace), "mcpServers": servers or []}
        )
        return created["sessionId"]

    def updates(self, session_id: str) -> list[dict[str, Any]]:
        return [
            m["params"]["update"]
            for m in list(self.out.messages)
            if m.get("method") == "session/update" and m["params"]["sessionId"] == session_id
        ]

    def close(self) -> None:
        self._to_agent.close()
        self._thread.join(timeout=10.0)
        assert not self._thread.is_alive()


@pytest.fixture
def host_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    hosts: list[_Host] = []

    def make(turn: Turn) -> _Host:
        host = _Host(tmp_path, monkeypatch, turn)
        hosts.append(host)
        return host

    yield make
    for host in hosts:
        host.close()


def test_initialize_offers_what_the_engine_takes(host_for) -> None:
    host = host_for(lambda session, message, token: 0)
    result = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert result["protocolVersion"] == 1
    capabilities = result["agentCapabilities"]
    assert capabilities["mcpCapabilities"] == {"http": True, "sse": False}
    assert capabilities["promptCapabilities"]["image"] is True
    assert capabilities["_meta"]["alysis"]["mcpToolSchemaBytes"] == 120_000
    # Saved sessions open again by id, and the host hears how full each one's context is.
    assert capabilities["loadSession"] is True
    assert capabilities["_meta"]["alysis"]["contextUsage"] is True
    assert result["authMethods"] == []


def test_a_turn_streams_its_reply_and_tools_then_ends_with_its_usage(host_for) -> None:
    def turn(session: _FakeSession, message: str, token: Any) -> int:
        surface = session.surface
        surface.emit_tool_call_started("call-1", "fs_read", json.dumps({"path": "τιμές.txt"}))
        surface.emit_tool_call_completed("call-1", True, "€0, €1, €5, €15")
        surface.emit_message_delta("Τιμές: ")
        surface.emit_message_delta("€0, €1, €5, €15.")
        surface.emit_message_end("Τιμές: €0, €1, €5, €15.")
        session.usage_summary.prompt += 1200
        session.usage_summary.completion += 80
        session.usage_summary.cost += 0.0125
        return 0

    host = host_for(turn)
    session_id = host.new_session(
        [
            {
                "name": "Υπολογιστής",
                "command": "/usr/bin/node",
                "args": ["computer-proxy.js"],
                "env": [{"name": "HARNESS_URL", "value": "http://127.0.0.1:4100"}],
            }
        ]
    )
    (fake,) = host.sessions
    (server,) = fake.kwargs["host_mcp_servers"]
    assert server.command == "/usr/bin/node"
    assert server.env == {"HARNESS_URL": "http://127.0.0.1:4100"}
    assert fake.kwargs["mode"] == "review"

    result = host.call(
        "session/prompt",
        {"sessionId": session_id, "prompt": [{"type": "text", "text": "Ποιες είναι οι τιμές;"}]},
    )
    assert result["stopReason"] == "end_turn"
    assert result["usage"] == {"inputTokens": 1200, "outputTokens": 80, "totalTokens": 1280}
    assert result["_meta"]["alysis"]["costUsd"] == pytest.approx(0.0125)

    updates = host.updates(session_id)
    kinds = [update["sessionUpdate"] for update in updates]
    assert kinds[:2] == ["tool_call", "tool_call_update"]
    assert updates[0]["kind"] == "read"
    assert updates[0]["locations"] == [{"path": os.fspath(fake.kwargs["root"] / "τιμές.txt")}]
    reply = "".join(
        update["content"]["text"]
        for update in updates
        if update["sessionUpdate"] == "agent_message_chunk"
    )
    assert reply == "Τιμές: €0, €1, €5, €15."
    # Every update of the turn reached the host before the turn's reply.
    messages = host.out.messages
    reply_index = next(i for i, m in enumerate(messages) if m.get("result") is result)
    assert all(
        i < reply_index for i, m in enumerate(messages) if m.get("method") == "session/update"
    )


def test_approvals_reach_the_host_and_its_answers_reach_the_engine(host_for) -> None:
    decisions: list[tuple[bool, bool]] = []

    def turn(session: _FakeSession, message: str, token: Any) -> int:
        surface = session.surface
        command = ApprovalRequest(
            kind="shell_run", reason="review asks first", preview="ls -la", command="ls -la"
        )
        tool = ApprovalRequest(
            kind="mcp_tool_run:computer/click",
            reason="review asks before MCP tools",
            preview="Run MCP tool\nserver: computer\ntool: click",
            command="mcp__computer__click",
            metadata={"mcp_server_id": "computer", "mcp_tool_id": "click"},
        )
        for request in (command, command, tool):
            decision = surface.request_approval(request)
            decisions.append((decision.allow, decision.allow_for_session))
        surface.emit_message_end("done")
        return 0

    host = host_for(turn)
    session_id = host.new_session()
    prompt_id = host.request(
        "session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": "go"}]}
    )
    asked: list[dict[str, Any]] = []

    def answer(option_id: str | None) -> None:
        request = host.out.wait_for(
            lambda m: m.get("method") == "session/request_permission" and m not in asked
        )
        asked.append(request)
        outcome = (
            {"outcome": "selected", "optionId": option_id}
            if option_id
            else {"outcome": "cancelled"}
        )
        host.send({"id": request["id"], "result": {"outcome": outcome}})

    answer("allow")
    answer("deny")
    answer(None)
    reply = host.out.wait_for(lambda m: m.get("id") == prompt_id)
    assert reply["result"]["stopReason"] == "end_turn"
    assert decisions == [(True, False), (False, False), (False, False)]

    first = asked[0]["params"]
    assert first["toolCall"]["kind"] == "execute"
    assert first["toolCall"]["rawInput"] == {"command": "ls -la"}
    kinds = {option["kind"] for option in first["options"]}
    assert {"allow_once", "reject_once"} <= kinds
    tool_call = asked[2]["params"]["toolCall"]
    assert tool_call["title"] == "mcp__computer__click"
    assert "rawInput" not in tool_call


def test_allow_for_this_chat_is_remembered_by_the_engine(host_for) -> None:
    decisions: list[tuple[bool, bool]] = []

    def turn(session: _FakeSession, message: str, token: Any) -> int:
        request = ApprovalRequest(
            kind="shell_run", reason="review asks first", preview="ls", command="ls"
        )
        for _ in range(2):
            decision = session.surface.request_approval(request)
            decisions.append((decision.allow, decision.allow_for_session))
        session.surface.emit_message_end("done")
        return 0

    host = host_for(turn)
    session_id = host.new_session()
    prompt_id = host.request(
        "session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": "go"}]}
    )
    request = host.out.wait_for(lambda m: m.get("method") == "session/request_permission")
    always = [o for o in request["params"]["options"] if o["kind"] == "allow_always"]
    assert always, request
    host.send(
        {
            "id": request["id"],
            "result": {"outcome": {"outcome": "selected", "optionId": always[0]["optionId"]}},
        }
    )
    host.out.wait_for(lambda m: m.get("id") == prompt_id)
    # The second identical command was allowed by the engine without asking again.
    assert decisions[0] == (True, True)
    assert decisions[1][0] is True
    assert (
        len([m for m in host.out.messages if m.get("method") == "session/request_permission"]) == 1
    )


def test_cancel_ends_the_prompt_as_cancelled(host_for) -> None:
    started = threading.Event()

    def turn(session: _FakeSession, message: str, token: Any) -> int:
        session.surface.emit_message_delta("Working")
        started.set()
        deadline = time.monotonic() + 10
        while not token.is_cancelled and time.monotonic() < deadline:
            time.sleep(0.01)
        token.throw_if_cancelled("cancelled_by_user")
        return 0

    host = host_for(turn)
    session_id = host.new_session()
    prompt_id = host.request(
        "session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": "go"}]}
    )
    assert started.wait(timeout=10)
    host.send({"method": "session/cancel", "params": {"sessionId": session_id}})
    reply = host.out.wait_for(lambda m: m.get("id") == prompt_id)
    assert reply["result"]["stopReason"] == "cancelled"


def test_a_failed_turn_ends_with_an_error_and_the_session_takes_the_next_prompt(host_for) -> None:
    turns = iter(["fail", "ok"])

    def turn(session: _FakeSession, message: str, token: Any) -> int:
        if next(turns) == "fail":
            raise RuntimeError("provider exploded with sk-secret-value")
        session.surface.emit_message_end("second answer")
        return 0

    host = host_for(turn)
    session_id = host.new_session()
    first = host.request(
        "session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": "1"}]}
    )
    failed = host.out.wait_for(lambda m: m.get("id") == first)
    assert failed["error"]["code"] == -32603
    assert "sk-secret-value" not in json.dumps(host.out.messages)
    second = host.call(
        "session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": "2"}]}
    )
    assert second["stopReason"] == "end_turn"


def test_the_session_takes_the_next_request_as_soon_as_the_host_has_the_answer(
    host_for, monkeypatch
) -> None:
    drain = stdio_bridge.StdioBridge._drain_prompt_queue

    def slow_to_put_the_turn_away(bridge: Any, session: Any) -> None:
        job = session.active_job
        if job is not None and job.thread is threading.current_thread():
            # The turn has ended and its worker has not returned yet. A busy machine stays here
            # for a while, and the engine refuses the session's next request meanwhile.
            time.sleep(0.3)
        drain(bridge, session)

    monkeypatch.setattr(stdio_bridge.StdioBridge, "_drain_prompt_queue", slow_to_put_the_turn_away)

    def turn(session: _FakeSession, message: str, token: Any) -> int:
        session.surface.emit_message_end("Έτοιμο.")
        return 0

    host = host_for(turn)
    session_id = host.new_session()
    prompt = {"sessionId": session_id, "prompt": [{"type": "text", "text": "Γεια"}]}
    assert host.call("session/prompt", prompt)["stopReason"] == "end_turn"
    assert host.call("session/prompt", prompt)["stopReason"] == "end_turn"
    host.call(
        "session/set_config_option",
        {"sessionId": session_id, "configId": "model", "value": "model-b"},
    )
    assert host.call("session/prompt", prompt)["stopReason"] == "end_turn"


def test_model_and_mode_are_chosen_through_acp(host_for) -> None:
    host = host_for(lambda session, message, token: 0)
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    created = host.call("session/new", {"cwd": os.fspath(host.workspace), "mcpServers": []})
    mode_option, model_option = created["configOptions"]
    assert model_option["category"] == "model" and model_option["currentValue"] == "model-a"
    assert [choice["value"] for choice in model_option["options"]] == ["model-a", "model-b"]
    # Hosts that use config options ignore ``modes``, so the mode is a config option too, and
    # both name the same modes.
    assert mode_option["category"] == "mode" and mode_option["currentValue"] == "default"
    legacy = {mode["id"] for mode in created["modes"]["availableModes"]}
    assert legacy == {choice["value"] for choice in mode_option["options"]}
    assert legacy == {"default", "auto", "read_only"}
    session_id = created["sessionId"]
    changed = host.call(
        "session/set_config_option",
        {"sessionId": session_id, "configId": "model", "value": "model-b"},
    )
    current = {option["id"]: option["currentValue"] for option in changed["configOptions"]}
    assert current == {"mode": "default", "model": "model-b"}
    assert host.sessions[0].cfg.model == "model-b"
    changed = host.call(
        "session/set_config_option",
        {"sessionId": session_id, "configId": "mode", "value": "read_only"},
    )
    current = {option["id"]: option["currentValue"] for option in changed["configOptions"]}
    assert current == {"mode": "read_only", "model": "model-b"}
    assert host.sessions[0].mode == "readonly"
    host.call("session/set_mode", {"sessionId": session_id, "modeId": "auto"})
    assert host.sessions[0].mode == "auto"
    for config_id, value in (("mode", "everything"), ("speed", "fast")):
        request_id = host.request(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
        )
        refused = host.out.wait_for(lambda m, request_id=request_id: m.get("id") == request_id)
        assert refused["error"]["code"] == -32602
    request_id = host.request(
        "session/set_config_option",
        {"sessionId": session_id, "configId": "model", "value": "not-offered"},
    )
    refused = host.out.wait_for(lambda m: m.get("id") == request_id)
    assert refused["error"]["code"] == -32602


@pytest.mark.parametrize(
    ("method", "params", "code"),
    [
        ("session/new", {"cwd": "relative/path", "mcpServers": []}, -32602),
        (
            "session/prompt",
            {"sessionId": "missing", "prompt": [{"type": "text", "text": "x"}]},
            -32602,
        ),
        ("session/load", {"sessionId": "x", "cwd": "relative/path", "mcpServers": []}, -32602),
        ("session/fork", {"sessionId": "x"}, -32601),
    ],
)
def test_bad_requests_get_errors_not_silence(host_for, method, params, code) -> None:
    host = host_for(lambda session, message, token: 0)
    request_id = host.request(method, params)
    reply = host.out.wait_for(lambda m: m.get("id") == request_id)
    assert reply["error"]["code"] == code


def test_a_message_that_is_not_json_rpc_is_answered(host_for) -> None:
    host = host_for(lambda session, message, token: 0)
    host._to_agent.write("not json\n")
    host._to_agent.flush()
    reply = host.out.wait_for(lambda m: "error" in m and m.get("id") is None)
    assert reply["error"]["code"] == -32700


_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


@pytest.mark.parametrize("reads_images", [True, False])
def test_a_prompt_image_reaches_the_model_only_when_the_model_reads_images(
    host_for, monkeypatch: pytest.MonkeyPatch, reads_images: bool
) -> None:
    if reads_images:
        monkeypatch.setenv("ALYSIS_SUPPORTS_VISION", "true")
    messages: list[str] = []
    host = host_for(lambda session, message, token: messages.append(message) or 0)
    session_id = host.new_session()
    host.call(
        "session/prompt",
        {
            "sessionId": session_id,
            "prompt": [
                {"type": "text", "text": "Τι δείχνει η εικόνα;"},
                {"type": "image", "data": _PNG, "mimeType": "image/png"},
            ],
        },
    )
    session = host.sessions[-1]
    saved = sorted((host.workspace / ".alysis_images").iterdir())
    assert len(saved) == 1 and saved[0].suffix == ".png"
    assert saved[0].read_bytes().startswith(b"\x89PNG")
    assert messages[0].startswith("Τι δείχνει η εικόνα;")
    assert f".alysis_images/{saved[0].name}" in messages[0]
    if reads_images:
        assert [Path(path).name for path in session.image_paths or []] == [saved[0].name]
        assert "reads text only" not in messages[0]
    else:
        assert not session.image_paths
        assert "reads text only" in messages[0]


def test_the_hosts_instructions_join_the_system_prompt_not_the_request(host_for) -> None:
    messages: list[str] = []
    host = host_for(lambda session, message, token: messages.append(message) or 0)
    initialized = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert initialized["agentCapabilities"]["_meta"]["alysis"]["sessionSystemPrompt"] is True
    instructions = "Είσαι η κουκουβάγια της ομάδας. Never scan the whole disk."
    created = host.call(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"systemPrompt": instructions}},
        },
    )
    host.call(
        "session/prompt",
        {"sessionId": created["sessionId"], "prompt": [{"type": "text", "text": "Γεια"}]},
    )
    appended = host.sessions[-1].kwargs["trusted_system_prompt_append"]
    assert appended.endswith(instructions)
    assert messages == ["Γεια"]


def test_a_host_that_keeps_memory_turns_the_engines_own_memory_off(host_for) -> None:
    from types import SimpleNamespace

    from alysis_code.local_memory import memory_turn

    host = host_for(lambda session, message, token: 0)
    initialized = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert initialized["agentCapabilities"]["_meta"]["alysis"]["sessionMemory"] is True
    for meta, kept_by_host in (
        ({"alysis": {"memory": False}}, True),
        ({"alysis": {"memory": True}}, False),
        (None, False),
    ):
        params: dict[str, Any] = {"cwd": os.fspath(host.workspace), "mcpServers": []}
        if meta is not None:
            params["_meta"] = meta
        host.call("session/new", params)
        assert getattr(host.sessions[-1], "memory_managed_externally", False) is kept_by_host
    # Such a session's turns get no saved-memory context and no memory tools.
    turn = memory_turn(
        SimpleNamespace(runtime_kind="interactive_chat", memory_managed_externally=True)
    )
    assert turn.tools == {} and turn.context() == ""


def test_a_host_that_runs_commands_on_its_own_computer_turns_local_commands_off(host_for) -> None:
    host = host_for(lambda session, message, token: 0)
    initialized = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert initialized["agentCapabilities"]["_meta"]["alysis"]["sessionLocalCommands"] is True
    for meta, local in (
        ({"alysis": {"localCommands": False}}, False),
        ({"alysis": {"localCommands": True}}, True),
        (None, True),
    ):
        params: dict[str, Any] = {"cwd": os.fspath(host.workspace), "mcpServers": []}
        if meta is not None:
            params["_meta"] = meta
        host.call("session/new", params)
        assert host.sessions[-1].kwargs.get("local_commands", True) is local
    request_id = host.request(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"localCommands": "no"}},
        },
    )
    reply = host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)
    assert reply["error"]["code"] == -32602


def test_a_memory_setting_that_is_not_true_or_false_is_refused(host_for) -> None:
    host = host_for(lambda session, message, token: 0)
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    request_id = host.request(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"memory": "off"}},
        },
    )
    reply = host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)
    assert reply["error"]["code"] == -32602
    assert not host.sessions


def test_a_session_without_host_instructions_gets_none(host_for) -> None:
    host = host_for(lambda session, message, token: 0)
    host.new_session()
    assert not host.sessions[-1].kwargs.get("trusted_system_prompt_append")


@pytest.mark.parametrize("kind", ["not text", "too long"])
def test_unusable_host_instructions_are_refused(host_for, kind: str) -> None:
    prompt: Any = 42 if kind == "not text" else "x" * (256 * 1024 + 1)
    host = host_for(lambda session, message, token: 0)
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    request_id = host.request(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"systemPrompt": prompt}},
        },
    )
    reply = host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)
    assert reply["error"]["code"] == -32602
    assert not host.sessions


def test_a_host_can_ask_for_each_answer_to_be_checked(host_for) -> None:
    host = host_for(lambda session, message, token: 0)
    initialized = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert initialized["agentCapabilities"]["_meta"]["alysis"]["replyCheck"] is True
    assert initialized["agentCapabilities"]["_meta"]["alysis"]["promptContext"] is True
    for meta, checked in (
        ({"alysis": {"replyCheck": True}}, True),
        ({"alysis": {"replyCheck": False}}, False),
        (None, False),
    ):
        params: dict[str, Any] = {"cwd": os.fspath(host.workspace), "mcpServers": []}
        if meta is not None:
            params["_meta"] = meta
        host.call("session/new", params)
        assert getattr(host.sessions[-1], "reply_check_enabled", False) is checked
    request_id = host.request(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"replyCheck": "yes"}},
        },
    )
    reply = host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)
    assert reply["error"]["code"] == -32602


def test_a_checked_answer_reaches_the_host_once_the_check_passes_it(host_for) -> None:
    def turn(session: _FakeSession, message: str, token: Any) -> int:
        surface = session.surface
        surface.emit_message_delta("I created primes.csv and summary.txt.")
        surface.emit_reply_check("started")
        surface.emit_reply_check("finished", "revise")
        surface.reset_streamed_assistant()
        surface.emit_message_delta("primes.csv is saved; summary.txt is not.")
        surface.emit_reply_check("started")
        surface.emit_reply_check("finished", "final")
        surface.emit_message_end("primes.csv is saved; summary.txt is not.")
        return 0

    host = host_for(turn)
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    created = host.call(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"replyCheck": True}},
        },
    )
    result = host.call(
        "session/prompt",
        {"sessionId": created["sessionId"], "prompt": [{"type": "text", "text": "Make both."}]},
    )
    assert result["stopReason"] == "end_turn"
    updates = host.updates(created["sessionId"])
    reply = "".join(
        u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"
    )
    assert reply == "primes.csv is saved; summary.txt is not."
    checks = [u for u in updates if u.get("toolCallId", "").startswith("reply-check-")]
    assert [u["sessionUpdate"] for u in checks] == [
        "tool_call",
        "tool_call_update",
        "tool_call",
        "tool_call_update",
    ]


def test_what_the_host_added_for_the_model_is_context_not_the_request(host_for) -> None:
    from alysis_code.ide.host_context import HOST_CONTEXT_OPENING

    messages: list[str] = []
    host = host_for(lambda session, message, token: messages.append(message) or 0)
    session_id = host.new_session()
    clock = "Current time when this message was sent: 2026-12-05 06:10"
    recalled = "Recalled for this message: “n,prime”, mdfind -name"
    host.call(
        "session/prompt",
        {
            "sessionId": session_id,
            "prompt": [
                {"type": "text", "text": clock, "annotations": {"audience": ["assistant"]}},
                {"type": "text", "text": recalled, "annotations": {"audience": ["assistant"]}},
                {"type": "text", "text": "Φτιάξε το primes.csv"},
            ],
        },
    )
    assert messages == ["Φτιάξε το primes.csv"]
    (context,) = host.sessions[-1].context_messages
    assert context == "\n\n".join([HOST_CONTEXT_OPENING, clock, recalled])


def test_an_approval_that_asks_every_time_is_marked_for_the_host(host_for) -> None:
    def turn(session: _FakeSession, message: str, token: Any) -> int:
        surface = session.surface
        every_call = ApprovalRequest(
            kind="mcp_tool_run:alysis-notion/notion-create-comment",
            reason="This tool can reach other people or can't be undone.",
            preview="Run MCP tool\nserver: alysis-notion\ntool: notion-create-comment",
            command="mcp__alysis-notion__notion-create-comment",
            metadata={
                "mcp_server_id": "alysis-notion",
                "mcp_tool_id": "notion-create-comment",
                "mandatory_explicit_approval": True,
                "always_ask_person": True,
                "connector_effect": "asks",
            },
        )
        ordinary = ApprovalRequest(
            kind="mcp_tool_run:alysis-notion/notion-create-pages",
            reason="This tool changes your own pages.",
            preview="Run MCP tool\nserver: alysis-notion\ntool: notion-create-pages",
            command="mcp__alysis-notion__notion-create-pages",
            metadata={"mcp_server_id": "alysis-notion", "mcp_tool_id": "notion-create-pages"},
        )
        for request in (every_call, ordinary):
            session.surface.request_approval(request)
        surface.emit_message_end("done")
        return 0

    host = host_for(turn)
    session_id = host.new_session()
    prompt_id = host.request(
        "session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": "Σχόλιο"}]}
    )
    asked: list[dict[str, Any]] = []
    for _ in range(2):
        request = host.out.wait_for(
            lambda m: m.get("method") == "session/request_permission" and m not in asked
        )
        asked.append(request)
        host.send(
            {
                "id": request["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": "allow"}},
            }
        )
    host.out.wait_for(lambda m: m.get("id") == prompt_id)
    first, second = (request["params"] for request in asked)
    declared = {"server": "alysis-notion", "readOnly": False, "destructive": False}
    assert first["toolCall"]["_meta"] == {
        "alysis": {"askEveryTime": True, "tool": {**declared, "name": "notion-create-comment"}}
    }
    assert [o["kind"] for o in first["options"]] == ["allow_once", "reject_once"]
    assert second["toolCall"]["_meta"] == {
        "alysis": {"tool": {**declared, "name": "notion-create-pages"}}
    }


def test_a_host_can_ask_for_the_accounts_connected_apps(host_for, monkeypatch) -> None:
    from alysis_code import hub_apps

    loads: list[int] = []

    def load(*_args: Any, **_kwargs: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        loads.append(1)
        return [], {"loaded": 0, "error": "signed_out", "allowance": {"calls_used": 3}}

    monkeypatch.setattr(hub_apps, "load_hub_catalogs", load)
    host = host_for(lambda session, message, token: 0)
    initialized = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    offered = initialized["agentCapabilities"]["_meta"]["alysis"]
    assert offered["apps"] is True and offered["askEveryTime"] is True
    assert offered["mcpToolEffects"] is True

    plain = host.call("session/new", {"cwd": os.fspath(host.workspace), "mcpServers": []})
    assert loads == []
    assert "apps" not in plain.get("_meta", {}).get("alysis", {})

    asked = host.call(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"apps": True}},
        },
    )
    assert loads == [1]
    # What loaded, or why nothing could: never the account's allowance.
    assert asked["_meta"]["alysis"]["apps"] == {"loaded": 0, "error": "signed_out"}

    request_id = host.request(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"apps": "yes"}},
        },
    )
    reply = host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)
    assert reply["error"]["code"] == -32602


def test_a_host_can_leave_apps_out_of_one_session(host_for, monkeypatch) -> None:
    from alysis_code import hub_apps

    excluded: list[frozenset[str]] = []

    def load(
        *_args: Any, exclude: frozenset[str] = frozenset(), **_kwargs: Any
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        excluded.append(exclude)
        return [], {"loaded": 0, "excluded": len(exclude), "allowance": {"calls_used": 1}}

    monkeypatch.setattr(hub_apps, "load_hub_catalogs", load)
    host = host_for(lambda session, message, token: 0)
    initialized = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert initialized["agentCapabilities"]["_meta"]["alysis"]["appsExclude"] is True

    # An owl whose GitHub is off or limited: the account's GitHub app never joins its session,
    # whatever the case of the id the host sends; every other app still does.
    asked = host.call(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"apps": {"exclude": ["GitHub", "slack"]}}},
        },
    )
    assert excluded == [frozenset({"github", "slack"})]
    assert asked["_meta"]["alysis"]["apps"] == {"loaded": 0, "excluded": 2}

    host.call(
        "session/new",
        {"cwd": os.fspath(host.workspace), "mcpServers": [], "_meta": {"alysis": {"apps": True}}},
    )
    assert excluded[-1] == frozenset()

    for wrong in (
        {"exclude": "github"},
        {"exclude": [7]},
        {"only": ["github"]},
        {"exclude": ["a b"]},
    ):
        request_id = host.request(
            "session/new",
            {
                "cwd": os.fspath(host.workspace),
                "mcpServers": [],
                "_meta": {"alysis": {"apps": wrong}},
            },
        )
        reply = host.out.wait_for(lambda m, i=request_id: m.get("id") == i and "method" not in m)
        assert reply["error"]["code"] == -32602, wrong
    assert len(excluded) == 2, "a wrong exclusion list never loads the apps"


def test_the_persons_own_request_permits_the_owls_own_computer_for_that_prompt_only(
    host_for,
) -> None:
    from alysis_code.person_request import OwnComputerGrant

    seen: list[Any] = []
    host = host_for(
        lambda session, message, token: (
            seen.append(getattr(session, "own_computer_grant", None)) or 0
        )
    )
    initialized = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert initialized["agentCapabilities"]["_meta"]["alysis"]["ownComputerByRequest"] is True
    session_id = host.new_session()
    grant = {"ownComputer": {"computer": True, "agents": ["vm_exec"]}}
    host.call(
        "session/prompt",
        {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": "Φτιάξε ένα γράφημα με τις πωλήσεις"}],
            "_meta": {"alysis": {"personRequest": grant}},
        },
    )
    # A routine's run, an activation or another owl: the host vouches for nothing.
    host.call(
        "session/prompt",
        {"sessionId": session_id, "prompt": [{"type": "text", "text": "Daily check-in"}]},
    )
    assert seen == [
        OwnComputerGrant(frozenset({"computer"}), frozenset({("agents", "vm_exec")})),
        None,
    ]
    # The grant never outlives its turn.
    assert host.sessions[-1].own_computer_grant is None
    for bad in ({"ownComputer": {"computer": "yes"}}, {"ownComputer": ["computer"]}, "all"):
        request_id = host.request(
            "session/prompt",
            {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "x"}],
                "_meta": {"alysis": {"personRequest": bad}},
            },
        )
        reply = host.out.wait_for(lambda m, request_id=request_id: m.get("id") == request_id)
        assert reply["error"]["code"] == -32602
    assert len(seen) == 2


def test_the_host_hears_how_full_the_context_is_after_each_model_call(host_for) -> None:
    from types import SimpleNamespace

    class _Calls:
        def __init__(self) -> None:
            self.calls = 0

        def totals(self) -> dict[str, Any]:
            return {"calls": self.calls, "prompt_tokens": 100 * self.calls}

        def by_model_rows(self) -> list[Any]:
            return []

        def records(self) -> list[Any]:
            return []

    def model_call(session: _FakeSession, used: int) -> None:
        # The call counts once its context is there to read: the report of an earlier event may
        # be reading both at this moment.
        session.context_left = lambda: SimpleNamespace(
            model_name="model-a",
            max_input_tokens=180_000,
            used_input_tokens=used,
            context_window_tokens=200_000,
        )
        session.usage_summary.calls += 1

    def turn(session: _FakeSession, message: str, token: Any) -> int:
        session.usage_summary = _Calls()
        session.conversation_compactor = SimpleNamespace(compactions_applied=0)
        surface = session.surface
        model_call(session, 150_000)
        surface.emit_tool_call_started("call-1", "fs_read", json.dumps({"path": "a.txt"}))
        surface.emit_tool_call_completed("call-1", True, "...")
        # A real model call takes far longer than the host's report of the one before it.
        hosts[0].out.wait_for(lambda m: "usage_update" in json.dumps(m))
        # The engine summarises the session (90% -> 70% of its window), then calls the model.
        session.conversation_compactor.compactions_applied = 1
        model_call(session, 100_000)
        surface.emit_message_end("Έτοιμο.")
        return 0

    hosts: list[_Host] = []
    host = host_for(turn)
    hosts.append(host)
    session_id = host.new_session()
    host.call(
        "session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": "Go"}]}
    )
    usage = [u for u in host.updates(session_id) if u["sessionUpdate"] == "usage_update"]
    assert usage == [
        {"sessionUpdate": "usage_update", "used": 150_000, "size": 200_000},
        {
            "sessionUpdate": "usage_update",
            "used": 100_000,
            "size": 200_000,
            "_meta": {"alysis": {"compacted": True}},
        },
    ]
