"""A chat the desktop app opens sends every tool of its own with every request, and where the
built-ins do wait behind search (a route that prefers it, a small window) its main abilities
still go up front: pictures, the web, the browser.

Hidden behind search, nothing tells a model that it can make a picture, search the web or open
a website: asked to, a model that doesn't search draws with code or says it can't, and the
account's image models are never used. Real bridge, session, tools and account declaration;
only the model and the image service are stand-ins.
"""

from __future__ import annotations

import io
import json
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from alysis_code import alysis_cloud, token_budget
from alysis_code.agent.tool_discovery import (
    SEARCH_RESULT_MAX_TOOLS,
    install_session_tool_discovery,
    install_tool_discovery,
    model_visible,
)
from alysis_code.config import AppConfig, save_config, save_persisted_profile_key
from alysis_code.context.tool_schema_budgeter import tool_schema_token_total
from alysis_code.ide import stdio_bridge
from alysis_code.llm.types import LLMResponse
from alysis_code.profiles import ProfileSpec, add_profile, set_active_profile
from tests.test_owl_pictures import service as service
from tests.test_prompt_request_budget import _Vocabulary
from tests.test_tool_discovery import names, tool

# What the main abilities are here: a desktop chat's own picture, web and browser tools.
_MAIN = {
    "image_generate",
    "web_search",
    "web_fetch",
    "asset_view",
    "browser_start",
    "browser_navigate",
    "browser_snapshot",
    "browser_click",
    "browser_type",
}


# What the desktop app's browser beside the chat answers (electron/runtime/embeddedBrowserHost.ts).
_APP_BROWSER = (
    "browser.list",
    "browser.open",
    "browser.read",
    "browser.navigate",
    "browser.back",
    "browser.forward",
    "browser.reload",
    "browser.close",
    "browser.snapshot",
    "browser.screenshot",
    "browser.click",
    "browser.type",
    "browser.select",
    "browser.scroll",
    "browser.key",
)
# Its tools that go up front with the main abilities: open and read a page, look, click, type.
_APP_BROWSER_MAIN = {
    "embedded_browser_open",
    "embedded_browser_read",
    "embedded_browser_snapshot",
    "embedded_browser_click",
    "embedded_browser_type",
}


class _Capture:
    model = "m"
    temperature = 0.2

    def __init__(self) -> None:
        self.offered: list[set[str]] = []

    def chat(self, *, messages, tools=None, **_kwargs):
        self.offered.append({schema["function"]["name"] for schema in tools or []})
        return LLMResponse(content="Έτοιμο.", tool_calls=[], raw={})


@pytest.fixture
def desktop(tmp_path, monkeypatch, service):
    """Open a chat as the desktop app does, on the account's connection."""
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")
    monkeypatch.delenv("ALYSIS_API_KEY", raising=False)
    save_persisted_profile_key(alysis_cloud.PROFILE_KEY, "slk_fixture")
    root = tmp_path / "project"
    root.mkdir()

    def open_chat(model: str, product: str, *, window: int | None = None):
        cfg = AppConfig(model=model, stream=False)
        if window is not None:
            cfg.extra_fields = {
                "model_metadata_overrides": {"models": {model: {"context_window_tokens": window}}}
            }
        add_profile(
            cfg,
            ProfileSpec(
                alysis_cloud.PROFILE_KEY,
                base_url=alysis_cloud.gateway_base_url(),
                default_model=model,
            ),
        )
        set_active_profile(cfg, alysis_cloud.PROFILE_KEY)
        save_config(cfg)
        bridge = stdio_bridge.StdioBridge(stdout=io.StringIO())
        request = stdio_bridge.ProtocolRequest(
            id="1",
            protocol_version="1",
            method="session.create",
            params={
                "workspace": str(root),
                "mode": "auto",
                "workspace_trusted": True,
                "product": product,
                # As the app asks: questions to the person, the next steps, its connected apps,
                # and the browser beside the chat.
                "user_questions": True,
                "next_steps": True,
                "hub_apps": True,
                "host_capabilities": {"protocol_version": "1", "actions": list(_APP_BROWSER)},
            },
        )
        opened = bridge._dispatch(request)[0]
        return bridge._require_session(opened["session_id"], request_id="1").agent_session

    return open_chat


@pytest.fixture(params=[True, False], ids=["exact count", "estimate"])
def vocabulary(request, monkeypatch):
    """Where the token vocabulary isn't downloaded (a first start, no network) the count is a high
    estimate, about twice the exact one."""
    encoder = _Vocabulary() if request.param else None
    monkeypatch.setattr(token_budget, "_token_encoder", lambda: encoder)
    return request.param


@pytest.mark.parametrize("product", ["work", "code"])
def test_a_desktop_chat_sends_every_tool_of_its_own(desktop, product, vocabulary):
    # A 128,000-token window, the smallest one a model the app offers declares.
    session = desktop("route-7", product, window=128_000)
    capture = _Capture()
    session.client = capture
    with closing(session):
        assert session.run_turn("Φτιάξε μου μια εικόνα με έναν φάρο στο ηλιοβασίλεμα") == 0
        own = {
            name for name, each in session.tools.items() if each.metadata.get("tool_type") != "mcp"
        }
        hidden = {name for name in own if not model_visible(session.tools[name])}
    assert hidden == set() and "tool_search" not in capture.offered[0]
    assert own <= capture.offered[0] and _MAIN | _APP_BROWSER_MAIN <= capture.offered[0]


@pytest.mark.parametrize("product", ["work", "code"])
@pytest.mark.parametrize(
    ("model", "window"),
    [("nemotron-3.5-super-vl", None), ("route-7", 24_000)],
    ids=["route prefers search", "small window"],
)
def test_where_built_ins_wait_behind_search_the_main_abilities_go_up_front(
    desktop, model, window, product, vocabulary
):
    session = desktop(model, product, window=window)
    capture = _Capture()
    session.client = capture
    with closing(session):
        assert (
            session.run_turn("Βρες στο διαδίκτυο τον καιρό στην Αθήνα και φτιάξε μια εικόνα") == 0
        )
        deferred = [name for name, each in session.tools.items() if not model_visible(each)]
    # The case this is about: built-ins wait behind search here.
    assert "tool_search" in capture.offered[0] and len(deferred) > 10
    # The browser beside the chat too, which asks no approval: hidden, a model opened websites
    # in the browser that does.
    assert _MAIN | _APP_BROWSER_MAIN <= capture.offered[0]


def test_an_account_without_pictures_offers_no_picture_tool(desktop, service):
    service.available = False
    session = desktop("route-7", "work")
    capture = _Capture()
    session.client = capture
    with closing(session):
        assert session.run_turn("Make me a picture of a lighthouse") == 0
    assert "image_generate" not in session.tools
    assert "image_generate" not in capture.offered[0]


def test_the_main_abilities_stay_up_front_when_the_built_ins_wait_behind_search():
    tools = {
        "fs_read": tool("fs_read", tool_type="builtin"),
        "image_generate": tool("image_generate", "Make a picture. " * 40, tool_type="builtin"),
        "web_search": tool("web_search", "Αναζήτηση στο διαδίκτυο. " * 40, tool_type="builtin"),
        "browser_navigate": tool("browser_navigate", "Open a page. " * 40, tool_type="builtin"),
        "repo_map": tool("repo_map", "Map the repository. " * 40, tool_type="builtin"),
        # A connected app's tool of the same name is not the session's own ability.
        "mcp__site__web_fetch": tool("mcp__site__web_fetch", "Fetch. " * 40),
    }
    for policy in ({"eager_schema_budget_tokens": 10}, {"defer_builtin_schemas": True}):
        each = {name: replace(t, metadata=dict(t.metadata)) for name, t in tools.items()}
        install_tool_discovery(each, **policy)
        visible = {name for name, t in each.items() if model_visible(t)}
        assert visible == {
            "fs_read",
            "image_generate",
            "web_search",
            "browser_navigate",
            "tool_search",
        }, policy
        json.dumps(each["tool_search"].as_openai_tool())


def test_built_ins_within_the_budget_all_go_with_every_request():
    tools = {
        "fs_read": tool("fs_read", tool_type="builtin"),
        "repo_map": tool("repo_map", "Map the repository. " * 40, tool_type="builtin"),
    }
    install_tool_discovery(tools, eager_schema_budget_tokens=10_000)
    assert "tool_search" not in tools
    assert all(model_visible(t) for t in tools.values())


class _Registry:
    """A model with a large window whose route declares a tool limit, so found tools are paged."""

    def get(self, model, *, include_provider_auth=False):
        return SimpleNamespace(
            context_window_tokens=1_000_000,
            max_tool_count=128,
            field_sources={"max_tool_count": "official_provider_model_catalog:fixture"},
        )


def test_tools_found_by_search_keep_the_sessions_own_budget_under_a_large_window():
    # The window's share lets the session's own tools all go up front; a connected app's tools
    # found by search still stay loaded only within the budget the session set, not that share.
    budget = 1_500
    tools = {
        "fs_read": tool("fs_read", tool_type="builtin"),
        **{
            f"mcp__app__step_{i:02d}": tool(f"mcp__app__step_{i:02d}", "Αναφορά. " * 60)
            for i in range(30)
        },
    }
    install_session_tool_discovery(
        tools,
        client=SimpleNamespace(),
        cfg=SimpleNamespace(model="route-7"),
        model_registry=_Registry(),
        eager_schema_budget_tokens=budget,
    )
    assert model_visible(tools["fs_read"])
    for i in range(30):
        tools["tool_search"].run({"names": [f"mcp__app__step_{i:02d}"]})
        found = [
            each.as_openai_tool()
            for name, each in tools.items()
            if name.startswith("mcp__") and name in names(tools)
        ]
        assert tool_schema_token_total(found) <= budget
    assert 1 < len(found) < SEARCH_RESULT_MAX_TOOLS
