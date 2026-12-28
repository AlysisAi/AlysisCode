"""A network drop while an owl's reply is arriving.

The connection can end cleanly (a proxy or gateway closes the body) or break (Wi-Fi changes, the
computer sleeps). Either way the reply never finished and nothing in it was used, so the owl asks
again, whatever protocol its AI speaks, and what was already shown is erased first.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator

import httpx
import pytest

from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.provider_limits import ProviderRetrySettings, owl_provider_retry_scope
from alysis_code.llm.types import LLMError, LLMStreamNoProgressError
from alysis_code.owls_failures import ErrorCause, exception_facts, model_cause

PARTIAL, FULL = "Ο δήμαρχος ", "Ο δήμαρχος είναι ο Στέλιος Αγγελούδης. 🦉"


def _sse(*events: dict, named: bool = True) -> list[bytes]:
    return [
        (f"event: {e['type']}\n" if named else "").encode() + f"data: {json.dumps(e)}\n\n".encode()
        for e in events
    ]


def _chat(text: str, *, ends: bool) -> list[bytes]:
    body = _sse({"choices": [{"index": 0, "delta": {"content": text}}]}, named=False)
    return [*body, b"data: [DONE]\n\n"] if ends else body


def _anthropic(text: str, *, ends: bool) -> list[bytes]:
    start = {"id": "m", "role": "assistant", "content": [], "usage": {"input_tokens": 1}}
    events: list[dict] = [
        {"type": "message_start", "message": start},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
    ]
    if ends:
        stop = {"stop_reason": "end_turn"}
        events += [
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": stop, "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
    return _sse(*events)


def _responses(text: str, *, ends: bool) -> list[bytes]:
    item = {"id": "i", "type": "message", "role": "assistant"}
    done = {**item, "content": [{"type": "output_text", "text": text, "annotations": []}]}
    where = {"item_id": "i", "output_index": 0, "content_index": 0}
    events: list[dict] = [
        {"type": "response.created", "response": {"id": "r", "status": "in_progress"}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "content": []},
        },
        {"type": "response.output_text.delta", **where, "delta": text},
    ]
    if ends:
        response = {"id": "r", "status": "completed", "output": [done]}
        events.append({"type": "response.completed", "response": response})
    return _sse(*events)


class _Body(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes], error: Exception | None) -> None:
        self.chunks, self.error = chunks, error

    def __iter__(self) -> Iterator[bytes]:
        yield from self.chunks
        if self.error is not None:
            raise self.error


PROTOCOLS: list[tuple[type, Callable[..., list[bytes]]]] = [
    (OpenAICompatClient, _chat),
    (AnthropicMessagesClient, _anthropic),
    (OpenAIResponsesClient, _responses),
]
ENDINGS: list[Callable[[], Exception | None]] = [
    lambda: None,
    lambda: httpx.RemoteProtocolError("peer closed connection"),
    lambda: httpx.ReadError("[Errno 104] Connection reset by peer"),
]


def _client(kind: type, handler: Callable[[httpx.Request], httpx.Response]):
    return kind(
        base_url="https://provider.example/v1",
        api_key="test-key",
        model="some-model",
        transport=httpx.MockTransport(handler),
        provider_retry_settings=ProviderRetrySettings(max_retries=3),
        provider_sleep_fn=lambda _seconds: None,
    )


@pytest.mark.parametrize("ending", ENDINGS, ids=["closed", "broken", "reset"])
@pytest.mark.parametrize(("kind", "body"), PROTOCOLS, ids=["chat", "anthropic", "responses"])
def test_an_owls_reply_cut_off_by_the_network_is_asked_again(kind, body, ending) -> None:
    attempts = 0
    shown: list[str] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        stream = (
            _Body(body(PARTIAL, ends=False), ending())
            if attempts == 1
            else _Body(body(FULL, ends=True), None)
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    def on_text_delta(delta: str) -> None:
        shown.append(delta)

    on_text_delta.stream_restart = shown.clear  # type: ignore[attr-defined]
    with owl_provider_retry_scope(True):
        reply = _client(kind, handler).chat(
            messages=[{"role": "user", "content": "Ποιος είναι ο δήμαρχος Θεσσαλονίκης;"}],
            stream=True,
            on_text_delta=on_text_delta,
        )
    assert attempts == 2
    assert reply.content == FULL
    assert "".join(shown) == FULL


@pytest.mark.parametrize("ending", ENDINGS, ids=["closed", "broken", "reset"])
@pytest.mark.parametrize(("kind", "body"), PROTOCOLS, ids=["chat", "anthropic", "responses"])
def test_a_connection_that_keeps_dropping_is_said_as_one(kind, body, ending) -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        stream = _Body(body(PARTIAL, ends=False), ending())
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    with owl_provider_retry_scope(True), pytest.raises(LLMError) as raised:
        _client(kind, handler).chat(messages=[{"role": "user", "content": "γεια"}], stream=True)
    assert attempts == 3
    facts = exception_facts(raised.value, structured=True)
    assert model_cause(facts, "plan") == ErrorCause.OFFLINE


def test_a_model_that_goes_silent_is_said_as_a_timeout() -> None:
    facts = exception_facts(LLMStreamNoProgressError("no payload"), structured=True)
    assert model_cause(facts, "key") == ErrorCause.TIMEOUT
