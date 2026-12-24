"""Plan limits are per session. Exercise the hosted client with an in-memory transport."""

from __future__ import annotations

import gc
import json
import weakref
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from alysis_code import account_login, ai_sources
from alysis_code.acp import owl_routes
from alysis_code.ai_sources import AiSource, Choice, PlanModel, SourceModel
from alysis_code.config import AppConfig
from alysis_code.llm.factory import make_llm_client
from alysis_code.llm.output_limit import EXPECTED_REPLY_TOKENS
from alysis_code.model_registry import ModelRegistry
from alysis_code.profile_presets import get_preset, make_profile_from_preset
from alysis_code.profiles import add_profile, set_active_profile
from alysis_code.token_budget import compute_input_budget
from alysis_code.usage_tracker import compute_context_left


@pytest.mark.parametrize("first", ["glm-5.3-flash", "reflection-beam"])
def test_plan_clients_survive_source_replacement_and_model_changes(monkeypatch, first):
    from alysis_code.plan_limits import bind_plan_limits

    sent = []
    connections = []

    def capture(request):
        body = json.loads(request.content)
        sent.append((body["model"], body["max_tokens"], request.headers["authorization"]))
        message = {"role": "assistant", "content": "391", "reasoning_content": "fixture"}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    def connect(**kwargs):
        connection = httpx.Client(transport=httpx.MockTransport(capture), **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr("alysis_code.llm.http_pool.EnvProxyClient", connect)
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", "https://gateway.example.invalid/functions/v1/llm/v1")
    engine = SimpleNamespace()
    for model in (first, "kimi-k3.1-pro", first):
        cfg = config(model)
        engine.model_registry = ModelRegistry(cfg=cfg)
        engine.client = make_llm_client(cfg=cfg, model=model, api_key="fixture")
        original = weakref.ref(engine.client)
        engine.conversation_compactor = SimpleNamespace(
            compactor_client=engine.client,
            update_model_registry=lambda registry: None,
            update_main_client=lambda client, stream: None,
        )
        bind_plan_limits(engine, {model: 32000}, 8192)
        gc.collect()
        assert original() is None
        assert all(c.is_closed for c in connections)
        for prompt, cap in [("17 × 23", 8192), ("17 × 23", 8192), ("Πόσο κάνει;", 4096)]:
            bind_plan_limits(engine, {model: 32000}, cap)
            answer = engine.client.chat(messages=[{"role": "user", "content": prompt}])
            assert answer.content == "391"
            assert sent[-1] == (model, cap, "Bearer fixture")
        engine.conversation_compactor.compactor_client.chat(
            messages=[{"role": "user", "content": "Summarize"}]
        )
        assert sent[-1] == (model, 4096, "Bearer fixture")
        assert sum(not c.is_closed for c in connections) == 1
    assert len(sent) == 12
    engine.client.close()
    assert all(c.is_closed for c in connections)


def test_retry_on_the_same_plan_client_after_a_failed_request(monkeypatch):
    from alysis_code.llm.provider_limits import ProviderRetrySettings
    from alysis_code.llm.types import LLMError
    from alysis_code.plan_limits import bind_plan_limits

    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(503, json={"error": {"message": "Unavailable"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "391"}}]})

    monkeypatch.setattr(
        "alysis_code.llm.http_pool.EnvProxyClient",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(respond), **kw),
    )
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", "https://gateway.example.invalid/functions/v1/llm/v1")
    cfg = config("glm-5.3-flash")
    engine = SimpleNamespace(
        client=make_llm_client(cfg=cfg, model=cfg.model, api_key="fixture"),
        model_registry=ModelRegistry(cfg=cfg),
    )
    engine.client.provider_retry_settings = ProviderRetrySettings(max_retries=0)
    bind_plan_limits(engine, {}, 8192)
    messages = [{"role": "user", "content": "17 × 23"}]
    with pytest.raises(LLMError):
        engine.client.chat(messages=messages)
    assert engine.client.chat(messages=messages).content == "391"
    assert len(requests) == 2
    assert requests[0].content == requests[1].content


@pytest.fixture
def plan(monkeypatch):
    return pro_plan(monkeypatch)


def pro_plan(monkeypatch):
    catalog = json.loads((Path(__file__).parent / "fixtures/pro-plan-catalog.json").read_text())
    return paid_source(monkeypatch, catalog)


def paid_source(monkeypatch, catalog):
    # Exercise every route, including the ones still pending in this historical fixture.
    for row in catalog["models"]:
        row.update(available=True, availability_reason=None)
    paid = account_login._account_paid(dict(catalog, burn_5h_microusd=0))
    assert paid
    monkeypatch.setattr(
        account_login,
        "fetch_trial_status",
        lambda cfg, key: SimpleNamespace(billing={"paid": paid}),
    )
    monkeypatch.setattr(
        account_login, "gateway_models", lambda key, **kw: [r["model"] for r in paid["models"]]
    )
    monkeypatch.setattr("alysis_code.account_images.picture_models", lambda key: frozenset())
    return AiSource("alysis", "plan", "Alysis", ai_sources._plan_models("fixture"))


def config(model, *, effort=None):
    profile = replace(
        make_profile_from_preset(get_preset("alysis")), default_model=model, reasoning_effort=effort
    )
    cfg = AppConfig(model=model, base_url=profile.base_url)
    add_profile(cfg, profile)
    set_active_profile(cfg, profile.name)
    return cfg


@pytest.mark.parametrize("provider", ["anthropic", "anthropic-native"])
def test_personal_model_budget_respects_separate_provider_input(provider):
    model = "claude-sonnet-5-5"
    preset = get_preset(provider)
    profile = replace(make_profile_from_preset(preset), default_model=model)
    cfg = AppConfig(model=model, base_url=profile.base_url)
    add_profile(cfg, profile)
    set_active_profile(cfg, profile.name)
    selected = ai_sources._key_model(SourceModel(model, model), profile, preset)
    meta = ModelRegistry(cfg=cfg).get(model, include_provider_auth=False)
    assert compute_input_budget(meta) == 999_488
    card = owl_routes.worker_card(selected)
    assert card["effectiveInputBudget"] == compute_input_budget(meta)
    assert card["maxOutput"] == 128_000
    assert "maxInput" not in card


@pytest.mark.parametrize(
    "model,window,output,cap,budget",
    [
        ("gpt-6-luna", 1_050_000, 32_000, 272_000, 271_744),
        ("gpt-6.1-terra", 1_050_000, 32_000, 272_000, 271_744),
        ("gpt-6.1-sol", 1_050_000, 32_000, 272_000, 271_744),
        ("claude-haiku-5-5", 1_000_000, 32_000, 100_000, 99_744),
        ("claude-sonnet-5-5", 1_000_000, 32_000, 999_999, 967_488),
        ("gemini-4-carbon", 1_000_000, 16_384, 1_000_000, 983_104),
        ("glm-5.3-flash", 1_000_000, 32_000, None, 967_488),
    ],
)
def test_plan_input_is_separate_from_window_and_output(plan, model, window, output, cap, budget):
    choice = Choice(model, plan, model)
    selected = owl_routes.current(choice)
    card = owl_routes.worker_card(selected)
    assert card["contextWindow"] == window and card["maxOutput"] == output
    assert card.get("maxInput") == cap
    assert card["effectiveInputBudget"] == budget
    option = owl_routes.option(model, model, selected)["_meta"]["alysis"]
    assert option["effectiveInputBudget"] == budget and option["maxOutput"] == output
    if cap is None:
        assert "maxInput" not in card

    cfg = config(model)
    original = ModelRegistry(cfg=cfg)
    nominal = original.get(model)
    engine = SimpleNamespace(model_registry=original, conversation_compactor=None)
    owl_routes.apply_input_limits(engine, choice)
    meta = engine.model_registry.get(model)
    assert meta.context_window_tokens == window
    assert meta.max_output_tokens == nominal.max_output_tokens
    assert meta.effective_max_output_tokens == output
    assert compute_input_budget(meta) == budget
    usage = compute_context_left(messages=[], model_name=model, registry=engine.model_registry)
    assert usage.context_window_tokens == window
    assert usage.effective_input_budget == budget
    assert compute_input_budget(original.get(model)) == window * 95 // 100 - 512

    local = AiSource("mine", "key", "Local", (SourceModel(model, model),))
    owl_routes.apply_input_limits(engine, Choice(f"mine::{model}", local, model))
    assert compute_input_budget(engine.model_registry.get(model)) == window * 95 // 100 - 512


def test_registered_aliases_share_the_plan_input_cap_without_prefix_matching(plan):
    model = "gpt-6-luna"
    engine = SimpleNamespace(model_registry=ModelRegistry(cfg=config(model)))
    owl_routes.apply_input_limits(engine, Choice(model, plan, model))
    for alias in (model.upper(), f"alysis/{model}"):
        assert compute_input_budget(engine.model_registry.get(alias)) == 271744
    assert engine.model_registry.get(f"{model}-future").max_input_tokens is None


@pytest.mark.parametrize("bad", [0, -1, True, 2.5, "12000", None])
def test_bad_cap_is_absent(monkeypatch, bad):
    row = {"model": "m", "label": "M", "unavailable": None, "plan": {"max_input_tokens": bad}}
    monkeypatch.setattr(account_login, "account_model_rows", lambda key: [row])
    (selected,) = ai_sources._plan_models("fixture")
    assert "maxInput" not in owl_routes.worker_card(selected)


def test_distinct_plan_route_keeps_verified_level_without_inheriting_family_default(plan):
    selected = owl_routes.current(Choice("kimi-k3.1-pro", plan, "kimi-k3.1-pro"))
    card = owl_routes.worker_card(selected)
    assert card["effortLevels"] == ["low", "high", "max"]
    assert "defaultEffort" not in card


@pytest.mark.parametrize("model", ["reflection-beam", "kimi-k3.1-pro"])
def test_plan_worker_omission_uses_route_default_not_saved_effort(plan, monkeypatch, model):
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", "https://gateway.example.invalid/functions/v1/llm/v1")
    sent = []

    def capture(request):
        sent.append(json.loads(request.content))
        message = {"role": "assistant", "content": "OK", "reasoning_content": "fixture"}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    selected = owl_routes.current(Choice(model, plan, model))
    assert isinstance(selected, PlanModel)
    assert "defaultEffort" not in owl_routes.worker_card(selected)
    cfg = config(model, effort="high")
    before = cfg.model_dump()
    client = make_llm_client(
        cfg=cfg, api_key="fixture", model=model, transport=httpx.MockTransport(capture)
    )
    engine = SimpleNamespace(client=client)
    for effort in ("", "low", ""):
        owl_routes.apply_effort(engine, effort, selected, worker=True)
        engine.client.chat(messages=[{"role": "user", "content": "fixture"}])
    assert [body.get("reasoning_effort") for body in sent] == [None, "low", None]
    assert [body["max_tokens"] for body in sent] == [131_072] * 3
    owl_routes.apply_effort(engine, "", None)
    assert engine.client is client and client.reasoning_effort == "high"
    assert cfg.model_dump() == before


class Captured(BaseException):
    """Stop at the mock HTTP boundary, before any response or retry."""


def mock_engine(cfg):
    model = cfg.model
    sent = []

    def capture(request):
        sent.append((request.url.path, json.loads(request.content)))
        raise Captured

    engine = SimpleNamespace(
        client=make_llm_client(
            cfg=cfg, model=model, api_key="fixture", transport=httpx.MockTransport(capture)
        ),
        model_registry=ModelRegistry(cfg=cfg),
    )
    return engine, sent


@pytest.mark.parametrize(("model", "saved"), [("glm-5.3-flash", "high"), ("gemini-4-neon", "max")])
def test_main_owl_does_not_inherit_unsupported_plan_effort(
    refreshed_catalog, monkeypatch, model, saved
):
    plan = paid_source(monkeypatch, refreshed_catalog)
    selected = owl_routes.current(ai_sources.AiSources((plan,)).pick(model))
    # A saved choice can belong to a different route, or cease to be offered.
    restricted = replace(selected, efforts=tuple(e for e in selected.efforts if e != saved))
    cfg = config("glm-5.3-flash", effort=saved)
    cfg.model = model
    engine, sent = mock_engine(cfg)
    original = engine.client

    def send(route, effort=""):
        owl_routes.apply_effort(engine, effort, route)
        with pytest.raises(Captured):
            engine.client.chat(messages=[{"role": "user", "content": "fixture"}])
        body = sent[-1][1]
        assert body["model"] == model
        return body.get("reasoning_effort")

    assert send(restricted) is None
    with pytest.raises(ValueError):
        send(restricted, saved)
    assert send(restricted, "low") == "low"
    assert send(selected) == (saved if saved in selected.efforts else None)
    owl_routes.apply_effort(engine, "", None)
    assert engine.client is original and original.reasoning_effort == saved


def test_saved_plan_effort_keeps_its_supported_wire_mode(refreshed_catalog, monkeypatch):
    plan = paid_source(monkeypatch, refreshed_catalog)
    model = "claude-sonnet-5-5"
    selected = owl_routes.current(ai_sources.AiSources((plan,)).pick(model))
    assert "between_tools" in selected.efforts
    engine, sent = mock_engine(config(model, effort="none"))
    owl_routes.apply_effort(engine, "", selected)
    with pytest.raises(Captured):
        engine.client.chat(messages=[{"role": "user", "content": "fixture"}])
    assert sent[-1][1].get("thinking") == {"type": "between_tools"}


@pytest.fixture
def historical_catalog(monkeypatch):
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", "https://gateway.example.invalid/functions/v1/llm/v1")
    return json.loads((Path(__file__).parent / "fixtures/pro-plan-catalog.json").read_text())


@pytest.fixture
def refreshed_catalog(historical_catalog):
    """Simulated billing rows and gateway availability. Neither is a client-side entitlement."""
    rows = {r["model"]: dict(r) for r in historical_catalog["models"]}
    carbon = rows.pop("gemini-4-carbon")
    for name in ("gemini-4-neon", "gemini-4-hydrogen"):
        rows[name] = dict(carbon, model=name)
    rows["gpt-6.2-sol"] = dict(rows.pop("gpt-6.1-sol"), model="gpt-6.2-sol")
    rows.pop("deepseek-v4-pro")
    return dict(historical_catalog, models=list(rows.values()))


@pytest.mark.parametrize("plan_id", ["plan_5", "plan_15"])
def test_hosted_picker_requires_current_membership_and_preserves_retired_pins(
    monkeypatch, refreshed_catalog, plan_id
):
    from alysis_code.profile_presets import model_options_for_preset

    catalog = dict(refreshed_catalog, plan=plan_id)
    if plan_id == "plan_5":
        catalog["models"] = [
            row
            for row in catalog["models"]
            if row["model"]
            in {"kimi-k3.1-pro", "gemini-4-hydrogen", "deepseek-v4.1-flash", "gpt-6-luna"}
        ]
    source = paid_source(monkeypatch, catalog)
    available = {m.id for m in source.models}
    assert {"kimi-k3.1-pro", "gemini-4-hydrogen", "deepseek-v4.1-flash"} <= available
    preset = get_preset("alysis")
    assert {
        row[0] for row in model_options_for_preset(preset, available_models=available)
    } == available
    assert not {row[0] for row in model_options_for_preset(preset)} & set(preset.paid_models)
    assert ("gemini-4-neon" in available) == (plan_id == "plan_15")
    for retired in ("gpt-6.1-sol", "deepseek-v4-pro", "gemini-4-carbon"):
        saved = account_login._alysis_profile(config(retired, effort="high"))
        assert (saved.default_model, saved.reasoning_effort) == (retired, "high")
        personal = AiSource("mine", "key", "Personal", (SourceModel(retired, retired),))
        sources = ai_sources.AiSources((source, personal))
        with pytest.raises(ai_sources.ModelNotOffered):
            sources.pick(retired)
        assert sources.pick(f"mine::{retired}").source is personal
        stale = replace(source, models=(SourceModel(retired, retired),))
        for refreshed in (source, replace(source, models=())):
            current = ai_sources.AiSources((refreshed, replace(personal, models=())))
            with pytest.raises(ValueError, match="no longer available"):
                owl_routes.resolve(Choice(retired, stale, retired), "", "", current)
            by_key = current.pick(f"mine::{retired}")
            assert owl_routes.resolve(by_key, "", "", current) == by_key


@pytest.mark.parametrize(
    "model,window,output,budget,vision,levels,default",
    [
        (
            "gemini-4-hydrogen",
            1_000_000,
            32_000,
            967_488,
            False,
            ["low", "medium", "high", "xhigh"],
            "high",
        ),
        (
            "gemini-4-neon",
            1_000_000,
            32_000,
            967_488,
            False,
            ["low", "medium", "high", "xhigh"],
            "high",
        ),
        (
            "gpt-6.2-sol",
            1_050_000,
            32_000,
            271_744,
            True,
            ["low", "medium", "high", "xhigh", "max"],
            "medium",
        ),
        ("kimi-k3.1-pro", 1_000_000, 16_384, 983_104, False, ["low", "high", "max"], None),
    ],
)
def test_hosted_declarations_match_account_worker_and_transport(
    monkeypatch, refreshed_catalog, model, window, output, budget, vision, levels, default
):
    from alysis_code.model_registry import ALYSIS_GATEWAY_TOOL_LIMIT

    plan = paid_source(monkeypatch, refreshed_catalog)
    choice = ai_sources.AiSources((plan,)).pick(model)
    selected = owl_routes.current(choice)
    card = owl_routes.worker_card(selected)
    assert (card["contextWindow"], card["maxOutput"], card["effectiveInputBudget"]) == (
        window,
        output,
        budget,
    )
    assert card["maxInput"] == (272_000 if model == "gpt-6.2-sol" else 1_000_000)
    option = owl_routes.option(model, model, selected)["_meta"]["alysis"]
    assert option["maxInput"] == card["maxInput"] and option["effectiveInputBudget"] == budget
    assert (
        card["vision"] is vision
        and card["effortLevels"] == levels
        and card.get("defaultEffort") == default
    )
    cfg = config(model, effort=levels[-1])
    engine, sent = mock_engine(cfg)
    owl_routes.apply_input_limits(engine, choice)
    meta = engine.model_registry.get(model)
    assert compute_input_budget(meta) == budget and meta.max_tool_count == ALYSIS_GATEWAY_TOOL_LIMIT
    assert meta.supports_vision is vision
    for level in (*levels, ""):
        owl_routes.apply_effort(engine, level, selected, worker=True)
        with pytest.raises(Captured):
            engine.client.chat(messages=[{"role": "user", "content": "fixture"}])
        path, body = sent[-1]
        assert body["model"] == model
        if not level:
            assert "reasoning_effort" not in body and "thinking" not in body
            assert "effort" not in body.get("reasoning", {})
        if model == "gpt-6.2-sol":
            assert path.endswith("/responses")
            assert body["max_output_tokens"] == EXPECTED_REPLY_TOKENS
            assert body.get("reasoning", {}).get("effort") == (level or None)
        else:
            assert path.endswith("/chat/completions")
            assert body["max_tokens"] == output
            assert body.get("reasoning_effort") == (level or None)
    for invalid in {"none", "low", "medium", "high", "xhigh", "max"} - set(levels):
        with pytest.raises(ValueError):
            owl_routes.apply_effort(engine, invalid, selected, worker=True)


@pytest.mark.parametrize(
    "model,streamed,nonstream",
    [
        ("gpt-6-luna", 128_000, 128_000),
        ("gpt-6.1-terra", 128_000, 128_000),
        ("gpt-6.2-sol", 128_000, 128_000),
        ("claude-haiku-5-5", 128_000, 128_000),
        ("claude-sonnet-5-5", 128_000, 128_000),
        ("glm-5.3-flash", 131_072, 131_072),
        ("mistral-large-4", 131_072, 131_072),
        ("deepseek-v4.1-flash", 393_216, 393_216),
        ("gemini-4-neon", 65_536, 65_536),
        ("gemini-4-hydrogen", 65_536, 65_536),
        ("kimi-k3.1-pro", 131_072, 131_072),
        ("kimi-k3", 131_072, 131_072),
        ("reflection-beam", 131_072, 131_072),
        ("glm-5.3", 131_072, 131_072),
        ("nemotron-3.5-super-vl", 131_072, 131_072),
        ("minimax-m3.1-flash", 524_288, 524_288),
    ],
)
def test_paid_output_is_limited_by_route_mode_and_request(
    monkeypatch, refreshed_catalog, model, streamed, nonstream
):
    _check_output(monkeypatch, refreshed_catalog, model, streamed, nonstream)


def test_historical_carbon_grant_is_still_honored(monkeypatch, historical_catalog):
    _check_output(monkeypatch, historical_catalog, "gemini-4-carbon", 65_536, 32_768)


def _check_output(monkeypatch, catalog, model, streamed, nonstream):
    engine, sent = mock_engine(config(model))
    row = next(r for r in catalog["models"] if r["model"] == model)
    row["max_output_tokens"] = streamed
    for maximum in (524_288, 32_000, 16_000):
        plan = paid_source(monkeypatch, dict(catalog, max_output_tokens=maximum))
        choice = ai_sources.AiSources((plan,)).pick(model)
        owl_routes.apply_input_limits(engine, choice)
        effective = min(maximum, streamed)
        assert owl_routes.worker_card(owl_routes.current(choice))["maxOutput"] == effective
        assert engine.model_registry.get(model).effective_max_output_tokens == effective
        for stream, ceiling in ((True, streamed), (False, nonstream)):
            for request in (None, 64, 600_000):
                with pytest.raises(Captured):
                    engine.client.chat(
                        messages=[{"role": "user", "content": "fixture"}],
                        stream=stream,
                        max_tokens=request,
                    )
                path, body = sent[-1]
                unnamed = EXPECTED_REPLY_TOKENS if path.endswith("/responses") else ceiling
                assert body.get("max_tokens", body.get("max_output_tokens")) == min(
                    ceiling, maximum, request or unnamed
                )


@pytest.mark.parametrize(
    "model, ceiling, declared, streaming, expected, summary_output",
    [
        ("minimax-m3.1-flash", 524288, 256, True, 256, 256),
        ("minimax-m3.1-flash", 524288, None, True, 524288, 524288),
        ("gemini-4-neon", 65536, None, True, 65536, 65536),
        ("gemini-4-hydrogen", 65536, None, False, 65536, 65536),
    ],
)
def test_current_request_allowance_reaches_budget_checks(
    tmp_path,
    monkeypatch,
    refreshed_catalog,
    model,
    ceiling,
    declared,
    streaming,
    expected,
    summary_output,
):
    from tests.test_ide_plan_limits import Captured as Sent
    from tests.test_ide_plan_limits import hosted_session

    row = next(r for r in refreshed_catalog["models"] if r["model"] == model)
    row["max_output_tokens"] = ceiling
    source = paid_source(monkeypatch, dict(refreshed_catalog, max_output_tokens=524288))
    calls = []
    engine = hosted_session(config(model), calls, tmp_path)
    engine.stream = streaming
    owl_routes.apply_input_limits(engine, Choice(model, source, model))
    comp = engine.conversation_compactor
    messages = [{"role": "user", "content": "你好"}]
    for client, stream in [(engine.client, streaming), (comp.compactor_client, False)]:
        if declared:
            client.set_declared_output_limit(declared)
        with pytest.raises(Sent):
            client.chat(messages=messages, stream=stream)
    assert calls == [expected, summary_output]
    budget = 1_000_000 - min(expected, 50_000) - 512
    assert comp._input_budget(model) == budget
    assert comp._compact_loop(messages=messages, tool_list=[], main_model=model) == (
        messages,
        False,
    )
    check = next(
        e["payload"] for e in comp._store.events_snapshot() if e["type"] == "compaction_check"
    )
    assert check["trigger_tokens"] == 900_000
    assert check["target_tokens"] == 700_000
    assert comp.request_fits_input_budget(messages=messages, tool_list=[], main_model=model)
    verification = [
        e["payload"]
        for e in comp._store.events_snapshot()
        if e["type"] == "compaction_budget_verification"
    ]
    assert verification[-1]["budget_tokens"] == budget
    assert engine.context_left().effective_input_budget == budget
    assert comp._compactor_request_budget() == int(
        (1_000_000 - min(summary_output, 50_000) - 512) * 0.85
    )
    assert engine.model_registry.get(model).effective_max_output_tokens == ceiling


def test_compaction_preflight_counts_with_refreshed_session_client(
    tmp_path, monkeypatch, refreshed_catalog
):
    from contextlib import closing

    from alysis_code.agent import session as sessions
    from alysis_code.config import clone_cfg
    from alysis_code.ide.stdio_bridge import _refresh_agent_session_config

    seen = []
    monkeypatch.setattr(
        sessions, "count_input_tokens_if_supported", lambda **kw: seen.append(kw["client"])
    )
    monkeypatch.setattr(
        "alysis_code.config.resolve_api_key",
        lambda cfg: SimpleNamespace(key="fixture", source="fixture"),
    )
    source = paid_source(monkeypatch, dict(refreshed_catalog, max_output_tokens=524288))
    cfg = config("gpt-6-luna")
    cfg.skills_enabled = False
    with closing(
        sessions.create_session(
            cfg=cfg,
            root=tmp_path,
            mode="review",
            yes=True,
            max_steps=2,
            no_log=True,
            api_key_override="fixture",
            session_log_dir_override=tmp_path / "log",
            session_id_override="synthetic-switch",
        )
    ) as engine:
        for model in ["gpt-6-luna", "claude-haiku-5-5", "minimax-m3.1-flash"]:
            if model != engine.client.model:
                updated = clone_cfg(engine.cfg)
                updated.model = model
                _refresh_agent_session_config(engine, updated)
            owl_routes.apply_input_limits(engine, Choice(model, source, model))
            comp = engine.conversation_compactor
            assert comp.request_fits_input_budget(
                messages=[{"role": "user", "content": "Συνέχισε."}], tool_list=[], main_model=model
            )
            assert seen[-1] is engine.client
            assert seen[-1].model == model and comp._main_client is engine.client


def test_learned_overflow_limit_tracks_the_affected_plan_input_only(tmp_path, monkeypatch):
    from alysis_code.plan_limits import bind_plan_limits
    from alysis_code.request_estimation import estimate_request_tokens
    from tests.test_compactor_prefix_reuse import _compactor
    from tests.test_conversation_compaction import _FakeCompactorClient, _summary

    monkeypatch.setenv("ALYSIS_GATEWAY_URL", "https://gateway.example.invalid/functions/v1/llm/v1")
    model = "minimax-m3.1-flash"
    engine, _ = mock_engine(config(model))
    fake = _FakeCompactorClient([_summary(decisions=["last option"])])
    fake.model = model
    comp = engine.conversation_compactor = _compactor(
        tmp_path, main_client=engine.client, compactor_client=fake
    )
    limits = {model: 524288}
    messages = [{"role": "system", "content": "Progress"}]
    for n in range(10):
        messages.append({"role": "user", "content": f"Help {n}"})
        messages.append({"role": "assistant", "content": "ab cd ef " * 200})
    original = estimate_request_tokens(messages, []) - 1
    bind_plan_limits(engine, {model: original}, 524288, limits)
    _, changed = comp.compact_for_overflow(messages=messages, tool_list=[], main_model=model)
    learned = comp._input_budget(model)
    assert changed and 0 < learned < original
    bind_plan_limits(engine, {model: original, "another": 46000}, 524288, limits)
    assert comp._input_budget(model) == learned
    bind_plan_limits(engine, {model: 1000000}, 524288, limits)
    assert comp._input_budget(model) == 949_488
    assert fake.calls == 1


def test_known_short_request_does_not_reserve_an_entire_flash_reply(
    tmp_path, monkeypatch, refreshed_catalog
):
    from tests.test_compactor_prefix_reuse import _compactor

    plan = paid_source(monkeypatch, dict(refreshed_catalog, max_output_tokens=393_216))
    model = "deepseek-v4.1-flash"
    engine, sent = mock_engine(config(model))
    folder = engine.conversation_compactor = _compactor(
        tmp_path, main_client=engine.client, compactor_client=engine.client
    )
    owl_routes.apply_input_limits(engine, Choice(model, plan, model))
    assert folder._input_budget(model) == 949_488
    engine.client.set_declared_output_limit(256)
    assert folder._input_budget(model) == 999_232
    with pytest.raises(Captured):
        engine.client.chat(messages=[{"role": "user", "content": "fixture"}], stream=True)
    assert sent[-1][1]["max_tokens"] == 256
    assert engine.model_registry.get(model).effective_max_output_tokens == 393_216


def test_pro_cutover_keeps_existing_worker_grants(
    monkeypatch, historical_catalog, refreshed_catalog
):
    from alysis_code.acp.owl_activity import worker_selection

    before = ai_sources.AiSources((paid_source(monkeypatch, historical_catalog),))
    after = ai_sources.AiSources((paid_source(monkeypatch, refreshed_catalog),))
    assert before.plan and after.plan
    assert before.plan.has("gemini-4-carbon") and not after.plan.has("gemini-4-carbon")
    for mode in ("auto", "maxi"):
        old, new = before.pick(mode), after.pick(mode)
        assert old.model == new.model
        for model in owl_routes.worker_models(old):
            if after.plan.has(model.id):
                assert worker_selection(old, old.model, model.id) == worker_selection(
                    new, old.model, model.id
                )


@pytest.mark.parametrize(
    "plan_id,mode,effort,expected",
    [
        ("plan_5", "auto", "medium", ["gpt-6-luna", "claude-haiku-5-5"]),
        (
            "plan_5",
            "maxi",
            "high",
            ["gpt-6-luna", "claude-haiku-5-5", "gpt-6.1-terra", "deepseek-v4.1-flash"],
        ),
        (
            "plan_15",
            "auto",
            "high",
            [
                "gpt-6-luna",
                "claude-haiku-5-5",
                "gpt-6.1-terra",
                "deepseek-v4.1-flash",
            ],
        ),
        (
            "plan_15",
            "maxi",
            "medium",
            [
                "gpt-6.1-terra",
                "gpt-6-luna",
                "claude-haiku-5-5",
                "claude-sonnet-5-5",
                "gpt-6.2-sol",
                "gemini-4-neon",
            ],
        ),
    ],
)
def test_worker_offers_follow_live_membership_and_mode(
    monkeypatch, refreshed_catalog, plan_id, mode, effort, expected
):
    # Even a catalog with every route enabled must respect the mode's shortlist.
    catalog = dict(
        refreshed_catalog, plan=plan_id, models=list(reversed(refreshed_catalog["models"]))
    )
    source = paid_source(monkeypatch, catalog)
    sources = ai_sources.AiSources((source,))
    choice = sources.pick(mode)
    assert choice.model == expected[0]
    offers = owl_routes.worker_models(choice)
    assert [m.id for m in offers] == expected
    option = owl_routes.option(mode, mode, offers[0])["_meta"]["alysis"]
    assert option["defaultEffort"] == effort
    assert owl_routes.resolve(choice, "", "", sources).model == choice.model
    for m in offers:
        card = owl_routes.worker_card(m)
        assert card["useFor"]
        assert card.get("defaultEffort") == m.default_effort
        assert card["ledgerUnitsPerMillionTokens"] == {k: m.rates[k] for k in ("input", "output")}
        assert owl_routes.resolve(choice, m.id, "", sources).model == m.id
        for level in m.efforts:
            assert owl_routes.resolve(choice, m.id, level, sources).model == m.id
        with pytest.raises(ValueError):
            owl_routes.resolve(choice, m.id, "unlisted-level", sources)
    for m in source.models:
        if m.id not in expected:
            with pytest.raises(ValueError):
                owl_routes.resolve(choice, m.id, "", sources)
    pinned = sources.pick(choice.model)
    assert [m.id for m in owl_routes.worker_models(pinned)] == [pinned.model]
    assert not owl_routes.mode_effort(pinned.value, offers[0])
    with pytest.raises(ValueError):
        owl_routes.resolve(pinned, expected[-1], "", sources)
    reduced = replace(source, models=tuple(m for m in source.models if m.id != expected[-1]))
    with pytest.raises(ValueError):
        owl_routes.resolve(choice, expected[-1], "", ai_sources.AiSources((reduced,)))


@pytest.mark.parametrize(
    "plan_id,mode,other_plan", [("plan_5", "maxi", "plan_15"), ("plan_15", "auto", "plan_5")]
)
def test_worker_menu_rechecks_flash_and_does_not_substitute_another_version(
    monkeypatch, refreshed_catalog, plan_id, mode, other_plan
):
    plan = paid_source(monkeypatch, dict(refreshed_catalog, plan=plan_id))
    choice = ai_sources.AiSources((plan,)).pick(mode)
    flash = next(m for m in plan.models if m.id == "deepseek-v4.1-flash")
    assert flash.efforts
    for change in (
        dict(tier="premium"),
        dict(rates=None),
        dict(plan_id=other_plan),
        dict(id="deepseek-v4.1-flash-1017"),
    ):
        models = tuple(replace(m, **change) if m == flash else m for m in plan.models)
        refreshed = ai_sources.AiSources((replace(plan, models=models),))
        assert [m.id for m in owl_routes.worker_models(refreshed.pick(mode))] == [
            "gpt-6-luna",
            "claude-haiku-5-5",
            "gpt-6.1-terra",
        ]
        with pytest.raises(ValueError):
            owl_routes.resolve(choice, flash.id, "", refreshed)


def test_alpha_maxi_worker_does_not_change_main_fallback(monkeypatch, refreshed_catalog):
    plan = paid_source(monkeypatch, dict(refreshed_catalog, plan="plan_5"))
    remaining = tuple(m for m in plan.models if m.id in {"gpt-6.1-terra", "deepseek-v4.1-flash"})
    sources = ai_sources.AiSources((replace(plan, models=remaining),))
    choice = sources.pick("maxi")
    assert choice.model == "gpt-6.1-terra"
    assert (
        owl_routes.resolve(choice, "deepseek-v4.1-flash", "high", sources).model
        == "deepseek-v4.1-flash"
    )


def test_mode_fallback_uses_an_available_model_and_its_own_capabilities(
    monkeypatch, refreshed_catalog
):
    plan = paid_source(monkeypatch, refreshed_catalog)
    luna = next(m for m in plan.models if m.id == "gpt-6-luna")
    haiku = next(m for m in plan.models if m.id == "claude-haiku-5-5")
    limited = replace(luna, efforts=("low",), default_effort="low", reads_images=False)
    plan = replace(plan, models=(limited, replace(haiku, reads_images=True)))
    sources = ai_sources.AiSources((plan,))
    assert sources.pick("auto").model == sources.pick("maxi").model == luna.id
    assert owl_routes.option("auto", "Auto", limited)["_meta"]["alysis"]["defaultEffort"] == "low"
    assert sources.pick("auto", images=True).model == haiku.id
    assert ai_sources.AiSources((replace(plan, models=(haiku,)),)).pick("auto").model == haiku.id


def test_missing_main_routes_never_promote_a_premium_worker(monkeypatch, refreshed_catalog):
    from alysis_code.acp.agent import _source_groups

    plan = paid_source(monkeypatch, refreshed_catalog)
    remaining = tuple(m for m in plan.models if m.id in {"glm-5.3-flash", "claude-sonnet-5-5"})
    sources = ai_sources.AiSources((replace(plan, models=remaining),))
    assert sources.pick("auto").model == "glm-5.3-flash"
    assert not sources.offers_maxi()
    with pytest.raises(ai_sources.ModelNotOffered):
        sources.pick("maxi")
    only_premium = tuple(m for m in remaining if m.tier == "premium")
    sources = ai_sources.AiSources(
        (replace(plan, models=only_premium, default_model="claude-sonnet-5-5"),)
    )
    for mode in ("auto", "maxi"):
        with pytest.raises(ai_sources.ModelNotOffered):
            sources.pick(mode)
    assert [m["value"] for m in _source_groups(sources)[0]["options"]] == ["claude-sonnet-5-5"]
    assert sources.pick("claude-sonnet-5-5").model == "claude-sonnet-5-5"


def test_extra_cheap_or_long_entries_cannot_authorize_worker_models(monkeypatch, refreshed_catalog):
    plan = paid_source(monkeypatch, refreshed_catalog)
    choice = ai_sources.AiSources((plan,)).pick("auto")
    extra = replace(
        plan.models[0], id="new-entry", rates={"input": 1, "output": 1}, window=5_000_000
    )
    expanded = replace(plan, models=(extra, *plan.models))
    assert owl_routes.worker_models(replace(choice, source=expanded)) == owl_routes.worker_models(
        choice
    )
    with pytest.raises(ValueError):
        owl_routes.resolve(choice, extra.id, "", ai_sources.AiSources((expanded,)))
    key = AiSource(
        "mine", "key", "Local", (SourceModel("gpt-6-luna", "Local"), SourceModel("mine", "Other"))
    )
    personal = Choice("mine::gpt-6-luna", key, "gpt-6-luna")
    assert owl_routes.worker_models(personal) == [key.models[0]]
    assert "useFor" not in owl_routes.worker_card(key.models[0])


@pytest.mark.parametrize(
    "model",
    [
        "minimax-m3.1-flash",
        "reflection-beam",
        "nemotron-3.5-super-vl",
        "glm-5.3",
        "kimi-k3",
        "kimi-k3.1-pro",
        "gemini-4-carbon",
    ],
)
def test_account_refresh_replaces_legacy_gateway_validator_per_model(
    monkeypatch, historical_catalog, model
):
    snapshot = dict(historical_catalog, max_output_tokens=524_288)
    row = next(r for r in snapshot["models"] if r["model"] == model)
    engine, sent = mock_engine(config(model))
    for advertised, expected in [
        (None, 16_384),
        (48_357, 48_357),
        (64_000, 64_000),
        (None, 16_384),
    ]:
        row["max_output_tokens"] = advertised
        source = paid_source(monkeypatch, snapshot)
        choice = ai_sources.AiSources((source,)).pick(model)
        owl_routes.apply_input_limits(engine, choice)
        assert owl_routes.worker_card(owl_routes.current(choice))["maxOutput"] == expected
        assert engine.model_registry.get(model).effective_max_output_tokens == expected
        with pytest.raises(Captured):
            engine.client.chat(messages=[{"role": "user", "content": "fixture"}], stream=True)
        assert sent[-1][1]["max_tokens"] == expected


@pytest.mark.parametrize("bad", [False, -1, 0, 1.5, "not a limit"])
def test_reject_invalid_account_route_ceiling(refreshed_catalog, bad):
    refreshed_catalog["models"][0]["max_output_tokens"] = bad
    assert account_login._account_paid(dict(refreshed_catalog, burn_5h_microusd=0)) is None


@pytest.mark.parametrize(
    "model,account,grant,expected",
    [
        ("gemini-4-hydrogen", 1_000_000, None, 65_536),
        ("gemini-4-neon", 1_000_000, "1000000", 65_536),
        ("gemini-4-neon", 32_000, 1_000_000, 32_000),
        ("gemini-4-carbon", 1_000_000, 1_000_000, 65_536),
        ("gemini-4-neon-unknown", 1_000_000, 1_000_000, None),
    ],
)
def test_account_or_unqualified_route_cannot_enable_long_decode(model, account, grant, expected):
    from alysis_code.model_reasoning import hosted_model_capabilities

    row = hosted_model_capabilities(
        model, plan_max_output_tokens=account, route_max_output_tokens=grant
    )
    assert row["max_output_tokens"] == expected
    assert not row.get("long_decode")


@pytest.mark.parametrize("model", ["gemini-4-neon", "gemini-4-hydrogen"])
def test_long_decode_needs_an_explicit_hosted_route_grant(monkeypatch, refreshed_catalog, model):
    from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
    from alysis_code.llm.openai_compat import OpenAICompatClient
    from alysis_code.llm.output_limit import fit_request_output, plan_limited_output
    from alysis_code.llm.types import BillingMode

    monkeypatch.delenv("ALYSIS_GATEWAY_URL", raising=False)
    cfg = config(model, effort="high")
    engine, sent = mock_engine(cfg)
    original = engine.client
    row = next(r for r in refreshed_catalog["models"] if r["model"] == model)
    refreshed_catalog["max_output_tokens"] = 1_000_000
    row["max_input_tokens"] = 272_000

    def refresh(grant):
        row["max_output_tokens"] = grant
        source = paid_source(monkeypatch, refreshed_catalog)
        choice = Choice(model, source, model)
        owl_routes.apply_input_limits(engine, choice)
        card = owl_routes.worker_card(owl_routes.current(choice))
        meta = engine.model_registry.get(model)
        assert compute_input_budget(meta) == card["effectiveInputBudget"] == 272_000
        assert meta.effective_max_output_tokens == card["maxOutput"]
        return card["maxOutput"]

    assert refresh(None) == 65_536
    assert engine.client.route_identity.protocol == "openai_compat"
    assert refresh(65_536) == 65_536
    assert isinstance(engine.client, OpenAICompatClient)
    assert refresh(1_000_000) == 1_000_000
    native = engine.client
    assert isinstance(native, GeminiGenerateContentClient)
    assert native.route_identity.protocol == "gemini_generate_content"
    assert native.provider_key == "alysis" and native.base_url == original.base_url
    assert native.base_url.endswith("/v1") and native._transport is original._transport
    assert native.reasoning_effort == "high"
    assert native.usage_contract.billing_mode == BillingMode.INCLUDED
    assert native.usage_contract.input_token_count_strategy == "none"
    assert native.reasoning_trace_capability.adapter == "gemini_thought_summary"
    assert not native.explicit_cached_content_enabled
    assert sent == []
    search = {
        "type": "function",
        "function": {"name": "web_search", "parameters": {"type": "object"}},
    }
    with pytest.raises(Captured):
        native.chat(messages=[{"role": "user", "content": "検証"}], tools=[search], max_tokens=64)
    path, envelope = sent[-1]
    assert path.endswith("/v1/generateContent")
    assert envelope["model"] == model and envelope["stream"] is True
    body = envelope["request"]
    assert body["tools"][0]["functionDeclarations"][0]["name"] == "web_search"
    assert body["generationConfig"]["maxOutputTokens"] == 64
    assert fit_request_output(native, native.declared_output_limit_for_model(), 120_000) == 880_000
    assert refresh(1_000_000) == 1_000_000 and engine.client is native
    assert refresh(125_000) == 125_000
    assert plan_limited_output(engine.client, 250_000) == 125_000
    assert plan_limited_output(engine.client, 64) == 64
    assert refresh(65_536) == 65_536
    assert isinstance(engine.client, OpenAICompatClient)
    assert engine.client.reasoning_effort == "high" and engine.client.provider_key == "alysis"
    assert refresh(32_000) == 32_000
    assert len(sent) == 1
    with pytest.raises(Captured):
        engine.client.chat(messages=[{"role": "user", "content": "Δοκιμή"}])
    assert sent[-1][0].endswith("/chat/completions")
    assert sent[-1][1]["max_tokens"] == 32_000
    assert original.declared_output_limit_for_model() == 65_536


@pytest.mark.parametrize(
    "provider,model,output",
    [
        ("gemini", "gemini-4-neon", 1_048_576),
        ("gemini-native", "gemini-4-hydrogen", 1_048_576),
        ("gemini-compat", "gemini-4-neon", 65_536),
        ("gemini", "gemini-4-carbon", 65_536),
        ("openrouter", "google/gemini-4-hydrogen", 65_536),
    ],
)
def test_long_decode_is_specific_to_the_native_connection(provider, model, output):
    from alysis_code.llm.output_limit import fit_request_output
    from alysis_code.model_registry import catalog_model_capabilities

    preset = get_preset(provider)
    profile = replace(make_profile_from_preset(preset), default_model=model)
    cfg = AppConfig(model=model, base_url=profile.base_url)
    add_profile(cfg, profile)
    set_active_profile(cfg, profile.name)
    selected = ai_sources._key_model(SourceModel(model, model), profile, preset)
    engine, _ = mock_engine(cfg)
    meta = engine.model_registry.get(model)
    assert selected.output == meta.max_output_tokens == output
    assert engine.client.route_identity.protocol == profile.protocol
    if output == 1_048_576:
        assert catalog_model_capabilities(model, "gemini")["long_decode"] is True
        assert engine.client.declared_output_limit_for_model() == output
        assert fit_request_output(engine.client, output, 120_000) == 928_576
