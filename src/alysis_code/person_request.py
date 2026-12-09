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
    """What a person's own request permits inside the owl's own computer, by server id."""

    # Servers whose tools count when they say they stay inside the owl's own computer.
    declared_servers: frozenset[str] = frozenset()
    # Tools the host names itself, as (server id, tool name).
    tools: frozenset[tuple[str, str]] = frozenset()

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
        }

    @classmethod
    def from_payload(cls, raw: Any) -> OwnComputerGrant | None:
        if raw is None:
            return None
        if not isinstance(raw, Mapping):
            raise PersonRequestError("A queued own-computer grant must be an object.")
        servers, tools = raw.get("declared_servers"), raw.get("tools")
        if not isinstance(servers, list) or not all(_name(server) for server in servers):
            raise PersonRequestError("A queued own-computer grant names its servers by id.")
        if not isinstance(tools, list) or not all(
            isinstance(pair, list) and len(pair) == 2 and all(_name(part) for part in pair)
            for pair in tools
        ):
            raise PersonRequestError("A queued own-computer grant names its tools as pairs.")
        if len(servers) > MAX_SERVERS or len(tools) > MAX_SERVERS * MAX_TOOLS_PER_SERVER:
            raise PersonRequestError("A queued own-computer grant names too much.")
        grant = cls(frozenset(servers), frozenset((pair[0], pair[1]) for pair in tools))
        return grant if grant.declared_servers or grant.tools else None


def _name(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= MAX_NAME_CHARS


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
    if raw is None:
        return None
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
    grant = OwnComputerGrant(frozenset(declared), frozenset(tools))
    return grant if grant.declared_servers or grant.tools else None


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
    "own_computer_grant",
    "permitted_by_request",
    "tool_stays_in_own_computer",
    "turn_tools",
]
