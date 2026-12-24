"""A chat keeps working when the next model's provider refuses the earlier provider's call ids."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest

from alysis_code.llm.anthropic_messages import _anthropic_messages_from_messages
from alysis_code.llm.openai_compat import OpenAICompatClient

_GEMINI_ID = "alysis_gemini_idless_" + "0" * 32
_KIMI_ID = "functions.fs_read:0"


def _history(*call_ids: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "Read it."}]
    for call_id in call_ids:
        messages += [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "fs_read", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": call_id, "content": "text"},
        ]
    return messages


def _chat_ids(base_url: str, *call_ids: str) -> list[str]:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Done."}}]})

    client = OpenAICompatClient(
        base_url=base_url,
        api_key="test-key",
        model="some-model",
        transport=httpx.MockTransport(handler),
    )
    messages = _history(*call_ids)
    before = json.dumps(messages)
    client.chat(messages=messages)
    assert json.dumps(messages) == before
    wire = requests[0]["messages"]
    calls = [m["tool_calls"][0]["id"] for m in wire if m.get("tool_calls")]
    assert [m["tool_call_id"] for m in wire if m["role"] == "tool"] == calls
    return calls


def _anthropic_ids(messages: list[dict[str, Any]]) -> list[str]:
    _, wire, _ = _anthropic_messages_from_messages(messages)
    blocks = [block for message in wire for block in message["content"]]
    calls = [block["id"] for block in blocks if block["type"] == "tool_use"]
    assert [b["tool_use_id"] for b in blocks if b["type"] == "tool_result"] == calls
    return calls


def test_anthropic_accepts_every_id_and_none_twice() -> None:
    ids = _anthropic_ids(_history("toolu_ok-1", _KIMI_ID, "call_0", "call_0", _GEMINI_ID))

    assert all(re.fullmatch(r"[a-zA-Z0-9_-]+", call_id) for call_id in ids)
    assert len(set(ids)) == 5
    assert (ids[0], ids[2], ids[4]) == ("toolu_ok-1", "call_0", _GEMINI_ID)
    # The same history is sent the same way every time, so it stays cached.
    assert ids == _anthropic_ids(_history("toolu_ok-1", _KIMI_ID, "call_0", "call_0", _GEMINI_ID))


def test_chat_completions_ids_stay_within_the_length_limit() -> None:
    ids = _chat_ids("https://api.openai.com/v1", _GEMINI_ID, _KIMI_ID, "call_abc")

    assert len(ids[0]) <= 40
    assert ids[1:] == [_KIMI_ID, "call_abc"]


def test_another_servers_own_long_ids_go_back_as_it_sent_them() -> None:
    """Some gateways keep a model's signature in the id and need it back."""
    signed = "call_abc123__thought__" + "c2ln" * 40

    assert _chat_ids("https://gateway.example/v1", signed, _KIMI_ID) == [signed, _KIMI_ID]


def test_mistral_ids_are_nine_letters_and_digits() -> None:
    ids = _chat_ids("https://api.mistral.ai/v1", _GEMINI_ID, "call_abc", "D681PevKs")

    assert all(re.fullmatch(r"[a-zA-Z0-9]{9}", call_id) for call_id in ids)
    assert len(set(ids)) == 3
    assert ids[2] == "D681PevKs"


@pytest.mark.parametrize("stream", [False, True])
def test_calls_a_server_sends_without_an_id_get_their_own(stream: bool) -> None:
    call = {"type": "function", "function": {"name": "fs_read", "arguments": "{}"}}

    def handler(request: httpx.Request) -> httpx.Response:
        if not stream:
            return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [call]}}]})
        chunk = {"choices": [{"delta": {"tool_calls": [{"index": 0, **call}]}}]}
        end = {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}
        body = "".join(f"data: {json.dumps(item)}\n\n" for item in (chunk, end))
        return httpx.Response(
            200, text=body + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"}
        )

    client = OpenAICompatClient(
        base_url="http://127.0.0.1:9/v1",
        api_key="",
        model="local-model",
        transport=httpx.MockTransport(handler),
    )
    ids = [
        call.id
        for _ in range(2)
        for call in client.chat(
            messages=[{"role": "user", "content": "Read it."}],
            stream=stream,
            on_text_delta=(lambda _text: None) if stream else None,
        ).tool_calls
    ]

    assert len(ids) == 2 and len(set(ids)) == 2 and all(ids)
