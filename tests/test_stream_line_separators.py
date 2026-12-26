"""Text with Unicode line separators streams whole on every chat protocol.

Only CR, LF and CRLF end an event-stream line, and JSON may hold every other separator as it is.
Documents people paste or ask about (Word, PDFs, web pages) contain them, so a model repeats
them in its reply or in a tool argument.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.types import LLMError

_SEPARATORS = ["\u2028", "\u2029", "\x85"]
_CALL_ID = "call_1"


def _anthropic_events(text: str) -> list[dict[str, Any]]:
    return [
        {"type": "message_start", "message": {"id": "m", "role": "assistant", "content": []}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": _CALL_ID, "name": "fs_write", "input": {}},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {
                "type": "input_json_delta",
                "partial_json": json.dumps({"content": text}, ensure_ascii=False),
            },
        },
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ]


def _gemini_events(text: str) -> list[dict[str, Any]]:
    parts = [
        {"text": text},
        {"functionCall": {"id": _CALL_ID, "name": "fs_write", "args": {"content": text}}},
    ]
    return [
        {
            "candidates": [
                {"content": {"role": "model", "parts": parts}, "finishReason": "STOP"},
            ]
        }
    ]


def _compat_events(text: str) -> list[dict[str, Any]]:
    call = {
        "index": 0,
        "id": _CALL_ID,
        "function": {
            "name": "fs_write",
            "arguments": json.dumps({"content": text}, ensure_ascii=False),
        },
    }
    return [{"choices": [{"index": 0, "delta": {"content": text, "tool_calls": [call]}}]}]


def _responses_events(text: str) -> list[dict[str, Any]]:
    output = [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        },
        {
            "type": "function_call",
            "call_id": _CALL_ID,
            "name": "fs_write",
            "arguments": json.dumps({"content": text}, ensure_ascii=False),
        },
    ]
    return [
        {
            "type": "response.completed",
            "response": {"id": "r", "status": "completed", "output": output},
        }
    ]


_every_protocol = pytest.mark.parametrize(
    ("client_type", "model", "events"),
    [
        pytest.param(AnthropicMessagesClient, "claude-sonnet-4-6", _anthropic_events, id="claude"),
        pytest.param(GeminiGenerateContentClient, "gemini-3-flash", _gemini_events, id="gemini"),
        pytest.param(OpenAICompatClient, "some-model", _compat_events, id="chat-completions"),
        pytest.param(OpenAIResponsesClient, "gpt-model", _responses_events, id="responses"),
    ],
)


@pytest.mark.parametrize("separator", _SEPARATORS)
@_every_protocol
def test_a_unicode_line_separator_does_not_cut_a_streamed_reply(
    client_type: Any, model: str, events: Any, separator: str
) -> None:
    text = f"Πρώτη γραμμή{separator}Δεύτερη γραμμή"
    body = "".join(
        f"data: {json.dumps(event, ensure_ascii=False)}\r\n\r\n" for event in events(text)
    )
    if client_type is OpenAICompatClient:
        body += "data: [DONE]\r\n\r\n"

    client = client_type(
        base_url="https://example.com/v1",
        api_key="test",
        model=model,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=body.encode()
            )
        ),
    )
    response = client.chat(messages=[{"role": "user", "content": "Γράψε το"}], stream=True)

    assert response.content == text
    assert [call.arguments for call in response.tool_calls] == [{"content": text}]


@_every_protocol
def test_half_an_emoji_does_not_fail_a_streamed_reply(
    client_type: Any, model: str, events: Any
) -> None:
    # A server that cuts text by UTF-16 units sends half an emoji as an escape in its JSON.
    text = "Γεια \ud83d σου"
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events(text))
    if client_type is OpenAICompatClient:
        body += "data: [DONE]\n\n"

    client = client_type(
        base_url="https://example.com/v1",
        api_key="test",
        model=model,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=body.encode("ascii")
            )
        ),
    )
    response = client.chat(messages=[{"role": "user", "content": "Γράψε το"}], stream=True)

    assert response.content == text
    assert [call.arguments for call in response.tool_calls] == [{"content": text}]


@pytest.mark.parametrize(
    ("client_type", "model", "events"),
    [
        pytest.param(AnthropicMessagesClient, "claude-sonnet-4-6", _anthropic_events, id="claude"),
        pytest.param(GeminiGenerateContentClient, "gemini-2.5-pro", _gemini_events, id="gemini"),
    ],
)
def test_a_streamed_call_with_a_number_that_is_not_json_is_not_taken(
    client_type: Any, model: str, events: Any
) -> None:
    # Taken, it would be saved, and no later request of the chat could be written as JSON.
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events("number"))
    body = body.replace('\\"number\\"', "NaN").replace('{"content": "number"}', '{"content": NaN}')
    assert "NaN" in body
    client = client_type(
        base_url="https://example.com/v1",
        api_key="test",
        model=model,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=body.encode("ascii")
            )
        ),
    )

    with pytest.raises(LLMError):
        client.chat(messages=[{"role": "user", "content": "Write it"}], stream=True)
