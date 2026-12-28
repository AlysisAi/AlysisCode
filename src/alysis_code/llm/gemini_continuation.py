"""Bounded GenerateContent REST continuations. Cursors stay inside this call."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx

from ..cancellation import note_progress
from ..mcp import github_policy_json
from .error_metadata import apply_provider_error_metadata, stream_error_status
from .gemini_generate_content import GeminiGenerateContentClient, error_body_text
from .http_cancellation import cancellable_httpx_request, raise_if_cancelled
from .rate_limit_metadata import provider_error_detail
from .streaming import SSEFrame, iter_response_lines, iter_sse_frames
from .types import LLMError

# A 1 Mi-token window needs 103 hosted slices of 10,240. Allow shorter
# slices too, with a backstop against a peer progressing one token at a time.
MAX_HOPS = 256
_COUNTS = (
    "promptTokenCount",
    "cachedContentTokenCount",
    "candidatesTokenCount",
    "thoughtsTokenCount",
    "toolUsePromptTokenCount",
    "totalTokenCount",
)


def _frames(response: httpx.Response, stream: bool) -> Iterator[tuple[SSEFrame, dict]]:
    if not stream:
        yield (
            SSEFrame("message", ""),
            (
                github_policy_json.provider_payload(response.text, protocol="gemini")
                if github_policy_json.active()
                else response.json()
            ),
        )
        return
    for frame in iter_sse_frames(iter_response_lines(response)):
        yield (
            frame,
            (
                github_policy_json.provider_payload(frame.data, protocol="gemini")
                if github_policy_json.active()
                # Keep untrusted SSE event names and raw payloads out of diagnostics.
                else json.loads(frame.data)
            ),
        )


def _add_usage(totals: dict, usage: dict, *, continued: bool, limit: int) -> None:
    # Each stream is cumulative. Only its last reading counts toward billing.
    counts = {key: usage[key] for key in _COUNTS if key in usage}
    if any(type(n) is not int or n < 0 for n in counts.values()):
        raise LLMError("Invalid Gemini token counts")
    generated = counts.get("candidatesTokenCount", 0) + counts.get("thoughtsTokenCount", 0)
    if continued and not generated:
        raise LLMError("Gemini continuation made no progress")
    if continued or totals:
        if "promptTokenCount" not in counts:
            raise LLMError("Missing Gemini continuation usage")
        if not totals:
            totals["initialPromptTokenCount"] = counts["promptTokenCount"]
        counts.setdefault(
            "totalTokenCount",
            counts["promptTokenCount"] + counts.get("toolUsePromptTokenCount", 0) + generated,
        )
    for name, count in counts.items():
        totals[name] = totals.get(name, 0) + count
    used = totals.get("candidatesTokenCount", 0) + totals.get("thoughtsTokenCount", 0)
    if used > limit or (continued and used == limit):
        raise LLMError("Gemini exceeded the requested output allowance")


def generate(
    *,
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    request: dict[str, Any],
    hosted_model: str | None,
    stream: bool,
    accept: Callable[[SSEFrame, dict], None],
    cancellation_token: Any,
) -> dict:
    """Continue only a completed hop. Never replay a generation after a drop."""
    limit = request["generationConfig"].get("maxOutputTokens")
    if type(limit) is not int or limit <= 0:
        raise LLMError("No room for a Gemini response in the requested context")
    seen = set()
    totals: dict[str, int] = {}
    cursor = None
    for _ in range(min(limit, MAX_HOPS)):
        raise_if_cancelled(cancellation_token)
        # The full original input and total allowance remain identical. The
        # provider already has the preceding output in the encrypted cursor.
        body = dict(request, continuationToken=cursor) if cursor else request
        if hosted_model:
            body = {"model": hosted_model, "stream": True, "request": body}
        reason = None
        submitted_cursor = cursor
        cursor = None
        usage = {}
        with cancellable_httpx_request(
            client=client,
            cancellation_token=cancellation_token,
            method="POST",
            url=url,
            headers=headers,
            json=body,
            stream=stream,
        ) as response:
            if response.status_code != 200:
                response.read()
                if not submitted_cursor:
                    raise GeminiGenerateContentClient._llm_error_from_response(response)
                # The provider's message may quote the submitted cursor.
                try:
                    detail = provider_error_detail(response.json())
                except ValueError:
                    detail = {}
                raise apply_provider_error_metadata(
                    LLMError(f"Gemini generation error {response.status_code}"),
                    status=response.status_code,
                    detail=detail,
                    headers=response.headers,
                )
            for frame, data in _frames(response, stream):
                raise_if_cancelled(cancellation_token)
                if not isinstance(data, dict):
                    raise LLMError("Invalid Gemini generation frame")
                if data.get("error"):
                    # Classified by the status its fields stand for, as its HTTP twin would
                    # be, with the stream's own Retry-After.
                    detail = provider_error_detail(data)
                    status = stream_error_status(detail)
                    text = "Gemini generation failed"
                    if status and not (submitted_cursor or cursor):
                        text = f"LLM error {status}: {error_body_text(data)}"
                    raise apply_provider_error_metadata(
                        LLMError(text),
                        status=status,
                        detail=detail,
                        headers=response.headers,
                    )
                if isinstance(data.get("usageMetadata"), dict):
                    usage = data["usageMetadata"]
                candidates = data.get("candidates")
                if not candidates:
                    continue
                if (
                    reason
                    or not isinstance(candidates, list)
                    or len(candidates) != 1
                    or not isinstance(candidates[0], dict)
                    or candidates[0].get("index", 0) != 0
                ):
                    raise LLMError("Invalid Gemini candidate sequence")
                candidate = candidates[0]
                token = candidate.pop("continuationToken", None)
                finish = candidate.get("finishReason")
                if finish and finish != "FINISH_REASON_UNSPECIFIED":
                    reason = finish
                # A mid-stream checkpoint is not permission to open another
                # request. Only the terminal CONTINUATION advances this loop.
                if reason == "CONTINUATION":
                    if not isinstance(token, str) or not token.strip():
                        raise LLMError("Missing Gemini continuation token")
                    digest = hashlib.sha256(token.encode()).digest()
                    if digest in seen:
                        raise LLMError("Gemini repeated a continuation token")
                    seen.add(digest)
                    cursor = token
                accept(frame, data)
                note_progress(cancellation_token)
        raise_if_cancelled(cancellation_token)
        if reason not in ("STOP", "MAX_TOKENS", "CONTINUATION"):
            raise LLMError("Gemini generation ended without a completed candidate")
        _add_usage(totals, usage, continued=cursor is not None, limit=limit)
        if not cursor:
            return totals
    raise LLMError("Gemini continuation exceeded the request limit")
