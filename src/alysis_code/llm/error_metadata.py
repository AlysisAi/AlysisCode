"""Shared, bounded provider error metadata for HTTP and streaming adapters."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from ..provider_failure_diagnostics import DIAGNOSTIC_CODES, set_safe_provider_error_fields
from .rate_limit_metadata import (
    BILLING_ERROR_CODE,
    HARD_QUOTA_CODES,
    requires_provider_billing,
    retry_timing,
)
from .types import LLMError

_Error = TypeVar("_Error", bound=BaseException)


# Only protocol identifiers, never the provider's message or arbitrary error fields.
DECLARED_ERROR_CODES = DIAGNOSTIC_CODES | {
    "plan_inactive",
    "plan_limit_reached",
    "plan_credits_exhausted",
    "request_too_large",
    "hosted_request_too_large",
    "invalid_token",
    "token_expired",
}

# Error codes and types a provider can send in the ``error`` object of an event in a
# stream that began with HTTP 200, mapped to the HTTP status of their twin answer, so
# both take the same retry path and name the same cause. The Alysis hosted gateway
# sends its own capacity and routing codes this way once it has started a stream.
STREAM_ERROR_STATUS = {
    "insufficient_quota": 429,
    "usage_limit_reached": 429,
    "billing_hard_limit_reached": 429,
    "rate_limit_exceeded": 429,
    "rate_limit_error": 429,
    "hosted_capacity_exceeded": 429,
    "server_error": 500,
    "internal_error": 500,
    "internal_server_error": 500,
    "api_error": 500,
    "overloaded_error": 503,
    "server_is_overloaded": 503,
    "slow_down": 503,
    "service_unavailable": 503,
    "hosted_routing_unavailable": 503,
}


def raise_if_web_page(response: Any) -> None:
    """Name the cause when something other than the model service answered a request.

    A network's sign-in page or a website at the configured address answers with HTML or sends
    the request elsewhere. Call it once the answer held nothing of the protocol: a service that
    streams a real reply under a wrong content type keeps working. Asking again cannot help, so
    the error matches none of the retryable causes.
    """
    kind = str(response.headers.get("content-type") or "").split(";")[0].strip().casefold()
    redirect = 300 <= response.status_code < 400
    if not redirect and kind not in ("text/html", "application/xhtml+xml"):
        return
    answered = "redirected the request" if redirect else "answered with a web page"
    raise LLMError(
        f"The model service's address {answered} instead of replying. If this network has a "
        "sign-in page, open it in a browser and sign in first. Otherwise check the base URL of "
        "this model connection."
    )


def stream_error_status(error: Any) -> int | None:
    """The HTTP status an in-stream error stands for: a numeric field, else its code or type."""
    if not isinstance(error, Mapping):
        return None
    for key in ("status_code", "status", "code"):
        value = error.get(key)
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value.strip())
        if type(value) is int and 400 <= value <= 599:
            return value
    for key in ("code", "type"):
        value = error.get(key)
        if isinstance(value, str) and (status := STREAM_ERROR_STATUS.get(value.strip().casefold())):
            return status
    return None


def _declared_code(detail: Mapping[str, Any], allowed: frozenset[str]) -> str | None:
    # A generic or unknown code must not hide a permanent quota in error.type.
    codes = [
        value
        for value in (detail.get("code"), detail.get("type"))
        if type(value) is str and value in allowed
    ]
    for code in codes:
        if code in HARD_QUOTA_CODES:
            return code
    return next(iter(codes), None)


def provider_error_code(detail: Mapping[str, Any], *, status: int | None = None) -> str | None:
    code = _declared_code(detail, DIAGNOSTIC_CODES)
    if code not in HARD_QUOTA_CODES and requires_provider_billing(status, detail):
        return BILLING_ERROR_CODE
    return code


def apply_provider_error_metadata(
    error: _Error,
    *,
    status: int | None,
    detail: Mapping[str, Any],
    headers: Mapping[str, str] | None = None,
) -> _Error:
    retry_after, reset_at = retry_timing(status, detail, headers=headers)
    # Keep the declared cause independent of the retry policy, which can infer billing
    # from a human-readable message. A UI recovery action needs the original signal.
    declared = _declared_code(detail, DECLARED_ERROR_CODES)
    error.provider_response_code = declared or "none"  # type: ignore[attr-defined]
    return set_safe_provider_error_fields(
        error,
        status=status,
        code=provider_error_code(detail, status=status),
        parameter=detail.get("param"),
        retry_after=retry_after,
        reset_at=reset_at,
    )
