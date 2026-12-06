"""JSON-RPC errors an ACP request can end with."""

from __future__ import annotations

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class AcpError(Exception):
    """A request the agent answers with a JSON-RPC error.

    ``message`` is shown to the person by most hosts, so it is plain words, never a stack trace.
    """

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def invalid_params(message: str) -> AcpError:
    return AcpError(INVALID_PARAMS, message)
