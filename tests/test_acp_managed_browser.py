"""An ACP host can keep its own computer without the engine's managed browser."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from alysis_code.agent import tools_assembly
from alysis_code.config import AppConfig
from alysis_code.ide import stdio_bridge
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.tools.web_search_runtime import WebSearchRuntimeStatus
from tests.test_acp_session_load import _Engine, _Model, workspace  # noqa: F401

_FIXTURE = Path(__file__).parent / "fixtures" / "mcp_servers" / "minimal_stdio_server.py"


class _CatalogModel(_Model):
    def __init__(self) -> None:
        super().__init__("Ready.")
        self.catalogs: list[set[str]] = []

    def chat(self, *, messages, **kwargs):
        self.catalogs.append(
            {tool.get("function", tool).get("name", "") for tool in kwargs.get("tools") or ()}
        )
        if len(self.catalogs) == 1:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="web",
                        name="tool_search",
                        arguments={"names": ["web_fetch", "web_search"]},
                    )
                ],
                raw={},
            )
        return super().chat(messages=messages, **kwargs)


def test_managed_browser_opt_out_reaches_model_on_new_and_after_load(
    workspace,  # noqa: F811
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(
        stdio_bridge,
        "load_config",
        lambda: AppConfig(
            model="test-model", routing_mode="code_only", stream=False, skills_auto_invoke=False
        ),
    )
    monkeypatch.setattr(
        tools_assembly,
        "resolve_web_search_runtime_status",
        lambda **_: WebSearchRuntimeStatus(
            mode="auto",
            provider="ddgs",
            registration_ready=True,
            base_url=None,
            model=None,
            api_key_available=False,
            notes=(),
        ),
    )
    fixture = tmp_path / "computer-tools.json"
    fixture.write_text(
        '{"tools_pages":[[{"name":"guest_screen","inputSchema":{"type":"object"}}]]}',
        encoding="utf-8",
    )
    servers = [
        {
            "name": "computer",
            "command": sys.executable,
            "args": [os.fspath(_FIXTURE)],
            "env": [{"name": "ALYSIS_TEST_MCP_CONFIG", "value": os.fspath(fixture)}],
        }
    ]
    first_model = _CatalogModel()
    first = _Engine(workspace, monkeypatch, first_model)
    try:
        cap = first.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        assert cap["agentCapabilities"]["_meta"]["alysis"]["sessionManagedBrowser"] is True
        default = first.call("session/new", first.setup("Default host."))["sessionId"]
        assert first.agent._bridge._sessions[default].managed_browser is not None
        first.ask(default, "Say hello.")
        first_model.catalogs.clear()

        restricted = first.setup("Owl host.")
        restricted["mcpServers"] = servers
        restricted["_meta"]["alysis"]["managedBrowser"] = False
        session_id = first.call("session/new", restricted)["sessionId"]
        assert first.agent._bridge._sessions[session_id].managed_browser is None
        with pytest.raises(stdio_bridge.ProtocolError) as error:
            first.agent._bridge._managed_browser_for_session(
                first.agent._bridge._sessions[session_id], request_id=1
            )
        assert error.value.code == "managed_browser_disabled"
        first.ask(session_id, "Say hello.")
        _assert_restricted(first_model)
    finally:
        first.close()

    second_model = _CatalogModel()
    second = _Engine(workspace, monkeypatch, second_model)
    try:
        second.call("session/load", {"sessionId": session_id, **restricted})
        second.ask(session_id, "Say hello again.")
        _assert_restricted(second_model)
    finally:
        second.close()


def _assert_restricted(model: _CatalogModel) -> None:
    offered = set.union(*model.catalogs)
    assert {"web_fetch", "web_search", "mcp__computer__guest_screen"} <= offered
    assert not {name for name in offered if name.startswith("browser_")}


@pytest.mark.parametrize("value", ["false", 0, None])
def test_managed_browser_requires_a_boolean(workspace, monkeypatch, value) -> None:  # noqa: F811
    engine = _Engine(workspace, monkeypatch, _Model("Ready."))
    try:
        params = engine.setup("Owl host.")
        params["_meta"]["alysis"]["managedBrowser"] = value
        reply = engine.answer(engine.request("session/new", params))
        assert reply["error"]["code"] == -32602
    finally:
        engine.close()


def test_owl_offers_public_web_on_first_request_under_tool_pressure(
    workspace,  # noqa: F811
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(
        stdio_bridge,
        "load_config",
        lambda: AppConfig(
            model="test-model", routing_mode="code_only", stream=False, skills_auto_invoke=False
        ),
    )
    monkeypatch.setattr(
        "alysis_code.llm.output_limit.declared_model_limit",
        lambda _, field: 128 if field == "max_tool_count" else None,
    )
    monkeypatch.setattr(
        tools_assembly,
        "resolve_web_search_runtime_status",
        lambda **_: WebSearchRuntimeStatus(
            mode="auto",
            provider="ddgs",
            registration_ready=True,
            base_url=None,
            model=None,
            api_key_available=False,
            notes=(),
        ),
    )

    class PrefersDiscovery(_Model):
        prefers_deferred_tool_schemas = True

        def __init__(self) -> None:
            super().__init__("Ready.")
            self.tools: list[list[str]] = []

        def chat(self, *, messages, **kwargs):
            self.tools.append([tool.get("function", tool)["name"] for tool in kwargs["tools"]])
            return super().chat(messages=messages, **kwargs)

    fixture = tmp_path / "computer-tools.json"
    tools = [
        {
            "name": f"guest_operation_{i}",
            "description": "Operate on a resource in the Owl's private computer.",
            "inputSchema": {
                "type": "object",
                "properties": {"resource": {"type": "string"}},
                "required": ["resource"],
            },
        }
        for i in range(150)
    ]
    fixture.write_text(json.dumps({"tools_pages": [tools[:75], tools[75:]]}), encoding="utf-8")
    servers = [
        {
            "name": "computer",
            "command": sys.executable,
            "args": [os.fspath(_FIXTURE)],
            "env": [{"name": "ALYSIS_TEST_MCP_CONFIG", "value": os.fspath(fixture)}],
        }
    ]

    def assert_first_request(model: PrefersDiscovery) -> None:
        assert len(model.tools) == 1
        request_tools = model.tools.pop()
        assert len(request_tools) <= 128
        offered = set(request_tools)
        assert {
            "web_fetch",
            "web_search",
            "tool_search",
            "mcp__computer__guest_operation_0",
        } <= offered
        assert "mcp__computer__guest_operation_149" not in offered
        assert not any(name.startswith(("browser_", "agent_browser_")) for name in offered)

    model = PrefersDiscovery()
    first = _Engine(workspace, monkeypatch, model)
    try:
        # Discovery behavior is unchanged for the default (managed browser) host.
        default = first.call("session/new", first.setup("Default host."))["sessionId"]
        first.ask(default, "Say hello.")
        assert {"web_search", "web_fetch"}.isdisjoint(model.tools.pop())

        params = first.setup("Owl host.")
        params["mcpServers"] = servers
        params["_meta"]["alysis"]["managedBrowser"] = False
        opened = first.call("session/new", params)
        receipt = opened["_meta"]["alysis"]["mcpUpFront"]
        assert receipt[0]["tools"] == 150
        assert 0 < receipt[0]["upFront"] < 150
        sid = opened["sessionId"]
        first.ask(sid, "Say hello.")
        assert_first_request(model)

        first.call("session/set_mode", {"sessionId": sid, "modeId": "auto"})
        first.ask(sid, "Say hello again.")
        assert_first_request(model)
    finally:
        first.close()

    model = PrefersDiscovery()
    second = _Engine(workspace, monkeypatch, model)
    try:
        second.call("session/load", {"sessionId": sid, **params})
        second.ask(sid, "Say hello after reopening.")
        assert_first_request(model)
    finally:
        second.close()
