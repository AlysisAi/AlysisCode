import json

import httpx
import pytest

from alysis_code import model_registry
from alysis_code.llm.metadata import assistant_message_from_response
from alysis_code.llm.openai_compat import (
    OpenAICompatClient,
    _messages_for_transport,
    _transport_provider_key,
)

BASE = "https://backend.example.invalid/functions/v1/llm/v1"


@pytest.fixture(autouse=True)
def configured_gateway(monkeypatch):
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", BASE)


MODELS = [
    "minimax-m3.1-flash",
    "reflection-beam",
    "nemotron-3.5-super-vl",
    "glm-5.3",
    "qwen3.8-2.4t",
    "kimi-k3",
]


@pytest.mark.parametrize("model", MODELS)
def test_expanded_hosted_models_use_their_own_contract_and_replay_final_reasoning(model):
    assert _transport_provider_key(base_url=BASE, provider_key="alysis", model=model) == "alysis"
    response = OpenAICompatClient._parse_non_stream_response(
        httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Done",
                            "reasoning_content": "opaque",
                        }
                    }
                ]
            },
        ),
        provider_key="alysis",
        model=model,
    )
    messages = [
        {"role": "system", "content": "original"},
        {"role": "user", "content": "task"},
        assistant_message_from_response(response),
        {"role": "system", "content": "verify"},
    ]
    result = _messages_for_transport(
        messages, provider_key="alysis", reasoning_provider_key="alysis", model=model
    )
    assistant = next(m for m in result if m["role"] == "assistant")
    assert assistant["reasoning_content"] == "opaque"
    assert "_alysis_provider_metadata" not in assistant
    assert messages[-1]["content"] == "verify"  # No history mutation.
    if model in {"qwen3.8-2.4t", "reflection-beam"}:
        assert result[0] == {"role": "system", "content": "original\n\nverify"}
        assert not any(m["role"] == "system" for m in result[1:])
    else:
        assert result[-1] == messages[-1]


@pytest.mark.parametrize(
    "model",
    ["deepseek-flash", "DeepSeek-V4-Flash-Vision-Exp", "deepseek-v4.1-flash"],
)
def test_legacy_and_direct_provider_routing_are_unchanged(model):
    assert (
        _transport_provider_key(
            base_url="https://api.alysiscode.com/v1", provider_key=None, model=model
        )
        == "deepseek"
    )
    assert (
        _transport_provider_key(
            base_url="https://api.openai.com/v1", provider_key="openai", model="gpt-oss-120b"
        )
        == "openai"
    )


@pytest.mark.parametrize("model", ["gemini-4-carbon", "gemini-4-hydrogen", "gemini-4-neon"])
def test_new_catalog_alias_uses_hosted_gemini_tool_replay(monkeypatch, model):
    alias = "catalog-fixture-portfolio"
    monkeypatch.setitem(model_registry._PROVIDER_CANONICAL_MODEL_IDS["alysis"], alias, model)
    signature = {"google": {"thought_signature": "synthetic-only"}}
    tool_call = {
        "id": "read-1",
        "type": "function",
        "function": {"name": "fs_read", "arguments": '{"path":"note.txt"}'},
        "extra_content": signature,
    }
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        message = (
            {"content": "", "tool_calls": [tool_call]} if len(sent) == 1 else {"content": "Ready"}
        )
        return httpx.Response(200, json={"choices": [{"message": message}]})

    client = OpenAICompatClient(
        base_url=BASE, api_key="fixture-only", model=alias, transport=httpx.MockTransport(handle)
    )
    prefix = [
        {"role": "system", "content": "Preserve the host rules."},
        {"role": "user", "content": "Διάβασε το σημείωμα."},
    ]
    first = client.chat(messages=prefix)
    messages = [
        *prefix,
        assistant_message_from_response(first),
        {"role": "tool", "tool_call_id": "read-1", "content": "Synthetic result."},
    ]
    estimate, provider = client._prompt_payload_for_estimation(messages, None)
    assert provider == "gemini"
    assert client.chat(messages=messages).content == "Ready"
    assert sent[1]["messages"][: len(prefix)] == sent[0]["messages"]
    assert sent[1]["messages"] == estimate["messages"]
    [replayed] = sent[1]["messages"][2]["tool_calls"]
    assert replayed["id"] == "read-1"
    assert replayed["function"]["name"] == "fs_read"
    assert json.loads(replayed["function"]["arguments"]) == {"path": "note.txt"}
    assert replayed["extra_content"] == signature
    assert (
        _transport_provider_key(
            base_url="https://api.openai.com/v1", provider_key=None, model=alias
        )
        == "openai"
    )


@pytest.mark.parametrize("base_url,hosted", [(BASE, True), ("https://api.deepseek.com/v1", False)])
def test_hosted_alias_gets_layout_from_serving_catalog_even_with_a_vendor_dialect(
    monkeypatch, base_url, hosted
):
    model = "catalog-fixture-chat"
    alias = "catalog-fixture-alias"
    monkeypatch.setitem(
        model_registry._OFFICIAL_PROVIDER_MODEL_METADATA["alysis"],
        model,
        {
            "openai_compat_transport": "deepseek",
            "openai_compat_requires_initial_instructions": True,
            "openai_compat_prefers_deferred_tool_schemas": True,
        },
    )
    monkeypatch.setitem(model_registry._PROVIDER_CANONICAL_MODEL_IDS["alysis"], alias, model)
    messages = [
        {"role": "system", "content": "Keep the workspace read-only."},
        {"role": "user", "content": "إقرأ الملاحظة."},
        {"role": "developer", "content": "Summarize in one sentence."},
    ]
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ready"}}]})

    client = OpenAICompatClient(
        base_url=base_url,
        api_key="fixture-only",
        model=alias,
        transport=httpx.MockTransport(handle),
    )
    assert client.prefers_deferred_tool_schemas is hosted
    assert client.preserves_late_system_message_position is (not hosted)
    assert client.chat(messages=messages).content == "Ready"
    estimate, provider = client._prompt_payload_for_estimation(messages, None)
    assert provider == "deepseek"
    assert estimate["messages"] == sent[0]["messages"]
    if hosted:
        assert estimate["messages"] == [
            {
                "role": "system",
                "content": "Keep the workspace read-only.\n\nSummarize in one sentence.",
            },
            messages[1],
        ]
    else:
        assert estimate["messages"] == messages


@pytest.mark.parametrize("base_url", [BASE, "https://custom-hosted.example.invalid/v1"])
def test_undeclared_hosted_model_uses_gateway_contract(base_url):
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ready"}}]})

    client = OpenAICompatClient(
        base_url=base_url,
        api_key="fixture-only",
        model="future-chat-fixture",
        provider_key="alysis",
        enable_thinking=False,
        reasoning_effort="low",
        transport=httpx.MockTransport(handle),
    )
    messages = [{"role": "user", "content": "Inspect the supplied record."}]
    assert client.chat(messages=messages).content == "Ready"
    assert "thinking" not in sent[0]
    assert "reasoning_effort" not in sent[0]
    assert client.request_capacity_ratio(messages=messages) > 0


@pytest.mark.parametrize("model", MODELS)
def test_hosted_models_send_the_verified_low_reasoning_effort(model):
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "ok",
                            "reasoning_content": "opaque",
                        }
                    }
                ]
            },
        )

    client = OpenAICompatClient(
        base_url=BASE,
        api_key="test",
        model=model,
        provider_key="alysis",
        reasoning_effort="low",
        transport=httpx.MockTransport(handle),
    )
    client.chat(messages=[{"role": "user", "content": "hello"}], max_tokens=64)
    assert sent[0]["reasoning_effort"] == "low"
    assert "thinking" not in sent[0]


@pytest.mark.parametrize(
    "model,context",
    [
        ("minimax-m3.1-flash", 1_000_000),
        ("reflection-beam", 1_000_000),
        ("nemotron-3.5-super-vl", 262_144),
        ("glm-5.3", 1_000_000),
        ("qwen3.8-2.4t", 1_000_000),
        ("kimi-k3", 1_000_000),
        ("deepseek-v4.1-flash", 1_000_000),
        ("deepseek-v4-pro", 1_048_576),
        ("mistral-large-4", 1_000_000),
    ],
)
def test_paid_route_uses_gateway_context_without_unknown_model_fallback(model, context):
    import warnings
    from dataclasses import replace

    from alysis_code.config import AppConfig
    from alysis_code.model_registry import ModelRegistry
    from alysis_code.profile_presets import get_preset, make_profile_from_preset
    from alysis_code.profiles import add_profile, set_active_profile

    profile = replace(make_profile_from_preset(get_preset("alysis")), default_model=model)
    cfg = AppConfig(model=model, base_url=profile.base_url)
    add_profile(cfg, profile)
    set_active_profile(cfg, profile.name)
    with warnings.catch_warnings(record=True) as emitted:
        metadata = ModelRegistry(cfg=cfg).get(model)
    assert metadata.context_window_tokens == context
    assert not any("Unknown model" in str(w.message) for w in emitted)
    assert metadata.supports_vision is (model != "qwen3.8-2.4t")
