"""A refusal inside a stream that began with HTTP 200 keeps the stream's own Retry-After header,
on both OpenAI routes: a retry waits at least that long, and an owl that can't wait that long
stops at once instead of asking again a second and four seconds later."""

from __future__ import annotations

import json

import httpx
import pytest

from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.provider_limits import ProviderRetrySettings, owl_provider_retry_scope
from alysis_code.llm.types import LLMError

REFUSAL = {"code": "hosted_capacity_exceeded", "message": "Τα μοντέλα είναι απασχολημένα."}


def _compat_refusal() -> bytes:
    return b": ping\n\ndata: " + json.dumps({"error": REFUSAL}).encode() + b"\n\n"


def _compat_answer() -> bytes:
    return b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'


def _responses_event(kind: str, data: dict) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode()


def _responses_refusal() -> bytes:
    return _responses_event("error", REFUSAL)


def _responses_answer() -> bytes:
    return _responses_event(
        "response.completed",
        {
            "response": {
                "id": "r1",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }
                ],
            }
        },
    )


ROUTES = {
    "chat_completions": (OpenAICompatClient, _compat_refusal, _compat_answer),
    "responses": (OpenAIResponsesClient, _responses_refusal, _responses_answer),
}


def _client(route: str, retry_after: str | None, max_delay: float):
    make, refusal, answer = ROUTES[route]
    requests: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        headers = {"content-type": "text/event-stream"}
        if len(requests) == 1 and retry_after is not None:
            headers["retry-after"] = retry_after
        body = refusal() if len(requests) == 1 else answer()
        return httpx.Response(200, headers=headers, content=body)

    client = make(
        base_url="https://example.invalid/v1",
        api_key="test-not-a-real-key",
        model="test-model",
        transport=httpx.MockTransport(handler),
        provider_retry_settings=ProviderRetrySettings(max_retries=1, max_delay_seconds=max_delay),
        provider_sleep_fn=sleeps.append,
        provider_random_fn=lambda: 0.5,
    )
    return client, requests, sleeps


def _chat(client):
    return client.chat(messages=[{"role": "user", "content": "γεια"}], stream=True)


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_a_retry_waits_at_least_what_the_streams_own_header_asked(route):
    client, requests, sleeps = _client(route, "45", max_delay=120.0)
    assert _chat(client).content == "ok"
    assert len(requests) == 2
    assert sleeps and sleeps[0] >= 45


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_an_owl_that_cannot_wait_that_long_stops_without_asking_again(route):
    client, requests, sleeps = _client(route, "60", max_delay=120.0)
    with owl_provider_retry_scope(True), pytest.raises(LLMError) as raised:
        _chat(client)
    assert len(requests) == 1
    assert sleeps == []
    assert getattr(raised.value, "provider_retry_after", 0) == 60


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_without_a_header_an_owl_still_retries_soon(route):
    client, requests, sleeps = _client(route, None, max_delay=120.0)
    with owl_provider_retry_scope(True):
        assert _chat(client).content == "ok"
    assert len(requests) == 2
    assert sleeps and sleeps[0] < 20
