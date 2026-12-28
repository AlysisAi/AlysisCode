"""Every request names the output limit the serving route declares for its model.

Without a named limit a provider applies an unstated default of its own (the Alysis gateway uses
8,192 tokens), and a thinking model can spend all of it before answering. The limit comes from a
source that declares it for the route: the person's settings, the signed-in provider's account
catalog or the active provider's official model list. A table matched by model name alone, a
conservative default or the unknown-model fallback is never named.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from alysis_code.config import AppConfig
from alysis_code.llm import factory
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.output_limit import declared_output_limit
from alysis_code.model_registry import OFFICIAL_PROVIDER_MODEL_CATALOG_SOURCE, ModelMeta

_MESSAGES = [{"role": "user", "content": "Γράψε μια σύντομη απάντηση."}]


def _meta(source: str, limit: int = 65_536) -> ModelMeta:
    return ModelMeta(
        model_name="any-model",
        context_window_tokens=1_000_000,
        max_output_tokens=limit,
        source=source,
        field_sources={"max_output_tokens": source},
    )


@pytest.mark.parametrize(
    "source",
    [
        f"{OFFICIAL_PROVIDER_MODEL_CATALOG_SOURCE}:alysis",
        f"{OFFICIAL_PROVIDER_MODEL_CATALOG_SOURCE}:openai",
        "provider_auth:chatgpt",
        "user:endpoints['local'].models['any-model']",
        "env:ALYSIS_MAX_OUTPUT_TOKENS",
    ],
)
def test_a_limit_declared_for_the_route_is_used(source: str) -> None:
    assert declared_output_limit(_meta(source)) == 65_536


@pytest.mark.parametrize(
    "source",
    [
        "bundled_litellm_snapshot",
        "canonical_model_catalog",
        "built_in",
        "fallback",
        "provider_auth:chatgpt:conservative-default",
        "",
    ],
)
def test_a_limit_found_by_name_or_guessed_is_never_named(source: str) -> None:
    assert declared_output_limit(_meta(source)) is None


def _chat_completion(*, finish_reason: str = "stop", completion_tokens: int = 10) -> dict:
    return {
        "id": "chatcmpl-1",
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": completion_tokens, "total_tokens": 15},
    }


def _named(payload: dict[str, Any]) -> int | None:
    return payload.get("max_tokens", payload.get("max_completion_tokens"))


def _compat(replies: list[dict], **kwargs: Any) -> tuple[OpenAICompatClient, list[dict]]:
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json=replies[min(len(payloads), len(replies)) - 1])

    client = OpenAICompatClient(
        base_url="https://llm.example.test/v1",
        api_key="test-key",
        model="test-model",
        transport=httpx.MockTransport(handler),
        **kwargs,
    )
    return client, payloads


def test_chat_completions_name_the_declared_limit_from_the_first_request() -> None:
    client, payloads = _compat([_chat_completion()])
    client.set_declared_output_limit(65_536)
    client.chat(messages=_MESSAGES)
    client.chat(messages=_MESSAGES, max_tokens=64)  # a caller's own limit still wins
    assert [_named(payload) for payload in payloads] == [65_536, 64]


def test_chat_completions_without_a_declared_limit_are_unchanged() -> None:
    client, payloads = _compat([_chat_completion()])
    client.chat(messages=_MESSAGES)
    assert _named(payloads[0]) is None


def test_a_limit_declared_for_another_model_is_not_named() -> None:
    client, payloads = _compat([_chat_completion()])
    client.set_declared_output_limit(65_536)
    client.model = "another-model"
    client.chat(messages=_MESSAGES)
    assert _named(payloads[0]) is None


def test_a_reply_cut_off_below_the_declared_limit_never_lowers_it() -> None:
    # A provider may cap a request below the model's own limit. The raised allowance chosen
    # after that cut-off must not replace the larger declared limit.
    client, payloads = _compat(
        [
            _chat_completion(finish_reason="length", completion_tokens=32_000),
            _chat_completion(),
        ],
        output_token_ceiling=128_000,
    )
    client.set_declared_output_limit(128_000)
    client.chat(messages=_MESSAGES)
    client.chat(messages=_MESSAGES)
    assert [_named(payload) for payload in payloads] == [128_000, 128_000]


def test_responses_name_the_declared_limit() -> None:
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "resp_1",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "id": "msg_1",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }
                ],
                "usage": {"input_tokens": 5, "output_tokens": 1, "total_tokens": 6},
            },
        )

    client = OpenAIResponsesClient(
        base_url="https://provider.invalid/v1",
        api_key="test-key",
        model="test-model",
        provider_key="openai",
        transport=httpx.MockTransport(handler),
    )
    client.chat(messages=_MESSAGES)
    client.set_declared_output_limit(128_000)
    client.chat(messages=_MESSAGES)
    assert [payload.get("max_output_tokens") for payload in payloads] == [None, 128_000]


def test_gemini_names_the_declared_limit() -> None:
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "responseId": "resp_1",
                "candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}}],
            },
        )

    client = GeminiGenerateContentClient(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key="test-key",
        model="test-model",
        transport=httpx.MockTransport(handler),
    )
    client.set_declared_output_limit(65_536)
    client.chat(messages=_MESSAGES)
    assert payloads[0]["generationConfig"]["maxOutputTokens"] == 65_536


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (f"{OFFICIAL_PROVIDER_MODEL_CATALOG_SOURCE}:alysis", 65_536),
        ("bundled_litellm_snapshot", None),
    ],
)
def test_new_clients_carry_the_routes_declared_limit(source: str, expected: int | None) -> None:
    client, _ = _compat([_chat_completion()])
    finished = factory._finish_client(AppConfig(), _meta(source), client, None)
    assert finished.declared_output_limit_for_model() == expected
