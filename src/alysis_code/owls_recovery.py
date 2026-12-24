"""Bounded recovery for Alysis Owls. Only known reads may repeat automatically."""

from __future__ import annotations

import random
import time
from collections.abc import Mapping

import httpx

from .cancellation import CooperativeCancellationError
from .failure_category import declared_status_code
from .llm.http_cancellation import raise_if_cancelled
from .llm.rate_limit_metadata import HARD_QUOTA_CODES, bounded_seconds, retry_timing
from .provider_auth.base import ProviderAuthError

READS = frozenset(
    {
        "fs_read",
        "fs_list",
        "fs_search",
        "read_file",
        "list_files",
        "search_history",
        "read_message",
        "read_working_note",
        "read_memory",
        "read_tool_result",
        "web_fetch",
        "web_search",
        "search_web",
        "fetch_web_page",
        "read_owl_csv",
        "read_owl_file",
    }
)
_TRANSIENT = {408, 429, 500, 502, 503, 504}
_REJECTED = HARD_QUOTA_CODES | {
    "invalid_api_key",
    "invalid_token",
    "authentication_error",
    "token_expired",
    "permission_denied",
    "plan_inactive",
    "plan_limit_reached",
    "plan_credits_exhausted",
    "request_too_large",
    "hosted_request_too_large",
    "context_length_exceeded",
}


def _chain(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _status(item):
    status = getattr(item, "provider_status_code", None)
    return status if type(status) is int and 100 <= status < 600 else declared_status_code(item)


def transient_transport(exc):
    return any(
        isinstance(item, (TimeoutError, ConnectionError, httpx.TransportError))
        or _status(item) in _TRANSIENT
        for item in _chain(exc)
    )


def permanent_rejection(exc):
    for item in _chain(exc):
        status = _status(item)
        codes = (
            getattr(item, "provider_response_code", None),
            getattr(item, "provider_error_code", None),
        )
        if (
            isinstance(status, int)
            and 400 <= status < 500
            and status not in _TRANSIENT
            or any(isinstance(code, str) and code in _REJECTED for code in codes)
            or isinstance(item, (CooperativeCancellationError, ProviderAuthError))
        ):
            return True
    return False


def throttled(exc):
    return any(
        _status(item) == 429
        or getattr(item, "provider_response_code", None) == "rate_limit_exceeded"
        for item in _chain(exc)
    )


def _delay(status, headers, hint):
    raw = (
        headers.get("Retry-After", headers.get("retry-after"))
        if isinstance(headers, Mapping)
        else None
    )
    wait, _ = retry_timing(status, {}, headers={"retry-after": str(raw)})
    return max(wait, bounded_seconds(hint))


def minimum_delay(exc):
    return max(
        _delay(
            _status(item),
            getattr(getattr(item, "response", None), "headers", None)
            or getattr(item, "headers", None),
            getattr(item, "provider_retry_after", 0),
        )
        for item in _chain(exc)
    )


def _read_delay(result):
    # A successful MCP read can return somebody else's error report as data.
    if not isinstance(result, Mapping) or result.get("is_error") is False:
        return None
    nested = result.get("structured_content")
    layers = (result, nested) if isinstance(nested, Mapping) else (result,)
    for layer in layers:
        code = layer.get("error_code")
        status = layer.get("status_code")
        if (
            layer.get("retryable") is False
            or isinstance(code, str)
            and (code in _REJECTED or code.startswith("approval_"))
            or type(status) is int
            and 400 <= status < 500
            and status not in _TRANSIENT
        ):
            return None
    result = {**result, **nested} if isinstance(nested, Mapping) else result
    status = result.get("status_code")
    if status is not None:
        if type(status) is not int or status not in _TRANSIENT:
            return None
    elif result.get("error_code") not in (
        "timeout",
        "timed_out",
        "connection_reset",
        "mcp_timeout",
    ):
        return None
    return _delay(status, result.get("headers"), result.get("retry_after"))


def run_read(call, token, *, before_dispatch_only=False):
    """Retry within one admitted read. An excessive server wait ends the attempt."""
    for attempt in range(3):
        raise_if_cancelled(token)
        try:
            result = call()
        except CooperativeCancellationError:
            raise
        except Exception as exc:
            raise_if_cancelled(token)
            if before_dispatch_only and getattr(exc, "dispatched", None) is not False:
                raise
            if attempt == 2 or permanent_rejection(exc):
                raise
            if not transient_transport(exc):
                raise
            delay = minimum_delay(exc)
            if delay > 10:
                raise
        else:
            raise_if_cancelled(token)
            if before_dispatch_only:
                return result
            delay = _read_delay(result)
            if delay is None or delay > 10 or attempt == 2:
                return result
        raise_if_cancelled(token)
        wait = getattr(token, "wait", time.sleep)
        wait(max(delay, 0.5 * 2**attempt * random.uniform(0.8, 1.2)))
        raise_if_cancelled(token)
