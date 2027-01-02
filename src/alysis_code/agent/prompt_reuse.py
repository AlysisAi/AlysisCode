"""Let a tool join a chat where it was found, so the next request still repeats this one.

A provider keeps a prompt for a while and reads it back at a fraction of the price, and faster, when
the next request starts the same. The tools are its start: one more in that list, and the whole
conversation behind it is new. So the history says where a tool joined, for the clients that can
tell their provider (``joins_tools_in_conversation``).
"""

from __future__ import annotations

from typing import Any

from ..llm.metadata import JOINED_TOOLS_KEY
from .tool_discovery import SEARCH_RESULT_MAX_TOOLS


def joins_tools(client: Any) -> bool:
    return getattr(client, "joins_tools_in_conversation", False) is True


def join_late_tools(session: Any, offered: list[str]) -> None:
    """Note where the tools joined that the chat's first request didn't have.

    A tool that is no longer offered loses its place: if it comes back, it joins anew at the end.
    More tools at once than a search can load are another set of tools (another mode or account), and
    a new list in front serves the rest of the chat better.
    """
    client = session.client
    messages = session.messages
    if not offered or not messages or not joins_tools(client):
        return
    route = getattr(getattr(client, "route_identity", None), "fingerprint", "")
    kept_route, front = getattr(session, "front_tools", None) or (None, frozenset())
    joined: set[str] = set()
    for message in messages:
        if names := message.get(JOINED_TOOLS_KEY):
            still = [name for name in names if name in offered]
            joined.update(still)
            if still:
                message[JOINED_TOOLS_KEY] = still
            else:
                message.pop(JOINED_TOOLS_KEY)
    late = [name for name in offered if name not in front and name not in joined]
    if kept_route != route or len(late) > SEARCH_RESULT_MAX_TOOLS:
        for message in messages:
            message.pop(JOINED_TOOLS_KEY, None)
        session.front_tools = (route, frozenset(offered))
    elif late:
        messages[-1][JOINED_TOOLS_KEY] = [*messages[-1].get(JOINED_TOOLS_KEY, ()), *late]
