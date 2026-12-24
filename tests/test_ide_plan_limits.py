"""Budget hosted desktop sessions with real clients and synthetic account responses."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from alysis_code import account_login
from alysis_code.acp import owl_routes
from alysis_code.agent.session import AgentSession
from alysis_code.ide import stdio_bridge
from alysis_code.llm.factory import make_llm_client
from alysis_code.llm.output_limit import EXPECTED_REPLY_TOKENS
from alysis_code.llm.protocols import OPENAI_RESPONSES_PROTOCOL
from alysis_code.model_registry import ModelRegistry
from alysis_code.usage_tracker import UsageSummary
from tests.test_compactor_prefix_reuse import _compactor
from tests.test_ide_stdio_bridge import _send_bridge_request
from tests.test_owl_plan_limits import config, pro_plan


class Captured(BaseException):
    """Stop at the mock HTTP boundary, before any response or retry."""


def hosted_session(cfg, calls, root):
    def capture(request):
        body = json.loads(request.content)
        calls.append(body.get("max_output_tokens", body.get("max_tokens")))
        raise Captured

    def client():
        return make_llm_client(
            cfg=cfg, model=cfg.model, api_key="fixture", transport=httpx.MockTransport(capture)
        )

    main = client()
    engine = SimpleNamespace(
        cfg=cfg,
        api_key="fixture",
        client=main,
        model_registry=ModelRegistry(cfg=cfg),
        usage_summary=UsageSummary(),
        messages=[],
        startup_messages=[],
        tool_list=[],
        tools={},
        pinned_prefix_len=0,
        startup_context_baseline_tokens=0,
        request_context_measurement=None,
        conversation_compactor=_compactor(root, main_client=main, compactor_client=client()),
        close=lambda: None,
    )
    engine.context_left = lambda: AgentSession.context_left(engine)
    return engine


def check_requests(engine, calls, output):
    for client in (engine.client, engine.conversation_compactor.compactor_client):
        responses = client.route_identity.protocol == OPENAI_RESPONSES_PROTOCOL
        unnamed = min(output, EXPECTED_REPLY_TOKENS) if responses else output
        for limit in (None, 64, 128000):
            with pytest.raises(Captured):
                client.chat(messages=[{"role": "user", "content": "fixture"}], max_tokens=limit)
        assert calls[-3:] == [unnamed, 64, output]


@pytest.mark.parametrize(
    "model,cap,output,budget",
    [
        ("claude-haiku-5-5", 100000, 32000, 99744),
        ("gpt-6-luna", 272000, 32000, 271744),
        ("glm-5.3-flash", None, 32000, 967488),
        ("reflection-beam", None, 16384, 983104),
    ],
)
def test_ide_and_owl_share_session_budget_and_wire_limits(
    model, cap, output, budget, tmp_path, monkeypatch
):
    from alysis_code.ai_sources import Choice

    plan = pro_plan(monkeypatch)
    cfg = config(model)
    out = io.StringIO()
    calls = []
    paid = json.loads((Path(__file__).parent / "fixtures/pro-plan-catalog.json").read_text())
    reads = []

    def status(cfg, *, key):
        reads.append(True)
        return SimpleNamespace(billing={"paid": paid})

    monkeypatch.setattr(account_login, "fetch_trial_status", status)
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: cfg)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='test'\n")
    created = []

    def create(**kwargs):
        engine = hosted_session(kwargs["cfg"], calls, tmp_path / "ide")
        engine.store = SimpleNamespace(session_artifact_root=tmp_path)
        created.append(engine)
        return engine

    bridge = stdio_bridge.StdioBridge(stdout=out, create_session_fn=create)
    try:
        reply = _send_bridge_request(
            bridge, out, "session.create", {"workspace": str(tmp_path), "mode": "readonly"}
        )
        sid = reply["result"]["session_id"]
        for _ in range(2):
            ctx = _send_bridge_request(bridge, out, "session.context", {"session_id": sid})[
                "result"
            ]
            assert ctx["effective_input_budget"] == budget
            assert ctx.get("plan_max_input_tokens") == cap
            assert ctx["effective_max_output_tokens"] == output
            assert (
                ctx["context_window_tokens"]
                == ModelRegistry(cfg=cfg).get(model).context_window_tokens
            )
        assert len(reads) == 1
        owl = hosted_session(cfg, calls, tmp_path / "owl")
        owl_routes.apply_input_limits(owl, Choice(model, plan, model))
        for engine in (created[0], owl):
            assert engine.conversation_compactor._input_budget(model) == budget
            check_requests(engine, calls, output)
        assert len(reads) == 1
    finally:
        bridge.close()


def test_reused_desktop_session_refreshes_caps_only_for_the_active_account(tmp_path, monkeypatch):
    from alysis_code.plan_limits import DesktopPlanLimits

    model = "claude-haiku-5-5"
    calls = []
    engine = hosted_session(config(model), calls, tmp_path)
    original, registry = engine.client, engine.model_registry
    plan_limits = DesktopPlanLimits()

    def paid(cap, output):
        return SimpleNamespace(
            billing={
                "paid": {
                    "models": [{"model": model, "max_input_tokens": cap}],
                    "max_output_tokens": output,
                }
            }
        )

    statuses = iter([paid(100000, 32000), None, paid(50000, 16000), None, paid(True, "5000")])
    reads = []

    def fetch(cfg, *, key):
        reads.append(True)
        return next(statuses)

    monkeypatch.setattr(account_login, "fetch_trial_status", fetch)
    for _ in range(3):
        plan_limits.apply(engine)
        assert engine.context_left().effective_input_budget == 99744
    assert len(reads) == 1
    assert engine.client is not original and not hasattr(original, "_plan_output_limit")
    assert registry.plan_max_output_tokens is None and not registry.plan_input_limits
    for budget, output in [(99744, 32000), (49744, 16000)]:
        plan_limits._read_at -= 301
        plan_limits.apply(engine)
        assert engine.context_left().effective_input_budget == budget
        assert engine.conversation_compactor._input_budget(model) == budget
        check_requests(engine, calls, output)
    for _ in range(2):
        engine.client.api_key += "-changed"
        plan_limits.apply(engine)
        assert engine.context_left().plan_max_input_tokens is None
        assert engine.context_left().effective_max_output_tokens == 128000
        check_requests(engine, calls, 128000)
    assert len(reads) == 5


def test_desktop_switch_rebinds_protocol_and_compactor_without_another_read(tmp_path, monkeypatch):
    from alysis_code.cli_impl.chat import loop

    cfg = config("gpt-6-luna")
    out = io.StringIO()
    calls = []
    paid = json.loads((Path(__file__).parent / "fixtures/pro-plan-catalog.json").read_text())

    def fetch(cfg, *, key):
        calls.append(True)
        return SimpleNamespace(billing={"paid": paid})

    monkeypatch.setattr(account_login, "fetch_trial_status", fetch)
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: cfg)
    monkeypatch.setattr(
        "alysis_code.config.resolve_api_key",
        lambda cfg: SimpleNamespace(key="fixture", source="fixture"),
    )
    for name in (
        "_rebuild_session_tools_for_mode",
        "refresh_session_environment_context_message",
        "refresh_session_workspace_binding_context_message",
        "_refresh_chat_hud_context_cache",
    ):
        monkeypatch.setitem(loop.__dict__, name, lambda *args, **kwargs: None)

    requests = []
    engine = hosted_session(cfg, requests, tmp_path)

    def create(**kwargs):
        engine.store = SimpleNamespace(session_artifact_root=tmp_path, append=lambda *a, **k: None)
        engine.surface = kwargs["surface"]
        engine.cfg = kwargs["cfg"]
        return engine

    bridge = stdio_bridge.StdioBridge(stdout=out, create_session_fn=create)
    try:
        reply = _send_bridge_request(
            bridge, out, "session.create", {"workspace": str(tmp_path), "mode": "readonly"}
        )
        sid = reply["result"]["session_id"]
        for model, budget in [("claude-haiku-5-5", 99744), ("gpt-6-luna", 271744)]:
            reply = _send_bridge_request(
                bridge, out, "session.setModel", {"session_id": sid, "model": model}
            )
            assert "result" in reply, reply.get("error")
            assert engine.client.model == model
            assert engine.client._plan_output_limit == (model, 32000)
            check_requests(engine, requests, 32000)
            assert engine.conversation_compactor._input_budget(model) == budget
            assert engine.context_left().effective_input_budget == budget
        assert len(calls) == 1
    finally:
        bridge.close()


def test_custom_route_does_not_inherit_plan_after_profile_rebuild(tmp_path, monkeypatch):
    from alysis_code.plan_limits import DesktopPlanLimits

    model = "gpt-6-luna"
    cfg = config(model)
    paid = json.loads((Path(__file__).parent / "fixtures/pro-plan-catalog.json").read_text())
    monkeypatch.setattr(
        account_login,
        "fetch_trial_status",
        lambda cfg, key: SimpleNamespace(billing={"paid": paid}),
    )
    limits = DesktopPlanLimits()
    engine = hosted_session(cfg, [], tmp_path)
    limits.apply(engine)
    assert engine.conversation_compactor._input_budget(model) == 271744
    monkeypatch.setattr(
        account_login,
        "fetch_trial_status",
        lambda cfg, key: pytest.fail("unrelated account lookup"),
    )
    # A provider change rebuilds the clients and registry but keeps the active compactor.
    new = hosted_session(cfg, [], tmp_path / "custom")
    engine.client = new.client
    engine.client.base_url = "https://custom.example.invalid/v1"
    engine.model_registry = new.model_registry
    engine.conversation_compactor.compactor_client = new.client
    limits.apply(engine)
    assert (
        engine.conversation_compactor._input_budget(model)
        == engine.context_left().effective_input_budget
        == 996_988
    )
    assert not getattr(engine.client, "_plan_output_limit", None)


@pytest.mark.parametrize("configured,expected", [(65536, 16384), (4096, 4096)])
def test_paid_output_respects_both_local_and_route_ceiling(
    tmp_path, monkeypatch, configured, expected
):
    from alysis_code.ai_sources import Choice

    monkeypatch.setenv("ALYSIS_MAX_OUTPUT_TOKENS", str(configured))
    model = "reflection-beam"
    calls = []
    engine = hosted_session(config(model), calls, tmp_path)
    owl_routes.apply_input_limits(engine, Choice(model, pro_plan(monkeypatch), model))
    assert engine.context_left().effective_max_output_tokens == expected
    check_requests(engine, calls, expected)


def test_native_plan_refresh_keeps_the_same_host_and_rebinds_the_compactor(tmp_path, monkeypatch):
    from alysis_code.llm import base
    from alysis_code.plan_limits import DesktopPlanLimits

    model = "gemini-4-neon"
    calls = []
    engine = hosted_session(config(model), calls, tmp_path)
    endpoint = engine.client.base_url
    base.require_tool_calling(engine.client, ["fixture_tool"])
    base.require_omitted_reasoning_display(engine.client)
    base.require_stateless_responses(engine.client)
    limits = DesktopPlanLimits()
    rows = [{"model": model, "max_output_tokens": 1_000_000, "max_input_tokens": 100_000}]
    paid = {"models": rows, "max_output_tokens": 1_000_000}
    status = SimpleNamespace(billing={"paid": paid})
    responses = iter([status, status, None])
    monkeypatch.setattr(account_login, "fetch_trial_status", lambda cfg, key: next(responses))
    for maximum, protocol in (
        (1_000_000, "gemini_generate_content"),
        (65_536, "openai_compat"),
        (65_536, "openai_compat"),
    ):
        limits._read_at = float("-inf")
        limits.apply(engine)
        for client in (engine.client, engine.conversation_compactor.compactor_client):
            assert client.base_url == endpoint and client.provider_key == "alysis"
            assert client.route_identity.protocol == protocol
            assert client.declared_output_limit_for_model() == maximum
        assert engine.model_registry.get(model).effective_max_output_tokens == maximum
        assert engine.context_left().effective_input_budget == 100_000
        assert engine.conversation_compactor._main_client is engine.client
        assert base.required_tool_names_for_client(engine.client) == ("fixture_tool",)
        assert base.omitted_reasoning_display_required(engine.client)
        assert base.stateless_responses_required(engine.client)
        assert not base.required_tool_names_for_client(
            engine.conversation_compactor.compactor_client
        )
        rows[0]["available"] = False
    assert calls == []
