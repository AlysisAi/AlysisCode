"""MCP servers a host passes for one session become that session's tools."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers
from alysis_code.agent.session import create_session
from alysis_code.agent.tool_discovery import model_visible
from alysis_code.config import AppConfig, ConfigError
from alysis_code.mcp.config import user_mcp_config_path
from alysis_code.mcp.manager import McpManager
from alysis_code.mcp.models import ResolvedMcpConfig
from alysis_code.runtime_kind import RuntimeKind

_FIXTURE_SERVER = (
    Path(__file__).resolve().parent / "fixtures" / "mcp_servers" / "minimal_stdio_server.py"
)


def _fixture(tmp_path: Path, name: str, tool: str) -> str:
    path = tmp_path / f"{name}.json"
    path.write_text(
        json.dumps(
            {
                "tools_pages": [
                    [
                        {
                            "name": tool,
                            "description": f"{tool} fixture",
                            "inputSchema": {"type": "object", "properties": {}, "required": []},
                            # Read-only, so review mode runs it without asking a person.
                            "annotations": {"readOnlyHint": True},
                        }
                    ]
                ]
            }
        ),
        encoding="utf-8",
    )
    return os.fspath(path)


def _session(tmp_path: Path, **kwargs):
    return create_session(
        cfg=AppConfig(model="test-model", base_url="https://example.com/v1"),
        root=tmp_path,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=True,
        api_key_override="k",
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        **kwargs,
    )


def test_host_servers_are_added_beside_the_persons_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(tmp_path / "cfg"))
    user_mcp_config_path().parent.mkdir(parents=True)
    user_mcp_config_path().write_text(
        json.dumps(
            {
                "servers": {
                    "computer": {
                        "transport": "stdio",
                        "command": sys.executable,
                        "args": [os.fspath(_FIXTURE_SERVER)],
                        "env": {"ALYSIS_TEST_MCP_CONFIG": _fixture(tmp_path, "own", "echo")},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    host = resolve_acp_mcp_servers(
        [
            {
                # Same name as the person's server: both stay.
                "name": "Computer",
                "command": sys.executable,
                "args": [os.fspath(_FIXTURE_SERVER)],
                "env": [
                    {
                        "name": "ALYSIS_TEST_MCP_CONFIG",
                        "value": _fixture(tmp_path, "host", "click"),
                    }
                ],
            }
        ],
        http=False,
    )
    session = _session(tmp_path, host_mcp_servers=host)
    try:
        tools = sorted(name for name in session.tools if name.startswith("mcp__"))
        assert tools == ["mcp__computer_2__click", "mcp__computer__echo"]
        # The host mounted its server for this session: the model sees its tool from the first
        # request. The person's own server waits behind tool_search as before.
        assert model_visible(session.tools["mcp__computer_2__click"])
        assert not model_visible(session.tools["mcp__computer__echo"])
        result = session.tools["mcp__computer_2__click"].run({})
        assert result["server_id"] == "computer-2"
        assert result["is_error"] is False
    finally:
        session.close()


def test_without_host_servers_a_session_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(tmp_path / "cfg"))
    session = _session(tmp_path)
    try:
        assert not [name for name in session.tools if name.startswith("mcp__")]
    finally:
        session.close()


def test_host_servers_cannot_be_added_to_a_supplied_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(tmp_path / "cfg"))
    manager = McpManager(
        resolved_config=ResolvedMcpConfig(
            workspace_root=tmp_path,
            user_config_path=tmp_path / "none",
            project_config_path=tmp_path / "none-project",
            user_config_present=False,
            project_config_present=False,
        ),
        workspace_root=tmp_path,
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
    )
    host = resolve_acp_mcp_servers(
        [{"name": "x", "command": sys.executable, "args": [], "env": []}], http=False
    )
    try:
        with pytest.raises(ConfigError):
            _session(tmp_path, mcp_manager=manager, host_mcp_servers=host)
    finally:
        manager.close()


def test_a_host_server_past_the_tool_budget_is_deferred_not_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(tmp_path / "cfg"))
    many = tmp_path / "many.json"
    many.write_text(
        json.dumps(
            {
                "tools_pages": [
                    [
                        {
                            "name": f"step_{index}",
                            "description": f"step {index}",
                            "inputSchema": {"type": "object", "properties": {}, "required": []},
                            "annotations": {"readOnlyHint": True},
                        }
                        for index in range(70)
                    ]
                ]
            }
        ),
        encoding="utf-8",
    )
    host = resolve_acp_mcp_servers(
        [
            {
                "name": name,
                "command": sys.executable,
                "args": [os.fspath(_FIXTURE_SERVER)],
                "env": [{"name": "ALYSIS_TEST_MCP_CONFIG", "value": config}],
            }
            for name, config in (
                ("small", _fixture(tmp_path, "small", "look")),
                ("large", os.fspath(many)),
            )
        ],
        http=False,
    )
    session = _session(tmp_path, host_mcp_servers=host)
    try:
        # 70 tools used to take the session past 64 and drop the server; now it is cut back to
        # what fits and the rest wait behind tool_search.
        assert sum(name.startswith("mcp__large__") for name in session.tools) == 70
        assert model_visible(session.tools["mcp__small__look"])
        assert model_visible(session.tools["mcp__large__step_0"])
        assert not model_visible(session.tools["mcp__large__step_63"])
        assert session.mcp_up_front == [
            {"server": "small", "tools": 1, "up_front": 1},
            {"server": "large", "tools": 70, "up_front": 63},
        ]
        assert "large (7 of its 70 tools)" in session.tools["tool_search"].description
        # A mode switch rebuilds the session's tools; the budget and tool search stay.
        from alysis_code.cli_impl.commands.welcome import _rebuild_session_tools_for_mode

        _rebuild_session_tools_for_mode(session=session, mode="auto")
        assert "tool_search" in session.tools
        assert model_visible(session.tools["mcp__large__step_0"])
        assert not model_visible(session.tools["mcp__large__step_63"])
        assert session.mcp_up_front[1] == {"server": "large", "tools": 70, "up_front": 63}
    finally:
        session.close()
