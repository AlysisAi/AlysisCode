"""A busy or failing provider that says so inside a stream that began with HTTP 200 is treated
like the same refusal sent as an HTTP status, on the native Gemini and Anthropic routes too:
retried within the budget, and named as busy (not unknown) once no retry is left."""

from __future__ import annotations

import json

import httpx
import pytest

from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.provider_limits import ProviderRetrySettings
from alysis_code.llm.types import LLMError


def _sse(data: dict, event: str | None = None) -> bytes:
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def _gemini_answer() -> bytes:
    return _sse(
        {
            "candidates": [
                {"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}
            ],
            "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1},
        }
    )


def _anthropic_answer() -> bytes:
    message = {
        "id": "m1",
        "type": "message",
        "role": "assistant",
        "model": "test-model",
        "content": [],
        "stop_reason": None,
        "usage": {"input_tokens": 3, "output_tokens": 0},
    }
    return b"".join(
        [
            _sse({"type": "message_start", "message": message}, "message_start"),
            _sse(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                "content_block_start",
            ),
            _sse(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "ok"},
                },
                "content_block_delta",
            ),
            _sse({"type": "content_block_stop", "index": 0}, "content_block_stop"),
            _sse(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 1},
                },
                "message_delta",
            ),
            _sse({"type": "message_stop"}, "message_stop"),
        ]
    )


ROUTES = {
    "gemini": (
        lambda **kw: GeminiGenerateContentClient(
            base_url="https://generativelanguage.googleapis.com/v1beta", model="test-model", **kw
        ),
        lambda error: _sse({"error": error}),
        _gemini_answer,
    ),
    "anthropic": (
        lambda **kw: AnthropicMessagesClient(
            base_url="https://api.anthropic.com/v1", model="test-model", **kw
        ),
        lambda error: _sse({"type": "error", "error": error}, "error"),
        _anthropic_answer,
    ),
}

BUSY = [
    # The hosted gateway's own code, on any route.
    ({"type": "hosted_capacity_exceeded", "code": "hosted_capacity_exceeded"}, 429),
    # Each provider's own busy and outage words.
    ({"type": "rate_limit_error"}, 429),
    ({"type": "overloaded_error"}, 503),
    ({"code": 429, "status": "RESOURCE_EXHAUSTED"}, 429),
]
MESSAGES = ["Busy right now.", "Οι λογαριασμοί είναι απασχολημένοι.", "托管账户繁忙。"]


def _client(route: str, error: dict, retries: int):
    make, refusal, answer = ROUTES[route]
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = refusal(error) if len(requests) == 1 else answer()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    client = make(
        api_key="test-not-a-real-key",
        transport=httpx.MockTransport(handler),
        provider_retry_settings=ProviderRetrySettings(max_retries=retries),
        provider_sleep_fn=lambda _: None,
    )
    return client, requests


def _chat(client):
    return client.chat(messages=[{"role": "user", "content": "γεια"}], stream=True)


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize(("error", "status"), BUSY)
@pytest.mark.parametrize("message", MESSAGES)
def test_a_busy_refusal_in_a_started_stream_is_retried_like_its_http_twin(
    route, error, status, message
):
    client, requests = _client(route, {**error, "message": message}, retries=1)
    assert _chat(client).content == "ok"
    assert len(requests) == 2


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize(("error", "status"), BUSY)
def test_once_no_retry_is_left_the_owl_names_the_cause(route, error, status):
    from alysis_code.owls_failures import exception_facts, model_cause

    client, requests = _client(route, {**error, "message": MESSAGES[1]}, retries=0)
    with pytest.raises(LLMError) as raised:
        _chat(client)
    facts = exception_facts(raised.value, structured=True)
    assert facts["status"] == status
    assert model_cause(facts, "plan").value in {"providerRateLimited", "providerOutage"}
    assert MESSAGES[1] not in repr(facts)
