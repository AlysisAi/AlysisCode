"""``alysis acp`` for a host that picks each session's AI source: the plan, an account or a key."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from alysis_code.ai_sources import AiSource, AiSources, PlanModel, SourceCatalog, SourceModel
from alysis_code.config import AppConfig, clone_cfg, config_path
from alysis_code.ide import stdio_bridge
from alysis_code.profiles import (
    SUBSCRIPTION_SELECTION_REQUIRED_KEY,
    ProfileSpec,
    active_subscription_selection_ready,
    add_profile,
    get_active_profile,
    set_active_profile,
)
from tests.test_acp_agent import _FakeSession, _Host

_RATES = {"input": 1_000_000, "cached_input": 100_000, "cache_write": 1_000_000}
_PLAN = AiSource(
    "alysis",
    "plan",
    "Alysis",
    (
        PlanModel("small", "Small", tier="economy", rates={**_RATES, "output": 2_000_000}),
        PlanModel("seeing", "Seeing", "economy", True, {**_RATES, "output": 3_000_000}),
        PlanModel("strong", "Strong", tier="premium", rates={**_RATES, "output": 9_000_000}),
    ),
    "small",
)
_ACCOUNT = AiSource("chatgpt", "account", "ChatGPT", (SourceModel("c-1", "C One"),), "c-1")
_KEY = AiSource("mine", "key", "Δικό μου", (SourceModel("vendor/m", "M"),), "vendor/m")


class _World:
    """What is connected, as the test changes it, and the hosts that see it."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.connected: dict[str, AiSource] = {s.profile: s for s in (_PLAN, _ACCOUNT, _KEY)}
        self.active = "mine"
        self.hosts: list[_Host] = []

    def config(self) -> AppConfig:
        cfg = AppConfig(model="vendor/m")
        for name in ("alysis", "chatgpt", "mine"):
            add_profile(
                cfg,
                ProfileSpec(
                    name=name, base_url=f"https://{name}.example.test/v1", default_model="vendor/m"
                ),
            )
        set_active_profile(cfg, self.active)
        return cfg

    def host(self, turn: Any = lambda session, message, token: 0) -> _Host:
        catalog = SourceCatalog(
            read=lambda: AiSources(tuple(self.connected.values()), active=self.active),
            connected=lambda: frozenset(self.connected),
        )
        host = _Host(self.tmp_path, self.monkeypatch, turn, source_catalog=catalog)
        self.monkeypatch.setattr(stdio_bridge, "load_config", self.config)
        self.hosts.append(host)
        return host


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    world = _World(tmp_path, monkeypatch)
    yield world
    for host in world.hosts:
        host.close()


TAKES = {"_meta": {"alysis": {"aiSources": True}}}


def _open(host: _Host, capabilities: dict[str, Any] | None = None) -> dict[str, Any]:
    answer = host.call(
        "initialize",
        {
            "protocolVersion": 1,
            "clientCapabilities": TAKES if capabilities is None else capabilities,
        },
    )
    assert answer["agentCapabilities"]["_meta"]["alysis"]["aiSources"] is True
    return host.call("session/new", {"cwd": os.fspath(host.workspace), "mcpServers": []})


def _model_option(reply: dict[str, Any]) -> dict[str, Any]:
    return next(option for option in reply["configOptions"] if option["id"] == "model")


@pytest.mark.parametrize("pending", [True, False])
def test_only_running_plan_reads_signal_pending_discovery(world: _World, pending: bool):
    from dataclasses import replace

    from alysis_code.acp.agent import _incomplete_plan

    plan = replace(_PLAN, models=(), discovery_incomplete=True, discovery_pending=pending)
    world.connected["alysis"] = plan
    option = _model_option(_open(world.host()))
    meta = option["_meta"]["alysis"]
    assert meta["modelDiscoveryIncomplete"]
    assert meta.get("modelDiscoveryPending", False) is pending
    data = _incomplete_plan(plan).data
    assert data and data["alysis"]["aiSource"].get("modelDiscoveryPending", False) is pending


@pytest.mark.parametrize("limit", ["rateLimited", "usageLimit"])
def test_model_limit_keeps_other_sources_and_is_not_pending(world: _World, limit: str):
    from dataclasses import replace

    world.connected["alysis"] = replace(
        _PLAN, models=(), discovery_incomplete=True, discovery_limit=limit
    )
    calls = []
    host = world.host(lambda session, message, token: calls.append(session.cfg.model) or 0)
    opened = _open(host)
    sid = opened["sessionId"]
    option = _model_option(opened)
    assert option["_meta"]["alysis"] == {
        "modelDiscoveryIncomplete": True,
        "modelDiscoveryLimit": limit,
    }
    assert _refused(_prompt(host, sid))[0] == "modelDiscoveryIncomplete"
    assert not calls
    assert "result" in _pick(host, sid, "mine::vendor/m")
    assert "result" in _prompt(host, sid)
    assert calls == ["vendor/m"]
    world.connected["alysis"] = _PLAN
    assert "result" in _pick(host, sid, "seeing")
    assert "result" in _prompt(host, sid)
    assert calls == ["vendor/m", "seeing"]


def test_explicit_prompt_rechecks_a_previously_limited_account(world: _World):
    from dataclasses import replace

    world.connected["alysis"] = replace(
        _PLAN, models=(), discovery_incomplete=True, discovery_limit="rateLimited"
    )
    host = world.host()
    opened = _open(host)
    world.connected["alysis"] = _PLAN
    assert "result" in _prompt(host, opened["sessionId"])


def test_a_picked_model_waits_for_a_list_still_on_its_way(world: _World):
    from dataclasses import replace

    pending = replace(_PLAN, models=(), discovery_incomplete=True, discovery_pending=True)
    world.connected["alysis"] = pending
    host = world.host()
    session = _open(host)["sessionId"]
    plans = [pending, pending, _PLAN]
    world.monkeypatch.setattr(
        host.agent._source_catalog, "_read", lambda: AiSources((plans.pop(0),), active="alysis")
    )
    assert "result" in _pick(host, session, "seeing")
    assert not plans
    # One that never comes is still refused.
    world.monkeypatch.setattr(host.agent._source_catalog, "_known", None)
    world.monkeypatch.setattr(
        host.agent._source_catalog, "_read", lambda: AiSources((pending,), active="alysis")
    )
    assert _refused(_pick(host, session, "seeing"))[0] == "modelDiscoveryIncomplete"


def _pick(host: _Host, session_id: str, value: str) -> dict[str, Any]:
    request_id = host.request(
        "session/set_config_option", {"sessionId": session_id, "configId": "model", "value": value}
    )
    return host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)


def _prompt(host: _Host, session_id: str, *blocks: dict[str, Any]) -> dict[str, Any]:
    request_id = host.request(
        "session/prompt",
        {"sessionId": session_id, "prompt": [{"type": "text", "text": "Γεια"}, *blocks]},
    )
    return host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)


def _runs_on(session: _FakeSession) -> tuple[str, str]:
    return session.cfg.extra_fields["active_profile"], session.cfg.model


def test_bridge_import_overlaps_only_the_first_session_source_read(world: _World) -> None:
    host = world.host()
    started = threading.Event()
    queried = threading.Event()
    imports = []

    def prepare():
        imports.append(True)
        started.set()
        assert queried.wait(timeout=5)

    def read():
        queried.set()
        assert started.wait(timeout=5)
        assert not host.sessions and host.agent._live_bridge is None
        return AiSources(tuple(world.connected.values()), active=world.active)

    host.agent._prepare_bridge = prepare
    world.monkeypatch.setattr(host.agent._source_catalog, "_read", read)
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": TAKES})
    assert not started.is_set() and not queried.is_set()
    params = {"cwd": os.fspath(host.workspace), "mcpServers": []}
    host.call("session/new", params)
    host.call("session/new", params)
    assert imports == [True]
    assert [_runs_on(session) for session in host.sessions] == [("alysis", "small")] * 2


def test_getting_ready_opens_nothing_and_the_first_session_is_the_same(world: _World) -> None:
    host = world.host()
    loaded = []
    apps_read = threading.Event()
    host.agent._load_agent = lambda: loaded.append(True)
    host.agent._load_apps = apps_read.set
    initialized = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": TAKES})
    assert initialized["agentCapabilities"]["_meta"]["alysis"]["getReady"] == 1
    assert host.call("_alysis/ready", {}) == {}
    assert loaded == [True] and not host.sessions and host.agent._live_bridge is None
    assert apps_read.wait(5)
    assert _model_option(_open(host))["currentValue"] == "auto"
    assert [_runs_on(session) for session in host.sessions] == [("alysis", "small")]


def test_getting_ready_does_not_wait_for_the_connected_apps(world: _World) -> None:
    host = world.host()
    answered = threading.Event()
    host.agent._load_apps = lambda: answered.wait(30)
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": TAKES})
    try:
        started = time.monotonic()
        assert host.call("_alysis/ready", {}) == {}
        assert time.monotonic() - started < 15
    finally:
        answered.set()


def test_what_fails_while_getting_ready_is_said_by_the_session(world: _World) -> None:
    host = world.host()

    def broken():
        raise ImportError("a damaged file")

    host.agent._load_agent = host.agent._load_apps = broken
    read = host.agent._source_catalog._read
    world.monkeypatch.setattr(host.agent._source_catalog, "_read", broken)
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": TAKES})
    assert host.call("_alysis/ready", {}) == {}
    # A list that couldn't be read then is read again for the session.
    world.monkeypatch.setattr(host.agent._source_catalog, "_read", read)
    assert _model_option(_open(host))["currentValue"] == "auto"


def test_every_connected_source_is_offered_the_plan_first(world: _World) -> None:
    host = world.host()
    option = _model_option(_open(host))
    assert option["currentValue"] == "auto"
    assert [
        (
            group["name"],
            group["_meta"]["alysis"]["kind"],
            [one["value"] for one in group["options"]],
        )
        for group in option["options"]
    ] == [
        ("Alysis", "plan", ["auto", "maxi", "small", "seeing", "strong"]),
        ("ChatGPT", "account", ["chatgpt::c-1"]),
        ("Δικό μου", "key", ["mine::vendor/m"]),
    ]
    assert [one["name"] for one in option["options"][0]["options"]][:2] == ["Auto", "Maxi"]
    # It starts on the plan, whatever the person uses themselves in Work and Code.
    assert _runs_on(host.sessions[0]) == ("alysis", "small")


def test_a_host_that_does_not_pick_sources_sees_what_it_always_did(world: _World) -> None:
    host = world.host()
    option = _model_option(_open(host, {}))
    assert option["currentValue"] == "vendor/m"
    assert [one["value"] for one in option["options"]] == ["vendor/m", "model-a", "model-b"]
    assert _runs_on(host.sessions[0]) == ("mine", "vendor/m")


def test_a_session_runs_on_the_source_it_is_given_and_nothing_else_changes(world: _World) -> None:
    host = world.host()
    first, second = _open(host), _open(host)
    for value, runs_on in (
        ("chatgpt::c-1", ("chatgpt", "c-1")),
        ("mine::vendor/m", ("mine", "vendor/m")),
        ("strong", ("alysis", "strong")),
        ("maxi", ("alysis", "strong")),
        ("auto", ("alysis", "small")),
        ("mine::vendor/m", ("mine", "vendor/m")),
    ):
        reply = _pick(host, first["sessionId"], value)
        assert _model_option(reply["result"])["currentValue"] == value
        assert _runs_on(host.sessions[0]) == runs_on
    # The other session keeps its own, and nothing was saved for Work and Code.
    assert _runs_on(host.sessions[1]) == ("alysis", "small")
    assert second["sessionId"] != first["sessionId"]
    assert not config_path().exists()


def test_pinned_plan_refresh_keeps_the_model_and_updates_its_limits(world: _World) -> None:
    from dataclasses import replace

    from alysis_code.acp import owl_routes

    host = world.host()
    sid = _open(host)["sessionId"]
    assert "result" in _pick(host, sid, "seeing")
    world.monkeypatch.setattr(host.agent._source_catalog, "_keep_seconds", 0)
    for cap in (2500, 2100):
        world.connected["alysis"] = replace(
            _PLAN, models=tuple(replace(item, max_input=cap) for item in _PLAN.models)
        )
        assert "result" in _prompt(host, sid)
        choice = host.agent._session(sid).choice
        assert choice.model == "seeing"
        assert owl_routes.current(choice).max_input == cap


def test_auto_chooses_for_each_message(world: _World) -> None:
    ran: list[str] = []

    def turn(session: _FakeSession, message: str, token: Any) -> int:
        ran.append(session.cfg.model)
        return 0

    host = world.host(turn)
    session_id = _open(host)["sessionId"]
    picture = {
        "type": "image",
        "mimeType": "image/png",
        "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
    }
    assert "error" not in _prompt(host, session_id)
    assert "error" not in _prompt(host, session_id, picture)
    assert "error" not in _prompt(host, session_id)
    assert ran == ["small", "seeing", "small"]


def test_a_host_can_go_on_as_soon_as_it_has_the_answer(world: _World) -> None:
    ran: list[str] = []
    host = world.host(lambda session, message, token: ran.append(session.cfg.model) or 0)
    session_id = _open(host)["sessionId"]
    for _ in range(10):
        for value in ("mine::vendor/m", "auto"):
            assert "error" not in _pick(host, session_id, value)
            assert "error" not in _prompt(host, session_id)
    assert ran == ["vendor/m", "small"] * 10


def test_each_answer_says_which_source_paid_and_the_credits_it_cost(world: _World) -> None:
    rows: list[dict[str, Any]] = []

    def turn(session: _FakeSession, message: str, token: Any) -> int:
        session.usage_summary.prompt += 100
        model = session.cfg.model
        row = next((one for one in rows if one["model"] == model), None)
        if row is None:
            row = {"model": model, "prompt_tokens": 0, "completion_tokens": 0}
            rows.append(row)
        row["prompt_tokens"] += 100
        row["completion_tokens"] += 10
        return 0

    host = world.host(turn)
    session_id = _open(host)["sessionId"]
    host.sessions[0].usage_summary.by_model_rows = lambda: [dict(row) for row in rows]
    for _ in range(2):
        meta = _prompt(host, session_id)["result"]["_meta"]["alysis"]
        assert meta["aiSource"] == {"id": "alysis", "kind": "plan", "name": "Alysis"}
        assert meta["model"] == "small"
        # One run's own: 100 in at 1 and 10 out at 2, the second time as the first.
        assert meta["creditsMicrousd"] == 120
    _pick(host, session_id, "mine::vendor/m")
    meta = _prompt(host, session_id)["result"]["_meta"]["alysis"]
    assert meta["aiSource"]["kind"] == "key" and meta["model"] == "vendor/m"
    assert "creditsMicrousd" not in meta


def _refused(reply: dict[str, Any]) -> tuple[str, str | None]:
    error = reply["error"]
    assert error["code"] == -32010, error
    source = error["data"]["alysis"]["aiSource"]
    return source["reason"], source["name"]


@pytest.mark.parametrize("value", ["gone::m", "chatgpt::c-1"])
def test_a_source_that_is_not_connected_is_refused_and_the_session_stays_put(
    world: _World, value: str
) -> None:
    del world.connected["chatgpt"]
    host = world.host()
    session_id = _open(host)["sessionId"]
    reply = _pick(host, session_id, value)
    assert _refused(reply) == ("notConnected", value.split("::")[0])
    assert _runs_on(host.sessions[0]) == ("alysis", "small")


@pytest.mark.parametrize(
    ("profile", "pick", "kind"),
    [
        ("alysis", "auto", "plan"),
        ("chatgpt", "chatgpt::c-1", "account"),
        ("mine", "mine::vendor/m", "key"),
    ],
)
def test_a_source_that_was_signed_out_says_how_it_is_connected_again(
    world: _World, monkeypatch: pytest.MonkeyPatch, profile: str, pick: str, kind: str
) -> None:
    saved = AppConfig(model="vendor/m")
    for one, provider in (("chatgpt", "openai"), ("mine", None)):
        add_profile(
            saved,
            ProfileSpec(name=one, base_url="https://a.example.test/v1", auth_provider=provider),
        )
    monkeypatch.setattr("alysis_code.ai_sources.load_config", lambda: saved)
    host = world.host()
    session_id = _open(host)["sessionId"]
    _pick(host, session_id, pick)
    source = world.connected.pop(profile)

    refused = _prompt(host, session_id)["error"]["data"]["alysis"]["aiSource"]
    assert refused == {"reason": "notConnected", "name": source.name, "id": profile, "kind": kind}
    refused = _pick(host, session_id, pick)["error"]["data"]["alysis"]["aiSource"]
    assert (refused["id"], refused["kind"]) == (profile, kind)


def test_a_source_removed_while_a_session_lives_is_never_used_again(world: _World) -> None:
    ran: list[str] = []
    host = world.host(lambda session, message, token: ran.append(session.cfg.model) or 0)
    session_id = _open(host)["sessionId"]
    _pick(host, session_id, "mine::vendor/m")
    _prompt(host, session_id)
    removed = world.connected.pop("mine")

    assert _refused(_prompt(host, session_id)) == ("notConnected", "Δικό μου")
    assert ran == ["vendor/m"]
    # The way on is the person's: another source, or the same one once it is back.
    world.connected["mine"] = removed
    assert "error" not in _prompt(host, session_id)
    world.connected.pop("mine")
    assert "error" not in _pick(host, session_id, "auto")
    assert "error" not in _prompt(host, session_id)
    assert ran == ["vendor/m", "vendor/m", "small"]


def test_signed_out_of_the_plan_nothing_runs_on_the_persons_own_key(world: _World) -> None:
    ran: list[str] = []
    host = world.host(lambda session, message, token: ran.append(session.cfg.model) or 0)
    session_id = _open(host)["sessionId"]
    del world.connected["alysis"]
    assert _refused(_prompt(host, session_id))[0] == "notConnected"
    assert ran == []


def test_a_host_can_ask_for_an_alysis_sign_in_whatever_source_a_session_runs_on(
    world: _World,
) -> None:
    ran: list[str] = []
    host = world.host(lambda session, message, token: ran.append(session.cfg.model) or 0)
    needs = {"_meta": {"alysis": {"aiSources": True, "aiSourcesNeedSignIn": True}}}
    session_id = _open(host, needs)["sessionId"]
    assert "error" not in _pick(host, session_id, "mine::vendor/m")
    assert "error" not in _prompt(host, session_id)
    plan = world.connected.pop("alysis")

    assert _refused(_prompt(host, session_id)) == ("notConnected", None)
    for value in ("auto", "strong", "chatgpt::c-1", "mine::vendor/m"):
        assert _refused(_pick(host, session_id, value)) == ("notConnected", None)
    # What is connected can still be read, and signing in is all it takes.
    created = host.call("session/new", {"cwd": os.fspath(host.workspace), "mcpServers": []})
    assert [group["group"] for group in _model_option(created)["options"]] == ["chatgpt", "mine"]
    world.connected = {"alysis": plan, **world.connected}
    assert "error" not in _prompt(host, session_id)
    assert ran == ["vendor/m", "vendor/m"]


def test_without_an_alysis_sign_in_the_persons_own_source_runs(world: _World) -> None:
    del world.connected["alysis"]
    ran: list[str] = []
    host = world.host(lambda session, message, token: ran.append(session.cfg.model) or 0)
    session_id = _open(host)["sessionId"]
    assert "error" not in _pick(host, session_id, "mine::vendor/m")
    assert "error" not in _prompt(host, session_id)
    assert _refused(_pick(host, session_id, "auto")) == ("notConnected", "Alysis")
    assert ran == ["vendor/m"]


def test_with_nothing_connected_a_session_says_so(world: _World) -> None:
    world.connected.clear()
    host = world.host()
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": TAKES})
    request_id = host.request("session/new", {"cwd": os.fspath(host.workspace), "mcpServers": []})
    reply = host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)
    assert _refused(reply) == ("notConnected", None)
    assert not host.sessions
    assert not host.agent._session_servers


def test_a_model_the_plan_no_longer_has_is_refused_in_plain_words(world: _World) -> None:
    world.connected["alysis"] = AiSource(
        "alysis", "plan", "Alysis", (PlanModel("small", "Small", "economy", False, None),), "small"
    )
    host = world.host()
    created = _open(host)
    assert [one["value"] for one in _model_option(created)["options"][0]["options"]] == [
        "auto",
        "small",
    ]
    reply = _pick(host, created["sessionId"], "maxi")
    assert _refused(reply) == ("modelNotOffered", "Alysis")
    assert reply["error"]["message"] == "Maxi isn't available on your plan. Choose Auto."
    assert _refused(_pick(host, created["sessionId"], "strong")) == ("modelNotOffered", "Alysis")


@pytest.mark.parametrize(
    ("default_model", "effort", "model", "expected_effort"),
    [
        # Connected and never set up for Work; set up with another model; with this one.
        ("", None, "m-α", "auto"),
        ("m-other", "high", "m-α", "auto"),
        ("m-α", "high", "m-α", "high"),
    ],
)
def test_one_session_runs_on_a_subscriptions_model_and_nothing_else_changes(
    default_model: str, effort: str | None, model: str, expected_effort: str
) -> None:
    saved = AppConfig()
    subscription = ProfileSpec(
        name="chatgpt-codex",
        protocol="openai_responses",
        base_url="https://chatgpt.example.test/codex",
        auth_provider="openai-codex",
        default_model=default_model,
        reasoning_effort=effort,
    )
    mine = ProfileSpec(name="mine", base_url="https://api.example.test/v1", default_model="m-mine")
    add_profile(saved, subscription)
    add_profile(saved, mine)
    set_active_profile(saved, "mine")
    saved.extra_fields[SUBSCRIPTION_SELECTION_REQUIRED_KEY] = "openai-codex"
    before = saved.model_dump()

    session = clone_cfg(saved)
    stdio_bridge._use_saved_profile(session, saved, "chatgpt-codex", model=model, request_id=None)

    assert active_subscription_selection_ready(session)
    assert (session.model, get_active_profile(session).name) == (model, "chatgpt-codex")
    assert get_active_profile(session).reasoning_effort == expected_effort
    assert saved.model_dump() == before


@pytest.mark.parametrize(
    ("worker_model", "worker_effort"), [("small", "high"), ("seeing", "high"), ("seeing", None)]
)
def test_owl_main_and_worker_client_settings_are_independent(
    world: _World, worker_model: str, worker_effort: str | None
) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from alysis_code.model_registry import ModelRegistry
    from alysis_code.token_budget import compute_input_budget
    from tests.test_acp_agent import _owl_prompt
    from tests.test_compactor_prefix_reuse import _compactor

    original = _FakeSession.__init__

    def create(session, *args, **kwargs):
        original(session, *args, **kwargs)
        # A supported saved setting distinct from both per-turn overrides.
        session.client = SimpleNamespace(reasoning_effort="medium", enable_thinking=True)
        session.store.append = lambda kind, payload: receipts.append((kind, payload))
        session.model_registry = ModelRegistry(cfg=session.cfg)
        # A provider change can replace the session registry after the compactor was built.
        session.conversation_compactor = _compactor(
            world.tmp_path / f"engine-{len(calls)}",
            main_client=session.client,
            compactor_client=session.client,
        )

    world.monkeypatch.setattr(_FakeSession, "__init__", create)
    world.connected["alysis"] = replace(
        _PLAN,
        models=tuple(
            replace(item, efforts=("low", "medium", "high"), window=8192, max_input=limit)
            for item, limit in zip(_PLAN.models, (4000, 2000, None), strict=True)
        ),
    )
    calls, receipts = [], []

    def turn(session, message, token):
        model = session.cfg.model
        budget = session.conversation_compactor._input_budget(model)
        calls.append((_runs_on(session), session.client.reasoning_effort, budget))
        assert compute_input_budget(session.model_registry.get(model)) == budget
        assert not session.conversation_compactor.request_fits_input_budget(
            messages=[{"role": "user", "content": "word " * 9000}],
            tool_list=None,
            main_model=model,
        )
        session.usage_summary.prompt += 100
        if "start_owl_worker" in session.tools:
            if len(calls) == 1:
                assert "Speak concisely" in session.kwargs["trusted_system_prompt_override"]
                assert sum(entry.count("Violet") for entry in session.context_messages) == 1
                tool = session.tools["start_owl_worker"]
                assert '"maxInput":2000' in tool.description
                assert "error" in tool.run({"brief": "Invalid", "model": "strong"})
                options = {"brief": "Find two options", "model": worker_model}
                if worker_effort:
                    options["effort"] = worker_effort
                reply = tool.run(options)
                assert "worker_id" in reply
            answer = "Checking the options."
        else:
            assert not session.context_messages
            assert session.kwargs["subagents_enabled"] is False
            assert session.kwargs["helper_subagents_enabled"] is False
            assert session.kwargs["local_commands"] is False
            answer = "Two options."
        session.surface.emit_message_end(answer)
        return 0

    host = world.host(turn)
    init = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": TAKES})
    assert init["agentCapabilities"]["_meta"]["alysis"]["owlContinuity"] == 1
    opened = host.call(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "_meta": {
                "alysis": {
                    "owlId": "juniper",
                    "owlTurnEvents": True,
                    "managedBrowser": False,
                    "memory": False,
                    "owlProfile": {
                        "name": "Juniper",
                        "owlId": "juniper",
                        "personalityVersion": 1,
                        "personality": "Speak concisely",
                    },
                }
            },
        },
    )
    assert host.sessions[0].conversation_compactor._input_budget("small") == 4000
    auto = _model_option(opened)["options"][0]["options"][0]
    assert auto["_meta"]["alysis"]["effortLevels"] == ["low", "medium", "high"]
    assert auto["_meta"]["alysis"]["contextWindow"] == 8192
    assert auto["_meta"]["alysis"]["maxInput"] == 4000
    params = _owl_prompt(opened["sessionId"], "first", "Look up two options")
    params["_meta"]["alysis"]["reasoningEffort"] = "low"
    params["prompt"].insert(
        0, {"type": "text", "text": "Violet", "annotations": {"audience": ["assistant"]}}
    )
    host.call("session/prompt", params)
    host.out.wait_for(
        lambda msg: msg.get("params", {}).get("update", {}).get("kind") == "worker.done"
    )
    host.call("session/prompt", _owl_prompt(opened["sessionId"], "second", "Thanks"))
    assert calls == [
        (("alysis", "small"), "low", 4000),
        (("alysis", worker_model), worker_effort, 4000 if worker_model == "small" else 2000),
        (("alysis", "small"), "medium", 4000),
    ]
    done = next(
        data
        for kind, data in receipts
        if kind == "owl_worker_event" and data["kind"] == "worker.done"
    )
    assert done["accounting"]["usage"]["inputTokens"] == 100
    assert done["accounting"]["model"] == worker_model
    assert done["accounting"].get("effort") == worker_effort
    assert done["accounting"]["sourceKind"] == "plan"


@pytest.mark.parametrize(
    "plan_id,auto_effort,maxi_model,maxi_effort",
    [("plan_5", "medium", "gpt-6-luna", "high"), ("plan_15", "high", "gpt-6.1-terra", "medium")],
)
def test_owl_mode_defaults_match_picker_and_survive_one_turn_overrides(
    world, plan_id, auto_effort, maxi_model, maxi_effort
):
    from dataclasses import replace
    from types import SimpleNamespace

    from alysis_code.model_reasoning import hosted_model_capabilities
    from alysis_code.profiles import update_profile
    from tests.test_acp_agent import _owl_prompt

    saved = world.config()
    update_profile(saved, "alysis", default_model="gpt-6-luna", reasoning_effort="low")
    world.monkeypatch.setattr(world, "config", lambda: clone_cfg(saved))

    original = _FakeSession.__init__

    def create(session, *args, **kwargs):
        original(session, *args, **kwargs)
        session.client = SimpleNamespace(reasoning_effort="low", enable_thinking=True)

    world.monkeypatch.setattr(_FakeSession, "__init__", create)
    world.connected["alysis"] = replace(
        _PLAN,
        models=tuple(
            PlanModel(
                name,
                name,
                tier=tier,
                rates={**_RATES, "output": 10},
                plan_id=plan_id,
                efforts=tuple(
                    e["id"] for e in hosted_model_capabilities(name)["reasoning_efforts"]
                ),
                default_effort=hosted_model_capabilities(name)["default_reasoning_effort"],
            )
            for name, tier in [
                ("gpt-6-luna", "economy"),
                ("gpt-6.1-terra", "standard"),
                ("deepseek-v4.1-flash", "economy"),
            ]
        ),
    )
    calls = []

    def turn(session, message, token):
        calls.append((session.cfg.model, session.client.reasoning_effort))
        if len(calls) == 1 and plan_id == "plan_15":
            tool = session.tools["start_owl_worker"]
            reply = tool.run(
                {"brief": "Check the steps", "model": "deepseek-v4.1-flash", "effort": "max"}
            )
            assert "worker_id" in reply
        session.surface.emit_message_end("Two steps.")
        return 0

    host = world.host(turn)
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": TAKES})
    opened = host.call(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "_meta": {
                "alysis": {
                    "owlId": "juniper",
                    "owlTurnEvents": True,
                    "managedBrowser": False,
                    "memory": False,
                    "owlProfile": {"name": "Juniper", "owlId": "juniper"},
                }
            },
        },
    )
    sid = opened["sessionId"]
    auto, maxi, luna = _model_option(opened)["options"][0]["options"][:3]
    assert auto["_meta"]["alysis"]["defaultEffort"] == auto_effort
    assert maxi["_meta"]["alysis"]["defaultEffort"] == maxi_effort
    assert luna["_meta"]["alysis"]["defaultEffort"] == "medium"
    host.call("session/prompt", _owl_prompt(sid, "first", "Check the steps"))
    expected = [("gpt-6-luna", auto_effort)]
    if plan_id == "plan_15":
        host.out.wait_for(
            lambda msg: msg.get("params", {}).get("update", {}).get("kind") == "worker.done"
        )
        expected.append(("deepseek-v4.1-flash", "max"))
    assert "result" in _pick(host, sid, "maxi")
    params = _owl_prompt(sid, "second", "Continue")
    params["_meta"]["alysis"]["reasoningEffort"] = "low"
    host.call("session/prompt", params)
    host.call("session/prompt", _owl_prompt(sid, "third", "Continue"))
    assert "result" in _pick(host, sid, "gpt-6-luna")
    host.call("session/prompt", _owl_prompt(sid, "fourth", "Continue"))
    assert calls == [
        *expected,
        (maxi_model, "low"),
        (maxi_model, maxi_effort),
        ("gpt-6-luna", "low"),
    ]


def test_incomplete_plan_has_distinct_acp_signal_then_revalidates_saved_choice(world: _World):
    from dataclasses import replace

    calls = []
    host = world.host(lambda session, message, token: calls.append(session.cfg.model) or 0)
    world.connected["alysis"] = replace(_PLAN, models=(), discovery_incomplete=True)
    opened = _open(host)
    sid = opened["sessionId"]
    assert _model_option(opened)["_meta"]["alysis"]["modelDiscoveryIncomplete"] is True
    assert _refused(_pick(host, sid, "seeing")) == ("modelDiscoveryIncomplete", "Alysis")
    assert _refused(_prompt(host, sid)) == ("modelDiscoveryIncomplete", "Alysis")
    assert not calls
    world.connected["alysis"] = _PLAN
    chosen = _pick(host, sid, "seeing")["result"]
    assert "_meta" not in _model_option(chosen)
    assert "result" in _prompt(host, sid) and calls == ["seeing"]


@pytest.mark.parametrize("model", ["c-1", "c-2"])
@pytest.mark.parametrize("effort", ["medium", ""])
def test_an_owl_answers_with_its_saved_effort_while_the_account_list_is_unread(
    world: _World, capsys: pytest.CaptureFixture[str], model: str, effort: str
) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from tests.test_acp_agent import _owl_prompt

    original = _FakeSession.__init__

    def create(session, *args, **kwargs):
        original(session, *args, **kwargs)
        session.client = SimpleNamespace(reasoning_effort=None, enable_thinking=None)

    world.monkeypatch.setattr(_FakeSession, "__init__", create)
    calls = []
    host = world.host(
        lambda session, message, token: (
            calls.append((session.cfg.model, session.client.reasoning_effort)) or 0
        )
    )
    world.connected["chatgpt"] = replace(_ACCOUNT, discovery_incomplete=True)
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": TAKES})
    opened = host.call(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "_meta": {
                "alysis": {
                    "owlId": "juniper",
                    "owlTurnEvents": True,
                    "memory": False,
                    "owlProfile": {"name": "Γλαύκα", "owlId": "juniper"},
                }
            },
        },
    )
    sid = opened["sessionId"]
    told = {group["group"]: group["_meta"]["alysis"] for group in _model_option(opened)["options"]}
    assert told["chatgpt"]["modelDiscoveryIncomplete"] is True
    assert "modelDiscoveryIncomplete" not in told["alysis"]
    assert "modelDiscoveryIncomplete" not in told["mine"]
    assert "result" in _pick(host, sid, f"chatgpt::{model}")
    params = _owl_prompt(sid, "first", "Γεια σου")
    params["_meta"]["alysis"]["reasoningEffort"] = effort
    host.call("session/prompt", params)
    assert calls == [(model, effort or None)]
    # A list that was read still says which levels there are.
    world.connected["chatgpt"] = replace(_ACCOUNT)
    host.agent._source_catalog._known = None
    assert "result" in _pick(host, sid, "chatgpt::c-1")
    params = _owl_prompt(sid, "second", "Γεια σου")
    params["_meta"]["alysis"]["reasoningEffort"] = "medium"
    request_id = host.request("session/prompt", params)
    refused = host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)
    assert "error" in refused and len(calls) == 1
    # The host's log says what was raised and where, never what was asked or picked.
    line = next(x for x in capsys.readouterr().err.splitlines() if "could not start" in x)
    assert "AcpError -32602 in _queue_prompt" in line and "ValueError in apply_effort" in line
    assert not any(word in line for word in ("Γεια", "c-1", "medium", "juniper", sid))


def test_plan_usage_keeps_nominal_size_and_updates_distinct_effective_budget(world: _World):
    host = world.host()
    sid = _open(host)["sessionId"]
    session = host.agent._session(sid)
    ctx = {
        "used_input_tokens": 13344,
        "context_window_tokens": 1050000,
        "effective_input_budget": 271744,
    }
    world.monkeypatch.setattr(
        host.agent,
        "_call",
        lambda method, params: ctx if method == "session.context" else {"call_count": 1},
    )
    updates = []
    world.monkeypatch.setattr(host.agent, "_notify", lambda session, update: updates.append(update))
    for _ in range(2):
        host.agent._report_context(session, turn_ended=True)
    ctx["effective_input_budget"] = 99744
    host.agent._report_context(session, turn_ended=True)
    ctx["compactions_applied"] = 1
    host.agent._report_context(session, turn_ended=True)
    assert [item["_meta"]["alysis"] for item in updates] == [
        {"effectiveInputBudget": 271744},
        {"effectiveInputBudget": 99744},
        {"effectiveInputBudget": 99744, "compacted": True},
    ]
    assert all(item["size"] == 1050000 and item["used"] == 13344 for item in updates)


def test_verified_options_are_for_display_only_on_temporary_failure(world: _World):
    import json
    from dataclasses import replace
    from types import SimpleNamespace

    from alysis_code.acp import owl_routes
    from tests.test_acp_agent import _owl_prompt

    original = _FakeSession.__init__

    def create(session, *args, **kwargs):
        original(session, *args, **kwargs)
        session.client = SimpleNamespace(reasoning_effort="default", enable_thinking=None)

    world.monkeypatch.setattr(_FakeSession, "__init__", create)
    plan = replace(
        _PLAN, models=tuple(replace(item, efforts=("low", "high")) for item in _PLAN.models)
    )
    world.connected["alysis"] = plan
    calls = []

    def turn(session, message, token):
        calls.append((session.cfg.model, session.client.reasoning_effort))
        session.surface.emit_message_end("OK")
        return 0

    host = world.host(turn)
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": TAKES})
    args = {
        "cwd": os.fspath(host.workspace),
        "_meta": {
            "alysis": {
                "owlId": "juniper",
                "owlTurnEvents": True,
                "memory": False,
                "managedBrowser": False,
                "owlProfile": {
                    "name": "Juniper",
                    "owlId": "juniper",
                    "personalityVersion": 1,
                    "personality": "Be concise.",
                },
            }
        },
    }
    sid = host.call("session/new", args)["sessionId"]
    assert "result" in _pick(host, sid, "seeing")
    world.monkeypatch.setattr(host.agent._source_catalog, "_keep_seconds", 0)
    world.connected["alysis"] = replace(plan, models=(), discovery_incomplete=True)
    incomplete = host.call("session/new", args)
    assert _model_option(incomplete)["_meta"]["alysis"]["modelDiscoveryIncomplete"]
    assert "seeing" in json.dumps(_model_option(incomplete))
    choice = host.agent._session(sid).choice
    with pytest.raises(ValueError):
        owl_routes.resolve(choice, "seeing", "high", host.agent._source_catalog.sources())
    assert _refused(_pick(host, sid, "seeing"))[0] == "modelDiscoveryIncomplete"
    request_id = host.request("session/prompt", _owl_prompt(sid, "checking", "Question"))
    blocked = host.out.wait_for(lambda item: item.get("id") == request_id and "method" not in item)
    assert _refused(blocked)[0] == "modelDiscoveryIncomplete"
    assert "providerOutage" in json.dumps(host.updates(sid))
    assert not calls
    # The account ended the sign-in: the owl asks for a new one, and offers it on its message.
    world.connected["alysis"] = replace(plan, models=(), sign_in_refused=True)
    assert _refused(_pick(host, sid, "seeing")) == ("notConnected", None)
    ended = _owl_prompt(sid, "ended", "Question")
    host.out.wait_for(
        lambda item, asked=host.request("session/prompt", ended): item.get("id") == asked
    )
    asked = [update.get("event", {}) for update in host.updates(sid)]
    assert [event["cause"] for event in asked if event.get("type") == "turn.failed"][-1] == (
        "providerSignedOut"
    )
    assert [event["app"] for event in asked if event.get("type") == "connect.requested"]
    assert not calls
    world.connected["alysis"] = plan
    prompt = _owl_prompt(sid, "first", "Question")
    prompt["_meta"]["alysis"]["reasoningEffort"] = "high"
    host.call("session/prompt", prompt)
    assert calls == [("seeing", "high")]
    world.connected["alysis"] = replace(plan, models=plan.models[:1])
    assert _refused(_pick(host, sid, "seeing"))[0] == "modelNotOffered"
    assert calls == [("seeing", "high")]


def test_same_profile_after_account_change_requires_rebinding(world: _World):
    import json
    from dataclasses import replace

    from alysis_code import ai_sources

    host = world.host()
    catalog = host.agent._source_catalog
    scope = ["first-private-id"]

    def identity():
        return frozenset(world.connected), scope[0]

    world.monkeypatch.setattr(catalog, "_identity", identity)
    world.connected["alysis"] = replace(_PLAN, account_scope=scope[0])
    opened = _open(host)
    assert scope[0] not in json.dumps(opened)
    sid = opened["sessionId"]
    first = host.agent._session(sid).choice
    scope[0] = "second-private-id"
    world.connected["alysis"] = replace(_PLAN, account_scope=scope[0])
    assert _refused(_prompt(host, sid))[0] == "notConnected"
    with pytest.raises(ai_sources.SourceNotConnected):
        catalog.require(first.source)
    requests = []
    original = host.agent._call

    def capture(method, params):
        if method == "session.setModel":
            requests.append(params)
        return original(method, params)

    world.monkeypatch.setattr(host.agent, "_call", capture)
    result = _pick(host, sid, "auto")
    assert "result" in result and scope[0] not in json.dumps(result)
    assert requests[0]["reload_profile"] is True
    assert host.agent._session(sid).choice.source.account_scope == scope[0]


def _list_models(host: _Host, capabilities: dict[str, Any] = TAKES) -> dict[str, Any]:
    host.call("initialize", {"protocolVersion": 1, "clientCapabilities": capabilities})
    request_id = host.request("_alysis/models/list", {})
    return host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)


def _new_session_reply(host: _Host) -> dict[str, Any]:
    request_id = host.request("session/new", {"cwd": os.fspath(host.workspace), "mcpServers": []})
    return host.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)


@pytest.mark.parametrize("missing", ["", "alysis", "chatgpt", "mine", "all"])
@pytest.mark.parametrize("plan", ["whole", "pending", "rateLimited"])
def test_the_model_list_is_the_one_a_new_session_has(
    world: _World, missing: str, plan: str
) -> None:
    from dataclasses import replace

    if plan != "whole":
        world.connected["alysis"] = replace(
            _PLAN,
            models=(),
            discovery_incomplete=True,
            discovery_pending=plan == "pending",
            discovery_limit="rateLimited" if plan == "rateLimited" else "",
        )
    if missing == "all":
        world.connected.clear()
    else:
        world.connected.pop(missing, None)
    host = world.host()
    listed = _list_models(host)
    # Nothing of a session was opened for it.
    assert not host.sessions and host.agent._live_bridge is None
    created = _new_session_reply(host)
    if "error" in created:
        assert listed["error"] == created["error"]
        assert missing == "all"
    else:
        assert listed["result"] == {"configOptions": [_model_option(created["result"])]}


def test_the_model_list_can_be_read_while_a_sign_in_is_needed(world: _World) -> None:
    """As with session/new: reading what is connected is allowed, running on it isn't."""
    del world.connected["alysis"]
    needs = {"_meta": {"alysis": {"aiSources": True, "aiSourcesNeedSignIn": True}}}
    [option] = _list_models(world.host(), needs)["result"]["configOptions"]
    assert [group["group"] for group in option["options"]] == ["chatgpt", "mine"]


def test_only_a_host_that_picks_sources_gets_the_model_list(world: _World) -> None:
    host = world.host()
    assert _list_models(host, {})["error"]["code"] == -32600


def _in_a_new_process(tmp_path: Path, *methods: str) -> tuple[dict[int, Any], str]:
    """The answers to `methods` after initialize, and which modules of a session were loaded."""
    import json
    import subprocess
    import sys

    program = (
        "import sys, atexit; sys.argv = ['alysis', 'acp']\n"
        "heavy = ('alysis_code.ide.stdio_bridge', 'alysis_code.agent.session', "
        "'alysis_code.mcp.client', 'alysis_code.session_reopen')\n"
        "atexit.register(lambda: print('LOADED', [n for n in heavy if n in sys.modules], "
        "file=sys.stderr))\n"
        "import runpy; runpy.run_module('alysis_code', run_name='__main__')\n"
    )
    messages = [
        {"id": 1, "method": "initialize", "params": {"clientCapabilities": TAKES}},
        *({"id": n, "method": method, "params": {}} for n, method in enumerate(methods, 2)),
    ]
    environment = {
        **os.environ,
        "ALYSIS_CONFIG_DIR": str(tmp_path / "config"),
        "ALYSIS_DATA_DIR": str(tmp_path / "data"),
        "PYTHONPATH": str(Path(stdio_bridge.__file__).parents[2]),
    }
    done = subprocess.run(
        [sys.executable, "-c", program],
        input="".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages),
        capture_output=True,
        encoding="utf-8",
        env=environment,
        cwd=tmp_path,
        timeout=100,
    )
    return {m["id"]: m for m in map(json.loads, done.stdout.splitlines())}, done.stderr


def test_the_model_list_loads_nothing_a_session_needs(tmp_path: Path) -> None:
    """In a new process, as a host reads it at its start."""
    answers, loaded = _in_a_new_process(tmp_path, "_alysis/models/list")
    assert answers[1]["result"]["agentCapabilities"]["_meta"]["alysis"]["modelList"] == 1
    # Nothing is connected in the empty settings, which is an answer too.
    assert answers[2]["error"]["data"]["alysis"]["aiSource"]["reason"] == "notConnected"
    assert "LOADED []" in loaded


def test_getting_ready_loads_what_a_session_needs_and_saves_no_chat(tmp_path: Path) -> None:
    answers, loaded = _in_a_new_process(tmp_path, "_alysis/ready")
    assert answers[2]["result"] == {}
    assert (
        "LOADED ['alysis_code.ide.stdio_bridge', 'alysis_code.agent.session', "
        "'alysis_code.mcp.client', 'alysis_code.session_reopen']" in loaded
    )
    assert not list((tmp_path / "data").rglob("*.jsonl"))
