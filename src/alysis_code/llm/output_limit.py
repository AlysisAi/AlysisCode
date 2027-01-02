"""Recognize a reply that the model's output limit cut off, whatever protocol returned it.

The Responses client raises LLMOutputLimitError for such a reply. The Anthropic Messages, Gemini
and chat-completions clients return it as an ordinary response, so every other caller keeps what it
got before, and raise LLMOutputLimitError only where that reply used to be an error. The agent
turn asks here, so it takes the same recovery on every protocol.
"""

from __future__ import annotations

import copy
import dataclasses
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from .metadata import ANTHROPIC_MESSAGES_PROVIDER_METADATA_KEY
from .types import LLMError, LLMResponse


def anthropic_reply_hit_output_limit(raw: Any) -> bool:
    """Whether an Anthropic Messages reply stopped at its output limit."""
    return isinstance(raw, Mapping) and str(raw.get("stop_reason") or "").strip() == "max_tokens"


def chat_completion_hit_output_limit(raw: Any) -> bool:
    """Whether a chat-completions reply stopped at its output limit (finish_reason "length")."""
    if not isinstance(raw, Mapping):
        return False
    reason = raw.get("finish_reason")  # streamed replies record it at the top level
    if reason is None:
        choices = raw.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            reason = choices[0].get("finish_reason")
    return isinstance(reason, str) and reason.strip().lower() == "length"


def gemini_reply_hit_output_limit(raw: Any) -> bool:
    """Whether a Gemini GenerateContent reply stopped at its output limit."""
    candidates = raw.get("candidates") if isinstance(raw, Mapping) else None
    candidate = candidates[0] if isinstance(candidates, list) and candidates else None
    return isinstance(candidate, Mapping) and candidate.get("finishReason") == "MAX_TOKENS"


def finished_text_blocks(content: Any) -> list[dict[str, Any]]:
    """The part of an interrupted Anthropic reply that may be replayed: its finished text.

    No tool call from it runs or is replayed (it was not finished being decided, even when its
    input happens to parse), and a thinking block cut off before its signature cannot be sent
    back; thinking is not required before an assistant message that has no tool use.
    """
    if not isinstance(content, list):
        return []
    return [
        copy.deepcopy(block)
        for block in content
        if isinstance(block, dict)
        and str(block.get("type") or "") == "text"
        and isinstance(block.get("text"), str)
        and block["text"].strip()
    ]


def _anthropic_reply_without_unfinished_parts(response: LLMResponse) -> LLMResponse:
    metadata = copy.deepcopy(response.provider_metadata) if response.provider_metadata else None
    anthropic_metadata = (
        metadata.get(ANTHROPIC_MESSAGES_PROVIDER_METADATA_KEY)
        if isinstance(metadata, dict)
        else None
    )
    if isinstance(anthropic_metadata, dict) and "content_blocks" in anthropic_metadata:
        anthropic_metadata["content_blocks"] = finished_text_blocks(
            anthropic_metadata["content_blocks"]
        )
    return dataclasses.replace(response, tool_calls=[], provider_metadata=metadata)


def response_cut_off_by_output_limit(response: Any) -> LLMResponse | None:
    """The reply reduced to what may be acted on and replayed, or None if it finished.

    None of its tool calls is kept, even one whose arguments parse: the model had not finished
    deciding on it. Anything other than an LLMResponse is left as it was.
    """
    if not isinstance(response, LLMResponse):
        return None
    raw = response.raw
    if anthropic_reply_hit_output_limit(raw):
        return _anthropic_reply_without_unfinished_parts(response)
    if gemini_reply_hit_output_limit(raw):
        # The metadata replays the reply's native parts, including the calls dropped here.
        return dataclasses.replace(response, tool_calls=[], provider_metadata=None)
    if chat_completion_hit_output_limit(raw):
        return dataclasses.replace(response, tool_calls=[])
    return None


# Sources that declare a model's output limit for the route that serves it: the person's own
# settings (env:, user:), the signed-in provider's account catalog (provider_auth:) and the
# official model list of the active provider (official_provider_model_catalog:). A table found
# by model name alone (the bundled or canonical catalogs, built-in values), a conservative
# default or the unknown-model fallback may describe the same name on another service, so it is
# never named as a request's output limit.
_DECLARED_OUTPUT_LIMIT_SOURCES = (
    "env:",
    "user:",
    "provider_auth:",
    "official_provider_model_catalog:",
)
_GUESSED_SOURCE_SUFFIX = ":conservative-default"


def declared_model_limit(model_meta: Any, field: str) -> int | None:
    """A positive limit (``max_output_tokens``, ``max_tool_count``) the serving route declares for
    this model, or None when no such source does."""
    limit = getattr(model_meta, field, None)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return None
    field_sources = getattr(model_meta, "field_sources", None)
    source = field_sources.get(field) if isinstance(field_sources, Mapping) else None
    if (
        not isinstance(source, str)
        or not source.startswith(_DECLARED_OUTPUT_LIMIT_SOURCES)
        or source.endswith(_GUESSED_SOURCE_SUFFIX)
    ):
        return None
    return limit


def declared_output_limit(model_meta: Any) -> int | None:
    """The output limit the serving route declares for this model, or None when none does."""
    return declared_model_limit(model_meta, "max_output_tokens")


def bind_request_context(client: Any, model_meta: Any) -> None:
    """Keep the resolved shared window with its route, including local overrides."""
    window = getattr(model_meta, "context_window_tokens", None)
    sources = getattr(model_meta, "field_sources", {})
    source = sources.get("context_window_tokens") or getattr(model_meta, "source", None)
    client._request_context = None
    if (
        type(window) is int
        and window > 0
        and isinstance(source, str)
        and source
        and source != "fallback"
        and not source.endswith(_GUESSED_SOURCE_SUFFIX)
    ):
        client._request_context = (client.model, getattr(client, "provider_key", None), window)


def inline_media_estimate(payload: dict[str, Any]) -> dict[str, Any]:
    """Treat inline media like data URLs in the prompt estimator, preserving the wire body."""
    history, parts = ("messages", "content") if "messages" in payload else ("contents", "parts")
    messages = payload[history]
    copy_of_messages = None
    for i, message in enumerate(messages):
        blocks = message.get(parts)
        if not isinstance(blocks, list):
            continue
        edited = None
        for j, block in enumerate(blocks):
            if not isinstance(block, dict):
                continue
            key = "source" if block.get("type") == "image" else "inlineData"
            source = block.get(key)
            if not isinstance(source, dict) or not isinstance(source.get("data"), str):
                continue
            if edited is None:
                edited = list(blocks)
            edited[j] = {**block, key: {**source, "data": "<omitted>"}}
        if edited is not None:
            if copy_of_messages is None:
                copy_of_messages = list(messages)
            copy_of_messages[i] = {**message, parts: edited}
    return payload if copy_of_messages is None else {**payload, history: copy_of_messages}


_measured_input: ContextVar[tuple[str, str | None, Callable[[], int | None]] | None] = ContextVar(
    "measured_request_input", default=None
)


@contextmanager
def measured_request_input(client: Any, measure: Callable[[], int | None]) -> Iterator[None]:
    """For the one request made inside: its size as far as the provider has counted its chat.

    Only a chat knows that of its own request. Everything else that asks the same client (a
    helper, a summary, another chat) is sent outside, and is fitted by its estimate.
    """
    token = _measured_input.set((client.model, getattr(client, "provider_key", None), measure))
    try:
        yield
    finally:
        _measured_input.reset(token)


def room_for_reply(client: Any, requested: int, input_tokens: int, window: int) -> int:
    """What the window has left for a reply by our estimate, or by the measured size of the
    request where the estimate would take from the reply and is the higher of the two.

    Text in some scripts comes out at up to twice what the provider counts. Where it counts
    more than we do, it refuses the request itself if it has to.
    """
    room = window - input_tokens
    measured = _measured_input.get()
    if (
        room >= requested
        or measured is None
        or measured[:2] != (client.model, getattr(client, "provider_key", None))
    ):
        return room
    tokens = measured[2]()
    return room if tokens is None else max(room, window - tokens)


def fit_request_output(client: Any, requested: int, input_tokens: int, *, minimum: int = 1) -> int:
    """Fit one reply to the full prompt, including any cached or continued prefix.

    Reuse the transport's estimate. Input-only plan caps do not reduce the shared
    window, and the hosted gateway still applies its own counted input bound.
    """
    context = getattr(client, "_request_context", None)
    if not context or context[:2] != (client.model, getattr(client, "provider_key", None)):
        return requested
    remaining = room_for_reply(client, requested, input_tokens, context[2])
    if remaining < minimum:
        error = LLMError("Context length exceeded. The request leaves no room for a valid reply.")
        error.provider_response_code = "context_length_exceeded"
        raise error
    return min(requested, remaining)


def plan_limited_output(client: Any, requested: int | None) -> int | None:
    """Enforce a paid ceiling even on explicit limits and retries with a larger allowance."""
    entry = getattr(client, "_plan_output_limit", None)
    if entry is None or client.provider_key != "alysis" or entry[0] != client.model:
        return requested
    return min(requested, entry[1]) if requested is not None else entry[1]


# Room one reply gets on the shared hosted route when its caller names no limit: about one reply
# in five thousand needs more.
EXPECTED_REPLY_TOKENS = 16_384


def expected_output(client: Any, limit: int | None) -> int | None:
    """What to ask the shared hosted route for when the caller named no limit.

    OpenAI's rate limits count the output a request may write, and so does the hosted gateway
    before it admits one, for all its users together: a request for a model's whole ceiling
    takes the room of many. Once a reply is cut off here, later requests ask for all of it.
    """
    if (
        limit is None
        or getattr(client, "provider_key", None) != "alysis"
        or client.model in _full_output_models(client)
    ):
        return limit
    return min(limit, EXPECTED_REPLY_TOKENS)


def allow_full_output(client: Any) -> None:
    _full_output_models(client).add(client.model)


def _full_output_models(client: Any) -> set[str]:
    """The models whose replies were cut off at the room of a short one.

    One set for a client and the copies a session makes of it (for a plan's limits, an effort,
    a compaction): a turn runs on a copy, and the chat's later turns on other copies.
    """
    models = getattr(client, "_full_output_models", None)
    if models is None:
        models = client._full_output_models = set()
    return models


def planned_output_limit(client: Any, model: str, *, stream: bool = True) -> int | None:
    """A smaller allowance known before a hosted request, scoped to this client's model."""
    if getattr(client, "provider_key", None) != "alysis" or client.model != model:
        return None
    resolve = getattr(client, "request_output_limit", None)
    return resolve(stream=stream) if callable(resolve) else None


class DeclaredOutputLimit:
    """A chat client's declared output limit, kept with the model it belongs to.

    Clients name it on every request that does not name a limit itself, so the provider never
    applies an unstated default of its own. Callers that switch a client's model in place set it
    again; a limit recorded for another model is not used.
    """

    _declared_output_limit: tuple[str, int] | None = None

    def set_declared_output_limit(self, limit: int | None) -> None:
        model = getattr(self, "model", None)
        valid = isinstance(limit, int) and not isinstance(limit, bool) and limit > 0
        self._declared_output_limit = (model, int(limit)) if valid and model else None

    def declared_output_limit_for_model(self) -> int | None:
        entry = self._declared_output_limit
        if entry is None or entry[0] != getattr(self, "model", None):
            return None
        return entry[1]


def catalogued_output_ceiling(model_meta: Any) -> int | None:
    """The model's output ceiling when a catalog states it.

    None when the registry only guessed it (the unknown-model fallback), since naming a guessed
    limit could be refused by the provider.
    """
    ceiling = getattr(model_meta, "max_output_tokens", None)
    if isinstance(ceiling, bool) or not isinstance(ceiling, int) or ceiling <= 0:
        return None
    field_sources = getattr(model_meta, "field_sources", None)
    source = (
        field_sources.get("max_output_tokens") if isinstance(field_sources, Mapping) else None
    ) or getattr(model_meta, "source", None)
    if not isinstance(source, str) or source in {"", "fallback"}:
        return None
    return ceiling
