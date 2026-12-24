"""A streamed reply that breaks off after some of it was shown (the connection drops, the provider
turns busy, the stream ends early) is asked again on every protocol once the surface has erased the
partial reply, and is never shown twice or passed off as finished."""

from __future__ import annotations

import json

import httpx
import pytest

from alysis_code.failure_category import is_provider_billing_error
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.provider_limits import ProviderRetrySettings, run_provider_limited_call
from alysis_code.llm.types import LLMError, LLMStreamInterruptedError
from alysis_code.llm_error_display import friendly_llm_error_message

BUSY = {"code": 503, "type": "overloaded_error", "message": "Overloaded"}


def _sse(*events: dict | str) -> list[bytes]:
    return [
        f"data: {event if isinstance(event, str) else json.dumps(event)}\n\n".encode()
        for event in events
    ]


def _chat(text: str) -> tuple[list[bytes], list[bytes]]:
    def chunk(delta: dict, finish: str | None = None) -> dict:
        return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    return _sse(chunk({"content": text})), _sse(chunk({}, "stop"), "[DONE]")


def _responses(text: str) -> tuple[list[bytes], list[bytes]]:
    item = {
        "id": "m",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }
    return (
        _sse(
            {
                "type": "response.output_text.delta",
                "item_id": "m",
                "output_index": 0,
                "content_index": 0,
                "delta": text,
            }
        ),
        _sse(
            {
                "type": "response.completed",
                "response": {"id": "r", "status": "completed", "output": [item]},
            }
        ),
    )


def _anthropic(text: str) -> tuple[list[bytes], list[bytes]]:
    message = {"id": "m", "type": "message", "role": "assistant", "content": []}
    return (
        _sse(
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        ),
        _sse(
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ),
    )


def _gemini(text: str) -> tuple[list[bytes], list[bytes]]:
    def chunk(text: str, **fields: str) -> dict:
        return {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, **fields}]}

    return _sse(chunk(text)), _sse(chunk("", finishReason="STOP"))


# Protocol: client, (reply, terminal events), an error event.
PROTOCOLS = {
    "chat": (OpenAICompatClient, _chat, lambda: _sse({"error": BUSY})),
    "responses": (
        OpenAIResponsesClient,
        _responses,
        lambda: _sse({"type": "response.failed", "response": {"error": BUSY}}),
    ),
    "anthropic": (
        AnthropicMessagesClient,
        _anthropic,
        lambda: _sse({"type": "error", "error": BUSY}),
    ),
    "gemini": (GeminiGenerateContentClient, _gemini, lambda: _sse({"error": BUSY})),
}


class _Stream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes], failure: Exception | None = None) -> None:
        self.chunks, self.failure = chunks, failure

    def __iter__(self):
        yield from self.chunks
        if self.failure is not None:
            raise self.failure


class _Surface:
    """A surface that can erase the reply it is showing."""

    def __init__(self) -> None:
        self.shown = ""
        self.restarts = 0

    def __call__(self, delta: str) -> None:
        self.shown += delta

    def stream_restart(self) -> None:
        self.shown = ""
        self.restarts += 1


def _ask(protocol: str, broken: _Stream, on_text_delta) -> tuple[list[int], object]:
    client_type, reply, _busy = PROTOCOLS[protocol]
    attempts: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        start, end = reply("Whole answer.")
        stream = broken if len(attempts) == 1 else _Stream(start + end)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    client = client_type(
        base_url="https://models.example.test/v1",
        api_key="test-key",
        model="test-model",
        transport=httpx.MockTransport(handler),
        provider_retry_settings=ProviderRetrySettings(max_retries=2),
        provider_sleep_fn=lambda _seconds: None,
    )
    try:
        outcome: object = client.chat(
            messages=[{"role": "user", "content": "Hi"}], stream=True, on_text_delta=on_text_delta
        )
    except LLMError as error:
        outcome = error
    return attempts, outcome


def _broken(protocol: str, how: str) -> _Stream:
    _client, reply, busy = PROTOCOLS[protocol]
    start, _end = reply("Half an")
    if how == "dropped":
        return _Stream(start, httpx.ReadError("[Errno 104] Connection reset by peer"))
    return _Stream(start + busy())


@pytest.mark.parametrize("how", ["dropped", "busy"])
@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_reply_broken_off_after_shown_text_is_asked_again(protocol: str, how: str) -> None:
    surface = _Surface()
    attempts, response = _ask(protocol, _broken(protocol, how), surface)
    assert not isinstance(response, LLMError), response
    assert response.content == "Whole answer."
    assert len(attempts) == 2
    assert (surface.shown, surface.restarts) == ("Whole answer.", 1)


@pytest.mark.parametrize("how", ["dropped", "busy"])
@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_reply_is_not_asked_again_when_nothing_can_erase_it(protocol: str, how: str) -> None:
    shown: list[str] = []
    attempts, outcome = _ask(protocol, _broken(protocol, how), shown.append)
    assert isinstance(outcome, LLMError)
    assert len(attempts) == 1
    assert shown == ["Half an"]


@pytest.mark.parametrize("shown", ["", "Half an"])
def test_gemini_reply_without_its_finish_reason_is_not_a_finished_reply(shown: str) -> None:
    """The connection closed in an orderly way after part of the reply (or before any of it)."""
    surface = _Surface()
    start = _gemini(shown)[0] if shown else []
    attempts, response = _ask("gemini", _Stream(start), surface)
    assert not isinstance(response, LLMError), response
    assert response.content == surface.shown == "Whole answer."
    assert len(attempts) == 2


# What had arrived when the stream ended without an error: nothing at all, part of the reply, or
# part of an event.
@pytest.mark.parametrize("arrived", ["nothing", "part of the reply", "part of an event"])
@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_reply_whose_stream_ends_early_is_asked_again(protocol: str, arrived: str) -> None:
    surface = _Surface()
    chunks: list[bytes] = []
    if arrived != "nothing":
        chunks = PROTOCOLS[protocol][1]("Half an")[0]
    if arrived == "part of an event":
        chunks = [*chunks, b'data: {"type": "resp']
    attempts, response = _ask(protocol, _Stream(chunks), surface)
    assert not isinstance(response, LLMError), response
    assert response.content == surface.shown == "Whole answer."
    assert len(attempts) == 2


def test_replies_that_keep_breaking_off_stop_at_the_retry_time_limit() -> None:
    """Each attempt runs a minute before its stream ends, so the attempts alone would allow it to
    go on for many minutes."""
    now = 0.0

    def call() -> None:
        nonlocal now
        now += 60.0
        raise LLMStreamInterruptedError("the stream ended")

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    with pytest.raises(LLMStreamInterruptedError):
        run_provider_limited_call(
            call=call,
            provider_key="test",
            retry_settings=ProviderRetrySettings(max_retries=20),
            operation="test",
            sleep_fn=sleep,
            clock_fn=lambda: now,
            retry_wall_clock_cap_seconds=180.0,
        )
    assert now <= 60.0 + 180.0 + 60.0


@pytest.mark.parametrize("protocol", ["chat", "responses", "anthropic"])
def test_a_drop_after_the_finished_reply_does_not_ask_again(protocol: str) -> None:
    surface = _Surface()
    start, end = PROTOCOLS[protocol][1]("Whole answer.")
    late = httpx.ReadTimeout("The read operation timed out")
    attempts, response = _ask(protocol, _Stream(start + end, late), surface)
    assert not isinstance(response, LLMError), response
    assert response.content == surface.shown == "Whole answer."
    assert (len(attempts), surface.restarts) == (1, 0)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("answer", ["sign-in page", "redirect"])
@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_web_page_instead_of_a_reply_is_named_and_not_asked_again(
    protocol: str, answer: str, stream: bool
) -> None:
    """A hotel's sign-in page, or a website at the configured address, answers the request."""
    attempts: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if answer == "redirect":
            return httpx.Response(302, headers={"location": "http://login.example.test/"})
        return httpx.Response(200, html="<!DOCTYPE html>\n<html>\n<body>Sign in</body>\n</html>\n")

    client = PROTOCOLS[protocol][0](
        base_url="https://models.example.test/v1",
        api_key="test-key",
        model="test-model",
        transport=httpx.MockTransport(handler),
        provider_retry_settings=ProviderRetrySettings(max_retries=2),
        provider_sleep_fn=lambda _seconds: None,
    )
    with pytest.raises(LLMError, match="instead of replying") as caught:
        client.chat(messages=[{"role": "user", "content": "Hi"}], stream=stream)
    assert "check the base URL" in friendly_llm_error_message(caught.value)
    assert len(attempts) == 1


# The whole reply as each protocol's one JSON document.
DOCUMENTS = {
    "chat": {
        "choices": [
            {"message": {"role": "assistant", "content": "Whole answer."}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    },
    "responses": {
        "id": "r",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Whole answer."}],
            }
        ],
        "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
    },
    "anthropic": {
        "id": "m",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": "Whole answer."}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 2},
    },
    "gemini": {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": "Whole answer."}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5},
    },
}


def _unstreamed(protocol: str, answer: dict) -> tuple[list[int], str, object]:
    attempts: list[int] = []
    shown: list[str] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(200, json=answer)

    client = PROTOCOLS[protocol][0](
        base_url="https://models.example.test/v1",
        api_key="test-key",
        model="test-model",
        transport=httpx.MockTransport(handler),
        provider_retry_settings=ProviderRetrySettings(max_retries=2),
        provider_sleep_fn=lambda _seconds: None,
    )
    try:
        outcome: object = client.chat(
            messages=[{"role": "user", "content": "Hi"}], stream=True, on_text_delta=shown.append
        )
    except LLMError as error:
        outcome = error
    return attempts, "".join(shown), outcome


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_refusal_in_plain_json_keeps_its_reason_when_a_stream_was_asked_for(protocol: str) -> None:
    attempts, _shown, error = _unstreamed(
        protocol,
        {"error": {"code": "insufficient_balance", "message": "Insufficient balance"}},
    )
    assert isinstance(error, LLMError)
    assert is_provider_billing_error(error)
    assert len(attempts) == 1


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_reply_in_plain_json_is_taken_when_a_stream_was_asked_for(protocol: str) -> None:
    attempts, shown, response = _unstreamed(protocol, DOCUMENTS[protocol])
    assert not isinstance(response, LLMError), response
    assert (len(attempts), shown, response.content) == (1, "Whole answer.", "Whole answer.")
    assert response.usage is not None and response.usage.total_tokens == 5
