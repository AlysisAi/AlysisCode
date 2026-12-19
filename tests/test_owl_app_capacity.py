"""Refresh a requested app within the same bounded, account-pinned toolset."""

from types import SimpleNamespace

import pytest

from alysis_code import hub_apps
from alysis_code.acp.agent import _refresh_owl_apps
from alysis_code.acp.owl_connections import OwlConnections
from alysis_code.cli_impl.commands import welcome
from alysis_code.mcp.plugin_hub import MAX_HUB_APPS
from tests.test_plugin_hub import _FakeClient, _listing


@pytest.fixture
def full_session(monkeypatch):
    names = [f"a{i:02}" for i in range(MAX_HUB_APPS)] + ["zebra", "zulu"]
    rows = [{"app": app, "id": f"ca_{app}", "status": "active", "selected": True} for app in names]
    client = _FakeClient(rows, {app: _listing(app, tested=True) for app in names})
    client.catalog = lambda query: {"apps": [client._listings[query.lower()]]}
    monkeypatch.setattr(hub_apps.HubAppsClient, "from_saved_account", lambda **kw: client)
    monkeypatch.setattr(hub_apps, "_tools_cache", {})
    catalogs, _ = hub_apps.load_hub_catalogs()
    assert [app["catalog_id"] for app in catalogs] == names[:MAX_HUB_APPS]
    other = {"plugin_id": "local"}
    session = SimpleNamespace(host_tool_inputs={"connector_mcp": [other, *catalogs]}, mode="review")

    def rebuild(*, session, mode):
        fixed, *loaded = session.host_tool_inputs["connector_mcp"]
        assert fixed is other and mode == session.mode
        assert len(loaded) <= MAX_HUB_APPS
        session.tools = {c["catalog_id"]: c["connection_id"] for c in loaded}

    monkeypatch.setattr(welcome, "_rebuild_session_tools_for_mode", rebuild)
    client.tool_reads.clear()
    return session, client


def test_requested_app_beyond_the_limit_uses_one_slot_after_an_explicit_refresh(full_session):
    session, client = full_session
    reads = []
    cards = OwlConnections()
    cards.begin(lambda _: pytest.fail("No sign-in expected"), on_lookup=reads.append)
    cards.refresh = lambda app, account: _refresh_owl_apps(session, frozenset(), app, account)
    request = {"app": "Zebra", "benefit": "Check access."}
    assert cards.check({**request, "check_only": True}) == {"status": "connected"}
    assert not client.tool_reads and not hasattr(session, "owl_apps_generation")
    assert cards.check(request)["status"] == "connected"
    assert reads == [True, True]
    assert len(session.tools) == MAX_HUB_APPS
    assert session.tools["zebra"] == "ca_zebra"
    assert client.tool_reads == ["zebra"]
    assert _refresh_owl_apps(session, frozenset(), "zulu", "ca_zulu")
    assert session.tools["zebra"] == "ca_zebra" and session.tools["zulu"] == "ca_zulu"
    assert _refresh_owl_apps(session, frozenset(), "zebra", "ca_zebra")
    # An explicit reload rechecks the requested app, while leaving its neighbors cached.
    assert client.tool_reads == ["zebra", "zulu", "zebra"]
    assert all(account == "ca_" + app for app, account in session.tools.items())
    assert session.owl_apps_generation == 3 and not client.calls


@pytest.mark.parametrize(
    "reason", ["missing", "other", "unselected", "excluded", "unavailable", "ambiguous"]
)
def test_unusable_requested_account_cannot_displace_a_valid_binding(full_session, reason):
    session, client = full_session
    row = next(item for item in client._connections if item["app"] == "zebra")
    if reason == "missing":
        client._connections.remove(row)
    elif reason == "other":
        row["id"] = "ca_other"
    elif reason == "unselected":
        row["selected"] = False
    elif reason == "unavailable":
        client._listings["zebra"] = hub_apps.HubAppsError("offline")
    elif reason == "ambiguous":
        client._connections.append({**row, "id": "ca_other"})
    excluded = frozenset({"zebra"}) if reason == "excluded" else frozenset()
    assert not _refresh_owl_apps(session, excluded, "zebra", "ca_zebra")
    assert session.tools == {f"a{i:02}": f"ca_a{i:02}" for i in range(MAX_HUB_APPS)}
    assert client.tool_reads == (["zebra"] if reason == "unavailable" else [])


def test_refresh_drops_switched_and_disabled_apps_and_never_adopts_an_unrequested_app(full_session):
    session, client = full_session
    client._connections[0]["id"] = "ca_other"
    assert _refresh_owl_apps(session, frozenset({"a01"}), "zebra", "ca_zebra")
    assert session.tools["zebra"] == "ca_zebra"
    assert not {"a00", "a01", "zulu"}.intersection(session.tools)
    assert client.tool_reads == ["zebra"]


def test_refresh_cannot_reuse_tools_across_scopes_or_after_a_grant_change(full_session):
    session, client = full_session
    app = "a00"
    client.owl_id = "juniper"
    row = client._connections[0]
    row["grant_revision"] = 2
    client._listings[app]["grant_revision"] = 2
    assert _refresh_owl_apps(session, frozenset(), app, "ca_a00")
    assert session.tools == {app: "ca_a00"}
    assert client.tool_reads == [app]  # The unscoped cache could not supply this binding.
    row["grant_revision"] = 3
    assert not _refresh_owl_apps(session, frozenset(), app, "ca_a00")
    assert not session.tools and client.tool_reads == [app, app]
    client._listings[app]["grant_revision"] = 3
    assert _refresh_owl_apps(session, frozenset(), app, "ca_a00")
    assert session.tools == {app: "ca_a00"} and client.tool_reads == [app, app, app]
    row["selected"] = False
    assert not _refresh_owl_apps(session, frozenset(), app, "ca_a00")
    assert not session.tools and client.tool_reads == [app, app, app]
