from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from alysis_code.agent.session import create_session
from alysis_code.config import AppConfig
from alysis_code.llm.anthropic_messages import (
    AnthropicMessagesClient,
    _anthropic_messages_from_messages,
)
from alysis_code.llm.base import require_omitted_reasoning_display
from alysis_code.llm.metadata import (
    PROVIDER_METADATA_KEY,
    REQUEST_CONTEXT_MESSAGE_KEY,
    REQUEST_ONLY_MESSAGE_KEY,
    assistant_message_from_response,
    attach_provider_metadata_to_assistant_message,
    stamp_provider_metadata_for_route,
    strip_provider_metadata_from_message,
)
from alysis_code.llm.provider_limits import ProviderRetrySettings, owl_provider_retry_scope
from alysis_code.llm.request_plan import LLMRequestPlan, RequestCachePlan
from alysis_code.llm.types import LLMError
from alysis_code.provider_telemetry import (
    last_provider_call_summary,
    reset_provider_telemetry_for_tests,
)
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_reopen import reopen_session
from alysis_code.surface import NoopSurface


def _client(transport: httpx.BaseTransport) -> AnthropicMessagesClient:
    # Retries still happen; the backoff between them just doesn't wait real time.
    return AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        transport=transport,
        provider_sleep_fn=lambda _seconds: None,
    )


@pytest.mark.parametrize("role", ["system", "developer"])
def test_controller_continuation_is_not_sent_as_assistant_prefill(role):
    messages = [
        {"role": "user", "content": "Fix the issue."},
        {"role": "assistant", "content": "The change is ready."},
        {"role": role, "content": "Verify the change before finalizing."},
    ]
    system, wire, _ = _anthropic_messages_from_messages(messages)
    assert system == "Verify the change before finalizing."
    assert wire[-1] == {
        "role": "user",
        "content": [{"type": "text", "text": "Continue following the instructions above."}],
    }
    assert wire[-2]["content"] == [{"type": "text", "text": "The change is ready."}]
    assert len(messages) == 3  # Wire normalization must not change durable history.


def test_cache_breakpoint_stays_at_startup_instructions_when_step_notes_change() -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 60})
        return httpx.Response(
            200,
            json={
                "id": "msg_done",
                "model": "claude-haiku-5-5",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://claude.example.com/v1",
        api_key="test-key",
        model="claude-haiku-5-5",
        prompt_cache_control_enabled=True,
        transport=httpx.MockTransport(handler),
    )
    history = [
        {"role": "system", "content": "Stable startup instructions."},
        {"role": "developer", "content": "Always preserve tool permissions."},
        {"role": "user", "content": "Ποια αποθέματα έχουν αλλάξει;"},
    ]
    client.chat(messages=history)
    client.chat(messages=[*history, {"role": "system", "content": "Check the latest snapshot."}])
    client.count_input_tokens(
        messages=[*history, {"role": "developer", "content": "Verify both inventory sources."}]
    )
    marked_note = {
        "type": "text",
        "text": "Check the latest snapshot.",
        "cache_control": {"type": "ephemeral"},
    }
    client.chat(messages=[*history, {"role": "system", "content": [marked_note]}])

    startup = {
        "type": "text",
        "text": "Stable startup instructions.\n\nAlways preserve tool permissions.",
        "cache_control": {"type": "ephemeral"},
    }
    assert [request["system"] for request in requests] == [
        [startup],
        [startup, {"type": "text", "text": "Check the latest snapshot."}],
        [startup, {"type": "text", "text": "Verify both inventory sources."}],
        [startup, marked_note],
    ]
    assert all(request["messages"] == requests[0]["messages"] for request in requests)
    assert all(request["cache_control"] == {"type": "ephemeral"} for request in requests)

    # A user-specified long marker may be followed by a short one, but a
    # new short startup marker cannot be inserted ahead of the long one.
    long_note = {
        "type": "text",
        "text": "Review operator instructions.",
        "cache_control": {"type": "ephemeral", "ttl": "1h"},
    }
    client.chat(messages=[*history, {"role": "system", "content": [long_note, marked_note]}])
    assert requests[-1]["system"] == [
        {"type": "text", "text": startup["text"]},
        long_note,
        marked_note,
    ]
    assert requests[-1]["cache_control"] == {"type": "ephemeral"}


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "claude-opus-5-6"])
def test_every_step_is_kept_for_the_next_request_though_the_apps_notes_change(model) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200, json={"content": [{"type": "text", "text": "Fertig."}], "role": "assistant"}
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model=model,
        prompt_cache_control_enabled=True,
        transport=httpx.MockTransport(handler),
    )

    def step(number: int, results: int) -> list[dict[str, Any]]:
        ids = [f"call_{number}_{index}" for index in range(results)]
        calls = [{"id": i, "function": {"name": "fs_read", "arguments": "{}"}} for i in ids]
        return [
            {"role": "assistant", "content": "", "tool_calls": calls},
            *({"role": "tool", "tool_call_id": i, "content": f"Ergebnis {i}"} for i in ids),
        ]

    pixel = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    picture = {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{pixel}"}}
    history = [
        {"role": "system", "content": "Startup."},
        {"role": "user", "content": "Τι άλλαξε στις τιμές;"},
    ]
    kept = json.loads(json.dumps(history))
    for number, results in enumerate((0, 1, 12, 3)):
        if results:
            history += step(number, results)
            if results == 3:  # Pictures of a page follow the results of the step they belong to.
                history.append({"role": "user", "content": [picture]})
            kept = json.loads(json.dumps(history))
        # The current memory follows the conversation, in other words each time.
        client.chat(messages=[*history, {"role": "user", "content": f"Σημειώσεις {number}"}])
        assert history == kept  # Markers are only on what is sent.
    history.append({"role": "assistant", "content": "Drei Preise."})
    client.chat(messages=[*history, {"role": "user", "content": "Und jetzt?"}])

    def marked(request: dict[str, Any]) -> list[tuple[int, int]]:
        return [
            (m, b)
            for m, message in enumerate(request["messages"])
            for b, block in enumerate(message["content"])
            if "cache_control" in block
        ]

    def plain(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: plain(item) for key, item in value.items() if key != "cache_control"}
        return [plain(item) for item in value] if isinstance(value, list) else value

    assert marked(requests[0]) == []  # Nothing is settled before the first reply.
    for earlier, later in zip(requests[1:], requests[2:], strict=False):
        [(message, block)] = marked(earlier)
        assert earlier["messages"][message]["content"][block]["type"] != "text"
        # What is marked is all of the last step, and the next request begins with the same.
        assert (message, block) == (
            len(earlier["messages"]) - 2,
            len(earlier["messages"][-2]["content"]) - 1,
        )
        assert plain(later["messages"][: message + 1]) == plain(earlier["messages"][: message + 1])
    assert all(json.dumps(request).count('"cache_control"') <= 4 for request in requests)


def _chat_with_hints(client: AnthropicMessagesClient) -> list[dict[str, Any]]:
    """Three requests' worth of a chat in which the app gives an instruction after most steps."""

    def step(number: int, thought: str) -> list[dict[str, Any]]:
        blocks = [
            {"type": "thinking", "thinking": "", "signature": thought},
            {"type": "tool_use", "id": f"toolu_{number}", "name": "fs_read", "input": {}},
        ]
        return [
            {
                "role": "assistant",
                "content": "",
                PROVIDER_METADATA_KEY: stamp_provider_metadata_for_route(
                    {"anthropic_messages": {"content_blocks": blocks}}, client.route_identity
                ),
            },
            {"role": "tool", "tool_call_id": f"toolu_{number}", "content": f"結果 {number}"},
        ]

    return [
        {"role": "system", "content": "Startup."},
        {"role": "user", "content": "Διόρθωσε τον υπολογισμό."},
        *step(1, "first"),
        {"role": "system", "content": "Run the tests before you finish."},
        *step(2, "second"),
        {"role": "assistant", "content": "Έτοιμο."},
        {"role": "developer", "content": "Check the second file too."},
        {"role": "user", "content": "Und die zweite Datei?"},
    ]


def _official(handler, **options: Any) -> AnthropicMessagesClient:
    return AnthropicMessagesClient(
        base_url=options.pop("base_url", "https://api.anthropic.com/v1"),
        api_key="test-key",
        model=options.pop("model", "claude-opus-5-6"),
        prompt_cache_control_enabled=True,
        transport=httpx.MockTransport(handler),
        provider_sleep_fn=lambda _seconds: None,
        **options,
    )


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items() if key != "cache_control"}
    return [_plain(item) for item in value] if isinstance(value, list) else value


_DONE = {"content": [{"type": "text", "text": "Fertig."}], "role": "assistant"}


@pytest.fixture
def no_refusals_known(monkeypatch):
    monkeypatch.setattr("alysis_code.llm.anthropic_messages._NO_INSTRUCTIONS_IN_PLACE", set())
    monkeypatch.setattr("alysis_code.llm.anthropic_messages._THINKING_IS_CHECKED", set())


def test_an_instruction_in_the_middle_changes_nothing_that_was_sent_before(no_refusals_known):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=_DONE)

    client = _official(handler)
    chat = _chat_with_hints(client)
    for end in (2, 5, 7, len(chat)):
        client.chat(messages=chat[:end])
    for earlier, later in zip(requests, requests[1:], strict=False):
        assert later["system"] == earlier["system"]
        sent = _plain(earlier["messages"])
        assert _plain(later["messages"])[: len(sent)] == sent
    messages = _plain(requests[-1]["messages"])
    hints = [index for index, item in enumerate(messages) if item["role"] == "system"]
    # Each stands after a message of the person or a result, and before the next reply.
    assert [messages[index - 1]["role"] for index in hints] == ["user", "user"]
    assert hints[-1] == len(messages) - 1 and messages[hints[0] + 1]["role"] == "assistant"
    texts = [messages[index]["content"][0]["text"] for index in hints]
    assert texts[0].endswith("Run the tests before you finish.")
    assert texts[1].endswith("Check the second file too.")


def test_a_reply_that_must_go_on_gets_the_instruction_after_a_user_message(no_refusals_known):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=_DONE)

    history = [
        {"role": "user", "content": "Διόρθωσέ το."},
        {"role": "assistant", "content": "Fertig."},
        {"role": "system", "content": "Run the tests first."},
    ]
    client = _official(handler)
    client.chat(messages=history)
    client.chat(messages=[*history, {"role": "assistant", "content": "Jetzt."}, history[0]])
    assert [item["role"] for item in requests[0]["messages"]] == [
        "user",
        "assistant",
        "user",
        "system",
    ]
    first = _plain(requests[0]["messages"])
    assert _plain(requests[1]["messages"])[: len(first)] == first


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "refusal",
    ["role 'system' is not supported on this model", "Invalid Messages role."],
    ids=["model", "gateway"],
)
def test_where_the_role_is_refused_instructions_go_to_the_top_from_then_on(
    no_refusals_known, stream, refusal
):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if any(item["role"] == "system" for item in body["messages"]):
            error = {"type": "invalid_request_error", "message": refusal}
            return httpx.Response(400, json={"type": "error", "error": error})
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 60})
        if not stream:
            return httpx.Response(200, json=_DONE)
        return _sse_response(
            _sse_event(
                "message_start",
                {"type": "message_start", "message": {**_DONE, "id": "m", "content": []}},
            ),
            _sse_event(
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": _DONE["content"][0]},
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_event("message_stop", {"type": "message_stop"}),
        )

    route = {"base_url": "https://gateway.example.com/v1", "provider_key": "alysis"}
    client = _official(handler, **route)
    chat = _chat_with_hints(client)
    assert client.chat(messages=chat, stream=stream).content == "Fertig."
    assert len(requests) == 2
    client.chat(messages=chat, stream=stream)
    client.count_input_tokens(messages=chat)
    # Another chat of this computer knows it too.
    _official(handler, **route).chat(messages=chat, stream=stream)
    assert len(requests) == 5
    for body in requests[1:]:
        texts = "\n".join(block["text"] for block in body["system"])
        assert "Run the tests before you finish." in texts
        assert "Check the second file too." in texts


@pytest.mark.parametrize("stream", [False, True])
def test_a_busy_moment_after_the_refusal_is_waited_out_for_an_owl_too(no_refusals_known, stream):
    answers = iter(
        [
            (400, {}, "Invalid Messages role."),
            (429, {"Retry-After": "5"}, "Hosted model capacity is busy. Retry in 5 seconds."),
            (400, {}, "max_tokens is too large"),
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        status, headers, message = next(answers)
        return httpx.Response(status, headers=headers, json={"error": {"message": message}})

    client = _official(handler)
    with owl_provider_retry_scope(True), pytest.raises(LLMError, match="max_tokens"):
        client.chat(messages=_chat_with_hints(client), stream=stream)
    assert not list(answers)


def test_counting_learns_it_as_well(no_refusals_known):
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        paths.append(request.url.path)
        if any(item["role"] == "system" for item in body["messages"]):
            return httpx.Response(400, json={"error": {"message": 'Unexpected role "system"'}})
        return httpx.Response(200, json={"input_tokens": 60})

    client = _official(handler)
    assert client.count_input_tokens(messages=_chat_with_hints(client)).input_tokens == 60
    assert len(paths) == 2


def test_an_instruction_stays_at_the_top_for_a_service_that_might_pass_over_it(no_refusals_known):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=_DONE)

    client = _official(handler, base_url="https://models.example.org/anthropic")
    client.chat(messages=_chat_with_hints(client))
    assert {item["role"] for item in requests[0]["messages"]} == {"user", "assistant"}
    assert len(requests[0]["system"]) == 3


def test_thinking_from_another_conversation_goes_and_the_work_stays(no_refusals_known):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if '"signature": "first"' in json.dumps(body):
            message = (
                "messages.1.content.0: Invalid `signature` in `thinking` block. The block is "
                "bound to a different conversation."
            )
            return httpx.Response(400, json={"error": {"message": message}})
        return httpx.Response(200, json=_DONE)

    client = _official(handler)
    chat = _chat_with_hints(client)
    before = json.dumps(chat)
    assert client.chat(messages=chat).content == "Fertig."
    assert json.dumps(chat) == before
    assert len(requests) == 2
    assert _plain(requests[1]["messages"]) == [
        {**item, "content": [b for b in item["content"] if b["type"] != "thinking"]}
        for item in _plain(requests[0]["messages"])
    ]
    later = json.loads(before)
    later += [json.loads(before.replace("first", "third"))[2], {**chat[3], "content": "結果 3"}]
    client.chat(messages=later)
    assert len(requests) == 3
    assert "third" in json.dumps(requests[2]) and "second" not in json.dumps(
        requests[2]["messages"][1:3]
    )


@pytest.mark.parametrize("said", ["max_tokens: too large", "Your role in this workspace changed"])
def test_another_refusal_is_told_and_not_tried_again(no_refusals_known, said):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": said}})

    client = _official(handler)
    with pytest.raises(LLMError, match=said[:10]):
        client.chat(messages=_chat_with_hints(client)[:2])
    assert len(requests) == 1


def test_plain_assistant_prefill_is_not_rewritten_as_controller_continuation():
    _, wire, _ = _anthropic_messages_from_messages(
        [
            {"role": "system", "content": "Reply in JSON."},
            {"role": "user", "content": "List two colors."},
            {"role": "assistant", "content": '{"colors": ['},
        ]
    )
    assert wire[-1]["role"] == "assistant"


def test_controller_nudge_does_not_insert_user_before_pending_tool_result():
    _, wire, _ = _anthropic_messages_from_messages(
        [
            {"role": "user", "content": "Read a file."},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "fs_read", "arguments": '{"path":"a.py"}'},
                    }
                ],
            },
            {"role": "system", "content": "Wait for the tool result."},
        ]
    )
    assert wire[-1]["role"] == "assistant"


def _web_search_function_tool() -> dict[str, object]:
    return {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Standalone Alysis Code web search.",
            "parameters": {"type": "object"},
        },
    }


def _sse_event(event: str, data: dict[str, object]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _sse_response(*events: str) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=httpx.ByteStream("".join(events).encode("utf-8")),
    )


class _TruncatedAnthropicSummaryStream(httpx.SyncByteStream):
    def __iter__(self):  # type: ignore[no-untyped-def]
        yield (
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_partial",
                        "role": "assistant",
                        "model": "claude-sonnet-4-6",
                        "content": [],
                    },
                },
            )
            + _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "thinking", "thinking": ""},
                },
            )
            + _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "thinking_delta",
                        "thinking": "Safe partial summary.",
                    },
                },
            )
        ).encode("utf-8")
        raise httpx.RemoteProtocolError("stream closed after partial summary")


def test_stream_does_not_retry_after_public_reasoning_summary() -> None:
    attempts = 0
    summaries: list[str] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_TruncatedAnthropicSummaryStream(),
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        enable_thinking=True,
        transport=httpx.MockTransport(handler),
        provider_retry_settings=ProviderRetrySettings(max_retries=1),
        provider_sleep_fn=lambda _seconds: None,
    )

    with pytest.raises(LLMError):
        client.chat(
            messages=[{"role": "user", "content": "hello"}],
            stream=True,
            on_reasoning_delta=summaries.append,
        )

    assert attempts == 1
    assert summaries == ["Safe partial summary."]


def test_count_input_tokens_uses_anthropic_count_endpoint() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.anthropic.com/v1/messages/count_tokens"
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"input_tokens": 456})

    result = _client(httpx.MockTransport(handler)).count_input_tokens(
        messages=[
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Hello"},
        ]
    )

    assert result is not None
    assert result.input_tokens == 456
    assert result.source.value == "provider_count"
    assert result.confidence.value == "authoritative"
    assert captured["model"] == "claude-sonnet-4-6"
    assert captured["system"] == "Be concise."
    assert captured["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
    ]


def test_count_input_tokens_applies_enabled_cache_control_plan() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"input_tokens": 456})

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        transport=httpx.MockTransport(handler),
        prompt_cache_control_enabled=True,
        prompt_cache_control_ttl="1h",
    )
    result = client.count_input_tokens(
        messages=[
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Hello"},
        ]
    )

    assert result is not None
    assert captured["system"] == [
        {
            "type": "text",
            "text": "Be concise.",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }
    ]
    assert captured["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


def test_count_input_tokens_mirrors_enabled_thinking_mode() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"input_tokens": 456})

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        enable_thinking=True,
        transport=httpx.MockTransport(handler),
    )
    result = client.count_input_tokens(
        messages=[{"role": "user", "content": "Hello"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "fs_read",
                    "parameters": {"type": "object"},
                },
            }
        ],
        tool_choice="required",
    )

    assert result is not None
    assert captured["thinking"] == {"type": "adaptive", "display": "omitted"}
    assert "tool_choice" not in captured


def test_chat_maps_messages_tools_tool_choice_and_usage() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["x-api-key"] == "test-key"
        assert request.headers["anthropic-version"] == "2023-06-01"
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_text",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 4,
                    "cache_read_input_tokens": 3,
                },
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        temperature=0.4,
        transport=httpx.MockTransport(handler),
    )
    response = client.chat(
        messages=[
            {"role": "system", "content": "System prompt."},
            {"role": "developer", "content": "Developer prompt."},
            {"role": "user", "content": "Read it."},
            {
                "role": "assistant",
                "content": "I will read.",
                "tool_calls": [
                    {
                        "id": "toolu_read",
                        "type": "function",
                        "function": {
                            "name": "fs_read",
                            "arguments": json.dumps({"path": "README.md"}),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "toolu_read", "content": "README contents"},
        ],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "fs_read",
                    "description": "Read a file.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            }
        ],
        tool_choice={"type": "function", "function": {"name": "fs_read"}},
        max_tokens=123,
    )

    assert captured["model"] == "claude-sonnet-4-6"
    assert captured["temperature"] == 0.4
    assert captured["max_tokens"] == 123
    assert captured["system"] == "System prompt.\n\nDeveloper prompt."
    assert captured["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "Read it."}]},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "I will read."},
                {
                    "type": "tool_use",
                    "id": "toolu_read",
                    "name": "fs_read",
                    "input": {"path": "README.md"},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_read",
                    "content": "README contents",
                }
            ],
        },
    ]
    assert captured["tools"] == [
        {
            "name": "fs_read",
            "description": "Read a file.",
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        }
    ]
    assert captured["tool_choice"] == {"type": "tool", "name": "fs_read"}
    assert response.content == "Done."
    assert response.usage is not None
    assert response.usage.prompt_tokens == 15
    assert response.usage.completion_tokens == 4
    assert response.usage.total_tokens == 19
    assert response.usage.cached_prompt_tokens == 3
    assert response.usage.cache_read_input_tokens == 3
    assert response.usage.input_tokens_uncached == 12


def test_chat_omits_temperature_for_anthropic_models_that_deprecated_sampling() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_opus",
                "model": "claude-opus-4-8",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-opus-4-8",
        temperature=0.2,
        transport=httpx.MockTransport(handler),
    )

    response = client.chat(messages=[{"role": "user", "content": "hello"}])

    assert response.content == "Done."
    assert "temperature" not in captured
    request_plan = response.provider_metadata["anthropic_messages"]["request_plan"]  # type: ignore[index]
    assert request_plan["temperature_omitted"] is True
    assert request_plan["temperature_omit_reason"] == ("anthropic_sampling_parameters_deprecated")


def test_chat_retries_without_temperature_when_anthropic_rejects_unknown_model() -> None:
    requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        requests.append(body)
        if "temperature" in body:
            return httpx.Response(
                400,
                json={
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": "temperature is not supported for this model",
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "msg_future",
                "model": "claude-future-model",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-future-model",
        temperature=0.2,
        transport=httpx.MockTransport(handler),
    )

    assert client.chat(messages=[{"role": "user", "content": "hello"}]).content == "Done."
    assert len(requests) == 2
    assert requests[0]["temperature"] == 0.2
    assert "temperature" not in requests[1]

    assert client.chat(messages=[{"role": "user", "content": "again"}]).content == "Done."
    assert len(requests) == 3
    assert "temperature" not in requests[2]


def test_chat_parses_anthropic_cache_write_usage() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_write",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 2,
                    "cache_read_input_tokens": 30,
                    "cache_creation_input_tokens": 40,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 12,
                        "ephemeral_1h_input_tokens": 28,
                    },
                },
            },
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[{"role": "user", "content": "hello"}],
    )

    assert response.usage is not None
    assert response.usage.prompt_tokens == 80
    assert response.usage.completion_tokens == 2
    assert response.usage.total_tokens == 82
    assert response.usage.cached_prompt_tokens == 30
    assert response.usage.cache_read_input_tokens == 30
    assert response.usage.cache_creation_input_tokens == 40
    assert response.usage.cache_creation_5m_input_tokens == 12
    assert response.usage.cache_creation_1h_input_tokens == 28
    assert response.usage.input_tokens_uncached == 10


def test_chat_omits_anthropic_cache_control_by_default() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert "cache_control" not in body
        return httpx.Response(
            200,
            json={
                "id": "msg_no_cache",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[{"role": "user", "content": "hello"}],
    )

    assert response.content == "Done."


def test_chat_sends_anthropic_cache_control_when_enabled_default_ttl() -> None:
    reset_provider_telemetry_for_tests()
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_default",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        prompt_cache_control_enabled=True,
        transport=httpx.MockTransport(handler),
    )

    response = client.chat(messages=[{"role": "user", "content": "hello"}])

    assert captured["cache_control"] == {"type": "ephemeral"}
    metadata = response.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert metadata["cache_policy"] == {
        "status": "enabled",
        "strategy": "anthropic_cache_control",
        "enabled": True,
        "used": True,
        "top_level_cache_control_used": True,
        "explicit_block_used": False,
        "explicit_block_count": 0,
        "ttl": "5m",
        "mode": "automatic",
    }
    summary = last_provider_call_summary()
    assert summary is not None
    assert summary["cache_policy"] == metadata["cache_policy"]
    assert summary["request_shape"]["cache_control_block_count"] == 0
    assert summary["request_shape"]["explicit_cache_control_block_count"] == 0
    assert summary["request_shape"]["top_level_cache_control_present"] is True
    assert summary["request_shape"]["cache_used"] is True
    assert summary["token_reconciliation"]["input_estimate_tokens"] > 0
    assert summary["token_reconciliation"]["sent_input_estimate_tokens"] > 0
    assert summary["token_reconciliation"]["reported_prompt_tokens"] is None


def test_chat_sends_anthropic_cache_control_one_hour_ttl_when_enabled() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_1h",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        prompt_cache_control_enabled=True,
        prompt_cache_control_ttl="1h",
        transport=httpx.MockTransport(handler),
    )

    client.chat(messages=[{"role": "user", "content": "hello"}])

    assert captured["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


def test_chat_sends_anthropic_cache_control_from_request_plan() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_plan",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        prompt_cache_control_enabled=False,
        transport=httpx.MockTransport(handler),
    )
    plan = LLMRequestPlan.from_chat_args(
        messages=[{"role": "user", "content": "hello"}],
        cache=RequestCachePlan(
            strategy="anthropic_cache_control",
            mode="automatic",
            anthropic_cache_control_enabled=True,
            anthropic_cache_control_ttl="1h",
        ),
    )

    response = client.chat(messages=[], request_plan=plan)

    assert captured["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    metadata = response.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert metadata["cache_policy"] == {
        "status": "enabled",
        "strategy": "anthropic_cache_control",
        "enabled": True,
        "used": True,
        "top_level_cache_control_used": True,
        "explicit_block_used": False,
        "explicit_block_count": 0,
        "ttl": "1h",
        "mode": "automatic",
    }


def test_chat_adds_native_system_cache_control_block_when_enabled() -> None:
    reset_provider_telemetry_for_tests()
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_system",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        prompt_cache_control_enabled=True,
        prompt_cache_control_ttl="1h",
        transport=httpx.MockTransport(handler),
    )

    response = client.chat(
        messages=[
            {"role": "system", "content": "Stable system prompt."},
            {"role": "user", "content": "hello"},
        ]
    )

    system = captured["system"]
    assert isinstance(system, list)
    assert system == [
        {
            "type": "text",
            "text": "Stable system prompt.",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }
    ]
    assert captured["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    metadata = response.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert metadata["cache_policy"]["explicit_block_used"] is True
    summary = last_provider_call_summary()
    assert summary is not None
    assert summary["cache_policy"]["explicit_block_used"] is True
    assert summary["request_shape"]["cache_control_block_count"] == 1
    assert summary["request_shape"]["explicit_cache_control_block_count"] == 1
    assert summary["request_shape"]["top_level_cache_control_present"] is True


def test_chat_preserves_existing_text_block_cache_control() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_existing",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "cached user prefix",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            }
        ],
    )

    sent_content = captured["messages"][0]["content"]  # type: ignore[index]
    assert sent_content == [
        {
            "type": "text",
            "text": "cached user prefix",
            "cache_control": {"type": "ephemeral"},
        }
    ]
    assert response.content == "Done."


def test_chat_preserves_system_cache_control_and_skips_conflicting_top_level_ttl() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_ttl_conflict",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        prompt_cache_control_enabled=True,
        prompt_cache_control_ttl="5m",
        transport=httpx.MockTransport(handler),
    )

    response = client.chat(
        messages=[
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "Stable system prompt.",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ],
            },
            {"role": "user", "content": "hello"},
        ]
    )

    assert "cache_control" not in captured
    assert captured["system"] == [
        {
            "type": "text",
            "text": "Stable system prompt.",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }
    ]
    metadata = response.provider_metadata["anthropic_messages"]["cache_policy"]  # type: ignore[index]
    assert metadata["used"] is True
    assert metadata["top_level_cache_control_used"] is False
    assert metadata["explicit_block_count"] == 1
    assert "anthropic_top_level_cache_control_skipped_ttl_conflict" in metadata["warnings"]


def test_chat_skips_top_level_cache_control_at_breakpoint_limit() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_breakpoint_limit",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        prompt_cache_control_enabled=True,
        transport=httpx.MockTransport(handler),
    )
    blocks = [
        {
            "type": "text",
            "text": f"cached block {index}",
            "cache_control": {"type": "ephemeral"},
        }
        for index in range(4)
    ]

    response = client.chat(messages=[{"role": "user", "content": blocks}])

    assert "cache_control" not in captured
    metadata = response.provider_metadata["anthropic_messages"]["cache_policy"]  # type: ignore[index]
    assert metadata["used"] is True
    assert metadata["top_level_cache_control_used"] is False
    assert metadata["explicit_block_count"] == 4
    assert "anthropic_top_level_cache_control_skipped_breakpoint_limit" in metadata["warnings"]


def test_chat_retries_without_cache_control_when_anthropic_rejects_it() -> None:
    reset_provider_telemetry_for_tests()
    calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(
                400,
                json={"error": {"type": "invalid_request_error", "message": "bad cache_control"}},
            )
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_fallback",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        prompt_cache_control_enabled=True,
        transport=httpx.MockTransport(handler),
    )

    response = client.chat(
        messages=[
            {"role": "system", "content": "Stable system prompt."},
            {"role": "user", "content": "hello"},
        ]
    )

    assert len(calls) == 2
    assert "cache_control" in calls[0]
    assert "cache_control" not in calls[1]
    assert all("cache_control" not in json.dumps(value, sort_keys=True) for value in [calls[1]])
    metadata = response.provider_metadata["anthropic_messages"]["cache_policy"]  # type: ignore[index]
    assert metadata["status"] == "fallback"
    assert metadata["used"] is False
    assert metadata["fallback"] == "anthropic_cache_control_rejected"
    assert metadata["disabled_fields"] == ["cache_control"]
    summary = last_provider_call_summary()
    assert summary is not None
    assert summary["request_shape"]["cache_used"] is False
    assert summary["request_shape"]["top_level_cache_control_present"] is False
    assert summary["request_shape"]["explicit_cache_control_block_count"] == 0


def _cache_config_tool(name: str = "cache_config") -> dict[str, object]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": "Configure caching.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cache_control": {"type": "string", "description": "Cache mode."},
                },
                "required": ["cache_control"],
            },
        },
    }


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "claude-sonnet-5-6"])
def test_chats_with_other_instructions_share_the_same_tools(model: str) -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "msg_shared_tools",
                "model": model,
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Έτοιμο."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model=model,
        prompt_cache_control_enabled=True,
        transport=httpx.MockTransport(handler),
    )
    tools = [_cache_config_tool("first"), _cache_config_tool("second")]
    before = copy.deepcopy(tools)
    for owl, extra in (("Νύχτα", []), ("Maya", [{"role": "assistant", "content": "Hola"}])):
        client.chat(
            messages=[
                {"role": "system", "content": f"You are {owl}."},
                {"role": "user", "content": "hello"},
                *extra,
                {"role": "user", "content": "and now?"},
            ],
            tools=tools,
        )
    assert requests[0]["tools"] == requests[1]["tools"]
    assert ["cache_control" in tool for tool in requests[0]["tools"]] == [False, True]
    # The provider refuses a request with more than four.
    assert all(
        json.dumps(request).count('"cache_control": {"type": "eph') <= 4 for request in requests
    )
    assert tools == before


def test_chat_ignores_tool_schema_property_named_cache_control() -> None:
    reset_provider_telemetry_for_tests()
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_schema_property",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        prompt_cache_control_enabled=True,
        prompt_cache_control_ttl="1h",
        transport=httpx.MockTransport(handler),
    )

    response = client.chat(
        messages=[
            {"role": "system", "content": "Stable system prompt."},
            {"role": "user", "content": "hello"},
        ],
        tools=[_cache_config_tool()],
    )

    assert captured["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert captured["system"] == [
        {
            "type": "text",
            "text": "Stable system prompt.",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }
    ]
    assert captured["tools"][0]["input_schema"]["properties"]["cache_control"] == {  # type: ignore[index]
        "type": "string",
        "description": "Cache mode.",
    }
    assert captured["tools"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}  # type: ignore[index]
    metadata = response.provider_metadata["anthropic_messages"]["cache_policy"]  # type: ignore[index]
    assert metadata["used"] is True
    assert metadata["top_level_cache_control_used"] is True
    assert metadata["explicit_block_count"] == 2
    assert "warnings" not in metadata
    summary = last_provider_call_summary()
    assert summary is not None
    assert summary["request_shape"]["explicit_cache_control_block_count"] == 2


def test_cache_control_downgrade_keeps_tool_schema_property_named_cache_control() -> None:
    calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(
                400,
                json={"error": {"type": "invalid_request_error", "message": "bad cache_control"}},
            )
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_schema_property_fallback",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        prompt_cache_control_enabled=True,
        transport=httpx.MockTransport(handler),
    )

    response = client.chat(
        messages=[
            {"role": "system", "content": "Stable system prompt."},
            {"role": "user", "content": "hello"},
        ],
        tools=[_cache_config_tool()],
    )

    assert len(calls) == 2
    assert "cache_control" in calls[0]
    assert "cache_control" not in calls[1]
    assert calls[1]["system"] == [{"type": "text", "text": "Stable system prompt."}]
    assert calls[1]["tools"][0]["input_schema"] == {  # type: ignore[index]
        "type": "object",
        "properties": {
            "cache_control": {"type": "string", "description": "Cache mode."},
        },
        "required": ["cache_control"],
    }
    metadata = response.provider_metadata["anthropic_messages"]["cache_policy"]  # type: ignore[index]
    assert metadata["status"] == "fallback"
    assert metadata["used"] is False
    assert metadata["fallback"] == "anthropic_cache_control_rejected"


def test_chat_parses_multiple_tool_use_blocks() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "msg_tools",
                "model": "claude-sonnet-4-6",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "fs_read",
                        "input": {"path": "README.md"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_2",
                        "name": "shell_run",
                        "input": {"cmd": "pytest -q"},
                    },
                ],
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 7, "output_tokens": 5},
            },
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[{"role": "user", "content": "Inspect."}],
        tools=[
            {"type": "function", "function": {"name": "fs_read", "parameters": {"type": "object"}}},
            {
                "type": "function",
                "function": {"name": "shell_run", "parameters": {"type": "object"}},
            },
        ],
    )

    assert response.content == ""
    assert [(tc.id, tc.name, tc.arguments) for tc in response.tool_calls] == [
        ("toolu_1", "fs_read", {"path": "README.md"}),
        ("toolu_2", "shell_run", {"cmd": "pytest -q"}),
    ]
    assert response.provider_metadata is not None
    assert response.provider_metadata["anthropic_messages"]["stop_reason"] == "tool_use"


def test_chat_function_tool_use_and_tool_result_round_trip_exact_id() -> None:
    calls: list[dict[str, object]] = []
    tool_use_block = {
        "type": "tool_use",
        "id": "toolu_exact_123",
        "name": "fs_read",
        "input": {"path": "README.md"},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "msg_tool_roundtrip",
                    "model": "claude-sonnet-4-6",
                    "content": [tool_use_block],
                    "stop_reason": "tool_use",
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "msg_done",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Read it."}],
                "stop_reason": "end_turn",
            },
        )

    client = _client(httpx.MockTransport(handler))
    first = client.chat(
        messages=[{"role": "user", "content": "read"}],
        tools=[
            {"type": "function", "function": {"name": "fs_read", "parameters": {"type": "object"}}}
        ],
    )
    assistant_message = attach_provider_metadata_to_assistant_message(
        {
            "role": "assistant",
            "content": first.content,
            "tool_calls": [
                {
                    "id": first.tool_calls[0].id,
                    "type": "function",
                    "function": {
                        "name": first.tool_calls[0].name,
                        "arguments": json.dumps(first.tool_calls[0].arguments),
                    },
                }
            ],
        },
        first,
    )

    client.chat(
        messages=[
            {"role": "user", "content": "read"},
            assistant_message,
            {"role": "tool", "tool_call_id": "toolu_exact_123", "content": "file contents"},
        ],
    )

    assert calls[1]["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "read"}]},
        {"role": "assistant", "content": [tool_use_block]},
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_exact_123",
                    "content": "file contents",
                }
            ],
        },
    ]


def test_chat_text_only_response_preserves_provider_metadata_for_next_turn() -> None:
    calls: list[dict[str, object]] = []
    content_blocks = [{"type": "text", "text": "First answer."}]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "msg_text_metadata",
                    "model": "claude-sonnet-4-6",
                    "content": content_blocks,
                    "stop_reason": "end_turn",
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "msg_second",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Second answer."}],
                "stop_reason": "end_turn",
            },
        )

    client = _client(httpx.MockTransport(handler))
    first = client.chat(messages=[{"role": "user", "content": "first"}])
    assistant_message = attach_provider_metadata_to_assistant_message(
        {"role": "assistant", "content": first.content},
        first,
    )

    assert PROVIDER_METADATA_KEY in assistant_message
    assert strip_provider_metadata_from_message(assistant_message) == {
        "role": "assistant",
        "content": "First answer.",
    }

    client.chat(
        messages=[
            {"role": "user", "content": "first"},
            assistant_message,
            {"role": "user", "content": "second"},
        ],
    )

    assert calls[1]["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "first"}]},
        {"role": "assistant", "content": content_blocks},
        {"role": "user", "content": [{"type": "text", "text": "second"}]},
    ]


def test_chat_native_mode_uses_only_anthropic_hosted_web_search() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_search",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        web_search_mode="native",
        web_search_adapter="anthropic_messages",
        transport=httpx.MockTransport(handler),
    )
    response = client.chat(
        messages=[{"role": "user", "content": "find docs"}],
        tools=[_web_search_function_tool()],
    )

    assert captured["tools"] == [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": 5}
    ]
    assert response.content == "ok"


def test_chat_auto_mode_prefers_anthropic_hosted_web_search_for_auto_adapter() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={"id": "msg_auto", "content": [{"type": "text", "text": "ok"}]},
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        web_search_mode="auto",
        web_search_adapter="auto",
        transport=httpx.MockTransport(handler),
    )
    client.chat(
        messages=[{"role": "user", "content": "find docs"}], tools=[_web_search_function_tool()]
    )

    assert captured["tools"] == [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": 5}
    ]


def test_chat_external_mode_uses_only_alysis_web_search_function() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={"id": "msg_external", "content": [{"type": "text", "text": "ok"}]},
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        web_search_mode="external",
        web_search_adapter="tavily",
        transport=httpx.MockTransport(handler),
    )
    client.chat(
        messages=[{"role": "user", "content": "find docs"}], tools=[_web_search_function_tool()]
    )

    assert captured["tools"] == [
        {
            "name": "web_search",
            "description": "Standalone Alysis Code web search.",
            "input_schema": {"type": "object"},
        }
    ]


def test_chat_off_mode_removes_all_web_search_tools() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200, json={"id": "msg_off", "content": [{"type": "text", "text": "ok"}]}
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        web_search_mode="off",
        web_search_adapter="anthropic_messages",
        transport=httpx.MockTransport(handler),
    )
    client.chat(
        messages=[{"role": "user", "content": "find docs"}],
        tools=[_web_search_function_tool(), {"type": "web_search_20260209", "name": "web_search"}],
    )

    assert "tools" not in captured


def test_chat_auto_mode_with_external_adapter_uses_alysis_web_search_function() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={"id": "msg_auto_external", "content": [{"type": "text", "text": "ok"}]},
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        web_search_mode="auto",
        web_search_adapter="tavily",
        transport=httpx.MockTransport(handler),
    )
    client.chat(
        messages=[{"role": "user", "content": "find docs"}], tools=[_web_search_function_tool()]
    )

    assert captured["tools"][0]["name"] == "web_search"
    assert "type" not in captured["tools"][0]


def test_chat_native_mode_rejects_non_anthropic_search_adapter() -> None:
    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        web_search_mode="native",
        web_search_adapter="tavily",
        transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
    )

    with pytest.raises(LLMError, match="web_search_mode=native.*anthropic_messages"):
        client.chat(
            messages=[{"role": "user", "content": "find docs"}],
            tools=[_web_search_function_tool()],
        )


def test_chat_extracts_web_search_citations_sources_and_queries_metadata() -> None:
    content_blocks = [
        {
            "type": "server_tool_use",
            "id": "srvtoolu_1",
            "name": "web_search",
            "input": {"query": "anthropic docs"},
        },
        {
            "type": "web_search_tool_result",
            "tool_use_id": "srvtoolu_1",
            "content": [
                {
                    "type": "web_search_result",
                    "title": "Anthropic Docs",
                    "url": "https://docs.anthropic.com/",
                    "encrypted_content": "encrypted-content",
                    "page_age": "May 21, 2026",
                }
            ],
        },
        {
            "type": "text",
            "text": "Use the docs.",
            "citations": [
                {
                    "type": "web_search_result_location",
                    "title": "Anthropic Docs",
                    "url": "https://docs.anthropic.com/",
                    "encrypted_index": "encrypted-index",
                    "cited_text": "Anthropic documentation excerpt",
                }
            ],
        },
    ]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "msg_search_metadata",
                "model": "claude-sonnet-4-6",
                "content": content_blocks,
                "stop_reason": "end_turn",
            },
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[{"role": "user", "content": "find docs"}]
    )

    assert response.content == "Use the docs."
    assert response.provider_metadata is not None
    metadata = response.provider_metadata["anthropic_messages"]
    assert metadata["content_blocks"] == content_blocks
    assert metadata["server_tool_uses"][0]["id"] == "srvtoolu_1"
    assert metadata["queries"] == ["anthropic docs"]
    assert metadata["sources"][0]["encrypted_content"] == "encrypted-content"
    assert metadata["citations"][0]["encrypted_index"] == "encrypted-index"


def test_chat_streams_text_and_provider_summarized_thinking_deltas() -> None:
    captured: dict[str, object] = {}
    text_deltas: list[str] = []
    reasoning_deltas: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return _sse_response(
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_stream_text",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-sonnet-4-6",
                        "content": [],
                        "usage": {"input_tokens": 11, "output_tokens": 0},
                    },
                },
            ),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "thinking", "thinking": ""},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "provider summary"},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "signature_delta", "signature": "sig-abc"},
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "text_delta", "text": "Hello "},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "text_delta", "text": "world."},
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 1}),
            _sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 4},
                },
            ),
            _sse_event("message_stop", {"type": "message_stop"}),
        )

    response = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        enable_thinking=True,
        transport=httpx.MockTransport(handler),
    ).chat(
        messages=[{"role": "user", "content": "hello"}],
        stream=True,
        on_text_delta=text_deltas.append,
        on_reasoning_delta=reasoning_deltas.append,
    )

    assert captured["stream"] is True
    assert captured["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert "temperature" not in captured
    assert response.content == "Hello world."
    assert text_deltas == ["Hello ", "world."]
    assert reasoning_deltas == ["provider summary"]
    assert [item.text for item in response.reasoning] == ["provider summary"]
    assert response.usage is not None
    assert response.usage.prompt_tokens == 11
    assert response.usage.completion_tokens == 4
    assert response.usage.total_tokens == 15
    metadata = response.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert metadata["content_blocks"][0]["thinking"] == "provider summary"
    assert metadata["content_blocks"][0]["signature"] == "sig-abc"
    assert "provider summary" not in response.content


def test_trace_callback_does_not_enable_anthropic_thinking_in_auto_mode() -> None:
    captured: dict[str, object] = {}
    reasoning_deltas: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_auto",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            },
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[{"role": "user", "content": "hello"}],
        on_reasoning_delta=reasoning_deltas.append,
    )

    assert response.content == "Done."
    assert reasoning_deltas == []
    assert response.reasoning == ()
    assert "thinking" not in captured
    assert "output_config" not in captured
    assert captured["temperature"] == 1.0


def test_unrequested_thinking_block_stays_opaque_with_trace_callback() -> None:
    captured: dict[str, object] = {}
    reasoning_deltas: list[str] = []
    opaque_block = {
        "type": "thinking",
        "thinking": "Legacy proxy raw thinking that must not be displayed.",
        "signature": "opaque-signature",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_legacy_raw_thinking",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [opaque_block, {"type": "text", "text": "Done."}],
            },
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[{"role": "user", "content": "hello"}],
        on_reasoning_delta=reasoning_deltas.append,
    )

    assert "thinking" not in captured
    assert reasoning_deltas == []
    assert response.reasoning == ()
    assert response.content == "Done."
    metadata = response.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert metadata["content_blocks"][0] == opaque_block


def test_trace_callback_only_changes_visibility_when_thinking_is_on_by_default() -> None:
    captured: dict[str, object] = {}
    reasoning_deltas: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_default_thinking",
                "model": "claude-sonnet-5",
                "role": "assistant",
                "type": "message",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": "Provider summary.",
                        "signature": "opaque-signature",
                    },
                    {"type": "text", "text": "Done."},
                ],
            },
        )

    response = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-5",
        transport=httpx.MockTransport(handler),
    ).chat(
        messages=[{"role": "user", "content": "hello"}],
        on_reasoning_delta=reasoning_deltas.append,
    )

    assert captured["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert "output_config" not in captured
    assert "temperature" not in captured
    assert reasoning_deltas == ["Provider summary."]
    assert [item.text for item in response.reasoning] == ["Provider summary."]


def test_opus_5_thinks_by_default_unlike_opus_4_8() -> None:
    # Omitting `thinking` runs adaptive on Opus 5 but nothing at all on Opus 4.8,
    # so auto mode must only ask for summary visibility on the former.
    captured: dict[str, dict[str, object]] = {}

    def handler_for(model: str):
        def handler(request: httpx.Request) -> httpx.Response:
            captured[model] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "id": f"msg_{model}",
                    "model": model,
                    "role": "assistant",
                    "type": "message",
                    "content": [{"type": "text", "text": "Done."}],
                },
            )

        return handler

    for model in ("claude-opus-5", "claude-opus-4-8"):
        AnthropicMessagesClient(
            base_url="https://api.anthropic.com/v1",
            api_key="test-key",
            model=model,
            transport=httpx.MockTransport(handler_for(model)),
        ).chat(
            messages=[{"role": "user", "content": "hello"}],
            on_reasoning_delta=lambda _text: None,
        )

    assert captured["claude-opus-5"]["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert "thinking" not in captured["claude-opus-4-8"]
    # Effort stays provider-owned in auto mode on both.
    assert "output_config" not in captured["claude-opus-5"]
    assert "output_config" not in captured["claude-opus-4-8"]


def test_opus_5_thinking_off_never_ships_an_effort_that_would_400() -> None:
    # Opus 5 rejects disabled thinking at xhigh/max. Asking for both must fall
    # back to the server default effort rather than emitting the illegal pair.
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_opus5_off",
                "model": "claude-opus-5",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-opus-5",
        enable_thinking=False,
        reasoning_effort="xhigh",
        transport=httpx.MockTransport(handler),
    ).chat(messages=[{"role": "user", "content": "hello"}])

    assert captured["thinking"] == {"type": "disabled"}
    assert "output_config" not in captured
    assert "temperature" not in captured  # sampling params are a 400 on Opus 5


def test_buffered_thinking_uses_summarized_display_and_preserves_opaque_blocks() -> None:
    captured: dict[str, object] = {}
    reasoning_deltas: list[str] = []
    content_blocks = [
        {
            "type": "thinking",
            "thinking": "Provider-produced summary.",
            "signature": "sig-summary",
        },
        {
            "type": "redacted_thinking",
            "data": "opaque-redacted-state",
        },
        {"type": "text", "text": "Final answer."},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_buffered_thinking",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": content_blocks,
                "usage": {"input_tokens": 3, "output_tokens": 7},
            },
        )

    response = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        reasoning_effort="medium",
        transport=httpx.MockTransport(handler),
    ).chat(
        messages=[{"role": "user", "content": "think"}],
        on_reasoning_delta=reasoning_deltas.append,
    )

    assert captured["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert captured["output_config"] == {"effort": "medium"}
    assert "temperature" not in captured
    assert reasoning_deltas == ["Provider-produced summary."]
    assert [item.text for item in response.reasoning] == ["Provider-produced summary."]
    assert response.content == "Final answer."
    metadata = response.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert metadata["content_blocks"] == content_blocks


def test_buffered_summary_display_rejection_falls_back_once_and_caches() -> None:
    payloads: list[dict[str, object]] = []
    reasoning_deltas: list[str] = []
    opaque_block = {
        "type": "thinking",
        "thinking": "Raw thinking after summary display was rejected.",
        "signature": "opaque-signature",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        payloads.append(payload)
        thinking = payload.get("thinking")
        if isinstance(thinking, dict) and thinking.get("display") == "summarized":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "type": "invalid_request_error",
                        "message": "thinking.display summarized is not supported",
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "msg_summary_fallback",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [opaque_block, {"type": "text", "text": "Done."}],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        reasoning_effort="medium",
        transport=httpx.MockTransport(handler),
    )

    first = client.chat(
        messages=[{"role": "user", "content": "think"}],
        on_reasoning_delta=reasoning_deltas.append,
    )
    second = client.chat(
        messages=[{"role": "user", "content": "think again"}],
        on_reasoning_delta=reasoning_deltas.append,
    )

    assert len(payloads) == 3
    assert payloads[0]["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert payloads[0]["output_config"] == {"effort": "medium"}
    for payload in payloads[1:]:
        assert payload["thinking"] == {"type": "adaptive"}
        assert payload["output_config"] == {"effort": "medium"}
    assert reasoning_deltas == []
    assert first.reasoning == ()
    assert second.reasoning == ()
    first_metadata = first.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert first_metadata["content_blocks"][0] == opaque_block


def test_streamed_summary_display_rejection_keeps_raw_thinking_opaque() -> None:
    payloads: list[dict[str, object]] = []
    reasoning_deltas: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        payloads.append(payload)
        thinking = payload.get("thinking")
        if isinstance(thinking, dict) and thinking.get("display") == "summarized":
            return httpx.Response(
                422,
                json={"error": {"message": "thinking display is an unexpected field"}},
            )
        return _sse_response(
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_stream_summary_fallback",
                        "role": "assistant",
                        "model": "claude-haiku-4-5-20251001",
                        "content": [],
                    },
                },
            ),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "thinking", "thinking": ""},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "thinking_delta",
                        "thinking": "Raw thinking that must remain opaque.",
                    },
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "text_delta", "text": "Done."},
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 1}),
            _sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 4},
                },
            ),
            _sse_event("message_stop", {"type": "message_stop"}),
        )

    response = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-haiku-4-5-20251001",
        enable_thinking=True,
        transport=httpx.MockTransport(handler),
    ).chat(
        messages=[{"role": "user", "content": "think"}],
        stream=True,
        on_reasoning_delta=reasoning_deltas.append,
        max_tokens=4096,
    )

    assert len(payloads) == 2
    assert payloads[0]["thinking"] == {
        "type": "enabled",
        "budget_tokens": 3072,
        "display": "summarized",
    }
    assert payloads[1]["thinking"] == {"type": "enabled", "budget_tokens": 3072}
    assert reasoning_deltas == []
    assert response.reasoning == ()
    assert response.content == "Done."
    metadata = response.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert metadata["content_blocks"][0]["thinking"] == ("Raw thinking that must remain opaque.")


def test_thinking_without_trace_requests_omitted_display() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_omitted_thinking",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "type": "message",
                "content": [
                    {"type": "thinking", "thinking": "", "signature": "sig-omitted"},
                    {"type": "text", "text": "Done."},
                ],
            },
        )

    response = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-4-6",
        enable_thinking=True,
        transport=httpx.MockTransport(handler),
    ).chat(messages=[{"role": "user", "content": "think"}])

    assert captured["thinking"] == {"type": "adaptive", "display": "omitted"}
    assert "temperature" not in captured
    assert response.reasoning == ()
    metadata = response.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert metadata["content_blocks"][0] == {
        "type": "thinking",
        "thinking": "",
        "signature": "sig-omitted",
    }


def test_omitted_reasoning_display_forces_omitted_display_in_default_thinking_mode() -> None:
    captured: dict[str, object] = {}
    reasoning_deltas: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_default_omitted_thinking",
                "model": "claude-sonnet-5",
                "role": "assistant",
                "type": "message",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": "",
                        "signature": "sig-default-omitted",
                    },
                    {"type": "text", "text": "Done."},
                ],
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-5",
        transport=httpx.MockTransport(handler),
    )
    require_omitted_reasoning_display(client)

    response = client.chat(
        messages=[{"role": "user", "content": "Inspect the approved UI."}],
        on_reasoning_delta=reasoning_deltas.append,
    )

    assert captured["thinking"] == {"type": "adaptive", "display": "omitted"}
    assert response.content == "Done."
    assert reasoning_deltas == []
    assert response.reasoning == ()


def test_omitted_display_tool_loop_replays_empty_signed_thinking_exactly() -> None:
    requests: list[dict[str, object]] = []
    empty_thinking_block = {
        "type": "thinking",
        "thinking": "",
        "signature": "sig-empty:AA+/=_Ω",
    }
    native_tool_block = {
        "type": "tool_use",
        "id": "toolu_inspect_record_strict",
        "name": "inspect_record",
        "input": {},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        requests.append(body)
        assert body["thinking"] == {"type": "adaptive", "display": "omitted"}
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "msg_omitted_observe",
                    "model": "claude-sonnet-5",
                    "role": "assistant",
                    "type": "message",
                    "content": [empty_thinking_block, native_tool_block],
                    "stop_reason": "tool_use",
                },
            )

        replayed_assistant = body["messages"][1]
        assert replayed_assistant["role"] == "assistant"
        replayed_thinking = replayed_assistant["content"][0]
        assert replayed_thinking == empty_thinking_block
        assert json.dumps(
            replayed_thinking,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8") == json.dumps(
            empty_thinking_block,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        assert replayed_assistant["content"][1] == native_tool_block
        assert body["messages"][2] == {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_inspect_record_strict",
                    "content": '{"snapshot_id":"snapshot-strict","elements":[]}',
                }
            ],
        }
        return httpx.Response(
            200,
            json={
                "id": "msg_omitted_done",
                "model": "claude-sonnet-5",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
                "stop_reason": "end_turn",
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-5",
        transport=httpx.MockTransport(handler),
    )
    require_omitted_reasoning_display(client)
    messages = [{"role": "user", "content": "Observe the approved UI."}]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "inspect_record",
                "description": "Observe the approved UI.",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
        }
    ]

    observed = client.chat(messages=messages, tools=tools)
    assert len(observed.tool_calls) == 1
    assert observed.tool_calls[0].id == "toolu_inspect_record_strict"
    messages.extend(
        [
            assistant_message_from_response(observed),
            {
                "role": "tool",
                "tool_call_id": observed.tool_calls[0].id,
                "name": observed.tool_calls[0].name,
                "content": '{"snapshot_id":"snapshot-strict","elements":[]}',
            },
        ]
    )
    completed = client.chat(messages=messages, tools=tools)

    assert completed.content == "Done."
    assert len(requests) == 2


def test_omitted_display_rejects_nonempty_thinking_under_omitted_contract() -> None:
    captured: dict[str, object] = {}
    private_summary = "PRIVATE_DESKTOP_SUMMARY_MUST_NOT_ESCAPE"

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_violated_omission",
                "model": "claude-sonnet-5",
                "role": "assistant",
                "type": "message",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": private_summary,
                        "signature": "sig-violated-omission",
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_violated_omission",
                        "name": "inspect_record",
                        "input": {},
                    },
                ],
                "stop_reason": "tool_use",
            },
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-sonnet-5",
        transport=httpx.MockTransport(handler),
    )
    require_omitted_reasoning_display(client)

    with pytest.raises(LLMError) as raised:
        client.chat(
            messages=[{"role": "user", "content": "Observe the approved UI."}],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "inspect_record",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        )

    assert captured["thinking"] == {"type": "adaptive", "display": "omitted"}
    assert "omitted" in str(raised.value).casefold()
    assert private_summary not in str(raised.value)


def test_manual_thinking_uses_safe_budget_and_omits_forced_tool_choice() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_manual_thinking",
                "model": "claude-haiku-4-5-20251001",
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "Done."}],
            },
        )

    response = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-haiku-4-5-20251001",
        enable_thinking=True,
        transport=httpx.MockTransport(handler),
    ).chat(
        messages=[{"role": "user", "content": "read"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "fs_read",
                    "description": "Read a file.",
                    "parameters": {"type": "object"},
                },
            }
        ],
        tool_choice={"type": "function", "function": {"name": "fs_read"}},
        on_reasoning_delta=lambda _delta: None,
        max_tokens=4096,
    )

    assert response.content == "Done."
    assert captured["thinking"] == {
        "type": "enabled",
        "budget_tokens": 3072,
        "display": "summarized",
    }
    assert "temperature" not in captured
    assert "tool_choice" not in captured


def test_chat_streams_tool_use_from_partial_json_deltas() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_stream_tool",
                        "role": "assistant",
                        "model": "claude-sonnet-4-6",
                        "content": [],
                    },
                },
            ),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_stream_1",
                        "name": "fs_read",
                        "input": {},
                    },
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": '{"path": '},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": '"README.md"}'},
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_event(
                "message_delta",
                {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
            ),
            _sse_event("message_stop", {"type": "message_stop"}),
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[{"role": "user", "content": "read"}],
        tools=[
            {"type": "function", "function": {"name": "fs_read", "parameters": {"type": "object"}}}
        ],
        stream=True,
    )

    assert response.content == ""
    assert [(tool.id, tool.name, tool.arguments) for tool in response.tool_calls] == [
        ("toolu_stream_1", "fs_read", {"path": "README.md"})
    ]
    assert response.provider_metadata is not None
    assert response.provider_metadata["anthropic_messages"]["content_blocks"][0]["input"] == {
        "path": "README.md"
    }


def test_chat_streams_parallel_tool_use_blocks_in_index_order() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {"id": "msg_parallel_tools", "role": "assistant", "content": []},
                },
            ),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_read",
                        "name": "fs_read",
                        "input": {},
                    },
                },
            ),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_shell",
                        "name": "shell_run",
                        "input": {},
                    },
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": '{"cmd":"pytest -q"}'},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": '{"path":"README.md"}'},
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 1}),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_event(
                "message_delta",
                {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
            ),
            _sse_event("message_stop", {"type": "message_stop"}),
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[{"role": "user", "content": "inspect"}],
        tools=[
            {"type": "function", "function": {"name": "fs_read", "parameters": {"type": "object"}}},
            {
                "type": "function",
                "function": {"name": "shell_run", "parameters": {"type": "object"}},
            },
        ],
        stream=True,
    )

    assert [(tool.id, tool.name, tool.arguments) for tool in response.tool_calls] == [
        ("toolu_read", "fs_read", {"path": "README.md"}),
        ("toolu_shell", "shell_run", {"cmd": "pytest -q"}),
    ]


def test_chat_stream_preserves_hosted_web_search_and_citation_metadata() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {"id": "msg_stream_search", "role": "assistant", "content": []},
                },
            ),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "server_tool_use",
                        "id": "srvtoolu_stream",
                        "name": "web_search",
                        "input": {},
                    },
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": '{"query":"Anthropic Messages streaming"}',
                    },
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {
                        "type": "web_search_tool_result",
                        "tool_use_id": "srvtoolu_stream",
                        "content": [
                            {
                                "type": "web_search_result",
                                "title": "Anthropic Docs",
                                "url": "https://docs.anthropic.com/",
                                "encrypted_content": "encrypted-content",
                            }
                        ],
                    },
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 1}),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 2,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 2,
                    "delta": {"type": "text_delta", "text": "Use the Anthropic docs."},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 2,
                    "delta": {
                        "type": "citations_delta",
                        "citation": {
                            "type": "web_search_result_location",
                            "title": "Anthropic Docs",
                            "url": "https://docs.anthropic.com/",
                            "encrypted_index": "encrypted-index",
                            "cited_text": "docs excerpt",
                        },
                    },
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 2}),
            _sse_event(
                "message_delta",
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            ),
            _sse_event("message_stop", {"type": "message_stop"}),
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[{"role": "user", "content": "search"}],
        stream=True,
    )

    assert response.content == "Use the Anthropic docs."
    metadata = response.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert metadata["server_tool_uses"][0]["id"] == "srvtoolu_stream"
    assert metadata["queries"] == ["Anthropic Messages streaming"]
    assert metadata["sources"][0]["encrypted_content"] == "encrypted-content"
    assert metadata["citations"][0]["encrypted_index"] == "encrypted-index"


def test_chat_stream_preserves_unknown_events_without_crashing() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {"id": "msg_unknown_event", "role": "assistant", "content": []},
                },
            ),
            _sse_event(
                "model_context_window_delta",
                {"type": "model_context_window_delta", "payload": {"remaining": 123}},
            ),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "ok"},
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_event("message_stop", {"type": "message_stop"}),
        )

    response = _client(httpx.MockTransport(handler)).chat(
        messages=[{"role": "user", "content": "hello"}],
        stream=True,
    )

    metadata = response.provider_metadata["anthropic_messages"]  # type: ignore[index]
    assert response.content == "ok"
    assert metadata["stream_metadata"]["unknown_events"][0]["event"] == "model_context_window_delta"


def test_chat_stream_surfaces_error_events_and_early_termination() -> None:
    def error_handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {"id": "msg_stream_error", "role": "assistant", "content": []},
                },
            ),
            _sse_event(
                "error",
                {
                    "type": "error",
                    "error": {
                        "type": "overloaded_error",
                        "message": "provider overloaded",
                    },
                },
            ),
        )

    with pytest.raises(LLMError, match="overloaded_error: provider overloaded"):
        _client(httpx.MockTransport(error_handler)).chat(
            messages=[{"role": "user", "content": "hello"}],
            stream=True,
        )

    def truncated_handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {"id": "msg_truncated", "role": "assistant", "content": []},
                },
            )
        )

    with pytest.raises(LLMError, match="ended before message_stop"):
        _client(httpx.MockTransport(truncated_handler)).chat(
            messages=[{"role": "user", "content": "hello"}],
            stream=True,
        )

    with pytest.raises(LLMError, match="no message_start"):
        _client(httpx.MockTransport(lambda _request: _sse_response())).chat(
            messages=[{"role": "user", "content": "hello"}],
            stream=True,
        )


def test_chat_surfaces_provider_errors() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"type": "invalid_request_error", "message": "bad request"}},
        )

    with pytest.raises(LLMError, match="LLM error 400: invalid_request_error: bad request"):
        _client(httpx.MockTransport(handler)).chat(
            messages=[{"role": "user", "content": "hello"}],
        )


def test_chat_rejects_empty_malformed_refusal_and_unsupported_options() -> None:
    with pytest.raises(LLMError, match="does not support response_format"):
        _client(httpx.MockTransport(lambda _request: httpx.Response(500))).chat(
            messages=[{"role": "user", "content": "hello"}],
            response_format={"type": "json_object"},
        )

    def empty_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"id": "msg_empty", "content": [], "stop_reason": "end_turn"}
        )

    with pytest.raises(LLMError, match="returned no assistant text or tool calls"):
        _client(httpx.MockTransport(empty_handler)).chat(
            messages=[{"role": "user", "content": "hello"}],
        )

    def malformed_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "msg_bad"})

    with pytest.raises(LLMError, match="missing content list"):
        _client(httpx.MockTransport(malformed_handler)).chat(
            messages=[{"role": "user", "content": "hello"}],
        )

    def refusal_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "msg_refusal",
                "content": [{"type": "refusal", "text": "I cannot help"}],
                "stop_reason": "refusal",
            },
        )

    with pytest.raises(LLMError, match="Anthropic Messages refusal"):
        _client(httpx.MockTransport(refusal_handler)).chat(
            messages=[{"role": "user", "content": "hello"}],
        )


def test_anthropic_chat_and_count_strip_state_from_different_credential_route() -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        sent.append(body)
        if str(request.url).endswith("/messages/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 12})
        return httpx.Response(
            200,
            json={
                "id": "msg_new",
                "model": "claude-sonnet-4-6",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            },
        )

    producer = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="credential-a",
        model="claude-sonnet-4-6",
    )
    consumer = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="credential-b",
        model="claude-sonnet-4-6",
        transport=httpx.MockTransport(handler),
    )
    messages = [
        {"role": "user", "content": "question"},
        {
            "role": "assistant",
            "content": "public answer",
            PROVIDER_METADATA_KEY: stamp_provider_metadata_for_route(
                {
                    "anthropic_messages": {
                        "content_blocks": [
                            {
                                "type": "thinking",
                                "thinking": "private-thinking-state",
                                "signature": "private-signature",
                            },
                            {"type": "text", "text": "public answer"},
                        ]
                    }
                },
                producer.route_identity,
            ),
        },
        {"role": "user", "content": "follow up"},
    ]

    assert consumer.count_input_tokens(messages=messages) is not None
    assert consumer.chat(messages=messages).content == "ok"

    assert len(sent) == 2
    assert all("private-" not in json.dumps(body) for body in sent)
    assert all("public answer" in json.dumps(body) for body in sent)


def test_anthropic_extra_headers_override_defaults_case_insensitively() -> None:
    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="fallback-key",
        model="claude-sonnet-4-6",
        extra_headers={
            "X-Api-Key": "override-key",
            "Anthropic-Version": "2099-01-01",
            "Content-Type": "application/custom+json",
        },
    )

    headers = client._headers()

    assert headers["x-api-key"] == "override-key"
    assert headers["anthropic-version"] == "2099-01-01"
    assert headers["content-type"] == "application/custom+json"
    assert len({name.casefold() for name in headers}) == len(headers)


def test_attached_images_are_sent_as_base64_and_web_links_as_urls() -> None:
    # Messages refuses a data URL in a URL source; an attached file must be base64.
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
    _system, messages, _ = _anthropic_messages_from_messages(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Ποιο είναι το χρώμα της εικόνας;"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
                    {
                        "type": "image_url",
                        "image_url": {"url": "https://example.com/chart.png", "detail": "high"},
                    },
                ],
            }
        ]
    )

    assert messages == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Ποιο είναι το χρώμα της εικόνας;"},
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": png},
                },
                {
                    "type": "image",
                    "source": {"type": "url", "url": "https://example.com/chart.png"},
                },
            ],
        }
    ]


@pytest.mark.parametrize(
    ("model", "effort", "output_effort"),
    [
        ("claude-3-5-haiku", "high", None),
        ("claude-haiku-3-5", "max", None),
        ("some-other-model", "high", None),
        ("claude-opus-4-6", "xhigh", "high"),
        ("claude-opus-4-8", "ultra", "max"),
    ],
)
def test_saved_effort_the_model_lacks_does_not_block_the_chat(
    model: str, effort: str, output_effort: str | None
) -> None:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            200, json={"role": "assistant", "content": [{"type": "text", "text": "ok"}]}
        )

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model=model,
        reasoning_effort=effort,
        transport=httpx.MockTransport(handler),
    )

    assert client.chat(messages=[{"role": "user", "content": "hi"}]).content == "ok"
    assert sent[0].get("output_config", {}).get("effort") == output_effort
    assert ("thinking" in sent[0]) == (output_effort is not None)


def _api_that_checks_thinking(
    refusals: list[str],
    *,
    accepted: list[dict[str, Any]] | None = None,
    steps: int | None = None,
    takes_the_role: bool = True,
) -> Callable[[httpx.Request], httpx.Response]:
    """Refuses replayed thinking the way Anthropic documents it for its newest models.

    A signature holds the system prompt, the tools and the messages before its block, and the
    block of thinking before it. Cache markers don't count. With ``steps``, every reply of that
    number ends the turn. ``accepted`` gets the requests that were answered.
    """
    accepted = [] if accepted is None else accepted

    def sign(value: Any) -> str:
        return hashlib.sha256(json.dumps(value).encode()).hexdigest()

    def plain(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: plain(item) for key, item in value.items() if key != "cache_control"}
        return [plain(item) for item in value] if isinstance(value, list) else value

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        roles = [message["role"] for message in body["messages"]]
        if "system" in roles and not takes_the_role:
            refusals.append("Invalid Messages role.")
            return httpx.Response(400, json={"error": {"message": refusals[-1]}})
        for index in (index for index, role in enumerate(roles) if role == "system"):
            assert roles[index - 1] == "user" and roles[index + 1 : index + 2] in (
                [],
                ["assistant"],
            )
        before = [plain(body.get("system")), plain(body.get("tools"))]
        previous = None
        for index, message in enumerate(body["messages"]):
            kept: list[Any] = []
            before.append([message["role"], kept])
            for place, block in enumerate(message["content"]):
                if block["type"] != "thinking":
                    kept.append(plain(block))
                    continue
                if block["signature"] != sign([before, previous]):
                    refusals.append(
                        f"messages.{index}.content.{place}: Invalid `signature` in `thinking` "
                        "block. The block is bound to a different conversation. Remove the block, "
                        'or set `thinking.block_binding.prefix_mismatch_behavior` to "drop_block".'
                    )
                    error = {"type": "invalid_request_error", "message": refusals[-1]}
                    return httpx.Response(400, json={"type": "error", "error": error})
                previous = block["signature"]
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 60})
        before.append(["assistant", []])
        signature = sign([before, previous])
        accepted.append(body)
        number = len(accepted)
        use = {"type": "tool_use", "id": f"toolu_{number}", "name": "fs_read", "input": {}}
        ends = steps and not number % steps
        content = [
            {"type": "thinking", "thinking": "", "signature": signature},
            {"type": "text", "text": "Έτοιμο."} if ends else use,
        ]
        if not body.get("stream"):
            return httpx.Response(200, json={"role": "assistant", "content": content})
        events = [("message_start", {"message": {"role": "assistant", "content": []}})]
        for index, block in enumerate(content):
            events.append(("content_block_start", {"index": index, "content_block": block}))
            events.append(("content_block_stop", {"index": index}))
        events.append(("message_stop", {}))
        return _sse_response(*(_sse_event(name, {"type": name, **data}) for name, data in events))

    return handler


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("change", ["system", "tools", "message"])
def test_a_chat_goes_on_when_its_earlier_thinking_is_refused(change: str, stream: bool) -> None:
    refusals: list[str] = []
    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-fable-5-2",
        prompt_cache_control_enabled=True,
        transport=httpx.MockTransport(_api_that_checks_thinking(refusals)),
        provider_sleep_fn=lambda _seconds: None,
    )

    def tool(name: str) -> dict[str, Any]:
        parameters = {"type": "object", "properties": {}}
        return {"type": "function", "function": {"name": name, "parameters": parameters}}

    chat: list[dict[str, Any]] = [
        {"role": "system", "content": "Startup."},
        {"role": "user", "content": "Διόρθωσε τον υπολογισμό."},
    ]
    tools = [tool("fs_read")]

    def step() -> None:
        reply = client.chat(messages=chat, tools=tools, stream=stream)
        chat.append(assistant_message_from_response(reply))
        for call in reply.tool_calls:
            chat.append({"role": "tool", "tool_call_id": call.id, "content": "結果"})

    step()
    step()
    assert refusals == []
    if change == "system":
        # An instruction added at the end stays in place and breaks nothing; the top prompt does.
        chat[0] = {"role": "system", "content": "Startup. Führe die Tests aus."}
    elif change == "tools":
        tools.append(tool("document_operation"))
    else:
        chat[1] = {**chat[1], "content": "Διόρθωσε τον υπολογισμό. 26/12/2026"}
    before = json.dumps(chat)
    assert client.count_input_tokens(messages=chat, tools=tools).input_tokens == 60
    assert json.dumps(chat) == before  # The chat itself keeps its thinking.
    assert len(refusals) == 1
    # Known from then on, and what is thought later is sent again and accepted.
    step()
    step()
    assert len(refusals) == 1
    # A second change is no end either.
    chat[0] = {"role": "system", "content": "Startup, neu."}
    step()
    assert len(refusals) == 2


def _thoughts(request: dict[str, Any]) -> int:
    return json.dumps(request["messages"]).count('"type": "thinking"')


def _cache_markers_are_settled(request: dict[str, Any]) -> bool:
    """Not more than the API takes, and none on what the app adds for one request."""
    marked = [
        (message["role"], block["type"])
        for message in request["messages"]
        for block in message["content"]
        if "cache_control" in block
    ]
    return json.dumps(request).count('"cache_control"') <= 4 and not (
        {("system", "text"), ("user", "text")} & set(marked)
    )


def _chat_session(tmp_path: Path, client: AnthropicMessagesClient, *, stream: bool = False):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    (project / "σημειώσεις.txt").write_text("42\n", encoding="utf-8")
    return create_session(
        cfg=AppConfig(model=client.model, routing_mode="code_only", stream=stream),
        root=project,
        mode="review",
        yes=True,
        max_steps=20,
        no_log=False,
        surface=NoopSurface(),
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        hooks_enabled=False,
        client_override=client,
        compactor_client_override=client,
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="chat",
    )


@pytest.mark.parametrize("takes_the_role", [True, False], ids=["api", "role-refused"])
@pytest.mark.parametrize("stream", [False, True])
def test_turns_and_a_reopened_chat_keep_all_thinking_without_a_refusal(
    tmp_path: Path, no_refusals_known, stream: bool, takes_the_role: bool
) -> None:
    refusals: list[str] = []
    accepted: list[dict[str, Any]] = []
    client = _official(
        _api_that_checks_thinking(
            refusals, accepted=accepted, steps=4, takes_the_role=takes_the_role
        )
    )

    first = _chat_session(tmp_path, client, stream=stream)
    try:
        for text in ("Διάβασε τις σημειώσεις.", "Und jetzt noch einmal."):
            assert first.run_turn(text) == 0
    finally:
        first.close()
    # The app's instructions for the turn are sent, and none of its marks.
    assert "Persistent memory is available." in json.dumps(accepted[-1])
    assert "_alysis" not in json.dumps(accepted)
    assert len(accepted) == 8
    second = _chat_session(tmp_path, client, stream=stream)
    try:
        reopen_session(second)
        assert second.run_turn("もう一度お願いします。") == 0
    finally:
        second.close()
    assert refusals == ([] if takes_the_role else ["Invalid Messages role."])
    assert [_thoughts(request) for request in accepted] == list(range(12))
    assert all(_cache_markers_are_settled(request) for request in accepted)


def test_context_of_one_message_costs_no_refusal_after_the_first(
    tmp_path: Path, no_refusals_known
) -> None:
    refusals: list[str] = []
    accepted: list[dict[str, Any]] = []
    client = _official(_api_that_checks_thinking(refusals, accepted=accepted, steps=3))
    session = _chat_session(tmp_path, client)
    try:
        for number in range(3):
            shown = f"Έξοδος τερματικού {number}"
            assert session.run_turn("Τι λέει;", ephemeral_user_messages=[shown]) == 0
            assert shown in json.dumps(accepted[-1], ensure_ascii=False)
    finally:
        session.close()
    # The next message no longer has it, so what was thought under it is not valid any more.
    assert [_thoughts(request) for request in accepted] == [0, 1, 2] * 3
    assert len(refusals) == 1


def _step_with_notes(client: AnthropicMessagesClient, chat: list, notes: list) -> None:
    """One step as a turn does it: what is for this request only follows the conversation."""
    before = json.dumps(chat)
    reply = client.chat(messages=[*chat, *notes])
    assert json.dumps(chat) == before
    chat.append(assistant_message_from_response(reply))
    for call in reply.tool_calls:
        chat.append({"role": "tool", "tool_call_id": call.id, "content": "結果"})


def _note(text: str, role: str = "system") -> dict[str, Any]:
    return {"role": role, "content": text, REQUEST_ONLY_MESSAGE_KEY: True}


def test_a_note_for_one_step_costs_the_thinking_of_that_step_only(no_refusals_known) -> None:
    refusals: list[str] = []
    accepted: list[dict[str, Any]] = []
    client = _official(_api_that_checks_thinking(refusals, accepted=accepted))
    chat: list[dict[str, Any]] = [
        {"role": "system", "content": "Startup."},
        {"role": "user", "content": "Διόρθωσε τον υπολογισμό."},
    ]
    turn = _note("Prüfe zuerst die Tests.")
    for _ in range(2):
        _step_with_notes(client, chat, [turn])
    _step_with_notes(client, chat, [turn, _note("Μόνο ένα βήμα ακόμη.")])
    assert accepted[-1]["messages"][-1]["content"][0]["text"].endswith("Μόνο ένα βήμα ακόμη.")
    for _ in range(2):
        _step_with_notes(client, chat, [turn])
    # The API says once that it checks. A later note, in any chat of this process, costs nothing.
    assert len(refusals) == 1
    assert [_thoughts(request) for request in accepted] == [0, 1, 2, 2, 3]
    _step_with_notes(client, chat, [turn, _note("最後の一歩です。")])
    _step_with_notes(client, chat, [turn])
    assert len(refusals) == 1
    assert [_thoughts(request) for request in accepted[-2:]] == [4, 4]
    last = json.dumps(accepted[-1], ensure_ascii=False)
    assert last.count("Prüfe zuerst die Tests.") == 1
    assert "Μόνο ένα βήμα ακόμη." not in last and "最後の一歩です。" not in last
    # What was thought is left out of the requests, never of the chat.
    assert json.dumps(chat).count('"type": "thinking"') == len(accepted)


def test_a_note_that_changes_is_sent_once_and_as_it_is_now(no_refusals_known) -> None:
    refusals: list[str] = []
    accepted: list[dict[str, Any]] = []
    client = _official(_api_that_checks_thinking(refusals, accepted=accepted))
    chat: list[dict[str, Any]] = [{"role": "user", "content": "Τι ξέρεις για μένα;"}]
    rules = _note("Regeln der Runde.")
    _step_with_notes(client, chat, [])
    for memory in (
        "Μένει στην Πάτρα.",
        "Μένει στην Πάτρα.",
        "Μένει στον Βόλο.",
        "Μένει στον Βόλο.",
    ):
        _step_with_notes(client, chat, [rules, _note(memory)])
    last = json.dumps(accepted[-1], ensure_ascii=False)
    assert "Πάτρα" not in last  # What a person changed or deleted doesn't come back.
    assert last.count("Βόλο") == last.count("Regeln der Runde.") == 1
    # The thinking from before the first note and under the current ones is still there.
    assert _thoughts(accepted[-1]) == 2
    assert len(refusals) == 1


@pytest.mark.parametrize("context_key", [REQUEST_ONLY_MESSAGE_KEY, REQUEST_CONTEXT_MESSAGE_KEY])
def test_context_for_a_turn_stays_where_the_turn_got_it(no_refusals_known, context_key) -> None:
    refusals: list[str] = []
    accepted: list[dict[str, Any]] = []
    client = _official(_api_that_checks_thinking(refusals, accepted=accepted))
    chat: list[dict[str, Any]] = []
    for turn, question in enumerate(("Τι ώρα είναι;", "Und in Tokio?")):
        chat.append({"role": "user", "content": question})
        context = {"role": "user", "content": f"Ώρα: 06:1{turn}", context_key: True}
        for _ in range(3):
            _step_with_notes(client, chat, [context])
    assert [_thoughts(request) for request in accepted] == [0, 1, 2, 0, 1, 2]
    assert len(refusals) == 1  # When the first turn's context left; known from then on.
    assert "06:10" not in json.dumps(accepted[-1])
    assert "_alysis" not in json.dumps(accepted)


def test_where_thinking_is_not_checked_none_is_left_out(no_refusals_known) -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        thought = {"type": "thinking", "thinking": "", "signature": f"s{len(requests)}"}
        return httpx.Response(200, json={**_DONE, "content": [thought, *_DONE["content"]]})

    client = _official(handler)
    chat: list[dict[str, Any]] = []
    for number in range(4):
        chat.append({"role": "user", "content": "Συνέχισε."})
        _step_with_notes(client, chat, [_note(f"Schritt {number}")])
    assert [_thoughts(request) for request in requests] == [0, 1, 2, 3]


@pytest.mark.parametrize(
    ("status", "said"),
    [
        (400, "max_tokens: too large"),
        (400, "messages.1.content.0: Invalid `signature` in `thinking` block."),
        (500, "thinking signature service unavailable"),
    ],
)
def test_a_refusal_that_sending_again_cannot_mend_is_told(status: int, said: str) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json={"error": {"message": said}})

    client = AnthropicMessagesClient(
        base_url="https://api.anthropic.com/v1",
        api_key="test-key",
        model="claude-fable-5-2",
        provider_retry_settings=ProviderRetrySettings(max_retries=0),
        transport=httpx.MockTransport(handler),
        provider_sleep_fn=lambda _seconds: None,
    )
    with pytest.raises(LLMError, match=said[:12]):
        client.chat(messages=[{"role": "user", "content": "Γεια"}])
    assert len(requests) == 1
