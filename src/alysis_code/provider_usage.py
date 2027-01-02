"""Provider response readings for display, independent of budgeting estimates."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .llm.types import LLMUsage, UsageConfidence, UsageSource
from .session_store import read_session_events
from .taken_out_files import without_files_taken_out
from .usage_tracker import RequestContextMeasurement, usage_context_from_client_response

_COUNTS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "uncached_tokens",
    "reasoning_tokens",
)


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _continued_prompt(scope: str, initial: Any, counts: dict) -> dict[str, int]:
    prompt = _count(initial)
    if (
        scope == "interaction"
        and prompt is not None
        and counts["input_tokens"] is not None
        and prompt <= counts["input_tokens"]
        and counts["output_tokens"] is not None
    ):
        return {"initial_prompt_tokens": prompt}
    return {}


def _validated_input_breakdown(value: Any, total: int | None) -> dict[str, int] | None:
    if not isinstance(value, Mapping) or total is None:
        return None
    counts = {key: _count(value.get(key)) for key in ("instructions", "tools", "conversation")}
    if any(count is None for count in counts.values()) or sum(counts.values()) != total:
        return None
    return counts


def _provider_input_breakdown(usage: LLMUsage) -> dict[str, int] | None:
    """Read observed per-field attribution without estimating or retaining item IDs.

    Some Responses routes report this optional shape. Require a complete partition
    matching the provider input total; absent or inconsistent attribution stays
    unavailable. Nested item/content counts overlap and must not be added twice.
    """
    raw = usage.raw_provider_usage
    attribution = raw.get("attribution") if isinstance(raw, Mapping) else None
    if usage.input_tokens_scope != "request" or not isinstance(attribution, Mapping):
        return None
    fields, items = attribution.get("request_fields"), attribution.get("items")
    if not isinstance(fields, Mapping) or not isinstance(items, Mapping):
        return None
    item_counts = [
        _count(item.get("input_tokens")) if isinstance(item, Mapping) else None
        for item in items.values()
    ]
    if any(count is None for count in item_counts):
        return None
    counts = {"conversation": sum(item_counts)}
    for name in ("instructions", "tools"):
        field = fields.get(name)
        counts[name] = _count(field.get("input_tokens")) if isinstance(field, Mapping) else None
    return _validated_input_breakdown(counts, _count(usage.prompt_tokens))


def usage_route(client: Any) -> str:
    # A digest only; never persist credentials, URLs or account identifiers here.
    identity = getattr(client, "route_identity", None)
    values = [getattr(client, key, None) for key in ("model", "base_url", "provider_key")]
    values += [
        getattr(identity, key, None)
        for key in (
            "protocol",
            "profile_name",
            "auth_provider",
            "credential_scope",
            "routing_headers",
            "routing_fields",
        )
    ]
    return hashlib.sha256(json.dumps(values, default=str).encode()).hexdigest()


def capture_provider_usage(usage: LLMUsage | None, *, client: Any) -> dict[str, Any] | None:
    if not isinstance(usage, LLMUsage) or usage.source != UsageSource.PROVIDER_RESPONSE:
        return None
    if usage.confidence == UsageConfidence.ESTIMATED:
        return None
    usage = usage.normalized()
    counts = dict(
        zip(
            _COUNTS,
            map(
                _count,
                (
                    usage.prompt_tokens,
                    usage.completion_tokens,
                    usage.total_tokens,
                    usage.cache_read_tokens,
                    usage.cache_creation_input_tokens,
                    usage.input_tokens_uncached,
                    usage.reasoning_tokens,
                ),
            ),
            strict=True,
        )
    )
    if all(value is None for value in counts.values()):
        return None
    breakdown = _provider_input_breakdown(usage)
    return {
        **counts,
        "uncached_derived": usage.input_tokens_uncached_derived,
        "input_scope": usage.input_tokens_scope,
        **_continued_prompt(usage.input_tokens_scope, usage.initial_prompt_tokens, counts),
        "model": str(getattr(client, "model", "")),
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "route_id": usage_route(client),
        **({"input_breakdown": breakdown} if breakdown is not None else {}),
    }


def validate_provider_usage(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not isinstance(value.get("model"), str):
        return None
    try:
        datetime.fromisoformat(value["measured_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(value.get("route_id"), str) or value.get("input_scope") not in {
        "request",
        "interaction",
    }:
        return None
    counts = {key: _count(value.get(key)) for key in _COUNTS}
    if all(count is None for count in counts.values()):
        return None
    breakdown = _validated_input_breakdown(value.get("input_breakdown"), counts["input_tokens"])
    return {
        **counts,
        **{key: value[key] for key in ("model", "measured_at", "route_id", "input_scope")},
        **_continued_prompt(value["input_scope"], value.get("initial_prompt_tokens"), counts),
        "uncached_derived": value.get("uncached_derived") is True,
        **(
            {"input_breakdown": breakdown}
            if breakdown is not None and value["input_scope"] == "request"
            else {}
        ),
    }


def session_provider_usage(session: Any) -> dict[str, Any] | None:
    reading = validate_provider_usage(getattr(session, "last_provider_usage", None))
    if reading is None or reading["route_id"] != usage_route(getattr(session, "client", None)):
        return None
    return {key: value for key, value in reading.items() if key != "route_id"}


def restore_provider_usage(
    session: Any, path: Path, history: list[dict[str, Any]] | None = None
) -> None:
    """Restore the recorded reading, never recount a reconstructed conversation.

    ``history`` holds the events the chat was rebuilt from, where these aren't the log as it is."""
    try:
        events = list(read_session_events(path))
    except OSError:
        return
    session.last_provider_usage, _ = _last_reading(events)
    # What left the chat took the readings of its requests along: they counted it.
    history = without_files_taken_out(events if history is None else history)
    session.request_context_measurement = _reopened_measurement(session, history)


def _last_reading(
    events: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The last reading in a log, and the events after it."""
    for at in range(len(events) - 1, -1, -1):
        payload = events[at].get("payload")
        if events[at].get("type") == "llm_usage" and isinstance(payload, dict):
            reading = validate_provider_usage(payload.get("provider_context"))
            if reading is not None:
                return reading, events[at + 1 :]
    return None, []


def _uncounted_messages(history: list[dict[str, Any]], since: list[dict[str, Any]]) -> int | None:
    """How many messages the chat got after the last reading and its answer: results of tools, a
    message of the person, an answer that was broken off. None when the chat was shortened or
    cleared since, so that the reading is about another history."""
    from .cli_impl.commands.chat_resume_helpers import (
        _CHAT_MODEL_HISTORY_BOUNDARY_EVENTS,
        _load_chat_resume_messages,
    )
    from .memory_evidence import HISTORY_KEY

    def replayed(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        messages = _load_chat_resume_messages(None, event_records=events, turn_context=True)
        # The receipts of what the answers remembered stand before the chat and are never sent.
        return [message for message in messages if HISTORY_KEY not in message]

    if any(event.get("type") in _CHAT_MODEL_HISTORY_BOUNDARY_EVENTS for event in since):
        return None
    snapshots = {
        id(event) for event in since if event.get("type") == "conversation_summary_updated"
    }
    noted = 0
    if snapshots:
        # A chat that is only opened again is written down whole as well (session.resume), with
        # what the engine notes at its end. Then the messages before are all still there.
        since = [event for event in since if id(event) not in snapshots]
        said = replayed([event for event in history if id(event) not in snapshots])
        now = replayed(history)
        if [*map(_said, now[: len(said)])] != [*map(_said, said)]:
            return None
        noted = len(now) - len(said)
    added = replayed(since)
    # The answer itself is in the reading, and is written down first.
    answered = bool(added) and added[0].get("role") == "assistant"
    return len(added) - answered + noted


def _said(message: dict[str, Any]) -> list[Any]:
    return [message.get(key) for key in ("role", "content", "tool_calls", "tool_call_id")]


def _reopened_measurement(
    session: Any, history: list[dict[str, Any]]
) -> RequestContextMeasurement | None:
    """What the provider counted for the chat before it was opened again: its last request and the
    answer to it. Without it the first request goes by the local count alone, which can be so far
    above that a chat is shortened long before it has to be."""
    reading, since = _last_reading(history)
    client = getattr(session, "client", None)
    messages = list(getattr(session, "messages", None) or [])
    if (
        reading is None
        or not messages
        or reading["input_scope"] != "request"
        or not reading["input_tokens"]
        or reading["route_id"] != usage_route(client)
    ):
        return None
    uncounted = _uncounted_messages(history, since)
    if uncounted is None or uncounted >= len(messages):
        return None
    messages = messages[: len(messages) - uncounted]
    generated = reading["output_tokens"] or 0
    context = usage_context_from_client_response(client=client, response=None, operation="main_llm")
    return RequestContextMeasurement(
        input_tokens=reading["input_tokens"],
        generated_tokens=generated,
        # The history as it was counted is gone, so what comes is taken at its local estimate.
        anchor_estimate_tokens=reading["input_tokens"],
        source=UsageSource.PROVIDER_RESPONSE.value,
        confidence=UsageConfidence.ESTIMATED.value,
        requested_model=client.model,
        provider_key=context["provider_key"],
        protocol=context["protocol"],
        base_url_host=context["base_url_host"],
        persistent_message_signatures=RequestContextMeasurement.history_signatures(
            messages, len(messages) - 1 if generated else None
        ),
    )
