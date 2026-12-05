from __future__ import annotations

import json
import re

import httpx
import pytest

from alysis_code.agent.session import create_session
from alysis_code.alysis_cloud import DEFAULT_CLOUD_API_URL
from alysis_code.config import AppConfig
from alysis_code.ide.stdio_bridge import _refresh_agent_session_config
from alysis_code.llm.cache_capabilities import CacheCapabilitySpec
from alysis_code.llm.factory import make_llm_client
from alysis_code.profiles import ProfileSpec, add_profile, set_active_profile
from alysis_code.surface.noop_surface import NoopSurface

TOGETHER = "https://api.together.ai/v1"
HOSTED = "https://api.alysiscode.com/v1"
HINT = "x-alysis-cache-session"
MODEL = "nvidia/NVIDIA-Nemotron-3.5-Super-VL"
HOSTED_MODEL = "nemotron-3.5-super-vl"
SESSION = "private-retained-conversation"
CREDENTIAL = "fixture-account-first"
MESSAGES = [{"role": "user", "content": "Γεια, κόσμε 👋"}]


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("ALYSIS_PROMPT_CACHE_MODE", raising=False)
    monkeypatch.delenv("ALYSIS_PROMPT_CACHE_KEY", raising=False)
    monkeypatch.setattr("alysis_code.config.load_persisted_profile_keys", lambda: {})
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda *args: pytest.fail("Expected MockTransport")
    )


def capture(endpoint, *, model=MODEL, session_id=SESSION, api_key=CREDENTIAL, profile=None, **cfg):
    profile = profile or ProfileSpec(name="together", base_url=endpoint, default_model=model)
    config = AppConfig(model=model, base_url=endpoint, prompt_cache_mode="auto").model_copy(
        update=cfg
    )
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ready"}}]})

    client = make_llm_client(
        cfg=config,
        api_key=api_key,
        model=model,
        profile=profile,
        session_id=session_id,
        prompt_cache_key=SESSION,
        prompt_cache_namespace="private-workspace",
        fixed_reasoning_effort="",
        transport=httpx.MockTransport(handle),
    )
    try:
        assert client.chat(messages=MESSAGES).content == "Ready"
        [request] = requests
        return json.loads(request.content), request.headers
    finally:
        client.close()


@pytest.mark.parametrize("endpoint", [TOGETHER, "https://api.together.xyz/v1"])
def test_direct_together_serializes_an_opaque_key_on_the_effective_endpoint(endpoint):
    profile = ProfileSpec(name="legacy", base_url="", default_model=MODEL)
    body, headers = capture(endpoint, profile=profile)
    key = body["prompt_cache_key"]
    assert re.fullmatch(r"[a-f0-9]{64}", key)
    assert HINT not in headers
    assert capture(endpoint, profile=profile)[0]["prompt_cache_key"] == key
    assert capture(endpoint, session_id="second-chat")[0]["prompt_cache_key"] != key
    assert capture(endpoint, api_key="fixture-account-second")[0]["prompt_cache_key"] != key
    assert capture(endpoint, model="openai/gpt-oss-120b")[0]["prompt_cache_key"] != key
    assert "prompt_cache_key" not in capture(endpoint, session_id=None)[0]
    assert "prompt_cache_retention" not in body


@pytest.mark.parametrize("endpoint", [TOGETHER, HOSTED])
def test_affinity_respects_cache_mode_and_key_toggle(endpoint):
    model = MODEL if endpoint == TOGETHER else HOSTED_MODEL
    for mode in ("manual", "off"):
        body, headers = capture(endpoint, model=model, prompt_cache_mode=mode)
        assert "prompt_cache_key" not in body
        assert HINT not in headers

    cfg = AppConfig(cache={"prompt_cache_key_enabled": False})
    body, headers = capture(endpoint, model=model, cache=cfg.cache, prompt_cache_key="saved-key")
    assert "prompt_cache_key" not in body
    assert HINT not in headers

    body, headers = capture(
        endpoint, model=model, prompt_cache_mode="manual", prompt_cache_key="saved-key"
    )
    assert re.fullmatch(r"[a-f0-9]{64}", body.get("prompt_cache_key") or headers[HINT])


@pytest.mark.parametrize("endpoint", [HOSTED, f"{DEFAULT_CLOUD_API_URL}/llm/v1"])
def test_hosted_chat_sends_the_reserved_hint_only_as_a_scoped_header(endpoint):
    profile = ProfileSpec(
        name="alysis", base_url=endpoint, default_model=HOSTED_MODEL, extra_headers={HINT: "forged"}
    )
    body, headers = capture(endpoint, model=HOSTED_MODEL, profile=profile)
    affinity = headers[HINT]
    assert re.fullmatch(r"[a-f0-9]{64}", affinity)
    assert "prompt_cache_key" not in body and HINT not in body
    assert capture(endpoint, model=HOSTED_MODEL)[1][HINT] == affinity
    assert capture(endpoint, model=HOSTED_MODEL, session_id="other-chat")[1][HINT] != affinity
    assert capture(endpoint, model=HOSTED_MODEL, api_key="fixture-second")[1][HINT] != affinity
    assert HINT not in capture(endpoint, model=HOSTED_MODEL, session_id=None)[1]


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://together-proxy.example.invalid/v1",
        "https://api.together.ai.example.invalid/v1",
        "https://api.together.ai:8443/v1",
        "https://supabase.co/functions/v1/llm/v1",
        "https://api.alysiscode.com.example.invalid/v1",
    ],
)
def test_custom_endpoint_has_no_automatic_together_or_hosted_affinity(endpoint):
    profile = ProfileSpec(
        name="together", base_url=endpoint, default_model=MODEL, extra_headers={HINT: "forged"}
    )
    body, headers = capture(endpoint, profile=profile)
    assert "prompt_cache_key" not in body
    assert HINT not in headers


def test_custom_endpoint_can_explicitly_declare_its_own_key_behavior():
    endpoint = "https://configured.example.invalid/v1"
    profile = ProfileSpec(
        name="custom",
        base_url=endpoint,
        default_model=MODEL,
        cache_capability=CacheCapabilitySpec(
            strategy="implicit_provider",
            enabled=True,
            supports_prompt_cache_key=True,
            emits_request_fields=True,
        ),
    )
    body, headers = capture(endpoint, profile=profile)
    assert body["prompt_cache_key"] == SESSION
    assert HINT not in headers


@pytest.mark.parametrize("endpoint,model", [(TOGETHER, MODEL), (HOSTED, HOSTED_MODEL)])
def test_retained_session_keeps_affinity_on_config_refresh(tmp_path, monkeypatch, endpoint, model):
    monkeypatch.setenv("ALYSIS_API_KEY", CREDENTIAL)
    monkeypatch.setenv("TOGETHER_API_KEY", CREDENTIAL)
    profile = ProfileSpec(
        name="retained",
        base_url="" if endpoint == TOGETHER else endpoint,
        default_model=model,
        api_key_env="TOGETHER_API_KEY" if endpoint == TOGETHER else "ALYSIS_API_KEY",
    )
    cfg = AppConfig(model=model, base_url=endpoint, prompt_cache_mode="auto", skills_enabled=False)
    add_profile(cfg, profile)
    set_active_profile(cfg, profile.name)
    cfg.base_url = endpoint
    cfg.prompt_cache_mode = "auto"
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ready"}}]})

    client = make_llm_client(
        cfg=cfg,
        api_key=CREDENTIAL,
        model=model,
        session_id=SESSION,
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
        provider_session_id=SESSION,
        hooks_enabled=False,
        surface=NoopSurface(),
        non_interactive=True,
        subagents_enabled=False,
        helper_subagents_enabled=False,
        enable_compaction=False,
        verification_enabled=False,
        trusted_system_prompt_override="Use the supplied context.",
    )

    def affinity(request):
        return request.headers.get(HINT) or json.loads(request.content).get("prompt_cache_key")

    try:
        assert client.chat(messages=MESSAGES).content == "Ready"
        for mode in ("off", "auto"):
            updated = agent.cfg.model_copy(deep=True)
            updated.prompt_cache_mode = mode
            _refresh_agent_session_config(agent, updated)
            assert agent.client is client
            assert client.chat(messages=MESSAGES).content == "Ready"
        first, off, resumed = map(affinity, requests)
        assert first is not None and resumed == first
        assert off is None
    finally:
        agent.close()
