"""``alysis acp`` for a host that picks each session's AI source: the plan, an account or a key."""

from __future__ import annotations

import os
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
    assert _refused(_pick(host, session_id, value)) == ("notConnected", value.split("::")[0])
    assert _runs_on(host.sessions[0]) == ("alysis", "small")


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
