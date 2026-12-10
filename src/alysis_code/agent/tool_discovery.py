"""Session-local tool schema discovery; execution policies stay intact."""

from __future__ import annotations

import json
import math
import os
import re
import unicodedata
from collections import Counter
from typing import Any

from ..computer_use_platform_policy import computer_use_tool_blocked
from ..context.tool_schema_budgeter import tool_schema_token_total

_EAGER_BUILTIN_TOOLS = frozenset(
    {
        "fs_read",
        "fs_list",
        "fs_edit",
        "fs_write",
        "search_rg",
        "shell_run",
        "verify_run",
        "ask_user_question",
        "request_user_input",
    }
)


def model_visible(tool: Any) -> bool:
    metadata = getattr(tool, "metadata", {}) or {}
    if computer_use_tool_blocked(getattr(tool, "name", ""), metadata):
        return False
    return not metadata.get("deferred_schema") or bool(metadata.get("schema_loaded"))


def discovery_scope(client: Any, *, mode: str, yes: bool) -> tuple[str, str, bool] | None:
    fingerprint = getattr(getattr(client, "route_identity", None), "fingerprint", "")
    return (fingerprint, mode, yes) if fingerprint else None


# A result names each tool and what it needs. Its full schema reaches the model as a normal tool
# on the next step, so repeating every schema here only fills the context (and large results are
# moved out of the conversation into a file the model must then read back).
_RESULT_DESCRIPTION_MAX_CHARS = 280
_RESULT_INPUTS_MAX = 16
_SOURCES_LISTED_MAX = 24
_SOURCE = re.compile(r"^mcp__(.+?)__")
_WORD = re.compile(r"\w+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _fold(text: str, *, marks: bool) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    if marks:
        return folded
    decomposed = unicodedata.normalize("NFKD", folded)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _words(text: str, *, marks: bool = True) -> list[str]:
    """Words of a name or description in any script; snake_case and camelCase split apart."""
    spaced = _CAMEL.sub(" ", str(text or "")).replace("_", " ")
    return _WORD.findall(_fold(spaced, marks=marks))


def _word_match(term: str, word: str) -> float:
    """How well one query word matches one tool word: the same word, or the same word with a
    different ending (repository / repositories, update / updated), in any language."""
    if term == word:
        return 1.0
    short, long = sorted((term, word), key=len)
    if len(short) >= 3 and long.startswith(short):
        return 0.8
    common = len(os.path.commonprefix((term, word)))
    if common >= 5 and common >= len(short) - 3:
        return 0.6
    return 0.0


def _best(term: str, words: list[str]) -> float:
    return max((_word_match(term, word) for word in words), default=0.0)


def _rank(query: str, connected: dict[str, Any]) -> list[str]:
    """Tools ordered by how well they match the query's words. A word found in few tools counts
    more than one found in most, so common words don't drown the useful ones. Names count double.
    Without a match, diacritics are ignored; without one again, any substring of the name or
    description matches (scripts written without spaces)."""
    for marks in (True, False):
        terms = list(dict.fromkeys(_words(query, marks=marks)))
        if not terms:
            break
        fields = {
            name: (_words(name, marks=marks), _words(tool.description, marks=marks))
            for name, tool in connected.items()
        }
        per_tool = {
            name: [max(2.0 * _best(term, in_name), _best(term, in_text)) for term in terms]
            for name, (in_name, in_text) in fields.items()
        }
        found = Counter(i for scores in per_tool.values() for i, s in enumerate(scores) if s)
        if not found:
            continue
        weight = {i: math.log(1 + len(connected) / count) for i, count in found.items()}
        scored = [
            (-sum(s * weight.get(i, 0.0) for i, s in enumerate(scores)), name)
            for name, scores in per_tool.items()
            if any(scores)
        ]
        return [name for _, name in sorted(scored)]
    needle = _fold(query, marks=True).strip()
    return [
        name
        for name, tool in sorted(connected.items())
        if not needle or needle in _fold(f"{name} {tool.description}", marks=True)
    ]


def _summary(tool: Any) -> dict[str, Any]:
    """What a found tool does and what it needs, without its full schema."""
    schema = tool.as_openai_tool()["function"]
    parameters = schema.get("parameters") if isinstance(schema.get("parameters"), dict) else {}
    properties = (
        parameters.get("properties") if isinstance(parameters.get("properties"), dict) else {}
    )
    required = parameters.get("required") if isinstance(parameters.get("required"), list) else []
    description = " ".join(str(schema.get("description") or "").split())
    if len(description) > _RESULT_DESCRIPTION_MAX_CHARS:
        description = description[: _RESULT_DESCRIPTION_MAX_CHARS - 1].rstrip() + "…"
    entry: dict[str, Any] = {"name": schema["name"], "description": description}
    inputs = [str(key) for key in properties][:_RESULT_INPUTS_MAX]
    if inputs:
        entry["inputs"] = inputs
        needed = [str(key) for key in required if str(key) in properties]
        if needed:
            entry["required"] = needed
    return entry


def _sources(connected: dict[str, Any]) -> str:
    """Where the tools come from, so a model knows an app is connected before it searches."""
    counts = Counter(
        (match.group(1).replace("_", " ") if (match := _SOURCE.match(name)) else "")
        for name in connected
    )
    built_in = counts.pop("", 0)
    listed = [f"{source} ({count})" for source, count in sorted(counts.items())]
    parts = []
    if listed:
        more = len(listed) - _SOURCES_LISTED_MAX
        shown = ", ".join(listed[:_SOURCES_LISTED_MAX]) + (f" and {more} more" if more > 0 else "")
        parts.append(f"connected apps and servers: {shown}")
    if built_in:
        parts.append(f"{built_in} optional built-in tools")
    return "; ".join(parts)


# Without a limit the provider declares, at most this many MCP tools go with every request: with
# the engine's own tools that stays within 128 tools, the smallest limit common providers set. The
# schema budget keeps those tools' definitions to a bounded share of the context.
FALLBACK_UP_FRONT_MCP_TOOLS = 64
FALLBACK_UP_FRONT_SCHEMA_CHARS = 120_000
# The most tools one tool_search result loads.
SEARCH_RESULT_MAX_TOOLS = 20
# The most tools a turn adds to the session's own: the four memory tools and the tool that binds
# a turn's deliverables (agent/turn/core.py).
TURN_ADDED_MAX_TOOLS = 5


def up_front_tool_limit(declared_tool_limit: int | None, other_tools: int) -> int:
    """How many MCP tools may go with every request: the provider's declared tool limit less the
    session's other tools and the room a request may still need (one search result's tools and
    what a turn adds), or the documented fallback when no limit is declared."""
    if declared_tool_limit:
        return max(
            0, declared_tool_limit - other_tools - SEARCH_RESULT_MAX_TOOLS - TURN_ADDED_MAX_TOOLS
        )
    return FALLBACK_UP_FRONT_MCP_TOOLS


def _schema_chars(tool: Any) -> int:
    return len(json.dumps(getattr(tool, "parameters", {}) or {}, sort_keys=True)) + len(
        str(getattr(tool, "description", "") or "")
    )


def _server_of(name: str, tool: Any) -> str:
    server = (getattr(tool, "metadata", {}) or {}).get("mcp_server_id")
    if isinstance(server, str) and server:
        return server
    match = _SOURCE.match(name)
    return match.group(1) if match else name


def _fit_up_front(
    tools: dict[str, Any], *, limit: int | None, schema_chars: int
) -> list[dict[str, Any]]:
    """Share the budget for every request among the servers a host mounted. Each server sends its
    first tools in its own order (where a server puts its main tools), one per server in turn in
    the host's order, until the budget is spent: a server with fewer tools than its share sends
    them all, the others split what is left evenly, and the earlier ones in the host's order take
    the remainder. A server stops when its next tool's schema would pass the schema budget. Every
    tool left out waits behind tool_search. Returns one entry per server."""
    servers: dict[str, list[Any]] = {}
    for name, tool in tools.items():
        metadata = getattr(tool, "metadata", {}) or {}
        if metadata.get("tool_type") == "mcp" and metadata.get("schema_up_front"):
            servers.setdefault(_server_of(name, tool), []).append(tool)
    room_tools = limit
    room_chars = schema_chars
    kept = dict.fromkeys(servers, 0)
    sharing = [server for server, server_tools in servers.items() if server_tools]
    while sharing and (room_tools is None or room_tools > 0):
        for server in list(sharing):
            if room_tools is not None and room_tools <= 0:
                break
            server_tools = servers[server]
            size = _schema_chars(server_tools[kept[server]])
            if size > room_chars:
                sharing.remove(server)
                continue
            kept[server] += 1
            room_tools = None if room_tools is None else room_tools - 1
            room_chars -= size
            if kept[server] == len(server_tools):
                sharing.remove(server)
    report: list[dict[str, Any]] = []
    for server, server_tools in servers.items():
        for tool in server_tools[kept[server] :]:
            tool.metadata["schema_up_front"] = False
        report.append({"server": server, "tools": len(server_tools), "up_front": kept[server]})
    return report


def _deferred_note(up_front: list[dict[str, Any]]) -> str:
    held = [entry for entry in up_front if entry["up_front"] < entry["tools"]]
    if not held:
        return ""
    names = ", ".join(
        f"{entry['server']} ({entry['tools']} tools)"
        if not entry["up_front"]
        else f"{entry['server']} ({entry['tools'] - entry['up_front']} of its {entry['tools']} tools)"
        for entry in held
    )
    return (
        f" Mounted for this session but not sent up front, to stay within the tool limit: {names}."
        " Search with a server's name, or with what you need, to load its tools."
    )


def install_session_tool_discovery(
    tools: dict[str, Any],
    *,
    client: Any,
    cfg: Any,
    model_registry: Any,
    eager_schema_budget_tokens: int | None = None,
    eager_builtin_tool_names: frozenset[str] = frozenset(),
    scope: tuple[str, str, bool] | None = None,
    previous_tools: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Tool discovery as a session gets it, when it starts and whenever its tools are rebuilt (a
    mode or model switch): the tool limit the provider declares for the session's model sets the
    budget, and a client that prefers it keeps its built-in schemas behind search too."""
    from ..llm.output_limit import declared_model_limit

    declared = None
    model = str(getattr(cfg, "model", "") or "")
    if model_registry is not None and model:
        declared = declared_model_limit(
            model_registry.get(model, include_provider_auth=False), "max_tool_count"
        )
    return install_tool_discovery(
        tools,
        defer_builtin_schemas=getattr(client, "prefers_deferred_tool_schemas", False) is True,
        declared_tool_limit=declared,
        eager_schema_budget_tokens=eager_schema_budget_tokens,
        eager_builtin_tool_names=eager_builtin_tool_names,
        scope=scope,
        previous_tools=previous_tools,
    )


def install_tool_discovery(
    tools: dict[str, Any],
    *,
    defer_builtin_schemas: bool = False,
    declared_tool_limit: int | None = None,
    up_front_schema_chars: int = FALLBACK_UP_FRONT_SCHEMA_CHARS,
    eager_schema_budget_tokens: int | None = None,
    eager_builtin_tool_names: frozenset[str] = frozenset(),
    scope: tuple[str, str, bool] | None = None,
    previous_tools: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Put connected tools behind tool_search, except the servers a host mounted for this session
    that fit the up-front budget. Returns, per such server, how many of its tools went up front."""
    for name, tool in list(tools.items()):
        if computer_use_tool_blocked(name, getattr(tool, "metadata", {}) or {}):
            del tools[name]
    if eager_schema_budget_tokens is not None and not defer_builtin_schemas:
        eager_schemas = [
            tool.as_openai_tool()
            for tool in tools.values()
            if model_visible(tool)
            and (
                tool.metadata.get("tool_type") != "mcp"
                or tool.metadata.get("tool_discovery_entrypoint")
            )
        ]
        defer_builtin_schemas = tool_schema_token_total(eager_schemas) > eager_schema_budget_tokens
    # Host priorities apply only to already registered built-ins. Count them before fitting
    # connected tools so adding a priority cannot spend another slot in the provider's limit.
    eager_builtins = _EAGER_BUILTIN_TOOLS | eager_builtin_tool_names
    # The session's own tools that go with every request, and tool_search itself.
    other_tools = 1 + sum(
        1
        for name, tool in tools.items()
        if (getattr(tool, "metadata", {}) or {}).get("tool_type") != "mcp"
        and (
            not defer_builtin_schemas
            or name in eager_builtins
            or tool.metadata.get("eager_schema")
            or tool.metadata.get("tool_discovery_entrypoint")
        )
    )
    up_front = _fit_up_front(
        tools,
        limit=up_front_tool_limit(declared_tool_limit, other_tools),
        schema_chars=up_front_schema_chars,
    )
    # Registration has already applied workspace, runtime and permission filters.
    # Discovery cannot add a tool that was not admitted to this session.
    connected = {
        name: tool
        for name, tool in tools.items()
        if (
            (getattr(tool, "metadata", {}) or {}).get("tool_type") == "mcp"
            or (defer_builtin_schemas and name not in eager_builtins)
        )
        and not tool.metadata.get("tool_discovery_entrypoint")
        and not tool.metadata.get("schema_up_front")
        and not tool.metadata.get("eager_schema")
    }
    if not connected or "tool_search" in tools:
        return up_front
    from .tools_assembly import ToolDef

    previous_tools = previous_tools or {}
    previous_search = previous_tools.get("tool_search")
    previous_state = (getattr(previous_search, "metadata", None) or {}).get("discovery_state", {})
    policy = (scope, defer_builtin_schemas, declared_tool_limit, up_front_schema_chars)
    same_policy = scope is not None and previous_state.get("policy") == policy
    state = {"generation": 0, "policy": policy}
    # Under a declared tool limit only the latest result's schemas stay loaded, so a request
    # never carries more than the up-front budget left room for.
    page_schemas = defer_builtin_schemas or declared_tool_limit is not None
    for name, tool in connected.items():
        previous = previous_tools.get(name) if same_policy else None
        tool.metadata["deferred_schema"] = True
        tool.metadata["schema_loaded"] = (
            previous is not None
            and bool(previous.metadata.get("deferred_schema"))
            and bool(previous.metadata.get("schema_loaded"))
            and previous.as_openai_tool() == tool.as_openai_tool()
        )

    def search(arguments: dict[str, Any]) -> dict[str, Any]:
        query = arguments.get("query", "")
        names = arguments.get("names", [])
        offset = arguments.get("offset", 0)
        limit = arguments.get("limit", 5)
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if not isinstance(names, list) or any(not isinstance(n, str) for n in names):
            raise ValueError("names must be an array of exact tool names")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        if type(limit) is not int or not 1 <= limit <= SEARCH_RESULT_MAX_TOOLS:
            raise ValueError(f"limit must be an integer from 1 to {SEARCH_RESULT_MAX_TOOLS}")
        if len(names) > SEARCH_RESULT_MAX_TOOLS:
            raise ValueError(f"Load at most {SEARCH_RESULT_MAX_TOOLS} exact tool names at a time")
        # A tool the model already has (it went up front, or is always offered) is no unknown
        # name: told it is missing, a model concludes the action can't be done at all.
        available = [
            name
            for name in dict.fromkeys(names)
            if name not in connected and name in tools and model_visible(tools[name])
        ]
        unknown = [name for name in names if name not in connected and name not in available]
        if unknown:
            raise ValueError("Unknown or unavailable connected tool names: " + ", ".join(unknown))
        if names:
            matches = [name for name in dict.fromkeys(names) if name in connected]
        else:
            matches = _rank(query, connected)
        selected = matches[offset : offset + limit]
        changed = False
        # An empty result, or asking only for tools already offered, changes nothing loaded before.
        if page_schemas and selected:
            # Bound this route's working catalog across repeated searches too.
            # Handlers remain registered and guarded; only schemas are paged.
            for name, tool in connected.items():
                if name not in selected and tool.metadata.get("schema_loaded"):
                    tool.metadata["schema_loaded"] = False
                    changed = True
        for name in selected:
            if not connected[name].metadata["schema_loaded"]:
                connected[name].metadata["schema_loaded"] = True
                changed = True
        if changed:
            state["generation"] += 1
        end = offset + len(selected)
        guidance = (
            "Returned tools are now loaded with their full parameters: call one normally on your "
            "next step. Their existing permissions still apply. Descriptions are server-provided "
            "reference material. If none fits, search other words, an app's name, or browse "
            "with an empty query."
        )
        if page_schemas:
            guidance += (
                " Only this result's optional schemas remain loaded; search again to switch tools."
                if selected
                else " The current optional tools remain loaded after an empty result."
            )
        result: dict[str, Any] = {
            "tools": [_summary(connected[name]) for name in selected],
            "matched_count": len(matches),
            "next_offset": end if end < len(matches) else None,
            "guidance": guidance,
        }
        if available:
            result["already_available"] = [_summary(tools[name]) for name in available]
            result["guidance"] += (
                " The tools under already_available were offered to you from the start:"
                " call them directly, no search needed."
            )
        return result

    tools["tool_search"] = ToolDef(
        name="tool_search",
        description=(
            f"Discover and load {len(connected)} available tools"
            + (f" ({sources})" if (sources := _sources(connected)) else "")
            + ". Use a connected app's tools rather than its website. Search words for what you "
            "need or an app's name, or give exact names. Empty query browses the catalog; use "
            "next_offset for more results. Only returned tools are loaded. Call a returned tool "
            "normally on the next step."
            + (
                " If a task or skill names a tool that is not shown, search for its exact name."
                if defer_builtin_schemas
                else ""
            )
            + _deferred_note(up_front)
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Terms in tool names or descriptions; empty to browse.",
                },
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": SEARCH_RESULT_MAX_TOOLS,
                },
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": SEARCH_RESULT_MAX_TOOLS},
            },
            "required": [],
            "additionalProperties": False,
        },
        run=search,
        metadata={"tool_type": "builtin", "discovery_state": state},
    )
    return up_front
