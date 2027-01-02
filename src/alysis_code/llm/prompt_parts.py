"""Tools that join a Responses prompt inside the conversation.

OpenAI reads a kept prompt back at a fraction of the price when the next one starts the same, and
the tool list is the start. A history message can say which tools joined after it (metadata.py).
Here they become an ``additional_tools`` item at that place, and the list stays as it was.

https://developers.openai.com/api/docs/guides/tools-tool-search
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .metadata import JOINED_TOOLS_KEY

# For each message of a history, the tools that joined after it. Empty when none did.
JoinedTools = tuple[tuple[str, ...], ...]


def joined_tools(messages: list[dict[str, Any]]) -> JoinedTools:
    joined = tuple(
        tuple(message.get(JOINED_TOOLS_KEY) or ())
        for message in messages
        if isinstance(message, dict)
    )
    return joined if any(joined) else ()


def prompt_with_joined_tools(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    joined: JoinedTools,
    *,
    input_items: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    forced_tool: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The request's input, and the tools that stay in the list before it.

    A tool the request forces stays in that list, the only one a tool choice is documented for.
    """
    names = {name for after in joined for name in after} - {forced_tool}
    joining = {
        tool["name"]: tool
        for tool in tools
        if tool.get("type") == "function" and tool.get("name") in names
    }
    if not joining:
        return input_items(messages), tools
    items: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []

    def join() -> None:
        if waiting:
            items.append({"type": "additional_tools", "role": "developer", "tools": list(waiting)})
            waiting.clear()

    for message, after in zip(messages, joined, strict=True):
        added = input_items([message])
        # The results of one step stay together.
        if added and added[0].get("type") != "function_call_output":
            join()
        items.extend(added)
        waiting.extend(joining[name] for name in after if name in joining)
    join()
    return items, [tool for tool in tools if tool.get("name") not in joining]
