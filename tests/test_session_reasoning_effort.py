"""The effort a host chooses for one session, over the one its engine was launched with."""

from types import SimpleNamespace

import pytest

from alysis_code.config import (
    AppConfig,
    clone_cfg,
    resolve_llm_enable_thinking,
    resolve_llm_reasoning_effort,
)
from alysis_code.ide import stdio_bridge
from alysis_code.ide.health import capabilities_payload
from alysis_code.ide.protocol import ProtocolError, ProtocolRequest
from alysis_code.llm.factory import make_llm_client
from alysis_code.profiles import ProfileSpec
from alysis_code.provider_auth.base import ProviderAuthError

ENV = "ALYSIS_RUN_REASONING_EFFORT"


def saved_config() -> AppConfig:
    profile = ProfileSpec(
        name="fixture",
        protocol="openai_responses",
        base_url="https://api.openai.com/v1",
        default_model="gpt-6-astra",
        reasoning_effort="high",
    )
    cfg = AppConfig(model="gpt-6-astra", llm_reasoning_effort="high")
    cfg.extra_fields = {
        "profiles": {profile.name: profile.to_dict()},
        "active_profile": profile.name,
    }
    return cfg


@pytest.fixture
def opened(monkeypatch, tmp_path):
    """Open a session as a host does; returns the settings it runs with."""
    monkeypatch.setattr(stdio_bridge, "load_config", saved_config)
    sessions: list[AppConfig] = []

    def create_session(*, cfg, **_kwargs):
        sessions.append(cfg)
        return SimpleNamespace(close=lambda: None, cfg=cfg)

    bridge = stdio_bridge.StdioBridge(create_session_fn=create_session)

    def open_session(**extra) -> AppConfig:
        name = f"chat-{len(sessions)}"
        bridge._session_create(
            ProtocolRequest(
                id=name,
                method="session.create",
                params={
                    "session_id": name,
                    "workspace": str(tmp_path),
                    "mode": "review",
                    **extra,
                },
                protocol_version="1",
            )
        )
        return sessions[-1]

    return open_session


@pytest.mark.parametrize("launched_with", [None, "auto", "max"])
@pytest.mark.parametrize(
    ("chosen", "expected"), [("low", "low"), ("medium", "medium"), ("auto", None), (None, "high")]
)
def test_the_sessions_effort_wins_over_the_engines(
    monkeypatch, opened, launched_with, chosen, expected
):
    if launched_with is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, launched_with)
    cfg = opened(reasoning_effort=chosen)
    for settings in (cfg, clone_cfg(cfg)):
        assert resolve_llm_reasoning_effort(settings) == expected
        client = make_llm_client(cfg=settings, api_key="fixture-key", model=settings.model)
        assert client.reasoning_effort == expected
    assert "_run_reasoning_effort" not in cfg.model_dump()


def test_sessions_in_one_engine_keep_their_own_effort(monkeypatch, opened):
    monkeypatch.setenv(ENV, "max")
    first, second = opened(reasoning_effort="low"), opened(reasoning_effort="medium")
    assert resolve_llm_reasoning_effort(first) == "low"
    assert resolve_llm_reasoning_effort(second) == "medium"
    # A host that names none, as every released app does, gets the engine's.
    assert resolve_llm_reasoning_effort(opened()) == "max"
    assert resolve_llm_enable_thinking(second) is True


def test_a_helper_on_another_model_does_not_take_the_sessions_effort(monkeypatch, opened):
    monkeypatch.delenv(ENV, raising=False)
    cfg = opened(reasoning_effort="low")
    helper = make_llm_client(
        cfg=cfg, api_key="fixture-key", model="gpt-6-sol", reasoning_effort="low"
    )
    assert helper.reasoning_effort is None


def test_an_effort_the_model_does_not_offer_is_refused_as_at_launch(monkeypatch, opened):
    monkeypatch.setenv(ENV, "low")
    with pytest.raises(ProviderAuthError, match="not supported"):
        resolve_llm_reasoning_effort(opened(reasoning_effort="not-a-level"))


@pytest.mark.parametrize("bad", [42, "", "   ", ["low"], "x" * 65])
def test_a_value_that_names_no_effort_is_refused(opened, bad):
    with pytest.raises(ProtocolError) as refused:
        opened(reasoning_effort=bad)
    assert refused.value.code == "invalid_params"


def test_the_engine_says_that_it_takes_the_effort_per_session():
    assert capabilities_payload()["features"]["session_reasoning_effort"] == {"version": 1}
