"""Provider-call helpers for the main agent loop.

These functions are transport/compatibility shims around ``client.chat`` and
LLM error classification. They are used by the agent loop, session runtime,
and the non-repo response path alike, and carry no routing semantics of their
own; they live here so the agent loop does not depend on the router module for
its own provider calls.
"""

from __future__ import annotations

import inspect
import logging
import re
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..compaction.spans import MISSING_IMAGES_KEY
from ..internal_artifacts import provider_history_messages
from ..language_policy import DEFAULT_REPLY_LANGUAGE, DEFAULT_REPLY_SCRIPT
from ..llm.base import effective_tools_for_client
from ..llm.image_input import reads_text_only
from ..llm.types import LLMError
from .prompt_context import _INLINE_CODE_SPAN_RE
from .turn_path import (
    _build_turn_language_system_message,
    _normalize_turn_language_name,
    _normalize_turn_script_name,
)

if TYPE_CHECKING:
    from .tools_assembly import ToolDef

# Set on a user-role message the host wrote itself (a picture or view a tool
# returned, a hook's line). Such a message is context for the model, not
# something the user's side said. Removed before a request.
TOOL_CONTEXT_MESSAGE_KEY = "alysis_tool_context"
# Set on a note the host writes when a turn begins (the language to answer in,
# for one). It belongs to that turn's request for as long as the request is
# being worked on. Removed before a request.
TURN_SETUP_MESSAGE_KEY = "alysis_turn_setup"
HOST_MESSAGE_KEYS = (TOOL_CONTEXT_MESSAGE_KEY, TURN_SETUP_MESSAGE_KEY, "_owl_source")


_LOG = logging.getLogger(__name__)


class RequestPhaseFailures:
    """Reports a host callback that fails to take provider request phases.

    Phases are display-only, so the request goes on either way. Keep one instance per turn: it
    logs the first failure as a warning with its traceback and later ones at debug level, so a
    callback that fails on every request is reported once a turn.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reported = False

    def report(self, phase: str) -> None:
        """Log the exception being handled. Call it from an ``except`` block."""
        with self._lock:
            first = not self._reported
            self._reported = True
        _LOG.log(
            logging.WARNING if first else logging.DEBUG,
            "The host did not take the provider request phase %r; the request continues.",
            phase,
            exc_info=True,
        )


def without_host_message_keys(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of the messages without the marks the host keeps for itself.

    A provider is never sent them: some reject a field they do not know. A message that lost its
    images when its conversation was reopened says so instead.
    """
    return [
        _with_missing_images_note(
            {key: value for key, value in message.items() if key not in HOST_MESSAGE_KEYS}
        )
        if isinstance(message, dict)
        else message
        for message in messages
    ]


def _with_missing_images_note(message: dict[str, Any]) -> dict[str, Any]:
    names = message.pop(MISSING_IMAGES_KEY, None)
    if names and isinstance(message.get("content"), str):
        message["content"] += (
            f"\n\n[Images attached to this message, not kept when the conversation was reopened: "
            f"{', '.join(names)}. You can't see them now. If they matter, ask the user to attach "
            "them again.]"
        )
    return message


def _llm_error_status_code(err: LLMError) -> int | None:
    match = re.match(r"LLM error (\d{3}):", str(err or "").strip())
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _is_fatal_non_repo_llm_error(err: LLMError) -> bool:
    status_code = _llm_error_status_code(err)
    # Provider/account and request-shape failures cannot be repaired by the
    # static clarification route. Surface them after the transport's own
    # compatibility retries instead of disguising them as a successful
    # "Could you clarify..." response.
    if status_code in {400, 401, 402, 403, 404, 422, 429}:
        return True

    msg = str(err).lower()
    markers = (
        "invalid_api_key",
        "incorrect api key",
        "api key",
        "authentication",
        "unauthorized",
        "forbidden",
        "permission denied",
        "access denied",
        "credit balance",
        "purchase credits",
        "billing",
        "insufficient_quota",
        "quota exhausted",
        "quota exceeded",
        "rate limit",
    )
    if any(marker in msg for marker in markers):
        return True

    # Recognized Alysis Code MiMo trial proxy errors (trial_expired,
    # quota_exhausted, rate_limit_exceeded, ...) must propagate so the REPL's
    # friendly-error renderer shows an actionable message, instead of being
    # swallowed into the generic "Could you clarify..." fallback. Lazy import
    # avoids an llm -> agent import cycle.
    from ..llm.openai_compat import alysis_trial_error_message

    return alysis_trial_error_message(err) is not None


def _is_stream_unsupported_error(err: LLMError) -> bool:
    msg = str(err).lower()
    mentions_stream = "stream" in msg or "sse" in msg
    unsupported = "unsupported" in msg or "not support" in msg
    bad_status = "llm error 400" in msg or "llm error 404" in msg or "llm error 422" in msg
    return mentions_stream and (unsupported or bad_status)


def _tool_schema_function_name(tool_schema: dict[str, Any]) -> str:
    if not isinstance(tool_schema, dict):
        return ""
    function = tool_schema.get("function")
    if not isinstance(function, dict):
        return ""
    return str(function.get("name") or "").strip()


def _registered_tool_schema_list(
    tool_defs: dict[str, ToolDef],
    tool_list: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not tool_defs:
        return []
    from .tool_discovery import model_visible

    canonical_by_name = {
        _tool_schema_function_name(schema): schema
        for schema in (tool.as_openai_tool() for tool in tool_defs.values() if model_visible(tool))
    }
    ordered: list[dict[str, Any]] = []
    added: set[str] = set()
    for tool_schema in tool_list or []:
        name = _tool_schema_function_name(tool_schema)
        if name not in canonical_by_name or name in added:
            continue
        ordered.append(canonical_by_name[name])
        added.add(name)
    for name, tool_schema in canonical_by_name.items():
        if name not in added:
            ordered.append(tool_schema)
    return ordered


# Sent in place of an image when the client's model is declared to read text only.
IMAGE_INPUT_UNSUPPORTED_CONTENT = (
    "[Image not sent: the selected model can't view images. If the image matters, tell the user "
    "to switch to a model that can view images, or to describe the image in text.]"
)
_IMAGE_PART_TYPES = frozenset({"image_url", "input_image", "image"})


def _without_image_parts(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace image parts with one text note per message, for the request only.

    A provider rejects the whole request when a text-only model receives an image, and the image
    stays in the history, so every later turn of that chat failed too. The session keeps its
    messages: a later switch to a model with vision still sends the image. A history without
    images comes back unchanged.
    """
    projected: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list) or not any(
            isinstance(part, dict) and part.get("type") in _IMAGE_PART_TYPES for part in content
        ):
            projected.append(message)
            continue
        parts: list[Any] = []
        noted = False
        for part in content:
            if isinstance(part, dict) and part.get("type") in _IMAGE_PART_TYPES:
                if not noted:
                    parts.append({"type": "text", "text": IMAGE_INPUT_UNSUPPORTED_CONTENT})
                    noted = True
                continue
            parts.append(part)
        projected.append({**message, "content": parts})
    return projected


def _main_agent_chat(
    *,
    client: Any,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    stream: bool,
    on_text_delta: Callable[[str], bool | None] | None,
    on_reasoning_delta: Callable[[str], None] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    cancellation_token: Any | None = None,
    tool_choice: Any | None = None,
    on_request_phase: Callable[[str], None] | None = None,
    request_phase_failures: RequestPhaseFailures | None = None,
) -> Any:
    if reads_text_only(client):
        messages = _without_image_parts(messages)
    tools = effective_tools_for_client(client, tools)
    if tools is None:
        tool_choice = None
    kwargs: dict[str, Any] = {
        "messages": messages,
        "tools": tools,
        "stream": stream,
        "on_text_delta": on_text_delta,
        "on_reasoning_delta": on_reasoning_delta,
        "temperature": temperature,
    }
    # Pass the token only when present. Signature filtering below keeps older
    # clients working without replaying a provider request after a TypeError.
    if cancellation_token is not None:
        kwargs["cancellation_token"] = cancellation_token
    if max_tokens is not None:
        # Deliberately not part of the compatibility-removal loop: a bounded
        # control-plane request must fail rather than silently become unbounded.
        kwargs["max_tokens"] = max_tokens
    if tool_choice is not None:
        kwargs["tool_choice"] = tool_choice
    compatibility_args = {
        "cancellation_token",
        "on_reasoning_delta",
        "temperature",
        "tool_choice",
    }
    try:
        parameters = inspect.signature(client.chat).parameters
    except (TypeError, ValueError):
        # Some extension callables do not expose a signature. Call exactly once
        # with the canonical contract; an incompatibility must be declared by
        # the adapter instead of guessed from exception text.
        parameters = None
    if parameters is not None and not any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    ):
        keyword_kinds = {
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        }
        for name in compatibility_args:
            parameter = parameters.get(name)
            if parameter is None or parameter.kind not in keyword_kinds:
                kwargs.pop(name, None)
    if on_request_phase is None:
        return client.chat(**kwargs)

    failures = (
        request_phase_failures if request_phase_failures is not None else RequestPhaseFailures()
    )

    def notify(phase: str) -> None:
        try:
            on_request_phase(phase)
        except Exception:
            # Display-only progress must not affect the request; report the failure instead.
            failures.report(phase)

    if on_text_delta is not None:

        def visible_delta(delta: str) -> None:
            # Only the main-turn filter explicitly acknowledges emitted text.
            if on_text_delta(delta) is True:
                notify("output_started")

        restart = getattr(on_text_delta, "stream_restart", None)
        if callable(restart):
            visible_delta.stream_restart = restart  # type: ignore[attr-defined]
        kwargs["on_text_delta"] = visible_delta
    notify("started")
    try:
        return client.chat(**kwargs)
    finally:
        notify("settled")


def _client_supports_tool_calling(client: Any) -> bool:
    return getattr(client, "supports_tool_calling", True) is not False


def _client_reasoning_or_thinking_active(client: Any) -> bool:
    for attr in ("reasoning_active", "thinking_active"):
        value = getattr(client, attr, None)
        if isinstance(value, bool):
            return value
    if getattr(client, "enable_thinking", None) is True:
        return True
    reasoning_effort = str(getattr(client, "reasoning_effort", "") or "").strip().casefold()
    return bool(reasoning_effort and reasoning_effort != "none")


def _client_supports_forced_tool_choice(client: Any) -> bool:
    return (
        getattr(client, "supports_forced_tool_choice", False) is True
        and _client_supports_tool_calling(client)
        and not _client_reasoning_or_thinking_active(client)
    )


def _function_tool_choice(tool_name: str) -> dict[str, Any]:
    return {"type": "function", "function": {"name": str(tool_name)}}


def _safe_forced_tool_choice_for_recovery(
    *,
    client: Any,
    tools: list[dict[str, Any]] | None,
    preferred_tool_names: tuple[str, ...],
) -> dict[str, Any] | None:
    if not _client_supports_forced_tool_choice(client):
        return None
    available: set[str] = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        name = _tool_schema_function_name(tool)
        if name:
            available.add(name)
    for name in preferred_tool_names:
        if name in available:
            return _function_tool_choice(name)
    return None


# ---------------------------------------------------------------------------
# Ephemeral request-message injection
# ---------------------------------------------------------------------------

# Content of a tool result the provider must see but the session never recorded: the turn
# was stopped while the call ran, or the call never started.
UNAVAILABLE_TOOL_RESULT_CONTENT = "[tool result unavailable: the call was stopped or did not run]"


def _with_tool_results_after_tool_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Put every assistant tool call's result directly after it, as providers require.

    OpenAI-compatible providers (DeepSeek, GLM, the hosted gateway) reject a request when an
    assistant message with ``tool_calls`` is not followed by one tool message per call
    ("insufficient tool messages following tool_calls message"). The tool loop appends
    controller notes right after a call's result, so in a batch of two or more calls a note
    (seen live: ``blast_radius_scope_advisory`` after the first call) lands between the
    results. Every later request of that session then fails, including the next turn's.
    A turn stopped between an assistant message and its results would leave the same gap.

    For the request only, this moves system and user messages that sit inside a batch to just
    after the batch's results, and answers calls that have no result with
    ``UNAVAILABLE_TOOL_RESULT_CONTENT``. A well-formed history comes back unchanged, so the
    order (and the provider's prompt cache) is untouched in the normal case.
    """

    out: list[dict[str, Any]] = []
    index = 0
    count = len(messages)
    while index < count:
        message = messages[index]
        index += 1
        out.append(message)
        if str(message.get("role") or "") != "assistant":
            continue
        raw_calls = message.get("tool_calls")
        if not isinstance(raw_calls, list):
            continue
        pending = list(
            dict.fromkeys(
                str(call.get("id") or "").strip()
                for call in raw_calls
                if isinstance(call, dict) and str(call.get("id") or "").strip()
            )
        )
        if not pending:
            continue
        results: list[dict[str, Any]] = []
        moved: list[dict[str, Any]] = []
        while index < count and pending:
            following = messages[index]
            role = str(following.get("role") or "")
            if role == "assistant":
                break
            if role == "tool":
                call_id = str(following.get("tool_call_id") or "").strip()
                if call_id not in pending:
                    break
                pending.remove(call_id)
                results.append(following)
            else:
                moved.append(following)
            index += 1
        out.extend(results)
        out.extend(
            {"role": "tool", "tool_call_id": call_id, "content": UNAVAILABLE_TOOL_RESULT_CONTENT}
            for call_id in pending
        )
        out.extend(moved)
    return out


def _request_messages_with_volatile_suffix(
    *,
    messages: list[dict[str, Any]],
    prefix_system_prompts: tuple[str, ...] = (),
    turn_system_prompts: list[str] | tuple[str, ...] | None = None,
    turn_user_contexts: list[str] | tuple[str, ...] | None = None,
    step_system_prompts: list[str] | tuple[str, ...] | None = None,
    turn_request: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Preserve transcript order and add transient context for this request.

    The turn's user contexts (what a host added beside the person's message) go just before
    ``turn_request``, the person's own message for this turn, so that message stays the latest
    thing the person said: a model reads the last user message as the one to answer, in its
    language. Without a request to anchor to they follow the history, as before.
    """

    cleaned_turn_system = [str(prompt or "").strip() for prompt in (turn_system_prompts or [])]
    cleaned_turn_user = [str(content or "").strip() for content in (turn_user_contexts or [])]
    cleaned_turn_user = [content for content in cleaned_turn_user if content]
    cleaned_step_system = [str(prompt or "").strip() for prompt in (step_system_prompts or [])]
    anchor = _turn_request_index(messages, turn_request) if cleaned_turn_user else None
    if anchor is not None:
        messages = [
            *messages[:anchor],
            *({"role": "user", "content": content} for content in cleaned_turn_user),
            *messages[anchor:],
        ]
        cleaned_turn_user = []
    history = without_host_message_keys(provider_history_messages(messages))
    history = _with_tool_results_after_tool_calls(history)
    if prefix_system_prompts:
        # Keep the existing startup authority first. Insert only request-wide
        # notes explicitly selected by the caller, outside the conversation.
        boundary = next(
            (
                index
                for index, message in enumerate(history)
                if message.get("role") not in {"system", "developer"}
            ),
            len(history),
        )
        history = _request_messages_with_ephemeral_system_prompts(
            messages=history, insert_index=boundary, prompts=prefix_system_prompts
        )
    return [
        *history,
        *({"role": "system", "content": prompt} for prompt in cleaned_turn_system if prompt),
        *({"role": "user", "content": content} for content in cleaned_turn_user if content),
        *({"role": "system", "content": prompt} for prompt in cleaned_step_system if prompt),
    ]


def _turn_request_index(
    messages: list[dict[str, Any]], request: dict[str, Any] | None
) -> int | None:
    """Where the turn's own user message sits: the same object, else the last equal message.

    Projections on the way here (memory receipts, offloaded reads) may copy messages, so an
    equal user message stands in for the object itself.
    """
    if not isinstance(request, dict) or request.get("role") != "user":
        return None
    for index in range(len(messages) - 1, -1, -1):
        if messages[index] is request:
            return index
    content = request.get("content")
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if (
            isinstance(message, dict)
            and message.get("role") == "user"
            and message.get("content") == content
        ):
            return index
    return None


def _request_messages_with_ephemeral_system_prompts(
    *,
    messages: list[dict[str, Any]],
    insert_index: int,
    prompts: list[str] | tuple[str, ...] | None,
) -> list[dict[str, Any]]:
    cleaned_prompts = [str(prompt or "").strip() for prompt in (prompts or [])]
    cleaned_prompts = [prompt for prompt in cleaned_prompts if prompt]
    if not cleaned_prompts:
        return list(messages)
    bounded_index = max(0, min(len(messages), insert_index))
    injected = [{"role": "system", "content": prompt} for prompt in cleaned_prompts]
    return list(messages[:bounded_index]) + injected + list(messages[bounded_index:])


def _request_messages_with_ephemeral_system_prompt_suffixes(
    *,
    messages: list[dict[str, Any]],
    prompts: list[str] | tuple[str, ...] | None,
) -> list[dict[str, Any]]:
    cleaned_prompts = [str(prompt or "").strip() for prompt in (prompts or [])]
    cleaned_prompts = [prompt for prompt in cleaned_prompts if prompt]
    if not cleaned_prompts:
        return list(messages)
    injected = [{"role": "system", "content": prompt} for prompt in cleaned_prompts]
    return list(messages) + injected


def _request_messages_with_ephemeral_user_messages(
    *,
    messages: list[dict[str, Any]],
    insert_index: int,
    contents: list[str] | tuple[str, ...] | None,
) -> list[dict[str, Any]]:
    cleaned_contents = [str(content or "").strip() for content in (contents or [])]
    cleaned_contents = [content for content in cleaned_contents if content]
    if not cleaned_contents:
        return list(messages)
    bounded_index = max(0, min(len(messages), insert_index))
    injected = [{"role": "user", "content": content} for content in cleaned_contents]
    return list(messages[:bounded_index]) + injected + list(messages[bounded_index:])


# ---------------------------------------------------------------------------
# Final-summary language rewrite
# ---------------------------------------------------------------------------


_FINAL_SUMMARY_REWRITE_SYSTEM_PROMPT = """Rewrite one successful coding-task final summary into the selected reply language/script.

Output only the rewritten summary.
Preserve technical meaning exactly.
Do not add or remove implementation claims, test claims, warnings, or blockers.
Keep file paths, code identifiers, CLI commands, config keys, JSON keys, fenced code blocks, and inline code exactly as written.
If the summary is already in the requested language/script, return it unchanged.
"""


_FENCED_CODE_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)


_REWRITE_PROTECTED_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_./:-]*[./_-][A-Za-z0-9_./:-]+\b")


def _non_repo_chat(
    *,
    client: Any,
    messages: list[dict[str, Any]],
    temperature: float,
    tools: list[dict[str, Any]] | None = None,
    stream: bool = False,
    on_text_delta: Callable[[str], None] | None = None,
    on_reasoning_delta: Callable[[str], None] | None = None,
) -> Any:
    if reads_text_only(client):
        messages = _without_image_parts(messages)
    tools = effective_tools_for_client(client, tools)
    base: dict[str, Any] = {"messages": messages, "tools": tools, "stream": stream}
    try:
        return client.chat(
            **base,
            on_text_delta=on_text_delta,
            on_reasoning_delta=on_reasoning_delta,
            temperature=temperature,
        )
    except TypeError:
        pass
    try:
        return client.chat(**base, on_text_delta=on_text_delta, temperature=temperature)
    except TypeError:
        pass
    try:
        return client.chat(**base, temperature=temperature)
    except TypeError:
        return client.chat(**base)


_ZERO_ACTIVITY_DISPOSITION_SYSTEM_PROMPT = (
    "You classify one assistant reply from a coding-agent session. The assistant "
    "made no tool calls this turn: it did not read, edit, run, or verify anything. "
    "Classify the reply text that follows as exactly one of these tokens:\n"
    "ANSWER - a direct answer, explanation, analysis, or a question back to the user.\n"
    "REFUSAL - it declines the request or reports being unable or blocked.\n"
    "WORK_CLAIM - it asserts that changes were made, a task was completed, or that "
    "tests or verification passed on this turn.\n"
    "The reply may be in any language; classify its meaning, not its wording.\n"
    "Reply with exactly one token: ANSWER, REFUSAL, or WORK_CLAIM."
)

_ZERO_ACTIVITY_DISPOSITION_TEXT_LIMIT = 6000


def _classify_zero_activity_disposition(
    *,
    client: Any,
    final_text: str,
    temperature: float = 0.0,
) -> tuple[str, str, Any, list[dict[str, Any]]]:
    """Classify a zero-tool-call candidate reply for the completion gate.

    Returns ``(disposition, source, response, messages)`` where disposition is
    ``answer`` | ``refusal`` | ``work_claim`` and source records how it was
    obtained (``llm``, ``fail_open_error``, ``fail_open_unparsed``).

    Model-based so the judgment holds in every reply language; deterministic
    English pattern matching is exactly what this check replaces. Failures fail
    open to ``answer``: in interactive chat a destroyed answer costs more than a
    rare unverified claim, and the append-only finalization invariant keeps even
    a misjudged claim non-destructive.
    """
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _ZERO_ACTIVITY_DISPOSITION_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": str(final_text or "")[:_ZERO_ACTIVITY_DISPOSITION_TEXT_LIMIT],
        },
    ]
    try:
        response = _non_repo_chat(
            client=client,
            messages=messages,
            temperature=temperature,
            tools=None,
            stream=False,
        )
    except Exception:  # noqa: BLE001 - disposition check must never crash the turn
        return "answer", "fail_open_error", None, messages
    text = str(getattr(response, "content", "") or "").upper()
    if "WORK_CLAIM" in text:
        return "work_claim", "llm", response, messages
    if "REFUSAL" in text:
        return "refusal", "llm", response, messages
    if "ANSWER" in text:
        return "answer", "llm", response, messages
    return "answer", "fail_open_unparsed", response, messages


def _extract_rewrite_protected_fragments(text: str) -> list[str]:
    fragments: list[str] = []
    seen: set[str] = set()

    def _add(fragment: str) -> None:
        candidate = str(fragment or "")
        if not candidate or candidate in seen:
            return
        seen.add(candidate)
        fragments.append(candidate)

    for fragment in _FENCED_CODE_BLOCK_RE.findall(str(text or "")):
        _add(fragment)
    for fragment in _INLINE_CODE_SPAN_RE.findall(str(text or "")):
        _add(fragment)
    for token in _REWRITE_PROTECTED_TOKEN_RE.findall(str(text or "")):
        _add(token)
    return fragments


def _rewritten_text_preserves_technical_tokens(original: str, rewritten: str) -> bool:
    if not original.strip():
        return True
    if not rewritten.strip():
        return False
    protected = _extract_rewrite_protected_fragments(original)
    return all(fragment in rewritten for fragment in protected)


def _rewrite_final_summary_for_language(
    *,
    client: Any,
    final_text: str,
    language: str = "",
    script: str = "",
    explicit_language_override: bool = False,
    record_usage: Callable[..., Any] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    clean = str(final_text or "").strip()
    if not clean:
        return clean, None

    resolved_language = _normalize_turn_language_name(language)
    resolved_script = _normalize_turn_script_name(script)
    if not (resolved_language or resolved_script):
        return clean, None
    if (
        not explicit_language_override
        and resolved_language == DEFAULT_REPLY_LANGUAGE
        and resolved_script in {"", DEFAULT_REPLY_SCRIPT}
    ):
        return clean, None

    payload: dict[str, Any] = {
        "language": resolved_language,
        "script": resolved_script,
        "explicit_language_override": explicit_language_override,
    }
    language_directive = _build_turn_language_system_message(
        resolved_language,
        resolved_script,
        explicit_language_override=explicit_language_override,
    )
    if not language_directive:
        payload.update({"status": "skipped", "reason": "no_language_directive"})
        return clean, payload

    protected_fragments = _extract_rewrite_protected_fragments(clean)
    payload["protected_fragment_count"] = len(protected_fragments)
    rewrite_messages = [
        {"role": "system", "content": _FINAL_SUMMARY_REWRITE_SYSTEM_PROMPT},
        {"role": "system", "content": language_directive},
        {
            "role": "user",
            "content": (
                "Rewrite this final assistant summary only.\n\n"
                "<assistant_summary>\n"
                f"{clean}\n"
                "</assistant_summary>"
            ),
        },
    ]
    try:
        response = _non_repo_chat(client=client, messages=rewrite_messages, temperature=0.0)
    except Exception as exc:  # noqa: BLE001
        payload.update({"status": "kept_original", "reason": "rewrite_error", "error": str(exc)})
        return clean, payload

    if record_usage is not None:
        record_usage(
            response=response,
            messages=rewrite_messages,
            tool_list=None,
            operation="final_summary_language_rewrite",
        )

    rewritten = str(getattr(response, "content", "") or "").strip()
    if not rewritten:
        payload.update({"status": "kept_original", "reason": "empty_rewrite"})
        return clean, payload
    if not _rewritten_text_preserves_technical_tokens(clean, rewritten):
        payload.update({"status": "kept_original", "reason": "protected_tokens_missing"})
        return clean, payload
    payload.update(
        {
            "status": "applied" if rewritten != clean else "unchanged",
            "reason": "rewrite_succeeded",
        }
    )
    return rewritten, payload
