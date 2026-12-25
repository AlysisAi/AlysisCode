"""A finished reply that holds nothing is recovered from on every chat protocol.

Models sometimes end their turn with no text and no tool call, most often right after a tool
result. Some clients return that reply and others raise ``LLMEmptyResponseError``; the turn asks
again the same way for both instead of ending. A reply the provider withheld is still reported.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.types import LLMEmptyResponseError, LLMError
from alysis_code.session_store import read_session_events

_ANSWER = "Η λίστα έχει δύο είδη: ψωμί και γάλα."


def _anthropic(kind: str) -> dict[str, Any]:
    content = {
        "call": [
            {"type": "tool_use", "id": "c", "name": "fs_read", "input": {"path": "λίστα.txt"}}
        ],
        "empty": [],
        "thinking": [{"type": "thinking", "thinking": "Σκέφτομαι", "signature": "s"}],
        "answer": [{"type": "text", "text": _ANSWER}],
    }[kind]
    return {"id": "m", "role": "assistant", "content": content, "stop_reason": "end_turn"}


def _gemini(kind: str) -> dict[str, Any]:
    content: dict[str, Any] = {"role": "model"}
    parts = {
        "call": [{"functionCall": {"name": "fs_read", "args": {"path": "λίστα.txt"}}}],
        "thinking": [{"text": "Σκέφτομαι", "thought": True}],
        "answer": [{"text": _ANSWER}],
    }.get(kind)
    if parts is not None:
        content["parts"] = parts
    return {"candidates": [{"content": content, "finishReason": "STOP"}]}


def _compat(kind: str) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": ""}
    if kind == "call":
        arguments = json.dumps({"path": "λίστα.txt"})
        call = {"id": "c", "type": "function"}
        call["function"] = {"name": "fs_read", "arguments": arguments}  # type: ignore[assignment]
        message["tool_calls"] = [call]
    elif kind == "thinking":
        message["reasoning_content"] = "Σκέφτομαι"
    elif kind == "answer":
        message["content"] = _ANSWER
    return {"choices": [{"message": message, "finish_reason": "stop"}]}


def _responses(kind: str) -> dict[str, Any]:
    output: list[dict[str, Any]] = {
        "call": [
            {
                "type": "function_call",
                "call_id": "c",
                "name": "fs_read",
                "arguments": json.dumps({"path": "λίστα.txt"}),
            }
        ],
        "empty": [],
        "thinking": [{"type": "reasoning", "summary": []}],
        "answer": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": _ANSWER}],
            }
        ],
    }[kind]
    return {"id": "r", "status": "completed", "output": output}


def _client(client_type: Any, model: str, payloads: list[dict[str, Any]]) -> Any:
    remaining = list(payloads)
    return client_type(
        base_url="https://example.com/v1",
        api_key="test",
        model=model,
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=remaining.pop(0))),
        provider_sleep_fn=lambda _seconds: None,
    )


def _without_token_count(client: Any) -> Any:
    client.count_input_tokens = lambda **_kwargs: None
    return client


@pytest.mark.parametrize("empty", ["empty", "thinking"])
@pytest.mark.parametrize(
    ("client_type", "model", "payload"),
    [
        pytest.param(AnthropicMessagesClient, "claude-sonnet-4-6", _anthropic, id="claude"),
        pytest.param(GeminiGenerateContentClient, "gemini-3-flash", _gemini, id="gemini"),
        pytest.param(OpenAICompatClient, "some-model", _compat, id="chat-completions"),
        pytest.param(OpenAIResponsesClient, "gpt-model", _responses, id="responses"),
    ],
)
def test_a_turn_asks_again_after_an_empty_reply(
    tmp_path: Path, client_type: Any, model: str, payload: Any, empty: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "λίστα.txt").write_text("ψωμί\nγάλα\n", encoding="utf-8")
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only", stream=False),
        root=workspace,
        mode="auto",
        yes=True,
        max_steps=8,
        no_log=False,
        api_key_override="test-key",
        verification_enabled=False,
        enable_compaction=False,
        session_log_dir_override=tmp_path / "sessions",
    )
    session.client = _without_token_count(
        _client(client_type, model, [payload("call"), payload(empty), payload("answer")])
    )
    try:
        exit_code = session.run_turn("Τι έχει η λίστα;")
        log_path = session.store.path
    finally:
        session.close()

    finals = [
        e["payload"]["content"] for e in read_session_events(log_path) if e["type"] == "final"
    ]
    assert exit_code == 0
    assert finals == [_ANSWER]


@pytest.mark.parametrize("content", [{"content": {"role": "model"}}, {}], ids=["no-parts", "none"])
@pytest.mark.parametrize(
    ("finish_reason", "withheld"),
    [
        ("STOP", False),
        ("MALFORMED_FUNCTION_CALL", False),
        ("SAFETY", True),
        ("PROHIBITED_CONTENT", True),
        ("RECITATION", True),
    ],
)
def test_gemini_tells_an_empty_reply_from_a_withheld_one(
    content: dict[str, Any], finish_reason: str, withheld: bool
) -> None:
    payload = {"candidates": [{**content, "finishReason": finish_reason}]}
    client = _client(GeminiGenerateContentClient, "gemini-3-flash", [payload])

    with pytest.raises(LLMError, match=finish_reason) as caught:
        client.chat(messages=[{"role": "user", "content": "Γεια"}])
    assert isinstance(caught.value, LLMEmptyResponseError) is not withheld


@pytest.mark.parametrize("stream", [True, False])
def test_a_filtered_chat_completions_reply_is_a_refusal_not_an_empty_answer(stream: bool) -> None:
    requests: list[httpx.Request] = []

    def reply(content: str) -> httpx.MockTransport:
        choice = {"index": 0, "finish_reason": "content_filter"}
        part = {"role": "assistant", "content": content}

        def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if stream:
                event = json.dumps({"choices": [{**choice, "delta": part}]}, ensure_ascii=False)
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=f"data: {event}\n\ndata: [DONE]\n\n".encode(),
                )
            return httpx.Response(200, json={"choices": [{**choice, "message": part}]})

        return httpx.MockTransport(handle)

    def ask(content: str) -> str:
        client = OpenAICompatClient(
            base_url="https://example.com/v1", api_key="k", model="m", transport=reply(content)
        )
        return client.chat(messages=[{"role": "user", "content": "γεια"}], stream=stream).content

    with pytest.raises(LLMError, match="withheld its answer"):
        ask("")
    assert len(requests) == 1
    # What was said before the filter stepped in is still an answer.
    assert ask("Μισή απάντηση") == "Μισή απάντηση"
