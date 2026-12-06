from __future__ import annotations

import json

import httpx
import pytest

from alysis_code.agent.session import create_session
from alysis_code.cli_impl.config_menu import ConfigMenuState, _resolved_cache_policy_for_state
from alysis_code.config import AppConfig
from alysis_code.ide.stdio_bridge import _refresh_agent_session_config
from alysis_code.llm.cache_capabilities import CacheCapabilitySpec
from alysis_code.llm.factory import make_llm_client
from alysis_code.profiles import ProfileSpec, add_profile, set_active_profile
from alysis_code.provider_diagnostics import build_provider_diagnostics
from alysis_code.surface.noop_surface import NoopSurface

CHAT = "openai_compat"
RESPONSES = "openai_responses"
MESSAGES = "anthropic_messages"
GEMINI = "gemini_generate_content"
OPENAI = "https://api.openai.com/v1"
CUSTOM = "https://mirror.openai/v1"
PROMPT = [{"role": "system", "content": "Siga las reglas."}, {"role": "user", "content": "Γεια"}]


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("FIXTURE_API_KEY", "fixture-only")
    monkeypatch.delenv("ALYSIS_PROMPT_CACHE_MODE", raising=False)
    monkeypatch.delenv("ALYSIS_PROMPT_CACHE_KEY", raising=False)
    monkeypatch.setattr("alysis_code.config.load_persisted_profile_keys", lambda: {})
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda *args: pytest.fail("Expected MockTransport")
    )


def config(base_url, protocol, model, *, capability=None):
    profile = ProfileSpec(
        name="fixture",
        protocol=protocol,
        base_url=base_url,
        api_key_env="FIXTURE_API_KEY",
        default_model=model,
        cache_capability=capability,
    )
    cfg = AppConfig(
        model=model, prompt_cache_mode="auto", skills_enabled=False, web_search_mode="off"
    )
    add_profile(cfg, profile)
    set_active_profile(cfg, profile.name)
    cfg.prompt_cache_key = "configured-affinity-key"
    cfg.prompt_cache_retention = "24h"
    return cfg


def fixture_response(protocol, *, streaming=False):
    if protocol == CHAT:
        usage = {
            "prompt_tokens": 2000,
            "prompt_cache_hit_tokens": 1500,
            "prompt_cache_miss_tokens": 500,
            "completion_tokens": 7,
        }
        payload = {"choices": [{"message": {"content": "Ready"}}], "usage": usage}
        events = [
            {"choices": [{"index": 0, "delta": {"content": "Ready"}, "finish_reason": "stop"}]},
            {"choices": [], "usage": usage},
        ]
    elif protocol == RESPONSES:
        usage = {
            "input_tokens": 2000,
            "input_tokens_details": {"cached_tokens": 1500},
            "output_tokens": 7,
        }
        payload = {
            "id": "fixture-response",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Ready"}],
                }
            ],
            "usage": usage,
        }
        events = [{"type": "response.completed", "response": payload}]
    elif protocol == MESSAGES:
        usage = {
            "input_tokens": 500,
            "cache_read_input_tokens": 1500,
            "cache_creation_input_tokens": 0,
            "output_tokens": 7,
        }
        payload = {
            "id": "fixture-message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Ready"}],
            "stop_reason": "end_turn",
            "usage": usage,
        }
        events = [
            {
                "type": "message_start",
                "message": {**payload, "content": [], "usage": {"input_tokens": 501}},
            },
            {"type": "content_block_start", "index": 0, "content_block": payload["content"][0]},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage},
            {"type": "message_stop"},
        ]
    else:
        usage = {
            "promptTokenCount": 2000,
            "cachedContentTokenCount": 1500,
            "candidatesTokenCount": 7,
        }
        payload = {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "Ready"}]}}],
            "usageMetadata": usage,
        }
        events = []
    if not streaming:
        return httpx.Response(200, json=payload), usage
    stream = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    if protocol == CHAT:
        stream += "data: [DONE]\n\n"
    return httpx.Response(200, text=stream, headers={"Content-Type": "text/event-stream"}), usage


def capture(cfg, protocol, *, stream=False):
    requests = []
    response, provider_usage = fixture_response(protocol, streaming=stream)

    def handle(request):
        requests.append(request)
        return response

    transport = httpx.MockTransport(handle)
    client = make_llm_client(
        cfg=cfg,
        api_key="fixture-only",
        model=cfg.model,
        prompt_cache_key=cfg.prompt_cache_key,
        prompt_cache_retention=cfg.prompt_cache_retention,
        fixed_reasoning_effort="",
        transport=transport,
    )
    try:
        result = client.chat(messages=PROMPT, stream=stream)
        [request] = requests
        return request, result, client.prompt_cache_policy_metadata, provider_usage
    finally:
        transport.close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "base_url,protocol,model,request_path",
    [
        ("https://api.deepseek.com", CHAT, "deepseek-flash", "/chat/completions"),
        (
            "https://api.deepseek.com/v1",
            CHAT,
            "deepseek-v4-flash-vision-exp",
            "/v1/chat/completions",
        ),
        ("https://api.deepseek.com/beta", CHAT, "deepseek-flash", "/beta/chat/completions"),
        ("https://api.deepseek.com", RESPONSES, "deepseek-v4-pro", "/responses"),
        (
            "https://api.deepseek.com/anthropic",
            MESSAGES,
            "claude-opus-4-7",
            "/anthropic/v1/messages",
        ),
        (
            "https://api.deepseek.com/anthropic/v1",
            MESSAGES,
            "deepseek-flash",
            "/anthropic/v1/messages",
        ),
    ],
)
def test_official_deepseek_uses_implicit_cache_and_protocol_usage(
    base_url, protocol, model, request_path, stream
):
    cfg = config(base_url, protocol, model)
    request, result, policy, raw_usage = capture(cfg, protocol, stream=stream)
    assert request.url.path == request_path
    body = json.loads(request.content)
    assert body["model"] == model
    assert "cache_control" not in request.content.decode()
    assert {"prompt_cache_key", "prompt_cache_retention"}.isdisjoint(body)
    assert policy["strategy"] == "implicit_provider"
    assert policy["emitted_fields"] == []
    assert "cache_read_input_tokens" in policy["trusted_usage_fields"]
    assert result.content == "Ready"
    assert result.usage.prompt_tokens == 2000
    assert result.usage.cache_read_tokens == 1500
    assert result.usage.input_tokens_uncached == 500
    assert result.usage.completion_tokens == 7
    assert result.usage.raw_provider_usage == raw_usage


def test_official_deepseek_diagnostics_explain_implicit_cache():
    cfg = config("https://api.deepseek.com/v1", CHAT, "deepseek-flash")
    capability = build_provider_diagnostics(cfg).cache_capability
    assert capability.notes == (
        "DeepSeek manages context caching automatically and reports cache reads.",
    )


@pytest.mark.parametrize(
    "endpoint,protocol,model",
    [
        (CUSTOM, CHAT, "gpt-4o"),
        (CUSTOM, RESPONSES, "openai/gpt-4o"),
        ("https://api.openai.com.example.invalid/v1", CHAT, "gpt-4o"),
        ("https://api.openai.com/alternate", CHAT, "gpt-4o"),
        ("https://mirror.anthropic/v1", MESSAGES, "claude-sonnet-5-5"),
        ("https://mirror.google/v1beta", GEMINI, "gemini-2.5-flash"),
    ],
)
def test_custom_endpoint_receives_no_inferred_cache_controls(endpoint, protocol, model):
    cfg = config(endpoint, protocol, model)
    request, result, policy, _ = capture(cfg, protocol)
    assert set(
        ("prompt_cache_key", "prompt_cache_retention", "cache_control", "cachedContent")
    ).isdisjoint(json.loads(request.content))
    assert "cache_control" not in request.content.decode()
    assert policy["strategy"] == "none"
    assert result.usage.cache_read_tokens == 1500
    for resolved in (
        _resolved_cache_policy_for_state(ConfigMenuState.from_cfg(cfg)),
        build_provider_diagnostics(cfg).cache_policy,
    ):
        assert resolved.strategy == "none"
        assert resolved.emitted_fields == ()


@pytest.mark.parametrize("scoped", [False, True])
def test_explicit_proxy_capability_still_sends_only_the_declared_control(scoped):
    spec = CacheCapabilitySpec(
        strategy="openai_prompt_cache",
        enabled=True,
        supports_prompt_cache_key=True,
    )
    if scoped:
        spec = CacheCapabilitySpec(endpoint_overrides=((CUSTOM, spec),))
    cfg = config(CUSTOM, CHAT, "openai/gpt-4o", capability=spec)
    request, _, policy, _ = capture(cfg, CHAT)
    body = json.loads(request.content)
    assert body["prompt_cache_key"] == cfg.prompt_cache_key
    assert "prompt_cache_retention" not in body
    assert policy["emitted_fields"] == ["prompt_cache_key"]


@pytest.mark.parametrize("endpoint", [OPENAI, "https://fixture.openai.azure.com/openai/v1"])
def test_documented_openai_routes_keep_their_controls_for_a_model_alias(endpoint):
    cfg = config(endpoint, CHAT, "fixture-deployment-alias")
    request, _, policy, _ = capture(cfg, CHAT)
    body = json.loads(request.content)
    assert body["prompt_cache_key"] == cfg.prompt_cache_key
    assert body["prompt_cache_retention"] == cfg.prompt_cache_retention
    assert policy["strategy"] == "openai_prompt_cache"


def test_retained_client_recomputes_policy_after_endpoint_change(tmp_path):
    cfg = config(OPENAI, CHAT, "gpt-4o")
    sent = []

    def handle(request):
        sent.append(request)
        return fixture_response(CHAT)[0]

    client = make_llm_client(
        cfg=cfg,
        api_key="fixture-only",
        model=cfg.model,
        prompt_cache_key=cfg.prompt_cache_key,
        transport=httpx.MockTransport(handle),
    )
    agent = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="readonly",
        yes=False,
        max_steps=4,
        no_log=True,
        client_override=client,
        hooks_enabled=False,
        surface=NoopSurface(),
        non_interactive=True,
        subagents_enabled=False,
        helper_subagents_enabled=False,
        enable_compaction=False,
        verification_enabled=False,
        trusted_system_prompt_override="Use the supplied context.",
    )
    try:
        assert client.chat(messages=PROMPT).content == "Ready"
        _refresh_agent_session_config(agent, config(CUSTOM, CHAT, "gpt-4o"))
        assert agent.client is client
        assert client.chat(messages=PROMPT).content == "Ready"
        _refresh_agent_session_config(agent, cfg)
        assert client.chat(messages=PROMPT).content == "Ready"
        assert [request.url.host for request in sent] == [
            "api.openai.com",
            "mirror.openai",
            "api.openai.com",
        ]
        assert ["prompt_cache_key" in json.loads(request.content) for request in sent] == [
            True,
            False,
            True,
        ]
    finally:
        agent.close()
