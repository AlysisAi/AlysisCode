"""Session-local tool schema discovery; execution policies stay intact."""

from __future__ import annotations

import json
import math
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from typing import Any

from ..context.tool_schema_budgeter import tool_schema_token_total
from .owl_pictures import PICTURE_TOOL, fit_owl_pictures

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
        "find_apps",
        "offer_plugin_connection",
    }
)


def model_visible(tool: Any) -> bool:
    metadata = getattr(tool, "metadata", {}) or {}
    return not metadata.get("deferred_schema") or bool(metadata.get("schema_loaded"))


def offer_tool(tools: dict[str, Any], name: str) -> None:
    """Show the model a tool that a result tells it to use next, as if it had searched for it."""
    tool, search = tools.get(name), tools.get("tool_search")
    if tool is not None and search is not None and not model_visible(tool):
        search.run({"names": [name]})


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


def _rank(query: str, connected: dict[str, Any], *, owl: bool = False) -> list[str]:
    """Tools ordered by how well they match the query's words. A word found in few tools counts
    more than one found in most, so common words don't drown the useful ones. Names count double.
    An owl searches in whole phrases, so for it a word that most tools have counts for little.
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
        weight = {
            i: math.log((1 + len(connected)) / count if owl else 1 + len(connected) / count)
            for i, count in found.items()
        }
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


def _own_name(name: str) -> str:
    """A tool's own name, without the ``mcp__<server>__`` its server's tools share."""
    return name.rsplit("__", 1)[-1]


def _offered(tools: dict[str, Any], connected: dict[str, Any]) -> dict[str, Any]:
    """The tools the model has without a search: offered from the start, or always."""
    return {
        name: tool
        for name, tool in tools.items()
        if name not in connected and name != "tool_search" and model_visible(tool)
    }


class _TurnTools:
    """The tools a turn offers, kept by reference: copying the search's metadata (as its events
    do) shares them instead of copying every tool."""

    __slots__ = ("tools",)

    def __init__(self, tools: dict[str, Any]) -> None:
        self.tools = tools

    def __copy__(self) -> _TurnTools:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> _TurnTools:
        return self


def offer_turn_tools(
    search_tool: Any, turn_tools: dict[str, Any], *, joining: bool = False
) -> None:
    """Tell tool_search which tools this turn offers the model. A turn adds tools of its own (its
    chat messages, for one) and leaves some of the session's out: a search that names a tool the
    model already has says so, and one it doesn't have this turn is unavailable. ``joining``: a
    found tool joins the conversation where it was found (prompt_reuse.py)."""
    state = (getattr(search_tool, "metadata", None) or {}).get("discovery_state")
    if isinstance(state, dict):
        state["offered"] = _TurnTools(turn_tools)
        state["joining"] = joining


def _named_by(query: str, tools: dict[str, Any], *, owl: bool = False) -> list[str]:
    """Of these tools, the ones a word of the query names (its own name has that word, or that
    word with another ending), best match first."""
    terms = list(dict.fromkeys(_words(query)))
    named = {
        name for name in tools if any(_best(term, _words(_own_name(name))) >= 0.8 for term in terms)
    }
    return [name for name in _rank(query, tools, owl=owl) if name in named]


# How many tools the model already has a search names for their descriptions alone.
_FITTING_MAX = 3


def _fitting(query: str, tools: dict[str, Any], named: list[str]) -> list[str]:
    """Of an owl's tools, the few besides the named ones whose descriptions fit the query best. A word
    that most of them have ("a", "to") says nothing of any."""
    fields = {name: _words(f"{name} {tool.description}") for name, tool in tools.items()}
    having = [
        {name for name, words in fields.items() if _best(term, words)} for term in _words(query)
    ]
    ranked = [name for name in _rank(query, tools, owl=True) if name not in named]
    if any(having):
        telling = [names for names in having if len(names) <= max(_FITTING_MAX, len(tools) / 2)]
        ranked = [name for name in ranked if any(name in names for names in telling)]
    return ranked[:_FITTING_MAX]


_OWL_OVERVIEW_READS = frozenset({"list_bots", "trigger_info", "list_unread_notifications"})


def _owl_host_name(tools: dict[str, Any], short: str) -> str:
    """Only the current owl's unambiguous host action can satisfy the short name."""
    if short != "memory_update" and short not in _OWL_OVERVIEW_READS:
        return short
    name = f"mcp__agents__{short}"
    metadata = getattr(tools.get(name), "metadata", None) or {}
    if (
        metadata.get("tool_type") == "mcp"
        and metadata.get("mcp_server_id") == "agents"
        and metadata.get("host_mcp_tool") == short
        and (short == "memory_update" or metadata.get("owl_observed_read") is True)
        and not any(other != name and _own_name(other) == short for other in tools)
    ):
        return name
    return short


def _owl_command_tool(tools: dict[str, Any]) -> str | None:
    """The tool that runs commands on the owl's own computer, when it has one."""
    for name, tool in tools.items():
        metadata = getattr(tool, "metadata", None) or {}
        if (
            metadata.get("mcp_server_id") == "agents"
            and metadata.get("host_mcp_tool") == "vm_exec"
            and model_visible(tool)
        ):
            return name
    return None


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


# The smallest limit on a request's tools that common providers set.
FALLBACK_TOOL_LIMIT = 128
# Without a limit the provider declares, at most this many MCP tools go with every request: with
# the engine's own tools that stays within that limit. The schema budget keeps those tools'
# definitions to a bounded share of the context.
FALLBACK_UP_FRONT_MCP_TOOLS = 64
FALLBACK_UP_FRONT_SCHEMA_CHARS = 120_000
# The general assistant receives a broad catalog before it knows the person's
# task. Reserve the full schemas of common operations, including team actions.
# Other registered operations are discoverable by name on the first request. The room
# includes the commands on an owl's own computer: with only the screen in view, an owl clicks
# through windows for what one command says.
_OWL_UP_FRONT_MCP_TOOLS = 21
_OWL_AGENT_PRIORITY = (
    "vm_exec",
    "list_bots",
    "create_bot",
    "coordinate_bots",
    "memory_update",
    "session_search",
    "tool_result_read",
    "trigger_info",
    "trigger",
    "assignment_status",
    "attach_file",
    "request_sign_in",
    "generate_image",
    "edit_image",
    "generate_video",
)
# The most tools one tool_search result loads.
SEARCH_RESULT_MAX_TOOLS = 20
# The session's own tool schemas may take this share of its model's window with every request
# before its optional built-ins wait behind search; a smaller budget the session sets is raised to
# it. A quarter of a 128,000-token window is 32,000: the desktop's own tools fit it on every
# platform, also counted by the high estimate made where the token vocabulary isn't downloaded.
TOOL_SCHEMAS_WINDOW_SHARE = 4
# What the tools of earlier searches may take of every request, beside a new result's own, when the
# session sets no budget for its schemas.
LOADED_SCHEMA_TOKENS = 2_000
# The most found tools a session keeps where each joined the conversation. There an unused one costs
# little, while taking one out makes the provider read everything after it again.
JOINED_TOOLS_MAX = 40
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


def _schema_tokens(tools: dict[str, Any], names: list[str]) -> int:
    return tool_schema_token_total([tools[name].as_openai_tool() for name in names])


def _server_of(name: str, tool: Any) -> str:
    server = (getattr(tool, "metadata", {}) or {}).get("mcp_server_id")
    if isinstance(server, str) and server:
        return server
    match = _SOURCE.match(name)
    return match.group(1) if match else name


def _with_companions(server_tools: list[Any], start: int) -> list[Any]:
    """The server's next tool and the later ones of its own it names to go up front with it."""
    tool = server_tools[start]
    wanted = (getattr(tool, "metadata", {}) or {}).get("up_front_with") or ()
    later = {
        (getattr(other, "metadata", {}) or {}).get("host_mcp_tool"): other
        for other in server_tools[start + 1 :]
    }
    return [tool, *(later[name] for name in dict.fromkeys(wanted) if name in later)]


def _fit_up_front(
    tools: dict[str, Any], *, limit: int | None, schema_chars: int, compact_owl_catalog: bool
) -> list[dict[str, Any]]:
    """Share the budget for every request among the servers a host mounted. Each server sends its
    first tools in its own order (where a server puts its main tools), one per server in turn in
    the host's order, until the budget is spent: a server with fewer tools than its share sends
    them all, the others split what is left evenly, and the earlier ones in the host's order take
    the remainder. A server stops when its next tool's schema would pass the schema budget. A
    tool goes with the tools of its server it names (``up_front_with``: the step its result tells
    the model to take next), taken in the same turn, or left out with them when the budget has
    no room for them all. Every tool left out waits behind tool_search. Returns one entry per
    server."""
    servers: dict[str, list[Any]] = {}
    for name, tool in tools.items():
        metadata = getattr(tool, "metadata", {}) or {}
        if metadata.get("tool_type") == "mcp" and metadata.get("schema_up_front"):
            servers.setdefault(_server_of(name, tool), []).append(tool)
    if compact_owl_catalog and "agents" in servers:
        # Only reorder this session's host mount. Do not promote configured
        # servers, change the dispatch order or bypass the provider's limit.
        rank = {name: index for index, name in enumerate(_OWL_AGENT_PRIORITY)}
        servers["agents"].sort(key=lambda t: rank.get(t.metadata.get("host_mcp_tool"), len(rank)))
    room_tools = limit
    room_chars = schema_chars
    kept = dict.fromkeys(servers, 0)
    sharing = [server for server, server_tools in servers.items() if server_tools]
    while sharing and (room_tools is None or room_tools > 0):
        for server in list(sharing):
            if room_tools is not None and room_tools <= 0:
                break
            server_tools = servers[server]
            group = _with_companions(server_tools, kept[server])
            sizes = [_schema_chars(tool) for tool in group]
            if room_tools is not None and len(group) > room_tools or sum(sizes) > room_chars:
                # No room for the tool with its companions: it waits behind tool_search with
                # them, as do the server's later tools, and the room goes to other servers.
                sharing.remove(server)
                continue
            # Its companions move up to follow it.
            rest = [tool for tool in server_tools[kept[server] :] if tool not in group]
            server_tools[kept[server] :] = [*group, *rest]
            kept[server] += len(group)
            room_tools = None if room_tools is None else room_tools - len(group)
            room_chars -= sum(sizes)
            if kept[server] == len(server_tools):
                sharing.remove(server)
    report: list[dict[str, Any]] = []
    for server, server_tools in servers.items():
        for tool in server_tools[kept[server] :]:
            tool.metadata["schema_up_front"] = False
        report.append({"server": server, "tools": len(server_tools), "up_front": kept[server]})
    return report


# What people ask a chat for by name: the web, a picture, a website in the browser, a look at a
# file. Behind search nothing says these can be done, and a model that doesn't search draws with
# code or says it can't, so they go with every request also where the rest wait behind search.
# The browser is both the one beside the chat, where the desktop has it (no approval, the one its
# tools ask to be preferred), and the session's own.
_MAIN_ABILITY_TOOLS = frozenset(
    {
        PICTURE_TOOL,
        "web_search",
        "web_fetch",
        "asset_view",
        "embedded_browser_open",
        "embedded_browser_read",
        "embedded_browser_snapshot",
        "embedded_browser_click",
        "embedded_browser_type",
        "browser_start",
        "browser_navigate",
        "browser_snapshot",
        "browser_screenshot",
        "browser_click",
        "browser_type",
        "browser_close",
    }
)


def _main_abilities(tools: dict[str, Any]) -> set[str]:
    """The main abilities this session has as its own tools (a host's tool of the same name is not
    one: an owl's pictures follow fit_owl_pictures)."""
    return {
        name
        for name in _MAIN_ABILITY_TOOLS
        if name in tools and (tools[name].metadata or {}).get("tool_type") == "builtin"
    }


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


def _owl_catalog_names(connected: dict[str, Any]) -> list[str]:
    """The optional tools an owl sees by name, without their descriptions and schemas."""
    from .owl_team import TEAM_ACTIONS

    team_tools = {name.removeprefix("mcp__agents__") for name in TEAM_ACTIONS}
    names = []
    remaining = 2400
    for name, tool in connected.items():
        # Team availability is narrower per turn, and conveyed separately by
        # team_guidance. Configured servers are advertised by source as usual.
        metadata = tool.metadata
        if metadata.get("tool_type") == "mcp":
            if not metadata.get("host_mcp_tool") or metadata["host_mcp_tool"] in team_tools:
                continue
        elif metadata.get("tool_type") != "builtin":
            continue
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", name):
            continue
        remaining -= len(name) + 2
        if remaining < 0:
            break
        names.append(name)
    return names


def install_session_tool_discovery(
    tools: dict[str, Any],
    *,
    client: Any,
    cfg: Any,
    model_registry: Any,
    eager_schema_budget_tokens: int | None = None,
    eager_builtin_tool_names: frozenset[str] = frozenset(),
    compact_owl_catalog: bool = False,
    scope: tuple[str, str, bool] | None = None,
    previous_tools: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Tool discovery as a session gets it, when it starts and whenever its tools are rebuilt (a
    mode or model switch): the tool limit the provider declares for the session's model sets the
    budget, and a client that prefers it keeps its built-in schemas behind search too."""
    from ..llm.output_limit import declared_model_limit

    declared = None
    window = None
    model = str(getattr(cfg, "model", "") or "")
    if model_registry is not None and model:
        meta = model_registry.get(model, include_provider_auth=False)
        declared = declared_model_limit(meta, "max_tool_count")
        window = getattr(meta, "context_window_tokens", None)
    budget = eager_schema_budget_tokens
    if budget is not None and isinstance(window, int) and not isinstance(window, bool):
        # The budget grows with the model's window: a fixed one hid every optional built-in,
        # pictures, web search and the browser among them, from every model as soon as their
        # schemas grew a little past it, and a model that doesn't search never used them.
        budget = max(budget, window // TOOL_SCHEMAS_WINDOW_SHARE)
    return install_tool_discovery(
        tools,
        defer_builtin_schemas=getattr(client, "prefers_deferred_tool_schemas", False) is True,
        declared_tool_limit=declared,
        eager_schema_budget_tokens=budget,
        # Found tools keep the session's own budget: the window's share is for its own tools.
        loaded_schema_budget_tokens=eager_schema_budget_tokens,
        eager_builtin_tool_names=eager_builtin_tool_names,
        compact_owl_catalog=compact_owl_catalog,
        scope=scope,
        previous_tools=previous_tools,
    )


def search_arguments(arguments: dict[str, Any]) -> tuple[str, list[str], int, int]:
    """Validate a discovery request without loading any schemas."""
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
    return query, names, offset, limit


def install_tool_discovery(
    tools: dict[str, Any],
    *,
    defer_builtin_schemas: bool = False,
    declared_tool_limit: int | None = None,
    up_front_schema_chars: int = FALLBACK_UP_FRONT_SCHEMA_CHARS,
    eager_schema_budget_tokens: int | None = None,
    loaded_schema_budget_tokens: int | None = None,
    eager_builtin_tool_names: frozenset[str] = frozenset(),
    compact_owl_catalog: bool = False,
    scope: tuple[str, str, bool] | None = None,
    previous_tools: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Put connected tools behind tool_search, except the servers a host mounted for this session
    that fit the up-front budget. Returns, per such server, how many of its tools went up front."""
    if compact_owl_catalog:
        defer_builtin_schemas = True
        eager_builtin_tool_names |= {
            "web_search",
            "web_fetch",
            "asset_view",
            "session_artifact_read",
            *fit_owl_pictures(tools),
        }
    elif eager_schema_budget_tokens is not None and not defer_builtin_schemas:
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
    if defer_builtin_schemas and not compact_owl_catalog:
        eager_builtin_tool_names |= _main_abilities(tools)
    # Host priorities apply only to already registered built-ins. Count them before fitting
    # connected tools so adding a priority cannot spend another slot in the provider's limit.
    eager_builtins = _EAGER_BUILTIN_TOOLS | eager_builtin_tool_names
    if compact_owl_catalog:
        # A project's own checks: tool_search has it for the rare owl that works on code.
        eager_builtins -= {"verify_run"}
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
    limit = up_front_tool_limit(declared_tool_limit, other_tools)
    up_front = _fit_up_front(
        tools,
        limit=min(limit, _OWL_UP_FRONT_MCP_TOOLS) if compact_owl_catalog else limit,
        schema_chars=up_front_schema_chars,
        compact_owl_catalog=compact_owl_catalog,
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
    policy = (
        scope,
        defer_builtin_schemas,
        declared_tool_limit,
        up_front_schema_chars,
        compact_owl_catalog,
    )
    same_policy = scope is not None and previous_state.get("policy") == policy
    # "recent" names the loaded tools, the latest first.
    state: dict[str, Any] = {"generation": 0, "policy": policy, "recent": []}
    # Under a declared tool limit no more schemas stay loaded than one search result can hold, so
    # a request never carries more than the up-front budget left room for.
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
    still_loaded = [name for name, tool in connected.items() if tool.metadata["schema_loaded"]]
    earlier = [name for name in previous_state.get("recent", ()) if name in still_loaded]
    state["recent"] = [*earlier, *(name for name in still_loaded if name not in earlier)]

    def search(arguments: dict[str, Any]) -> dict[str, Any]:
        query, names, offset, limit = search_arguments(arguments)
        if compact_owl_catalog:
            names = [_owl_host_name(tools, name) for name in names]
        # What the model has now: this turn's tools (offer_turn_tools), else the session's.
        offered = state.get("offered")
        current = offered.tools if isinstance(offered, _TurnTools) else tools
        # A tool the model already has (it went up front, is always offered, or this turn added
        # it) is no unknown name: told it is missing, a model concludes the action can't be done
        # at all.
        available = [
            name
            for name in dict.fromkeys(names)
            if name not in connected and name in current and model_visible(current[name])
        ]
        unknown = [name for name in names if name not in connected and name not in available]
        if unknown:
            # A model that asks for a name there is none of means a tool that does exist: told
            # only that the name is unknown, it guesses the next one.
            usable = {**_offered(current, connected), **connected}
            near = _named_by(" ".join(unknown), usable, owl=compact_owl_catalog)[:limit]
            raise ValueError(
                "Unknown or unavailable connected tool names: "
                + ", ".join(unknown)
                + (f". Tools with similar names: {', '.join(near)}" if near else "")
            )
        if names:
            matches = [name for name in dict.fromkeys(names) if name in connected]
        else:
            offered_now = _offered(current, connected)
            # A query that says the exact name of a tool it has asks for that one alone.
            exact = any(
                (_owl_host_name(tools, word) if compact_owl_catalog else word) in offered_now
                for word in query.split()
            )
            matches = [] if exact else _rank(query, connected, owl=compact_owl_catalog)
            # The tools it already has whose own names the query's words name, as for exact
            # names above: told only of others, a model concludes what it asked for can't be done.
            available = _named_by(query, offered_now, owl=compact_owl_catalog)[:limit]
            if compact_owl_catalog and query.strip() and not exact:
                # An owl also hears of the few whose descriptions fit best.
                available += _fitting(query, offered_now, available)
        selected = matches[offset : offset + limit]
        changed = False
        unloaded: list[str] = []
        paging = page_schemas
        if paging and state.get("joining"):
            others = 1 + len(_offered(current, connected))
            most = min(JOINED_TOOLS_MAX, (declared_tool_limit or FALLBACK_TOOL_LIMIT) - others)
            paging = len({*selected, *state["recent"]}) > most
        # An empty result, or asking only for tools already offered, changes nothing loaded before.
        if paging and selected:
            # Tools found earlier stay: a model that looks up one more is still working with
            # them, and one that lost the tool it needs calls a wrong one instead. The oldest
            # make room, so repeated searches stay within this route's limit. Handlers remain
            # registered and guarded; only schemas are paged.
            kept = list(selected)
            room = loaded_room - _schema_tokens(connected, selected)
            for name in state["recent"]:
                if name in kept:
                    continue
                size = _schema_tokens(connected, [name])
                if len(kept) >= SEARCH_RESULT_MAX_TOOLS or size > room:
                    break
                room -= size
                kept.append(name)
            unloaded = [name for name in state["recent"] if name not in kept]
            for name in unloaded:
                connected[name].metadata["schema_loaded"] = False
                changed = True
            state["recent"] = kept
        elif selected:
            state["recent"] = list(dict.fromkeys([*selected, *state["recent"]]))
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
                " Tools found earlier remain loaded too."
                if not unloaded
                else " To make room, these are no longer loaded: "
                + ", ".join(unloaded)
                + ". Search for one by its exact name to use it again."
            )
        result: dict[str, Any] = {
            "tools": [_summary(connected[name]) for name in selected],
            "matched_count": len(matches),
            "next_offset": end if end < len(matches) else None,
            "guidance": guidance,
        }
        if available:
            result["already_available"] = [_summary(current[name]) for name in available]
            # Told first of results there are none of, a model searched for the same tools again.
            result["guidance"] = (guidance + " " if selected else "") + (
                "You already have the tools under already_available: call them directly on your "
                "next step. Another search for them changes nothing."
            )
        # An owl looks for its files in many words and languages, few of which are in any tool's
        # description, and then says that it can't open them.
        command = _owl_command_tool(current) if compact_owl_catalog else None
        if command and command not in available:
            result["guidance"] += (
                f" You also have {command}: it runs commands on your own computer, so it lists,"
                " opens and changes the files you keep there."
            )
        return result

    # As the only names to choose from, a model asks less often for tools it already has than with
    # the same names in the description.
    offered = _owl_catalog_names(connected) if compact_owl_catalog else []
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
            + (" names takes the ones not loaded yet; find others with query." if offered else "")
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
                    "items": {"type": "string", **({"enum": offered} if offered else {})},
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
    # What the session's schema budget leaves beside the tools that go with every request.
    always = [name for name, tool in tools.items() if name not in connected and model_visible(tool)]
    loaded_room = (
        LOADED_SCHEMA_TOKENS
        if eager_schema_budget_tokens is None
        else eager_schema_budget_tokens - _schema_tokens(tools, always)
    )
    if loaded_schema_budget_tokens is not None:
        # Tools found by search never take more than the budget set for them, however much room
        # a large window leaves beside the session's own.
        loaded_room = min(loaded_room, loaded_schema_budget_tokens)
    # A reopened chat's tools have to fit the same room; None is no limit.
    state["room"] = loaded_room if page_schemas else None
    return up_front


# Written when a chat is reopened: the found tools it goes on with, the latest first. A chat that
# is reopened again from that log keeps them, also when the search itself is in an older log.
TOOLS_RESTORED_EVENT = "found_tools_restored"


def _found_tools(events: Iterable[Any]) -> list[str]:
    """The tools a chat's log shows it had found or used, the latest first."""
    found: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        kind, payload = event.get("type"), event.get("payload")
        if kind == "conversation_cleared":
            found = []
        if not isinstance(payload, dict):
            continue
        names: list[Any] = []
        if kind == TOOLS_RESTORED_EVENT:
            found = []
            names = payload.get("names") if isinstance(payload.get("names"), list) else []
        elif kind == "tool_call":
            names = [payload.get("name")]
        elif kind == "tool_result" and payload.get("name") == "tool_search":
            result = payload.get("result")
            listed = result.get("tools") if isinstance(result, dict) else None
            names = [entry.get("name") for entry in listed or () if isinstance(entry, dict)]
        names = [name for name in dict.fromkeys(names) if isinstance(name, str)]
        found = [*names, *(name for name in found if name not in names)]
    return found


def restore_found_tools(session: Any, events: Iterable[Any]) -> list[str]:
    """Load the tools a reopened chat had found with tool_search.

    What is loaded lives in the engine process, while the conversation comes back from its log. A
    new process that offered only the first tools would leave the model without ones its own
    conversation shows it using, and it makes do with a wrong one. Only tools this session
    registered behind tool_search are loaded, the latest first, within the room a search has."""
    tools = getattr(session, "tools", None)
    if not isinstance(tools, dict):
        return []
    state = (getattr(tools.get("tool_search"), "metadata", None) or {}).get("discovery_state")
    if not isinstance(state, dict):
        return []
    deferred = {name: tool for name, tool in tools.items() if tool.metadata.get("deferred_schema")}
    found = [name for name in _found_tools(events) if name in deferred]
    room = state.get("room")
    kept = [name for name in state["recent"] if name in deferred]
    if room is not None:
        room -= _schema_tokens(deferred, kept)
    restored: list[str] = []
    for name in found:
        if name in kept:
            continue
        if room is not None:
            size = _schema_tokens(deferred, [name])
            if len(kept) + len(restored) >= SEARCH_RESULT_MAX_TOOLS or size > room:
                break
            room -= size
        restored.append(name)
    if not restored:
        return []
    for name in restored:
        deferred[name].metadata["schema_loaded"] = True
    state["recent"] = [*kept, *restored]
    state["generation"] += 1
    from .llm_calls import _registered_tool_schema_list

    session.tool_list = _registered_tool_schema_list(tools, getattr(session, "tool_list", None))
    store = getattr(session, "store", None)
    if store is not None:
        store.append(TOOLS_RESTORED_EVENT, {"names": state["recent"]})
    return restored
