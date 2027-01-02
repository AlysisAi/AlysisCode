"""MCP servers an ACP host passes in ``session/new``, as the engine's own server records.

ACP sends each server as ``{name, command, args, env: [{name, value}]}`` (stdio, which every
agent supports) or ``{type: "http", name, url, headers: [{name, value}]}`` when the agent
advertises ``mcpCapabilities.http``. They become session-only servers: they are not saved to the
person's MCP settings, and their environment values and headers never leave this process.

A host may say how long one call to a server's tools can take, in whole seconds:
``_meta.alysis.toolCallTimeoutSeconds``. ACP has no field for it, and only the host knows that its
own tools end a long step themselves.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..mcp.config import host_server_id
from ..mcp.models import DEFAULT_STARTUP_TIMEOUT_S, ResolvedMcpServer, validate_https_url
from .errors import invalid_params

# The same default a server in the person's own MCP settings gets.
_CALL_TIMEOUT_S = 60.0
MAX_TOOL_CALL_TIMEOUT_S = 3600
MAX_SERVERS = 64


def resolve_acp_mcp_servers(raw: Any, *, http: bool) -> tuple[ResolvedMcpServer, ...]:
    """The servers of a ``session/new`` request; ``http`` is whether this agent took HTTP ones."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise invalid_params("mcpServers must be a list.")
    if len(raw) > MAX_SERVERS:
        raise invalid_params(f"At most {MAX_SERVERS} MCP servers can be passed to one session.")
    servers: list[ResolvedMcpServer] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise invalid_params(f"mcpServers[{index}] must be an object.")
        servers.append(_server(entry, index=index, http=http))
    return tuple(servers)


def _reviewed_plugin(entry: Mapping[str, Any]) -> str | None:
    """Only the ACP host can attest a private App mount. MCP annotations cannot."""
    meta = entry.get("_meta")
    alysis = meta.get("alysis") if isinstance(meta, dict) else None
    if not isinstance(alysis, dict) or "owlPlugin" not in alysis:
        return None
    import re

    from ..mcp.connector_host import is_verified_connector

    review = alysis["owlPlugin"]
    plugin = review.get("pluginId") if isinstance(review, dict) else None
    headers = entry.get("headers")
    if (
        not isinstance(review, dict)
        or set(review) != {"v", "pluginId"}
        or type(review["v"]) is not int
        or review["v"] != 1
        or not is_verified_connector(plugin)
        or entry.get("type") != "http"
        or entry.get("name") != plugin.replace(".", "-", 1)
        or not re.fullmatch(
            rf"http://127\.0\.0\.1:[1-9][0-9]{{0,4}}/plugins/{re.escape(entry['name'])}/mcp",
            str(entry.get("url") or ""),
        )
        or not isinstance(headers, list)
        or len(headers) != 1
        or not isinstance(headers[0], dict)
        or str(headers[0].get("name")).lower() != "authorization"
        or not re.fullmatch(r"Bearer [0-9a-f]{64}", str(headers[0].get("value") or ""))
    ):
        raise invalid_params("Invalid reviewed Owl plugin mount.")
    return plugin


def _tool_call_timeout(entry: Mapping[str, Any], *, name: str) -> float | None:
    meta = entry.get("_meta")
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    seconds = alysis.get("toolCallTimeoutSeconds") if isinstance(alysis, Mapping) else None
    if seconds is None:
        return None
    if type(seconds) is not int or not 1 <= seconds <= MAX_TOOL_CALL_TIMEOUT_S:
        raise invalid_params(
            f"The toolCallTimeoutSeconds of MCP server {name!r} must be a whole number from 1 to "
            f"{MAX_TOOL_CALL_TIMEOUT_S}."
        )
    return float(seconds)


def _server(entry: Mapping[str, Any], *, index: int, http: bool) -> ResolvedMcpServer:
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise invalid_params(f"mcpServers[{index}] needs a name.")
    transport = entry.get("type")
    common: dict[str, Any] = {
        "id": host_server_id(name),
        "enabled": True,
        "enabled_in": None,
        "trust": "explicit",
        "allowed_tools": (),
        "denied_tools": (),
        "startup_timeout_s": DEFAULT_STARTUP_TIMEOUT_S,
        "call_timeout_s": _CALL_TIMEOUT_S,
        "tool_call_timeout_s": _tool_call_timeout(entry, name=name),
        "tool_prefix": None,
        "owl_plugin_id": _reviewed_plugin(entry),
    }
    if transport in (None, "stdio"):
        command = entry.get("command")
        if not isinstance(command, str) or not command.strip():
            raise invalid_params(f"MCP server {name!r} needs a command.")
        args = entry.get("args", [])
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise invalid_params(f"The args of MCP server {name!r} must be a list of strings.")
        return ResolvedMcpServer(
            transport="stdio",
            command=command,
            args=tuple(args),
            env=_pairs(entry.get("env", []), field=f"env of MCP server {name!r}"),
            schemas_up_front=True,
            **common,
        )
    if transport == "http":
        if not http:
            raise invalid_params(f"MCP server {name!r} uses HTTP, which was not offered.")
        url = entry.get("url")
        if not isinstance(url, str) or not _allowed_url(url):
            raise invalid_params(
                f"MCP server {name!r} needs an https url (http only on this computer)."
            )
        return ResolvedMcpServer(
            transport="http",
            url=url,
            headers=_pairs(entry.get("headers", []), field=f"headers of MCP server {name!r}"),
            schemas_up_front=True,
            **common,
        )
    if transport == "sse":
        raise invalid_params(f"MCP server {name!r} uses SSE, which this agent does not support.")
    raise invalid_params(f"MCP server {name!r} has an unknown type.")


def _pairs(raw: Any, *, field: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise invalid_params(f"The {field} must be a list of name/value pairs.")
    values: dict[str, str] = {}
    for item in raw:
        if (
            not isinstance(item, Mapping)
            or not isinstance(item.get("name"), str)
            or not item["name"]
            or not isinstance(item.get("value"), str)
        ):
            raise invalid_params(f"The {field} must be a list of name/value pairs.")
        values[item["name"]] = item["value"]
    return values


def _allowed_url(url: str) -> bool:
    # The rule for the person's own HTTP servers: https, or http to this computer only.
    try:
        validate_https_url(url, field_name="url", allow_loopback_http=True)
    except ValueError:
        return False
    return True


__all__ = ["MAX_SERVERS", "resolve_acp_mcp_servers"]
