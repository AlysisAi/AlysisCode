"""Owls on this computer can think with a personal sign-in (the ChatGPT plan), never in the Cloud.

A sign-in is not an API key: it authorizes each request through its provider_auth adapter, the
same one Work and Code use, and it stays on the person's computer. These tests use the real
adapter with its account status stubbed, so no request leaves the machine.
"""

from __future__ import annotations

import pytest

from alysis_code.config import AppConfig, save_config
from alysis_code.provider_auth import ProviderAccountStatus, create_provider_auth

PLAN = "openai-codex"
KEY_ENDPOINT = "https://api.z.ai/api/coding/paas/v4"


def _adapter():
    return create_provider_auth(PLAN)


@pytest.fixture
def signed_in(monkeypatch):
    """The plan's account reports a connected sign-in (no network, no stored token)."""
    state = {"connected": True}
    monkeypatch.setattr(
        type(_adapter()),
        "account_status",
        lambda self: ProviderAccountStatus(connected=state["connected"]),
    )
    return state


def _config(tmp_path, monkeypatch, *, active="chatgpt-plan", **plan_overrides):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_LOCAL_TEST_KEY", "placeholder")
    plan = {
        "protocol": "openai_responses",
        "base_url": _adapter().base_url,
        "auth_provider": PLAN,
        "default_model": "gpt-6-luna",
        "reasoning_effort": "medium",
    }
    plan.update(plan_overrides)
    cfg = AppConfig(model="glm-5.3", base_url=KEY_ENDPOINT)
    cfg.extra_fields["profiles"] = {
        "chatgpt-plan": plan,
        # A second, key-based model connection: owls keep it beside the plan.
        "zai": {
            "protocol": "openai_compat",
            "base_url": KEY_ENDPOINT,
            "default_model": "glm-5.3",
            "api_key_env": "ALYSIS_LOCAL_TEST_KEY",
        },
    }
    cfg.extra_fields["active_profile"] = active
    save_config(cfg)


def _bootstrap(tmp_path, profile="chatgpt-plan"):
    return {"directory": str(tmp_path / "data"), "token": "t" * 40, "profile": profile}


def test_a_signed_in_plan_is_offered_to_owls_on_this_computer(tmp_path, monkeypatch, signed_in):
    from alysis_code.bots.local_service import profiles, saved_connections, settings_from_bootstrap

    _config(tmp_path, monkeypatch)
    available = {item["name"]: item["available"] for item in profiles()["profiles"]}
    assert available == {"chatgpt-plan": True, "zai": True}

    settings = settings_from_bootstrap(_bootstrap(tmp_path))
    assert (settings.service_mode, settings.auth_provider) == ("local", PLAN)
    assert (settings.protocol, settings.model) == ("openai_responses", "gpt-6-luna")
    assert settings.api_key == ""

    # Both connections stay pickable, each with its own way in: the sign-in or the key.
    listed = {item.id: item.settings for item in saved_connections(settings)()}
    assert listed["chatgpt-plan"].auth_provider == PLAN
    assert listed["zai"].auth_provider is None
    assert listed["zai"].api_key == "placeholder"


@pytest.mark.parametrize(
    "change",
    [
        {"connected": False},  # signed out
        {"reasoning_effort": None},  # model chosen, effort not
        {"default_model": None},  # nothing chosen yet
        {"protocol": "openai_compat"},  # not the adapter's protocol
    ],
)
def test_a_plan_that_is_not_ready_is_not_offered(tmp_path, monkeypatch, signed_in, change):
    from alysis_code.bots.local_service import (
        profiles,
        settings_from_bootstrap,
        start_failure_code,
    )

    signed_in["connected"] = change.pop("connected", True)
    _config(tmp_path, monkeypatch, **change)
    available = {item["name"]: item["available"] for item in profiles()["profiles"]}
    assert available == {"chatgpt-plan": False, "zai": True}
    with pytest.raises(ValueError) as refused:
        settings_from_bootstrap(_bootstrap(tmp_path))
    assert start_failure_code(refused.value) == "settings"
    # The key-based connection still starts owls on this computer.
    assert settings_from_bootstrap(_bootstrap(tmp_path, "zai")).auth_provider is None


def test_the_cloud_never_takes_a_personal_sign_in(tmp_path):
    from alysis_code.bots.app import Settings

    plan = dict(
        api_key="",
        base_url=_adapter().base_url,
        model="gpt-6-luna",
        protocol="openai_responses",
        auth_provider=PLAN,
    )
    with pytest.raises(ValueError, match="only owls on that computer"):
        Settings(tmp_path / "bots.db", "t" * 40, service_mode="cloud", **plan)
    # A sign-in speaks its adapter's protocol; on any other it is refused, not guessed.
    with pytest.raises(ValueError):
        Settings(
            tmp_path / "bots.db",
            "t" * 40,
            service_mode="local",
            **(plan | {"protocol": "openai_compat"}),
        )
    # Without a sign-in an API key is still required.
    with pytest.raises(ValueError, match="model API key"):
        Settings(
            tmp_path / "bots.db", "t" * 40, service_mode="local", **(plan | {"auth_provider": None})
        )


def test_an_owl_on_the_plan_thinks_through_the_sign_in(tmp_path, monkeypatch, signed_in):
    from fastapi.testclient import TestClient

    from alysis_code.bots.app import create_app
    from alysis_code.bots.browser_images import declared_image_support
    from alysis_code.bots.local_service import saved_connections, settings_from_bootstrap
    from alysis_code.llm.openai_compat import OpenAICompatClient
    from alysis_code.llm.openai_responses import OpenAIResponsesClient

    _config(tmp_path, monkeypatch)
    settings = settings_from_bootstrap(_bootstrap(tmp_path))
    app = create_app(settings, model_connections=saved_connections(settings))
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + settings.token
        assert client.get("/v1/status").json()["mode"] == "local"
        listed = {item["id"]: item for item in client.get("/v1/models").json()["models"]}
        assert listed["chatgpt-plan"]["default"] is True
        # Images follow the model's declared capability at its endpoint; the sign-in adds nothing.
        declared = declared_image_support("gpt-6-luna", _adapter().base_url)
        assert listed["chatgpt-plan"]["image_input"] is declared
        for name in ("Μελέτη", "勉強", "Study"):
            assert client.post("/v1/bots", json={"name": name}).status_code == 201
        picked = client.post("/v1/bots", json={"name": "Ειδήσεις", "model": "zai"})
        assert picked.json()["model"] == "zai"

        thinker = app.state.runtime.client_factory("task-1")
        assert isinstance(thinker, OpenAIResponsesClient)
        assert thinker.provider_auth is _adapter()
        assert thinker.api_key == ""
        assert thinker._alysis_browser_image_input is declared

    # The second model is reached with its key, without the sign-in.
    key_settings = settings_from_bootstrap(_bootstrap(tmp_path, "zai"))
    keyed = create_app(key_settings).state.runtime.client_factory("task-2")
    assert isinstance(keyed, OpenAICompatClient)
    assert getattr(keyed, "provider_auth", None) is None


@pytest.mark.parametrize("native_approval", [True, False])
@pytest.mark.parametrize("browser", [True, False])
@pytest.mark.parametrize("offline_computer", [True, False])
def test_every_owl_tool_reaches_the_plan_intact(offline_computer, browser, native_approval):
    # The sign-in adapter rewrites each Responses request; a tool it dropped or bent would
    # silently take that ability away from every owl on the plan.
    from alysis_code.bots.runtime import TOOL_DEFINITIONS, tool_schema
    from alysis_code.llm.openai_responses import _responses_tool_from_chat_tool

    tools = [
        _responses_tool_from_chat_tool(
            tool_schema(
                name,
                offline_computer=offline_computer,
                browser=browser,
                native_approval=native_approval,
            )
        )
        for name in TOOL_DEFINITIONS
    ]
    tools = [tool for tool in tools if tool is not None]
    payload = {
        "model": "gpt-6-luna",
        "input": [
            {"type": "message", "role": "system", "content": "Owl instructions"},
            {"type": "message", "role": "user", "content": "Φτιάξε μου μια περίληψη"},
        ],
        "tools": tools,
    }
    adapted = _adapter().adapt_responses_payload(payload)
    # The adapter groups the owl's functions under one namespace; look inside it.
    sent = {
        inner["name"]: inner
        for tool in adapted["tools"]
        for inner in (tool.get("tools", []) if tool.get("type") == "namespace" else [tool])
    }
    assert set(sent) == {tool["name"] for tool in tools}
    for name, tool in sent.items():
        assert tool["parameters"].get("type") == "object", name
