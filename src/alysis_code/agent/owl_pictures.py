"""An owl's own way to make a picture: the Engine's image tool, fitted to a chat.

An owl's picture goes to its person, who sees it in the chat as soon as it is made
(acp/owl_files.OwlFileTools.show_pictures), so the owl's tool also takes the line under it. A host
can mount picture tools of its own, which draw with the person's own image key. Without such a key
they would only be refused, so they are left out where the session has this one; with one, the
person chose who draws, and this one waits behind tool_search.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ..bots.reply_style import REPLY_LANGUAGE

PICTURE_TOOL = "image_generate"
#: What the picture shows, in the reply's language: the line under it in the chat.
PICTURE_SUMMARY = "summary"

_DESCRIPTION = (
    "Make a new picture (a logo, an illustration, a photo-like image, a diagram) from a written "
    "brief, or change one: give a picture you made or the person sent as source_path. The person sees it in the chat as soon as it is made, with your summary under it, so "
    "don't attach, link or save it again; just answer. It is also written as a new .png, .jpg, "
    ".jpeg or .webp file at output_path in your workspace; existing files are never overwritten. "
    "Each picture counts against the person's usage. If it fails, tell the person what its result "
    "says went wrong, in plain words, and what they can do."
)


def _fitted(tool: Any) -> Any:
    properties = tool.parameters.get("properties", {})
    if PICTURE_SUMMARY in properties:
        return tool
    parameters = {
        **tool.parameters,
        "properties": {
            **properties,
            PICTURE_SUMMARY: {
                "type": "string",
                "minLength": 1,
                "maxLength": 300,
                "description": (
                    f"One plain line saying what the picture shows, {REPLY_LANGUAGE}. "
                    "It stands under the picture in the chat."
                ),
            },
        },
        "required": [*tool.parameters.get("required", []), PICTURE_SUMMARY],
    }
    metadata = {**tool.metadata, "model_description": _DESCRIPTION}
    return replace(tool, description=_DESCRIPTION, parameters=parameters, metadata=metadata)


def fit_owl_pictures(tools: dict[str, Any]) -> frozenset[str]:
    """Fit the session's own image tool to an owl's chat, and leave out what stands in for it.

    Returns the tool to send with every request: the session's own, unless the host's goes first."""
    own = tools.get(PICTURE_TOOL)
    if own is None or own.metadata.get("tool_type") != "builtin":
        return frozenset()
    tools[PICTURE_TOOL] = _fitted(own)
    # Only a server the host mounted for this session speaks for the host.
    hosts = {name: tool for name, tool in tools.items() if tool.metadata.get("host_mcp_tool")}
    for name, tool in hosts.items():
        if tool.metadata.get("stands_in_for") == PICTURE_TOOL:
            del tools[name]
    if any(tool.metadata.get("goes_before") == PICTURE_TOOL for tool in hosts.values()):
        return frozenset()
    return frozenset({PICTURE_TOOL})


__all__ = ["PICTURE_SUMMARY", "PICTURE_TOOL", "fit_owl_pictures"]
