"""The person's own request, for one turn: what it permits inside the owl's own computer.

A request the person makes in an owl's own chat is their permission for the work it needs inside
the owl's own computer: a sealed computer of the owl's own that holds only copies of the person's
files. Asking again there with a card, or having a reviewer check each step, adds a wait without
adding safety. Only the host knows who started a turn, so the host vouches for it per prompt (ACP
``session/prompt`` ``_meta.alysis.personRequest``) and names that computer's tools:

    {"ownComputer": {"computer": true, "agents": ["vm_exec"]}}

``true`` stands for the server's own word on each tool (``_meta.alysis.ownComputer: true`` in its
listing: the tool acts only inside that computer); a list names the tools themselves. A call the
grant covers runs without a review or a card, at every approval level. Anything else follows the
approval mode as before: input to websites (whose tools don't say they stay inside), tools of any
other server, and every turn the person didn't start (a routine, an activation, another owl),
which carries no grant. A tool that declares it asks every time still asks, and read-only mode and
deny rules still hold.

New Owls can also name its mounted built-in servers in ``owlHostActions``. The Engine admits
only the specific scoped operations below. The host still checks permissions before committing.

``receiptServers`` names servers the host itself runs for the request whose word that a step ran
to its end (``_meta.alysis.completed``, a command that exited 0) it vouches for. Any other
server's such mark is ignored: a connector can't make its own step count as seen through.

``askingServers`` names servers the host itself runs for the request that put their calls to the
person themselves, in a place no owl can answer: the desktop app's own window, with Allow, Always
allow and Don't allow, before each command on the person's computer or before an owl uses their
screen. The Engine doesn't ask again for their calls, so the person is asked once; read-only mode
and deny rules still hold.

The grant lives for one turn and its tool calls, never in process state: executor threads don't
inherit ContextVars, so each tool call is bound to it, as project folders are.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any

# Bounds on what a host may name: a handful of servers and tools is all a computer has.
MAX_SERVERS = 16
MAX_TOOLS_PER_SERVER = 64
MAX_NAME_CHARS = 128


class PersonRequestError(ValueError):
    """The host's ``personRequest`` value is not one this engine reads."""


@dataclass(frozen=True)
class OwnComputerGrant:
    """What the host allows on the authority of the person's own chat request."""

    # Servers whose tools count when they say they stay inside the owl's own computer.
    declared_servers: frozenset[str] = frozenset()
    # Tools the host names itself, as (server id, tool name).
    tools: frozenset[tuple[str, str]] = frozenset()
    owl_host_actions: frozenset[str] = frozenset()
    # Servers the host itself runs for this request whose word that a step ran to its end
    # (``_meta.alysis.completed``) it vouches for, as ``receiptServers`` names them.
    receipt_servers: frozenset[str] = frozenset()
    # Servers the host itself runs for this request that ask the person before each call
    # themselves, as ``askingServers`` names them: the Engine doesn't ask a second time.
    asking_servers: frozenset[str] = frozenset()

    def permits(self, server_id: str | None, tool_name: str, stays_inside: bool) -> bool:
        if not server_id:
            return False
        if (server_id, tool_name) in self.tools:
            return True
        return stays_inside and server_id in self.declared_servers

    def to_payload(self) -> dict[str, Any]:
        """A plain form for the prompt queue; ``from_payload`` reads it back."""
        return {
            "declared_servers": sorted(self.declared_servers),
            "tools": sorted([server, tool] for server, tool in self.tools),
            "owl_host_actions": sorted(self.owl_host_actions),
            "receipt_servers": sorted(self.receipt_servers),
            "asking_servers": sorted(self.asking_servers),
        }

    def vouches_completion(self, server_id: Any) -> bool:
        """Whether the host vouches for this server's word that a step ran to its end."""
        return isinstance(server_id, str) and server_id in self.receipt_servers

    def host_asks(self, server_id: Any) -> bool:
        """Whether the host puts every call of this server to the person itself."""
        return isinstance(server_id, str) and server_id in self.asking_servers

    @classmethod
    def from_payload(cls, raw: Any) -> OwnComputerGrant | None:
        if raw is None:
            return None
        if not isinstance(raw, Mapping):
            raise PersonRequestError("A queued own-computer grant must be an object.")
        servers, tools = raw.get("declared_servers"), raw.get("tools")
        host_actions = _owl_host_action_servers(raw.get("owl_host_actions", []))
        receipt_servers = raw.get("receipt_servers", [])
        asking_servers = raw.get("asking_servers", [])
        if not isinstance(servers, list) or not all(_name(server) for server in servers):
            raise PersonRequestError("A queued own-computer grant names its servers by id.")
        if not _server_names(receipt_servers):
            raise PersonRequestError("A queued own-computer grant names its receipt servers by id.")
        if not _server_names(asking_servers):
            raise PersonRequestError("A queued own-computer grant names its asking servers by id.")
        if not isinstance(tools, list) or not all(
            isinstance(pair, list) and len(pair) == 2 and all(_name(part) for part in pair)
            for pair in tools
        ):
            raise PersonRequestError("A queued own-computer grant names its tools as pairs.")
        if len(servers) > MAX_SERVERS or len(tools) > MAX_SERVERS * MAX_TOOLS_PER_SERVER:
            raise PersonRequestError("A queued own-computer grant names too much.")
        grant = cls(
            frozenset(servers),
            frozenset((pair[0], pair[1]) for pair in tools),
            host_actions,
            frozenset(receipt_servers),
            frozenset(asking_servers),
        )
        return grant if grant.names_anything() else None

    def names_anything(self) -> bool:
        return bool(
            self.declared_servers
            or self.tools
            or self.owl_host_actions
            or self.receipt_servers
            or self.asking_servers
        )


def _name(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= MAX_NAME_CHARS


def _server_names(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= MAX_SERVERS
        and all(_name(server) for server in value)
    )


def _owl_host_action_servers(raw: Any) -> frozenset[str]:
    if not isinstance(raw, list) or not all(server in ("agents", "data") for server in raw):
        raise PersonRequestError("An owl host action grant must list built-in servers.")
    return frozenset(raw)


def own_computer_grant(person_request: Any) -> OwnComputerGrant | None:
    """The grant in a host's ``personRequest`` value, or None when it names nothing.

    Server names are the host's, as in ``session/new``'s ``mcpServers``; they map to server ids
    the way those servers' names do. Anything malformed is refused, never half read.
    """
    from .mcp.config import host_server_id

    if person_request is None:
        return None
    if not isinstance(person_request, Mapping):
        raise PersonRequestError("personRequest must be an object.")
    raw = person_request.get("ownComputer")
    host_actions = _owl_host_action_servers(person_request.get("owlHostActions", []))
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise PersonRequestError("personRequest.ownComputer must map server names to tools.")
    if len(raw) > MAX_SERVERS:
        raise PersonRequestError("personRequest.ownComputer names too many servers.")
    declared: set[str] = set()
    tools: set[tuple[str, str]] = set()
    for name, value in raw.items():
        if not _name(name):
            raise PersonRequestError("personRequest.ownComputer has a server without a name.")
        server_id = host_server_id(name)
        if value is True:
            declared.add(server_id)
        elif isinstance(value, list):
            if len(value) > MAX_TOOLS_PER_SERVER or not all(_name(tool) for tool in value):
                raise PersonRequestError(
                    f"personRequest.ownComputer[{name!r}] must list tool names."
                )
            tools.update((server_id, tool) for tool in value)
        elif value is not False:
            raise PersonRequestError(
                f"personRequest.ownComputer[{name!r}] must be true or a list of tool names."
            )
    receipts = _host_servers(person_request, "receiptServers")
    asking = _host_servers(person_request, "askingServers")
    grant = OwnComputerGrant(
        frozenset(declared),
        frozenset(tools),
        host_actions,
        frozenset(host_server_id(name) for name in receipts),
        frozenset(host_server_id(name) for name in asking),
    )
    return grant if grant.names_anything() else None


def _host_servers(person_request: Mapping[str, Any], key: str) -> list[str]:
    names = person_request.get(key, [])
    if not isinstance(names, list) or not all(_name(name) for name in names):
        raise PersonRequestError(f"personRequest.{key} must list server names.")
    if len(names) > MAX_SERVERS:
        raise PersonRequestError(f"personRequest.{key} names too many servers.")
    return names


def tool_stays_in_own_computer(raw_tool: Any) -> bool:
    """Whether a listed tool says it acts only inside the owl's own computer
    (``_meta.alysis.ownComputer: true``). It counts only for a server a grant names."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    return isinstance(alysis, Mapping) and alysis.get("ownComputer") is True


_current: ContextVar[OwnComputerGrant | None] = ContextVar("own_computer_grant", default=None)


@contextmanager
def grant_scope(grant: OwnComputerGrant | None):
    token = _current.set(grant)
    try:
        yield
    finally:
        _current.reset(token)


def permitted_by_request(server_id: str | None, tool_name: str, stays_inside: bool) -> bool:
    """Whether the current turn's person request permits this tool call without asking."""
    grant = _current.get()
    return grant is not None and grant.permits(server_id, tool_name, stays_inside)


def asked_by_host(server_id: str | None) -> bool:
    """Whether the current turn's host puts every call of this server to the person itself."""
    grant = _current.get()
    return grant is not None and grant.host_asks(server_id)


def mounted_owl_server(server_id: str) -> bool:
    """The host explicitly vouched for this built-in server on this turn."""
    grant = _current.get()
    return grant is not None and server_id in grant.owl_host_actions


def ambiguous_owl_binding(server_id: str | None, tool_name: str, *, host: bool) -> bool:
    """A same-name connection must not inherit a built-in grant or displace its review."""
    if not server_id:
        return False
    base, separator, suffix = server_id.partition("-")
    if not (
        (base == "agents" and tool_name in {"memory_update", "trigger"})
        or (base == "data" and tool_name == "data_describe")
    ):
        return False
    if not mounted_owl_server(base):
        return False
    # with_host_servers adds a numeric suffix on an ID collision. The grant
    # and receipts still refer to the original, unsuffixed identity.
    return (not host and not separator) or (host and suffix.isdigit())


def host_schedule_tool(name: str, metadata: Any) -> bool:
    """Only the host's own trigger binding can review or attest to a schedule."""
    return (
        name == "mcp__agents__trigger"
        and isinstance(metadata, dict)
        and metadata.get("tool_type") == "mcp"
        and metadata.get("mcp_server_id") == "agents"
        and metadata.get("host_mcp_tool") == "trigger"
    )


def schedule_target_matches(arguments: Mapping[str, Any], result: Mapping[str, Any]) -> bool:
    """A preview and a receipt must each address the exact requested owl."""
    if "for_bot_id" not in arguments:
        return "forBotId" not in result
    target = arguments["for_bot_id"]
    if not isinstance(target, str) or not target.strip():
        return False
    return result.get("forBotId") == target.strip()


def owl_host_action_by_request(
    server_id: str | None, tool_name: str, arguments: Mapping[str, Any]
) -> bool:
    """Allow scoped built-in actions that the host independently validates and records."""
    return owl_host_action(_current.get(), server_id, tool_name, arguments) in {
        "read_data",
        "memory",
        "schedule",
    }


def owl_host_action(
    grant: OwnComputerGrant | None,
    server_id: str | None,
    tool_name: str,
    arguments: Mapping[str, Any],
) -> str | None:
    """Classify operations only on the built-in servers the host mounted for this request."""
    if grant is None or server_id not in grant.owl_host_actions:
        return None
    if server_id == "data" and tool_name == "data_describe":
        # Looking up saved data is safe. A supplied SELECT needs the normal policy.
        return "read_data" if set(arguments) <= {"id"} else None
    if server_id != "agents":
        return None
    if tool_name == "session_search" or (
        tool_name == "trigger_info" and arguments.get("include_address") is not True
    ):
        return "read"
    if tool_name == "memory_update" and arguments.get("action") in (
        "append",
        "prefer",
        "replace",
        "supersede",
    ):
        return "memory"
    if tool_name == "memory_update" and arguments.get("action") in ("forget", "remove"):
        # A receipt can verify a removal, but the normal approval rules still apply.
        return "memoryRemoval"
    if (
        tool_name == "trigger"
        and arguments.get("action") in ("create", "review")
        and arguments.get("when") == "schedule"
    ):
        # A targeted receipt can verify a write, never authorize one.
        return "targetSchedule" if "for_bot_id" in arguments else "schedule"
    return None


def turn_tools(session: Any, tools: dict[str, Any]) -> dict[str, Any]:
    """The turn's tools, each call bound to the session's grant for this turn (if any)."""
    grant = getattr(session, "own_computer_grant", None)
    if not isinstance(grant, OwnComputerGrant):
        return tools
    result = {}
    for name, tool in tools.items():

        def run(arguments, original=tool.run):
            with grant_scope(grant):
                return original(arguments)

        result[name] = replace(tool, run=run)
    return result


__all__ = [
    "OwnComputerGrant",
    "PersonRequestError",
    "grant_scope",
    "host_schedule_tool",
    "own_computer_grant",
    "owl_host_action",
    "mounted_owl_server",
    "owl_host_action_by_request",
    "permitted_by_request",
    "schedule_target_matches",
    "tool_stays_in_own_computer",
    "turn_tools",
]


def tool_only_browses(raw_tool: Any) -> bool:
    """Whether a listed tool of the owl's own computer says it only moves about or reads pages in
    its browser (``_meta.alysis.onlyBrowses: true``, with ``noWebsiteInput``): one that fails has
    changed nothing a website or the person receives, as a failed web read hasn't."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    return (
        isinstance(alysis, Mapping)
        and alysis.get("ownComputer") is True
        and alysis.get("noWebsiteInput") is True
        and alysis.get("onlyBrowses") is True
    )


def tool_shows_screen(raw_tool: Any) -> bool:
    """Whether a listed tool of the owl's own computer says it looks at what its screen or its
    browser's page shows now (``_meta.alysis.showsScreen: true``), not at its clipboard, files,
    programs or list of pages. Such a look shows what an earlier step there did."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    return (
        isinstance(alysis, Mapping)
        and alysis.get("ownComputer") is True
        and alysis.get("showsScreen") is True
    )


def tool_up_front_with(raw_tool: Any) -> tuple[str, ...]:
    """The tools of its own server a listed tool says go up front with it
    (``_meta.alysis.upFrontWith``): the step its result tells the model to take next. A few
    exact names; anything else is ignored."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    names = alysis.get("upFrontWith") if isinstance(alysis, Mapping) else None
    if not isinstance(names, list):
        return ()
    return tuple(
        dict.fromkeys(
            name
            for name in names[:4]
            if isinstance(name, str) and 0 < len(name) <= 64 and name.isprintable()
        )
    )


def tool_gives_no_website_input(raw_tool: Any) -> bool:
    """Whether a listed tool of the owl's own computer says it gives no input a website could
    receive (``_meta.alysis.noWebsiteInput: true``: its browser's reading and moving about, its
    programs and files). Such a step that shows a page only looked at it."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    return (
        isinstance(alysis, Mapping)
        and alysis.get("ownComputer") is True
        and alysis.get("noWebsiteInput") is True
    )
