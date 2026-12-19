"""Closed, payload-free provider failure facts: class, category, status, code and parameter."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypeVar

from .failure_category import FailureCategory, classify_failure_category
from .llm.rate_limit_metadata import RETRY_TIMING_STATUS_CODES

_ExceptionT = TypeVar("_ExceptionT", bound=BaseException)
DIAGNOSTIC_CLASSES = frozenset(
    {
        "UnknownError",
        "AgentRuntimeError",
        "LLMError",
        "ResponsesError",
        "RequiredToolCallingUnsupportedError",
        "ProviderAuthError",
        "ProviderCredentialScopeMismatchError",
        "ProtocolError",
        "TypeError",
        "ValueError",
        "KeyError",
        "AttributeError",
        "RuntimeError",
        "AssertionError",
        "TimeoutError",
        "ConnectionError",
        "OSError",
        "UnicodeDecodeError",
        "JSONDecodeError",
        "HTTPStatusError",
        "ConnectError",
        "ConnectTimeout",
        "ReadError",
        "ReadTimeout",
        "WriteError",
        "WriteTimeout",
        "PoolTimeout",
        "RemoteProtocolError",
        "DecodingError",
        "NameError",
        "UnboundLocalError",
        "IndexError",
        "LookupError",
        "ImportError",
        "ModuleNotFoundError",
        "NotImplementedError",
        "RecursionError",
        "MemoryError",
        "OverflowError",
        "ZeroDivisionError",
        "ArithmeticError",
        "StopIteration",
        "StopAsyncIteration",
        "ReferenceError",
        "EOFError",
        "FileNotFoundError",
        "FileExistsError",
        "PermissionError",
        "IsADirectoryError",
        "NotADirectoryError",
        "BrokenPipeError",
        "ConnectionAbortedError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "ProcessLookupError",
        "ChildProcessError",
        "InterruptedError",
        "BlockingIOError",
        "UnicodeError",
        "UnicodeEncodeError",
        "UnicodeTranslateError",
        "SyntaxError",
        "IndentationError",
        "TabError",
        "ExceptionGroup",
        "ValidationError",
        "PydanticUserError",
        "PydanticSerializationError",
        "CancelledError",
        "Empty",
        "Full",
        "ConfigError",
        "ProviderLoginRequiredError",
        "CancellationTransportUnsupportedError",
        "UnsupportedProtocolError",
        "SessionWorkdirError",
        "ApprovalDeclinedError",
        "WorkspaceContextError",
        "WorkspaceBindingError",
        "ModelMetadataPolicyError",
        "ProviderModelCatalogError",
        "DeadlineExhausted",
        "ManagedHostDeadlineError",
        "ManagedSessionError",
        "PermissionPolicyError",
        "PermissionPolicyValidationError",
        "PermissionPolicyCorruptError",
    }
)
DIAGNOSTIC_CATEGORIES = frozenset(item.value for item in FailureCategory)
DIAGNOSTIC_CODES = frozenset(
    {
        "none",
        "invalid_request_error",
        "invalid_api_key",
        "authentication_error",
        "permission_denied",
        "model_not_found",
        "context_length_exceeded",
        "content_filter",
        "content_policy_violation",
        "safety_blocked",
        "rate_limit_exceeded",
        "insufficient_quota",
        "usage_limit_reached",
        "billing_hard_limit_reached",
        "server_error",
        "internal_error",
        "overloaded_error",
        "unsupported_parameter",
        "unsupported_value",
        "invalid_value",
        "invalid_type",
        "missing_required_parameter",
        "invalid_function_parameters",
        "tool_call_mismatch",
    }
)
DIAGNOSTIC_PARAMETERS = frozenset(
    {
        "none",
        "input",
        "messages",
        "tools",
        "tool_choice",
        "model",
        "reasoning",
        "include",
        "previous_response_id",
        "max_output_tokens",
        "max_tokens",
        "temperature",
        "store",
        "parallel_tool_calls",
        "stream",
        "response_format",
    }
)


@dataclass(frozen=True, slots=True)
class ProviderFailureDiagnostic:
    error_class: str
    category: str
    status: int
    code: str
    parameter: str
    retry_after: int = 0
    reset_at: int = 0


def _attribute(value: Any, name: str) -> Any:
    try:
        return getattr(value, name, None)
    except BaseException:  # noqa: BLE001 - diagnostic properties must not break cleanup
        return None


def _allowed_text(value: Any, allowed: frozenset[str], fallback: str = "none") -> str:
    return value if type(value) is str and value in allowed else fallback


def _status(value: Any) -> int:
    return value if type(value) is int and 400 <= value <= 599 else 0


def _bounded_timing(value: Any, maximum: int) -> int:
    return value if type(value) is int and 0 <= value <= maximum else 0


def set_safe_provider_error_fields(
    error: _ExceptionT,
    *,
    status: Any = None,
    code: Any = None,
    parameter: Any = None,
    retry_after: Any = 0,
    reset_at: Any = 0,
) -> _ExceptionT:
    """Copy only closed scalar metadata while the provider response is still available."""
    safe_status = _status(status)
    if safe_status:
        error.status_code = safe_status  # type: ignore[attr-defined]
    error.provider_error_code = _allowed_text(code, DIAGNOSTIC_CODES)  # type: ignore[attr-defined]
    error.provider_error_parameter = _allowed_text(parameter, DIAGNOSTIC_PARAMETERS)  # type: ignore[attr-defined]
    if safe_status in RETRY_TIMING_STATUS_CODES:
        error.provider_retry_after = _bounded_timing(retry_after, 2_678_400)  # type: ignore[attr-defined]
    if safe_status == 429:
        error.provider_reset_at = _bounded_timing(reset_at, 4_102_444_800)  # type: ignore[attr-defined]
    return error


def provider_failure_diagnostic(error: BaseException) -> ProviderFailureDiagnostic:
    """Read closed facts from an exception, its causes and its contexts; never its message."""
    pending = [error]
    seen: set[int] = set()
    error_class = "UnknownError"
    category = FailureCategory.IMPLEMENTATION_FAILED.value
    status = 0
    code = parameter = "none"
    retry_after = reset_at = 0
    while pending and len(seen) < 16:
        current = pending.pop(0)
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        if error_class == "UnknownError":
            error_class = _allowed_text(type(current).__name__, DIAGNOSTIC_CLASSES, error_class)
        if category == FailureCategory.IMPLEMENTATION_FAILED.value:
            try:
                candidate = classify_failure_category(current).value
                if (
                    candidate == FailureCategory.IMPLEMENTATION_FAILED.value
                    and _attribute(current, "provider_error_origin") == "responses_stream"
                ):
                    candidate = FailureCategory.PROVIDER_ERROR.value
            except BaseException:  # noqa: BLE001 - retain only the closed fallback
                candidate = category
            category = _allowed_text(candidate, DIAGNOSTIC_CATEGORIES, category)
        status = status or _status(_attribute(current, "status_code"))
        status = status or _status(_attribute(_attribute(current, "response"), "status_code"))
        retry_after = retry_after or _bounded_timing(
            _attribute(current, "provider_retry_after"), 2_678_400
        )
        reset_at = reset_at or _bounded_timing(
            _attribute(current, "provider_reset_at"), 4_102_444_800
        )
        if code == "none":
            for name in ("provider_error_code", "code"):
                code = _allowed_text(_attribute(current, name), DIAGNOSTIC_CODES)
                if code != "none":
                    break
        if parameter == "none":
            for name in ("provider_error_parameter", "param", "parameter"):
                parameter = _allowed_text(_attribute(current, name), DIAGNOSTIC_PARAMETERS)
                if parameter != "none":
                    break
        pending.extend((_attribute(current, "__cause__"), _attribute(current, "__context__")))
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions[:16])
    if status == 429:
        category = FailureCategory.PROVIDER_THROTTLED.value
    elif status >= 500:
        category = FailureCategory.PROVIDER_UNAVAILABLE.value
    elif status:
        category = FailureCategory.PROVIDER_ERROR.value
    return ProviderFailureDiagnostic(
        error_class,
        category,
        status,
        code,
        parameter,
        retry_after if status in RETRY_TIMING_STATUS_CODES else 0,
        reset_at if status == 429 else 0,
    )
