"""JSON-RPC errors an ACP request can end with."""

from __future__ import annotations

from typing import Any

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
# ACP's "resource not found": a session/load of a session this agent has no record of.
RESOURCE_NOT_FOUND = -32002
# The AI source a session's model names isn't connected, or doesn't offer that model. Not ACP's
# "authentication required" (-32000), which says the whole agent is signed out: every other
# session's source may be fine.
SOURCE_UNAVAILABLE = -32010


class AcpError(Exception):
    """A request the agent answers with a JSON-RPC error.

    ``message`` is shown to the person by most hosts, so it is plain words, never a stack trace.
    """

    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        # The error's machine-readable part, sent as JSON-RPC's ``data`` when there is one.
        self.data = data


def invalid_params(message: str) -> AcpError:
    return AcpError(INVALID_PARAMS, message)


def source_unavailable(
    reason: str, message: str, source: str | None, *, profile: str = "", kind: str | None = None
) -> AcpError:
    """A session that can't run on the AI source its model names.

    ``data`` says why for the host (``notConnected``, ``modelNotOffered``, ``modelDiscoveryIncomplete``),
    and the source's name (null when no source is connected at all). ``id`` and ``kind`` say which
    one it is and how it is connected again: ``plan`` and ``account`` by signing in, ``key`` by a key.
    """
    known = {"id": profile, "kind": kind} if profile and kind else {}
    return AcpError(
        SOURCE_UNAVAILABLE,
        message,
        {"alysis": {"aiSource": {"reason": reason, "name": source, **known}}},
    )


def session_not_found(session_id: str) -> AcpError:
    """A session/load of a session this agent never kept (or no longer has).

    ``data`` names the id asked for and nothing else: a host reads exactly that as "this session
    is gone" and starts a new one, and reads every other error as a failure to report.
    """
    return AcpError(
        RESOURCE_NOT_FOUND, f'Session "{session_id}" not found.', {"sessionId": session_id}
    )
