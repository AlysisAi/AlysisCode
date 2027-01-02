"""MCP tools past the session's budget wait behind tool_search; no server is dropped for its size.

A host (an ACP owl harness) mounts servers for a session and their tools go with every request,
up to a budget: the provider's declared tool limit less the session's own tools, or 64 when no
limit is declared. The servers share that budget: each sends its first tools, a small server sends
all of them and the others split the rest evenly. Every server with tools left out is named, to the
model in tool_search's description and to the host in the session's report.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from alysis_code.agent.tool_discovery import (
    FALLBACK_UP_FRONT_MCP_TOOLS,
    install_tool_discovery,
    model_visible,
    up_front_tool_limit,
)
from alysis_code.agent.tools_assembly import ToolDef
from alysis_code.llm.output_limit import declared_model_limit
from alysis_code.model_registry import ModelMeta


def _mcp(server: str, count: int, *, up_front: bool = True) -> dict[str, ToolDef]:
    return {
        f"mcp__{server}__tool_{index}": ToolDef(
            name=f"mcp__{server}__tool_{index}",
            description=f"{server} tool {index}",
            parameters={"type": "object", "properties": {}},
            run=lambda _args: {},
            metadata={"tool_type": "mcp", "schema_up_front": up_front, "mcp_server_id": server},
        )
        for index in range(count)
    }


def _builtin(count: int) -> dict[str, ToolDef]:
    return {
        f"builtin_{index}": ToolDef(
            name=f"builtin_{index}",
            description="built-in",
            parameters={"type": "object"},
            run=lambda _args: {},
            metadata={},
        )
        for index in range(count)
    }


def _visible(tools: dict[str, Any], server: str) -> int:
    return sum(
        1
        for name, tool in tools.items()
        if name.startswith(f"mcp__{server}__") and model_visible(tool)
    )


def test_servers_share_the_budget_and_the_rest_waits_behind_search() -> None:
    tools = {**_builtin(10), **_mcp("first", 53), **_mcp("second", 32), **_mcp("third", 5)}
    report = install_tool_discovery(tools)
    # 64 tools to share: the third server needs fewer than its share and sends all 5; the first
    # and second split the other 59, the first in the host's order taking the odd one.
    assert report == [
        {"server": "first", "tools": 53, "up_front": 30},
        {"server": "second", "tools": 32, "up_front": 29},
        {"server": "third", "tools": 5, "up_front": 5},
    ]
    assert (_visible(tools, "first"), _visible(tools, "second"), _visible(tools, "third")) == (
        30,
        29,
        5,
    )
    # Each server sends its first tools, in its own order.
    assert [model_visible(tools[f"mcp__second__tool_{i}"]) for i in (0, 28, 29, 31)] == [
        True,
        True,
        False,
        False,
    ]
    # Nothing is dropped: the rest of each server's tools are registered and searchable.
    assert sum(name.startswith("mcp__first__") for name in tools) == 53
    assert sum(name.startswith("mcp__second__") for name in tools) == 32
    description = tools["tool_search"].description
    assert "not sent up front" in description
    assert "first (23 of its 53 tools)" in description
    assert "second (3 of its 32 tools)" in description
    assert "third" not in description.split("not sent up front")[1]
    found = tools["tool_search"].run({"query": "", "names": ["mcp__second__tool_31"]})
    assert found["tools"][0]["name"] == "mcp__second__tool_31"
    assert model_visible(tools["mcp__second__tool_31"])


def test_no_server_keeps_the_budget_to_itself() -> None:
    # A large server first in the host's order would fill a budget it filled whole; shared, the
    # servers after it still send their first tools.
    tools = {**_builtin(59), **_mcp("first", 53), **_mcp("second", 32), **_mcp("third", 5)}
    report = install_tool_discovery(tools, declared_tool_limit=128)
    # 128 less 59 built-ins, tool_search, one search result (20) and what a turn adds (5): 43.
    assert [entry["up_front"] for entry in report] == [19, 19, 5]


def test_a_server_with_no_room_left_is_deferred_whole_and_named() -> None:
    # Room for two tools among three servers: one each, in the host's order.
    tools = {**_mcp("first", 3), **_mcp("second", 3), **_mcp("third", 3)}
    report = install_tool_discovery(tools, declared_tool_limit=28)
    assert [entry["up_front"] for entry in report] == [1, 1, 0]
    description = tools["tool_search"].description
    assert "third (3 tools)" in description
    assert "first (2 of its 3 tools)" in description


def test_the_schema_budget_stops_a_server_whose_next_tool_does_not_fit() -> None:
    def tools_of(server: str, count: int, description: str) -> dict[str, ToolDef]:
        return {
            f"mcp__{server}__tool_{index}": ToolDef(
                name=f"mcp__{server}__tool_{index}",
                description=description,
                parameters={"type": "object", "properties": {}},
                run=lambda _args: {},
                metadata={"tool_type": "mcp", "schema_up_front": True, "mcp_server_id": server},
            )
            for index in range(count)
        }

    tools = {**tools_of("wide", 4, "w" * 1000), **tools_of("narrow", 8, "n")}
    schema = len(json.dumps({"type": "object", "properties": {}}, sort_keys=True))
    wide, narrow = 1000 + schema, 1 + schema
    report = install_tool_discovery(tools, up_front_schema_chars=2 * wide + 5 * narrow)
    # In turn: wide, narrow, wide, narrow; the third wide tool would pass the budget, so that
    # server stops at 2 and the narrow one goes on while its tools fit.
    assert [entry["up_front"] for entry in report] == [2, 5]


def test_the_providers_declared_tool_limit_sets_the_budget() -> None:
    tools = {**_builtin(20), **_mcp("first", 10), **_mcp("second", 10)}
    # 64 tools in all, less 20 built-ins and tool_search, one search result (20) and what a turn
    # adds (5): 18 MCP tools go up front, 9 from each server.
    report = install_tool_discovery(tools, declared_tool_limit=64)
    assert [entry["up_front"] for entry in report] == [9, 9]
    assert up_front_tool_limit(64, 21) == 18
    assert up_front_tool_limit(40, 21) == 0
    assert up_front_tool_limit(None, 21) == FALLBACK_UP_FRONT_MCP_TOOLS


@pytest.mark.parametrize("names", [("browser", "data"), ("zeta", "alpha")])
def test_the_budget_never_looks_at_server_names(names: tuple[str, str]) -> None:
    first, second = names
    tools = {**_mcp(first, 60), **_mcp(second, 10)}
    report = install_tool_discovery(tools)
    assert [(entry["server"], entry["up_front"]) for entry in report] == [(first, 54), (second, 10)]
    # The host's order, not the name, decides who takes the odd tool.
    swapped = {**_mcp(second, 40), **_mcp(first, 40), **_mcp("other", 40)}
    assert [(e["server"], e["up_front"]) for e in install_tool_discovery(swapped)] == [
        (second, 22),
        (first, 21),
        ("other", 21),
    ]


def test_the_persons_own_servers_stay_behind_search_and_outside_the_report() -> None:
    tools = {**_mcp("own", 100, up_front=False), **_mcp("host", 3)}
    report = install_tool_discovery(tools)
    assert report == [{"server": "host", "tools": 3, "up_front": 3}]
    assert _visible(tools, "own") == 0 and _visible(tools, "host") == 3
    assert "not sent up front" not in tools["tool_search"].description


def test_a_tool_limit_counts_only_when_a_source_declares_it_for_the_route() -> None:
    def meta(source: str) -> ModelMeta:
        return ModelMeta(
            model_name="m",
            context_window_tokens=100_000,
            max_output_tokens=8_000,
            max_tool_count=128,
            field_sources={"max_tool_count": source},
        )

    assert (
        declared_model_limit(meta("official_provider_model_catalog:alysis"), "max_tool_count")
        == 128
    )
    assert declared_model_limit(meta("user:models['m']"), "max_tool_count") == 128
    assert declared_model_limit(meta("bundled_litellm_snapshot"), "max_tool_count") is None
    assert declared_model_limit(meta("fallback"), "max_tool_count") is None


def test_a_search_with_the_deferred_servers_name_finds_its_tools() -> None:
    tools = {**_mcp("first", 60), **_mcp("second", 40)}
    install_tool_discovery(tools)
    found = tools["tool_search"].run({"query": "second", "limit": 20})
    # 32 of the second server's 40 tools went up front; search finds the 8 that wait.
    assert found["matched_count"] == 8
    assert {tool["name"].split("__")[1] for tool in found["tools"]} == {"second"}


@pytest.mark.parametrize("model", ["kimi-k3", "claude-haiku-5-5", "gpt-6-luna", "deepseek-v4-pro"])
def test_the_alysis_gateways_tool_limit_is_declared_for_every_model_it_serves(model: str) -> None:
    from alysis_code.config import AppConfig
    from alysis_code.model_registry import ALYSIS_GATEWAY_TOOL_LIMIT, ModelRegistry

    cfg = AppConfig(model=model, base_url="https://api.alysiscode.com/v1")
    meta = ModelRegistry(cfg=cfg).get(model, include_provider_auth=False)
    assert declared_model_limit(meta, "max_tool_count") == ALYSIS_GATEWAY_TOOL_LIMIT == 128


@pytest.mark.parametrize("limit", [128, 96])
def test_a_request_never_passes_a_declared_tool_limit(limit: int) -> None:
    from alysis_code.agent.tool_discovery import SEARCH_RESULT_MAX_TOOLS, TURN_ADDED_MAX_TOOLS

    tools = {**_builtin(48), **_mcp("agents", 53), **_mcp("browser", 32), **_mcp("data", 5)}
    install_tool_discovery(tools, declared_tool_limit=limit)

    def sent() -> int:
        return sum(1 for tool in tools.values() if model_visible(tool))

    for query in ("agents", "data", "browser"):
        tools["tool_search"].run({"query": query, "limit": SEARCH_RESULT_MAX_TOOLS})
        # A turn may still add its own tools on top of what search loaded.
        assert sent() + TURN_ADDED_MAX_TOOLS <= limit
    # Every tool of the latest result is loaded: the browser's, which wait behind search.
    loaded = [n for n, t in tools.items() if t.metadata.get("schema_loaded")]
    waiting = [n for n in tools if n.startswith("mcp__browser__") and not model_visible(tools[n])]
    assert any(name.startswith("mcp__browser__") for name in loaded)
    assert not waiting or all(name.startswith("mcp__browser__") for name in loaded)
    assert len(loaded) <= SEARCH_RESULT_MAX_TOOLS


def test_the_turn_reserve_covers_every_tool_a_turn_can_add() -> None:
    import inspect
    import re

    from alysis_code.agent.tool_discovery import TURN_ADDED_MAX_TOOLS
    from alysis_code.local_memory import memory_turn

    memory_tools = set(
        re.findall(
            r'"(memory_\w+)"\]? = ToolDef\(|"(memory_\w+)": ToolDef\(',
            inspect.getsource(memory_turn),
        )
    )
    names = {name for pair in memory_tools for name in pair if name}
    # The memory tools plus the one that binds a turn's deliverables.
    assert names and len(names) + 1 <= TURN_ADDED_MAX_TOOLS


def test_eager_builtins_use_slots_without_adding_unregistered_tools() -> None:
    tools = {**_builtin(3), **_mcp("guest", 150)}
    report = install_tool_discovery(
        tools,
        defer_builtin_schemas=True,
        declared_tool_limit=128,
        eager_builtin_tool_names=frozenset({"builtin_0", "builtin_1", "unregistered"}),
    )
    assert report == [{"server": "guest", "tools": 150, "up_front": 100}]
    assert model_visible(tools["builtin_0"])
    assert model_visible(tools["builtin_1"])
    assert not model_visible(tools["builtin_2"])
    assert "unregistered" not in tools


def _owl_tools():
    tools = {**_mcp("agents", 40), **_mcp("data", 5), **_mcp("own", 1, up_front=False)}
    for name in (
        "list_bots",
        "create_bot",
        "coordinate_bots",
        "memory_update",
        "session_search",
        "trigger",
        "trigger_info",
        "request_sign_in",
    ):
        full = f"mcp__agents__{name}"
        tools[full] = ToolDef(
            full,
            name,
            {"type": "object"},
            lambda _: {},
            {"tool_type": "mcp", "schema_up_front": True, "mcp_server_id": "agents"},
        )
    for name, tool in tools.items():
        if tool.metadata["schema_up_front"]:
            tool.metadata["host_mcp_tool"] = name.split("__")[-1]
    for name in ("web_search", "web_fetch", "asset_view", "git_diff", "make_owl_file"):
        tools[name] = ToolDef(
            name,
            name,
            {"type": "object"},
            lambda _: {},
            {"tool_type": "builtin", "eager_schema": name == "make_owl_file"},
        )
    return tools


def test_default_owl_discovers_optional_tools_and_keeps_team_actions_up_front():
    tools = _owl_tools()
    before = dict(tools)
    report = install_tool_discovery(tools, compact_owl_catalog=True)
    assert report == [
        {"server": "agents", "tools": 48, "up_front": 16},
        {"server": "data", "tools": 5, "up_front": 5},
    ]
    assert all(tools[name] is tool for name, tool in before.items())
    assert all(
        model_visible(tools[name])
        for name in (
            "mcp__agents__list_bots",
            "mcp__agents__create_bot",
            "mcp__agents__coordinate_bots",
            "mcp__agents__memory_update",
            "mcp__agents__session_search",
            "mcp__agents__trigger",
            # A site that needs the person's own sign-in is handed to them on its card: an owl
            # that had to search for the step told them it couldn't sign in instead.
            "mcp__agents__request_sign_in",
            "web_search",
            "web_fetch",
            "asset_view",
            "make_owl_file",
        )
    )
    search = tools["tool_search"]
    assert "mcp__own__tool_0" not in search.description
    assert not model_visible(tools["mcp__own__tool_0"])
    names = ["mcp__agents__tool_39", "git_diff"]
    # The names to choose from are of tools that are not loaded, and stand there only once.
    offered = search.parameters["properties"]["names"]["items"]["enum"]
    assert set(names) <= set(offered) and not any(model_visible(tools[name]) for name in offered)
    assert not any(name in search.description for name in offered)
    result = search.run({"names": names})
    assert [tool["name"] for tool in result["tools"]] == names
    assert all(model_visible(tools[name]) for name in names)
    assert tools[names[0]].metadata["host_mcp_tool"] == "tool_39"
    search.run({"names": ["mcp__agents__tool_38"]})
    assert all(model_visible(tools[name]) for name in names)
    # Every name from the original catalog is either immediately callable or
    # discoverable with the same handler, even after cycling through pages.
    for name in before:
        found = search.run({"names": [name]})
        entries = found["tools"] + found.get("already_available", [])
        assert [row["name"] for row in entries] == [name]
        assert model_visible(tools[name]) and tools[name] is before[name]


def test_default_owl_catalog_respects_declared_limits_and_team_scope():
    tools = _owl_tools()
    # Provider room for one tool per server. Never authorize a deferred team
    # tool by putting its name in the session-wide list of suggestions.
    report = install_tool_discovery(tools, compact_owl_catalog=True, declared_tool_limit=32)
    assert [server["up_front"] for server in report] == [1, 1]
    assert model_visible(tools["mcp__agents__list_bots"])
    assert not model_visible(tools["mcp__agents__create_bot"])
    shown = str(tools["tool_search"].as_openai_tool())
    assert "create_bot" not in shown and "coordinate_bots" not in shown
    tools["tool_search"].run({"query": "agents", "limit": 20})
    assert sum(model_visible(t) for t in tools.values()) + 5 <= 32
