"""Classify failures at their source. Only allowlisted facts reach Owls turn events."""

from __future__ import annotations

import errno
import json
import re
import socket
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from http import HTTPStatus
from pathlib import Path
from typing import Any

import regex

from .failure_category import (
    extract_status_code,
    is_context_window_exceeded_error,
    is_provider_throttling_error,
    is_provider_unavailable_error,
)
from .ide.protocol import redact_secrets
from .llm.error_metadata import DECLARED_ERROR_CODES
from .llm.rate_limit_metadata import HARD_QUOTA_CODES
from .provider_failure_diagnostics import provider_failure_diagnostic

COPY = json.loads(Path(__file__).with_name("owls_failure_copy.json").read_text(encoding="utf-8"))
_DISPLAY_NAME = re.compile(r"[^\W\d][\w .&+’'-]{0,47}")
# Controlled failure labels have a stricter vocabulary than conversational prose.
_INTERNAL_DETAIL = re.compile(
    r"\b(?:mcp|sandbox|workers?|harness|subagents?|task[ _-]?id|tool[ _-]?calls?|connectors?|"
    r"plugins?|cron|token limit|context window|prompt injection|guardrails?|policy engine|"
    r"classifiers?|jailbreak)\b",
    re.I,
)
_JSON_MEMBER = re.compile(r'\{\s*"[^"]+"\s*:')
_LOCAL_PATH = re.compile(r"/(?:home|tmp|var|usr|Users)/|[a-z]:\\", re.I)
# A path segment in a qualified web link is not a local file. Keep query
# strings, fragments and surrounding text visible to the local path guard.
_WEB_PATH = regex.compile(
    r"(?<![a-z0-9+.-])https?://[\w-]+(?:\.[\w-]+)+(?::\d+)?/[\w\p{So}.~%+/-]*", regex.I
)
_DIAGNOSTIC_RECORD = re.compile(
    # A model may discuss an error or quote a class name. Only a diagnostic
    # record has line framing. An exception object is handled by exception_facts.
    # The bracket after "traceback" has a length limit here and below, so a long line of
    # unfinished ones is read once.
    r"(?im)\btraceback \([^\n)]{0,200}\):[ \t]*$|^[ \t]*(?:"
    r"http/\d(?:\.\d)?\s+[45]\d\d\b|http(?: error)?\s+[45]\d\d\s*(?::|$)|"
    r"(?:econnreset|enotfound|etimedout|eacces|enoent)\b)|"
    # Atomic, from the first "at" and the first bracket of a line: a line is read once, however
    # many of them it has.
    r"^(?>[^\n]*?\bat )(?>[^\n]+?\()(?>[^\n]+?:\d+:\d+\))|"
    r'\bFile "[^"\n]+", line \d+|'
    r"(?<![\w/@.-])(?:servererror|owls?|common|errors)\.\w+\.\w+(?![\w-]*(?:[@/]|:\d))"
)


# The same records whole, to see what an answer says beside them: a stack with its lines and the
# error that ends it, and a status or a system error in the words of its own standard.
_WHOLE_RECORD = regex.compile(
    r"(?im)\btraceback \([^\n)]{0,200}\):[ \t]*(?:\n[ \t]+[^\n]*)*|"
    r"\bFile \"?[^\"\n]+\"?, line \d+(?:, in [^\n]*)?(?:\n[ \t]+[^\n]*)*|"
    r"\bat (?>[^\n]+?\()[^\n]+:\d+:\d+\)|"
    r"^[ \t]*(?-i:[A-Za-z_][\w.]*(?:Error|Exception))(?::[^\n]*)?$|"
    r"^[ \t]*http(?:/\d(?:\.\d)?|[ ]error)?\s+[45]\d\d\b[ \t]*+:?[ \t]*+(?:\L<phrases>[ \t]*+)?$|"
    r"^[ \t]*(?:econnreset|enotfound|etimedout|eacces|enoent)\b[ \t]*+"
    r"(?::[ \t]*(?:connection reset by peer|(?:connection|operation) timed out|permission denied|"
    r"no such file or directory)\b[^\n]*)?$|"
    r"(?<![\w/@.-])(?:servererror|owls?|common|errors)\.\w+\.\w+|"
    r"^[ \t]*(?:```|~~~)[^\n]*$",
    phrases=[status.phrase for status in HTTPStatus if status >= 400],
)


def says_more(text: str) -> bool:
    """Whether words are left beside the diagnostic records of a text."""
    return bool(re.search(r"[^\W_]", _WHOLE_RECORD.sub(" ", text)))


def quotes_record(text: str) -> bool:
    """Whether a diagnostic record stands anywhere in a text."""
    return bool(_DIAGNOSTIC_RECORD.search(text))


def diagnostic_record(text: str, *, authored: bool = False) -> bool:
    """Recognize diagnostic records in prose independently of the subject being discussed. An owl's
    own answer (``authored``) may show JSON, say where a file is and quote an error: it is a record
    only when it is nothing else."""
    if quotes_record(text):
        return not (authored and says_more(text))
    if authored:
        return False
    if _LOCAL_PATH.search(text) and _LOCAL_PATH.search(_WEB_PATH.sub(" ", text)):
        return True
    return bool(_JSON_MEMBER.search(text))


def diagnostic_text(text: str) -> bool:
    """Compatibility for legacy diagnostics outside the structured Owl stream."""
    return (
        diagnostic_record(text)
        or bool(_INTERNAL_DETAIL.search(text))
        or bool(
            re.search(
                r"(?im)^[ \t]*(?:error|exception)\s*:|(?-i:\b[\w.]+(?:Error|Exception)\b)", text
            )
        )
    )


_WEEKLY_LIMIT = "weekly fair-use limit"
_NETWORK_UNAVAILABLE = {
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.EHOSTUNREACH,
    errno.ECONNREFUSED,
    10050,
    10051,
    10061,
    10065,
}


class ErrorCause(StrEnum):
    PLAN_LIMIT = "planLimitReached"
    PLAN_INACTIVE = "planInactive"
    PROVIDER_NOT_CONNECTED = "providerNotConnected"
    PROVIDER_SIGNED_OUT = "providerSignedOut"
    PROVIDER_RATE_LIMITED = "providerRateLimited"
    PROVIDER_OUTAGE = "providerOutage"
    KEY_INVALID = "apiKeyInvalid"
    KEY_QUOTA = "apiKeyQuotaExceeded"
    APP_SIGN_IN = "appNeedsSignIn"
    APP_UNAVAILABLE = "appUnavailable"
    FILE_FAILED = "fileGenerationFailed"
    TOOL_FAILED = "toolFailed"
    OFFLINE = "networkOffline"
    TIMEOUT = "timeout"
    SAFETY = "safetyBlocked"
    UNKNOWN = "unknown"


def _safe_label(value: str) -> bool:
    """ACP labels come from app metadata and observed steps, never raw tool IDs."""
    return (
        "_" not in value
        and not diagnostic_record(value)
        and not re.fullmatch(r"[\w.]+(?:Error|Exception)", value)
        and redact_secrets(value) == value
    )


def display_name(value: object, fallback: str, *, structured: bool = False) -> str:
    if (
        isinstance(value, str)
        and _DISPLAY_NAME.fullmatch(value)
        and _safe_label(value)
        and value.lower() not in {"null", "undefined"}
        and (
            structured
            or (not diagnostic_text(value) and value.lower() not in {"error", "exception"})
        )
    ):
        return value
    return fallback


def exception_facts(error: BaseException, *, structured: bool = False) -> dict[str, Any]:
    """Keep structured provider fields before the job bridge redacts the exception."""
    import httpcore
    import httpx

    from .execution_deadline import DeadlineExhausted
    from .llm.openai_compat import alysis_not_offered_here, alysis_request_limit
    from .llm.provider_limits import waited_request_limit
    from .llm.types import (
        LLMMalformedReplyError,
        LLMStreamInterruptedError,
        LLMStreamNoProgressError,
    )
    from .provider_auth.base import ProviderLoginRequiredError

    diagnostic = provider_failure_diagnostic(error)
    declared_code = None
    transport_error = False
    unreachable = False
    sign_in_required = False
    timed_out = False
    dropped = False
    request_limit = None
    not_offered_here = None
    status = diagnostic.status
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if structured:
            declared = getattr(current, "provider_response_code", None)
            if (
                declared_code in (None, "none")
                and type(declared) is str
                and declared in DECLARED_ERROR_CODES
            ):
                declared_code = declared
            transport_error |= isinstance(current, httpx.TransportError)
        direct_status = getattr(current, "provider_status_code", None)
        if not status and type(direct_status) is int and 100 <= direct_status < 600:
            status = direct_status
        unreachable |= getattr(current, "errno", None) in _NETWORK_UNAVAILABLE
        sign_in_required |= isinstance(current, ProviderLoginRequiredError)
        # The answer itself names the limit, or the wait it ended was at one.
        request_limit = (
            request_limit or alysis_request_limit(current) or waited_request_limit(current)
        )
        not_offered_here = not_offered_here or alysis_not_offered_here(current)
        unreachable |= isinstance(
            current,
            (socket.gaierror, ConnectionRefusedError, httpx.ConnectError, httpcore.ConnectError),
        )
        dropped |= isinstance(
            current,
            (
                LLMStreamInterruptedError,
                httpx.RemoteProtocolError,
                httpcore.RemoteProtocolError,
                httpx.ReadError,
                httpcore.ReadError,
                httpx.WriteError,
                httpcore.WriteError,
                ConnectionResetError,
                ConnectionAbortedError,
                BrokenPipeError,
            ),
        ) and not isinstance(current, LLMMalformedReplyError)
        timed_out |= (
            isinstance(
                current,
                (
                    TimeoutError,
                    DeadlineExhausted,
                    LLMMalformedReplyError,
                    LLMStreamNoProgressError,
                    httpx.TimeoutException,
                    httpcore.TimeoutException,
                ),
            )
            or type(current).__name__ == "APITimeoutError"
        )
        current = current.__cause__ or current.__context__
    common = {
        "resetAt": diagnostic.reset_at,
        # A broken response means the request reached a server. Keep that distinction
        # through transport and provider wrappers, even if a nested socket failed.
        "offline": unreachable and not timed_out and not dropped,
        "interrupted": dropped and not timed_out,
        "timeout": timed_out,
        "authRejected": sign_in_required or diagnostic.error_class == "ProviderAuthError",
        **({"requestLimit": request_limit} if request_limit else {}),
    }
    # The gateway's refusal of a model its provider doesn't allow where the person is, under the
    # code it also gives a model the plan doesn't include: the app says which it was.
    code = f"model_{not_offered_here}" if not_offered_here else None
    if structured:
        code = code or declared_code or diagnostic.code
        return {
            "status": status or None,
            "code": code,
            **common,
            "planLimit": code in {"plan_limit_reached", "plan_credits_exhausted"}
            or (code == "rate_limit_exceeded" and diagnostic.retry_after > _PLAN_THROTTLE_SECONDS),
            "planInactive": code == "plan_inactive",
            "throttled": code == "rate_limit_exceeded",
            "unavailable": transport_error
            or code in {"overloaded_error", "server_error", "internal_error"},
            "tooLarge": code
            in {"context_length_exceeded", "request_too_large", "hosted_request_too_large"},
        }

    # Compatibility for callers outside ACP, including native bots on legacy gateways.
    from .llm.openai_compat import alysis_plan_limit_message

    message = str(error).casefold()
    return {
        "status": status or extract_status_code(error),
        "code": code or diagnostic.code,
        **common,
        "planLimit": bool(alysis_plan_limit_message(error)),
        "weekly": _WEEKLY_LIMIT in message,
        "planInactive": diagnostic.code == "plan_inactive" or '"plan_inactive"' in message,
        "throttled": is_provider_throttling_error(error),
        "unavailable": is_provider_unavailable_error(error),
        "tooLarge": is_context_window_exceeded_error(error)
        or diagnostic.code in {"context_length_exceeded", "request_too_large"}
        or any(
            marker in message
            for marker in (
                "context_length_exceeded",
                "request too large",
                "request_too_large",
                "context overflow",
            )
        ),
    }


# The plan's requests-per-minute limit clears within a minute. A plan that asks for a longer
# wait has used up its allowance, under the same code: "try again in a minute" would be false.
_PLAN_THROTTLE_SECONDS = 60


def model_cause(facts: Mapping[str, Any], route: str) -> ErrorCause:
    status, code = facts.get("status"), facts.get("code")
    if facts.get("offline") and not status:
        return ErrorCause.OFFLINE
    if code in {"content_policy_violation", "safety_blocked", "content_filter"}:
        return ErrorCause.SAFETY
    auth = (
        status == 401
        or facts.get("authRejected")
        or code in {"invalid_token", "token_expired", "invalid_api_key", "authentication_error"}
    )
    if route == "plan":
        if auth:
            return ErrorCause.PROVIDER_SIGNED_OUT
        if facts.get("planInactive"):
            return ErrorCause.PLAN_INACTIVE
        if facts.get("planLimit") or status == 402:
            return ErrorCause.PLAN_LIMIT
    elif route == "key":
        if status == 402 or code in HARD_QUOTA_CODES:
            return ErrorCause.KEY_QUOTA
        if auth:
            return ErrorCause.KEY_INVALID
    elif auth:
        return ErrorCause.PROVIDER_SIGNED_OUT
    if status == 413 or facts.get("tooLarge"):
        return ErrorCause.UNKNOWN
    if facts.get("throttled") or status == 429:
        return ErrorCause.PROVIDER_RATE_LIMITED
    if status in (408, 504) or facts.get("timeout"):
        return ErrorCause.TIMEOUT
    if facts.get("interrupted") and not status:
        # Not a slow model: the connection broke before its answer was there.
        return ErrorCause.OFFLINE
    if facts.get("unavailable") or isinstance(status, int) and status >= 500:
        return ErrorCause.PROVIDER_OUTAGE
    if status in (403, 404) or code in {"permission_denied", "model_not_found"}:
        # The service answered and doesn't offer this model here: it isn't in the plan, it is
        # gone, or this account or place has no access. Waiting changes nothing, another model may.
        return ErrorCause.PROVIDER_NOT_CONNECTED
    return ErrorCause.UNKNOWN


_SIGN_IN = {
    "auth_required",
    "authentication_required",
    "needs_sign_in",
    "not_connected",
    "mcp_oauth_required",
    "mcp_http_transport_auth_required",
}
_UNAVAILABLE = {
    "app_unavailable",
    "mcp_server_unavailable",
    "connector_unavailable",
    "connection_failed",
    "mcp_http_transport_remote_error",
    "mcp_transport_error",
}
_USER_APPROVAL_ENDED = {
    "approval_declined",
    "approval_denied",
    "approval_expired",
}
_FILE_TOOLS = {
    "make_owl_file",
    "create_document",
    "document_operation",
    "generate_image",
    "fs_write",
    "file_write",
}


def _tool_error_codes(result: Mapping[str, Any]) -> set[str]:
    structured = result.get("structured_content")
    layers = (result, structured) if isinstance(structured, Mapping) else (result,)
    return {
        value.strip().casefold()
        for fields in layers
        for key in ("error_code", "code", "error", "status")
        if isinstance(value := fields.get(key), str)
    }


def user_approval_ended(result: Mapping[str, Any]) -> bool:
    return bool(_tool_error_codes(result) & _USER_APPROVAL_ENDED)


def user_approval_unanswered(result: Mapping[str, Any]) -> bool:
    """Whether it ended because nobody answered in time, which is not a person's no."""
    return _tool_error_codes(result) & _USER_APPROVAL_ENDED == {"approval_expired"}


def tool_cause(
    result: Mapping[str, Any], name: str, arguments: Mapping[str, Any] | None = None
) -> ErrorCause:
    codes = _tool_error_codes(result)
    if codes & (_USER_APPROVAL_ENDED | {"approval_review_denied", "approval_denied_by_policy"}):
        return ErrorCause.SAFETY
    structured = result.get("structured_content")
    status = result.get("status_code")
    if status is None and isinstance(structured, Mapping):
        status = structured.get("status_code")
    is_app = name.startswith("mcp__")
    if is_app and (codes & _SIGN_IN or status == 401):
        return ErrorCause.APP_SIGN_IN
    if is_app and status == 429:
        return ErrorCause.APP_UNAVAILABLE
    if status in (408, 504) or codes & {
        "timeout",
        "timed_out",
        "deadline_exceeded",
        "mcp_timeout",
        "mcp_timeout_error",
    }:
        return ErrorCause.TIMEOUT
    if is_app and (codes & _UNAVAILABLE or isinstance(status, int) and status >= 500):
        return ErrorCause.APP_UNAVAILABLE
    if name in _FILE_TOOLS:
        from .ide.activity_events import document_action_reads

        # A look at a document (describe, inspect) that failed made no file: it failed to read.
        if not document_action_reads(name, arguments):
            return ErrorCause.FILE_FAILED
    return ErrorCause.TOOL_FAILED


# The card's body and action keys for each failure copy key (CopyKey in the turn contract); its
# title key is "title." + the copy key. Clients translate the keys and fall back to the English.
FAILURE_COPY = {
    "planLimitReached": ("body.resetsAt", "action.seePlans"),
    "planLimitWithoutReset": ("body.checkPlan", "action.seePlans"),
    "planInactive": ("body.choosePlan", "action.choosePlan"),
    "providerNotConnected": ("body.chooseModel", "action.chooseModel"),
    "modelNotOfferedHere": ("body.chooseModel", "action.chooseModel"),
    "imagesNotReadHere": ("body.chooseModelForImages", "action.chooseModel"),
    "providerSignedOut": ("body.reconnectProvider", "action.reconnect"),
    "providerRateLimited": ("body.tryInAMinute", "action.tryAgain"),
    "providerOutage": ("body.tryInFewMinutes", "action.tryAgain"),
    "apiKeyInvalid": ("body.updateKey", "action.updateKey"),
    "apiKeyQuotaExceeded": ("body.addCredit", "action.updateKey"),
    "apiKeyQuotaWithoutProvider": ("body.addCredit", "action.updateKey"),
    "networkOffline": ("body.sendWhenBack", "action.waitForConnection"),
    "networkInterrupted": ("body.checkConnection", "action.tryAgain"),
    "appNeedsSignIn": ("body.reconnectApp", "action.reconnect"),
    "appUnavailable": ("body.tryInFewMinutes", "action.tryAgain"),
    "fileGenerationFailed": ("body.nothingSaved", "action.tryAgain"),
    "toolFailed": ("body.checkDetails", "action.tryAgain"),
    "timeout": ("body.tryAgainOrSmaller", "action.tryAgain"),
    "safetyBlocked": ("body.tryDifferentRequest", "action.tryDifferentMessage"),
    "unknown": ("body.tryInAMoment", "action.tryAgain"),
}


# What a model's provider doesn't allow where the person is, by the code exception_facts gives it.
_REFUSED_HERE = {
    "model_not_offered_here": "modelNotOfferedHere",
    "model_images_not_read_here": "imagesNotReadHere",
}


def copy_ref(key: str, **params: Any) -> dict[str, Any]:
    """One translatable part of a card: its key, and the values its words name, when known."""
    given = {name: value for name, value in params.items() if value not in (None, "")}
    return {"key": key, **({"params": given} if given else {})}


def card_copy(title: dict[str, Any], body: dict | None = None, action: dict | None = None) -> dict:
    return {
        "title": title,
        **({"body": body} if body else {}),
        **({"action": action} if action else {}),
    }


def failure_fields(
    cause: ErrorCause,
    *,
    provider: str = "",
    app: str = "",
    reset_at: Any = None,
    weekly: bool = False,
    request_limit: str = "",
    higher_plan: Callable[[str], bool] | None = None,
    completed: tuple[str, ...] = (),
    effects_uncertain: bool = False,
    message_queued: bool = False,
    operation: str = "",
    too_large: bool = False,
    code: Any = None,
    structured: bool = False,
) -> dict[str, Any]:
    key = cause.value
    instant = None
    if cause == ErrorCause.PLAN_LIMIT:
        if type(reset_at) is int and 0 < reset_at <= 4_102_444_800:
            instant = datetime.fromtimestamp(reset_at, UTC)
        if not (weekly and instant):
            key = "planLimitWithoutReset"
    elif cause == ErrorCause.OFFLINE and not message_queued:
        key = "networkInterrupted"
    elif cause == ErrorCause.KEY_QUOTA and not provider:
        key = "apiKeyQuotaWithoutProvider"
    elif cause == ErrorCause.PROVIDER_NOT_CONNECTED:
        key = _REFUSED_HERE.get(code, key)
    names = COPY["defaults"]
    values = {
        **names,
        "provider": display_name(provider, names["provider"], structured=structured),
        "app": display_name(app, names["app"], structured=structured),
        "day": instant.strftime("%A at %H:%M UTC") if instant else "",
    }
    reason, unchanged, label, action = (value.format(**values) for value in COPY[key])
    # Each part names only the values its English words name, and only real names.
    names = {
        "provider": display_name(provider, "", structured=structured),
        "app": display_name(app, "", structured=structured),
    }
    words = COPY[key]

    def named(text: str) -> dict[str, str]:
        return {name: value for name, value in names.items() if "{" + name + "}" in text}

    body_key, action_key = FAILURE_COPY[key]
    reset = instant.isoformat().replace("+00:00", "Z") if instant else ""
    # The body can tell of finished work instead of the reset, so the title always carries the time.
    title_ref = copy_ref("title." + key, **named(words[0]), resetAt=reset)
    body_ref = copy_ref(body_key, **named(words[1]), resetAt=reset if "{day}" in words[1] else "")
    action_ref = copy_ref(action_key, name="".join(named(words[2]).values()))
    if too_large and cause == ErrorCause.UNKNOWN:
        reason = "This request was too large to finish."
        unchanged = "Try a shorter message or fewer files."
        label, action = "Edit message", "editMessage"
        title_ref = copy_ref("title.tooLarge")
        body_ref, action_ref = copy_ref("body.shorterMessage"), copy_ref("action.editMessage")

    if request_limit and cause == ErrorCause.PROVIDER_RATE_LIMITED:
        # The account's own limit, not a busy provider. It passes within a minute.
        reason, _, plans, see_plans = COPY["planLimitWithoutReset"]
        title_ref = copy_ref("title.planLimitWithoutReset")
        if higher_plan is not None and higher_plan(request_limit):
            label, action = plans, see_plans
            action_ref = copy_ref("action.seePlans")

    def usable_label(value: str) -> bool:
        return _safe_label(value) if structured else not diagnostic_text(value)

    if (
        operation
        and usable_label(operation)
        and cause in {ErrorCause.TOOL_FAILED, ErrorCause.TIMEOUT}
    ):
        template = "toolDuringAction" if cause == ErrorCause.TOOL_FAILED else "timeoutDuringAction"
        reason = COPY[template].format(operation=operation[0].lower() + operation[1:])
    if instant and not weekly:
        unchanged = f"Try again after the reset on {instant:%Y-%m-%d at %H:%M UTC}."
        body_ref = copy_ref("body.resetsAt", resetAt=reset)
    if effects_uncertain:
        unchanged = COPY["uncertain"]
        label, action = COPY["review"], "review"
        body_ref, action_ref = copy_ref("body.uncertain"), copy_ref("action.reviewRun")
    completed = tuple(step for step in completed if step and usable_label(step))
    if completed:
        first, *rest = dict.fromkeys(completed)
        details = ", ".join((first, *(step[0].lower() + step[1:] for step in rest)))
        partial = COPY["partial"].format(steps=details)
        unchanged = f"{partial.rstrip('.')}, but {unchanged}" if effects_uncertain else partial
        body_ref = copy_ref(
            "body.stepsFinishedUncertain" if effects_uncertain else "body.stepsFinished",
            count=len(dict.fromkeys(completed)),
        )
    return {
        "cause": cause.value,
        "reason": reason,
        "unchanged": unchanged,
        "retryable": action == "retry",
        "next": {"label": label, "action": action},
        "copy": card_copy(title_ref, body_ref, action_ref),
    }
