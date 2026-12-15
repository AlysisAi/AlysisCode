import json
from pathlib import Path

import httpx
import pytest

from alysis_code import model_registry
from alysis_code.failure_category import is_context_window_exceeded_error
from alysis_code.llm.hosted_request_limits import (
    hosted_chat_capacity_ratio,
    hosted_chat_input_bound,
    validate_hosted_chat_capacity,
)
from alysis_code.llm.openai_compat import (
    OpenAICompatClient,
    attach_provider_metadata_to_assistant_message,
)
from alysis_code.llm.types import LLMError


def test_hosted_bound_matches_gateway_fixtures():
    fixtures = json.loads(
        (Path(__file__).parent / "fixtures/hosted_request_capacity.json").read_text(
            encoding="utf-8"
        )
    )
    for case in fixtures:
        assert hosted_chat_input_bound(case["payload"]) == case["bound"]


@pytest.mark.parametrize(
    "model", ["deepseek-flash", "deepseek-v4-flash-vision-exp", "glm-5.3-flash", "gemini-4-carbon"]
)
def test_hosted_preflight_rejects_context_before_http_without_inflating_token_usage(model):
    calls = []
    client = OpenAICompatClient(
        base_url="https://gateway.test/v1",
        api_key="test",
        model=model,
        provider_key="alysis",
        transport=httpx.MockTransport(lambda request: calls.append(request)),
    )
    messages = [{"role": "user", "content": "a" * 530000}]
    assert client.request_capacity_ratio(messages=messages) > 1
    assert client.count_input_tokens(messages=messages).input_tokens < 200000
    with pytest.raises(LLMError, match="context_length_exceeded") as exc:
        client.chat(messages=messages)
    assert is_context_window_exceeded_error(exc.value)
    assert exc.value.provider_response_code == "context_length_exceeded"
    assert calls == []


@pytest.mark.parametrize(
    "base_url,model",
    [
        ("https://api.deepseek.com", "deepseek-flash"),
        ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-4-carbon"),
        ("https://api.together.ai/v1", "nvidia/NVIDIA-Nemotron-3.5-Super-VL"),
    ],
)
def test_direct_routes_keep_their_native_capacity(base_url, model):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = OpenAICompatClient(
        base_url=base_url,
        api_key="test",
        model=model,
        transport=httpx.MockTransport(respond),
    )
    messages = [{"role": "user", "content": "a" * 530000}]
    assert client.request_capacity_ratio(messages=messages) == 0
    assert client.chat(messages=messages).content == "ok"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "model,canonical,rewritten",
    [
        ("deepseek-v4-flash", "deepseek-flash", True),
        ("deepseek-v4-flash-vision-exp", "deepseek-flash", True),
        ("deepseek-v4.1-flash-expires-on-0910", "deepseek-flash", True),
        ("DeepSeek-V4-Flash-Vision-Exp", "deepseek-flash", False),
        ("nvidia/NVIDIA-Nemotron-3.5-Super-VL", "nemotron-3.5-super-vl", False),
        ("zai-org/GLM-5.3-Flash", "glm-5.3-flash", False),
    ],
)
def test_hosted_admission_counts_only_the_gateway_rewrites_and_preserves_outbound_id(
    model, canonical, rewritten
):
    messages = [{"role": "user", "content": "Γεια, κόσμε 👋"}]
    payload = {"model": model, "messages": messages, "stream": True}
    expected_delta = 0 if rewritten else 2 * (len(model) - len(canonical))
    assert hosted_chat_input_bound(payload) == (
        hosted_chat_input_bound({**payload, "model": canonical}) + expected_delta
    )
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = OpenAICompatClient(
        base_url="https://api.alysiscode.com/v1",
        api_key="test",
        model=model,
        transport=httpx.MockTransport(respond),
    )
    assert 0 < client.request_capacity_ratio(messages=messages) < 1
    assert client.chat(messages=messages).content == "ok"
    assert sent[0]["model"] == model


@pytest.mark.parametrize(
    "model,limit",
    [
        ("deepseek-v4-flash-vision-exp", 1_048_576),
        ("DeepSeek-V4.1-Flash", 1_000_000),
        ("nvidia/NVIDIA-Nemotron-3.5-Super-VL", 262_144),
        ("google/gemini-4-carbon", 1_000_000),
        ("Mistral-Small-4", 256_000),
        ("openai/gpt-oss-120b", 131_072),
        ("MiniMax-M3", 524_288),
        ("unknown-model", 1_048_576),
    ],
)
def test_hosted_admission_rejects_bound_at_the_serving_limit(model, limit):
    message = {"role": "user", "content": ""}
    payload = {"model": model, "messages": [message]}
    room = (limit - hosted_chat_input_bound(payload)) // 2
    message["content"] = "a" * (room - 1)
    assert hosted_chat_capacity_ratio(payload) < 1
    validate_hosted_chat_capacity(payload)

    message["content"] += "a"
    assert hosted_chat_input_bound(payload) == limit
    assert hosted_chat_capacity_ratio(payload) > 1
    with pytest.raises(LLMError, match="context_length_exceeded"):
        validate_hosted_chat_capacity(payload)


def test_new_catalog_alias_uses_admission_bound_separately_from_context(monkeypatch):
    model, alias = "admission-fixture-model", "admission-fixture-alias"
    monkeypatch.setitem(
        model_registry._OFFICIAL_PROVIDER_MODEL_METADATA["alysis"],
        model,
        {"context_window_tokens": 100_000, "openai_compat_hosted_input_bound_limit": 8_000},
    )
    monkeypatch.setitem(model_registry._PROVIDER_CANONICAL_MODEL_IDS["alysis"], alias, model)
    payload = {"model": alias, "messages": [{"role": "user", "content": "α" * 1000}]}

    assert 8_000 < hosted_chat_input_bound(payload) < 100_000
    assert hosted_chat_capacity_ratio(payload) > 1
    with pytest.raises(LLMError, match="context_length_exceeded"):
        validate_hosted_chat_capacity(payload)


@pytest.mark.parametrize("repeat,expected", [(1, 5610), (2000, 149538)])
def test_hosted_signed_thinking_counts_replayed_bytes_instead_of_image_allowance(repeat, expected):
    # Gateway prepareRequest bounds for the same short and long signed histories.
    chunks = [
        {
            "type": "thinking",
            "thinking": [{"type": "text", "text": "δεύτερη επιλογή 选项" * repeat}],
            "signature": "synthetic-signed-chunk",
            "closed": True,
        },
        {"type": "text", "text": "Answer"},
    ]
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": chunks}}]})

    client = OpenAICompatClient(
        base_url="https://gateway.test/v1",
        api_key="test",
        provider_key="alysis",
        model="mistral-large-4",
        reasoning_trace_adapter="mistral_thinking",
        transport=httpx.MockTransport(respond),
    )
    messages = [{"role": "user", "content": "start"}]
    reply = client.chat(messages=messages, temperature=0.2)
    messages += [
        attach_provider_metadata_to_assistant_message(
            {"role": "assistant", "content": reply.content}, reply
        ),
        {"role": "user", "content": "continue"},
    ]
    client.chat(messages=messages, temperature=0.2)
    assert sent[-1]["messages"][1]["content"] == chunks
    assert hosted_chat_input_bound(sent[-1]) == expected


def test_body_overflow_triggers_recovery_but_generic_validation_does_not():
    assert is_context_window_exceeded_error('LLM error 413: {"code":"hosted_request_too_large"}')
    assert not is_context_window_exceeded_error(
        'LLM error 400: {"code":"invalid_request_error","message":"Unknown hosted model."}'
    )
