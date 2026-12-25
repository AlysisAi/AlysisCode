"""A reply cut off part-way is asked for again on every chat protocol.

The surface erases the partial text first (the ``stream_restart`` attribute of the text
callback), so the finished reply shows once. Without that channel the call is not repeated.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.provider_limits import ProviderRetrySettings
from alysis_code.llm.types import LLMError, LLMStreamInterruptedError
from alysis_code.llm_error_display import friendly_llm_error_message

_WHOLE = "Η Αθήνα έχει 643.452 κατοίκους."
_HALF = _WHOLE[:12]


def _frames(events: list[dict[str, Any]]) -> list[bytes]:
    return [f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode() for event in events]


def _anthropic(text: str, *, complete: bool) -> list[bytes]:
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": {"id": "m", "role": "assistant", "content": []}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
    ]
    if complete:
        events += [
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
    return _frames(events)


def _gemini(text: str, *, complete: bool) -> list[bytes]:
    candidate: dict[str, Any] = {"content": {"role": "model", "parts": [{"text": text}]}}
    if complete:
        candidate["finishReason"] = "STOP"
    return _frames([{"candidates": [candidate]}])


def _compat(text: str, *, complete: bool) -> list[bytes]:
    frames = _frames([{"choices": [{"index": 0, "delta": {"content": text}}]}])
    return [*frames, b"data: [DONE]\n\n"] if complete else frames


def _responses(text: str, *, complete: bool) -> list[bytes]:
    message = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }
    events: list[dict[str, Any]] = [
        {
            "type": "response.output_text.delta",
            "output_index": 0,
            "content_index": 0,
            "delta": text,
        }
    ]
    if complete:
        response = {"id": "r", "status": "completed", "output": [message]}
        events.append({"type": "response.completed", "response": response})
    return _frames(events)


_PROTOCOLS = [
    pytest.param(AnthropicMessagesClient, "claude-sonnet-4-6", _anthropic, id="claude"),
    pytest.param(GeminiGenerateContentClient, "gemini-3-flash", _gemini, id="gemini"),
    pytest.param(OpenAICompatClient, "some-model", _compat, id="chat-completions"),
    pytest.param(OpenAIResponsesClient, "gpt-model", _responses, id="responses"),
]


class _Body(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes], *, dropped: bool) -> None:
        self._chunks = chunks
        self._dropped = dropped

    def __iter__(self) -> Iterator[bytes]:
        yield from self._chunks
        if self._dropped:
            raise httpx.RemoteProtocolError(
                "peer closed connection without sending complete message body "
                "(incomplete chunked read)"
            )


def _client(client_type: Any, model: str, bodies: list[_Body], requests: list[Any]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = bodies[min(len(requests), len(bodies)) - 1]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)

    return client_type(
        base_url="https://example.com/v1",
        api_key="test",
        model=model,
        transport=httpx.MockTransport(handler),
        provider_retry_settings=ProviderRetrySettings(max_retries=1),
        provider_sleep_fn=lambda _seconds: None,
    )


@pytest.mark.parametrize("dropped", [True, False], ids=["connection-dropped", "ended-early"])
@pytest.mark.parametrize(("client_type", "model", "body"), _PROTOCOLS)
def test_a_reply_cut_off_after_shown_text_is_erased_and_asked_again(
    client_type: Any, model: str, body: Any, dropped: bool
) -> None:
    requests: list[Any] = []
    shown: list[str] = []

    def on_text_delta(delta: str) -> None:
        shown.append(delta)

    on_text_delta.stream_restart = shown.clear  # type: ignore[attr-defined]
    client = _client(
        client_type,
        model,
        [
            _Body(body(_HALF, complete=False), dropped=dropped),
            _Body(body(_WHOLE, complete=True), dropped=False),
        ],
        requests,
    )

    response = client.chat(
        messages=[{"role": "user", "content": "Πόσοι;"}], stream=True, on_text_delta=on_text_delta
    )

    assert response.content == _WHOLE
    assert "".join(shown) == _WHOLE
    assert len(requests) == 2


@pytest.mark.parametrize("dropped", [True, False], ids=["connection-dropped", "ended-early"])
@pytest.mark.parametrize(("client_type", "model", "body"), _PROTOCOLS)
def test_a_cut_off_reply_is_an_error_when_the_shown_text_cannot_be_erased(
    client_type: Any, model: str, body: Any, dropped: bool
) -> None:
    requests: list[Any] = []
    shown: list[str] = []
    client = _client(
        client_type, model, [_Body(body(_HALF, complete=False), dropped=dropped)], requests
    )

    with pytest.raises(LLMError):
        client.chat(
            messages=[{"role": "user", "content": "Πόσοι;"}],
            stream=True,
            on_text_delta=shown.append,
        )

    assert shown == [_HALF]
    assert len(requests) == 1


@pytest.mark.parametrize(("client_type", "model", "body"), _PROTOCOLS)
def test_a_failing_surface_does_not_ask_the_provider_again(
    client_type: Any, model: str, body: Any
) -> None:
    requests: list[Any] = []

    def on_text_delta(_delta: str) -> None:
        raise ConnectionResetError("the window went away")

    on_text_delta.stream_restart = lambda: None  # type: ignore[attr-defined]
    client = _client(
        client_type, model, [_Body(body(_WHOLE, complete=True), dropped=False)], requests
    )

    with pytest.raises(LLMError):
        client.chat(
            messages=[{"role": "user", "content": "Πόσοι;"}],
            stream=True,
            on_text_delta=on_text_delta,
        )
    assert len(requests) == 1


def test_claude_tool_arguments_that_are_not_json_are_asked_for_again() -> None:
    def body(arguments: str) -> _Body:
        events = [
            {"type": "message_start", "message": {"id": "m", "role": "assistant", "content": []}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "t", "name": "fs_write", "input": {}},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": arguments},
            },
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
            {"type": "message_stop"},
        ]
        return _Body(_frames(events), dropped=False)

    requests: list[Any] = []
    bodies = [body('{"path": "Αναφορά.md", '), body('{"path": "Αναφορά.md"}')]
    client = _client(AnthropicMessagesClient, "claude-sonnet-4-6", bodies, requests)
    response = client.chat(messages=[{"role": "user", "content": "Γράψε"}], stream=True)
    assert [call.arguments for call in response.tool_calls] == [{"path": "Αναφορά.md"}]
    assert len(requests) == 2

    client = _client(AnthropicMessagesClient, "claude-sonnet-4-6", bodies[:1], [])
    with pytest.raises(LLMStreamInterruptedError, match="malformed tool input JSON") as caught:
        client.chat(messages=[{"role": "user", "content": "Γράψε"}], stream=True)
    # The connection was fine, so nobody is sent to check their network.
    shown = friendly_llm_error_message(caught.value)
    assert "could not be read" in shown and "etwork" not in shown


@pytest.mark.parametrize(("client_type", "model", "body"), _PROTOCOLS)
def test_a_reply_with_no_content_at_all_is_asked_for_again(
    client_type: Any, model: str, body: Any
) -> None:
    requests: list[Any] = []
    bodies = [_Body([], dropped=False), _Body(body(_WHOLE, complete=True), dropped=False)]
    client = _client(client_type, model, bodies, requests)

    response = client.chat(messages=[{"role": "user", "content": "Πόσοι;"}], stream=True)

    assert response.content == _WHOLE
    assert len(requests) == 2


@pytest.mark.parametrize("code", ["server_is_overloaded", "slow_down", "server_error"])
def test_an_overloaded_responses_server_is_asked_again(code: str) -> None:
    failed = {
        "type": "response.failed",
        "response": {"id": "r", "status": "failed", "error": {"code": code, "message": "Busy"}},
    }
    requests: list[Any] = []
    bodies = [
        _Body(_frames([failed]), dropped=False),
        _Body(_responses(_WHOLE, complete=True), dropped=False),
    ]
    client = _client(OpenAIResponsesClient, "gpt-model", bodies, requests)

    response = client.chat(messages=[{"role": "user", "content": "Πόσοι;"}], stream=True)

    assert response.content == _WHOLE
    assert len(requests) == 2


@pytest.mark.parametrize("stream", [True, False])
def test_a_request_the_provider_blocked_says_so_and_is_not_repeated(stream: bool) -> None:
    blocked = {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}
    requests: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if stream:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"".join(_frames([blocked])),
            )
        return httpx.Response(200, json=blocked)

    client = GeminiGenerateContentClient(
        base_url="https://example.com/v1",
        api_key="test",
        model="gemini-3-flash",
        transport=httpx.MockTransport(handler),
        provider_retry_settings=ProviderRetrySettings(max_retries=1),
        provider_sleep_fn=lambda _seconds: None,
    )
    with pytest.raises(LLMError, match=r"blocked this request.*PROHIBITED_CONTENT"):
        client.chat(messages=[{"role": "user", "content": "Πόσοι;"}], stream=stream)
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("client_type", "model", "reply"),
    [
        pytest.param(
            AnthropicMessagesClient,
            "claude-sonnet-4-6",
            {
                "role": "assistant",
                "content": [{"type": "text", "text": _WHOLE}],
                "stop_reason": "end_turn",
            },
            id="claude",
        ),
        pytest.param(
            GeminiGenerateContentClient,
            "gemini-3-flash",
            {"candidates": [{"content": {"parts": [{"text": _WHOLE}]}, "finishReason": "STOP"}]},
            id="gemini",
        ),
        pytest.param(
            OpenAIResponsesClient,
            "gpt-model",
            {
                "id": "r",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": _WHOLE}],
                    }
                ],
            },
            id="responses",
        ),
    ],
)
def test_a_whole_reply_to_a_streaming_request_is_used(
    client_type: Any, model: str, reply: dict[str, Any]
) -> None:
    shown: list[str] = []
    client = client_type(
        base_url="https://example.com/v1",
        api_key="test",
        model=model,
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=reply)),
        provider_retry_settings=ProviderRetrySettings(max_retries=0),
    )
    response = client.chat(
        messages=[{"role": "user", "content": "Πόσοι;"}], stream=True, on_text_delta=shown.append
    )
    assert response.content == _WHOLE
    assert shown == [_WHOLE]
