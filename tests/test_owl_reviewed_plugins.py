"""An Owl uses a review supplied by its verified App binding, never a tool name."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from alysis_code.acp.errors import AcpError
from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers
from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.mcp.manager import mcp_tool_owl_operation
from tests.test_mcp_tool_effects import _binding, _Client, _Surface, _tools

REVISION = "d" * 64
MARKER = {"v": 1, "pluginId": "alysis.teams"}
ENTRY = {
    "name": "alysis-teams",
    "type": "http",
    "url": "http://127.0.0.1:9876/plugins/alysis-teams/mcp",
    "headers": [{"name": "authorization", "value": "Bearer " + "c" * 64}],
    "_meta": {"alysis": {"owlPlugin": MARKER}},
}
DELIVERY = {
    "channel": "message",
    "kind": "message",
    "targetFields": ["chatId"],
    "bodyField": "body",
    "reviewable": True,
}


def _server(**fields):
    return resolve_acp_mcp_servers([{**ENTRY, **fields}], http=True)[0]


def _raw(**fields):
    return {
        "_meta": {
            "alysis": {"effect": "asks", "owlOperation": {"v": 1, "revision": REVISION, **fields}}
        }
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "alysis-slack"},
        {"type": "stdio", "command": "example"},
        {"url": "https://example.com/plugins/alysis-teams/mcp"},
        {"url": ENTRY["url"] + "?another"},
        {"url": ENTRY["url"].replace("alysis-teams", "alysis-slack")},
        {"headers": []},
        {"headers": ENTRY["headers"] * 2},
        {"_meta": {"alysis": {"owlPlugin": {**MARKER, "v": True}}}},
        {"_meta": {"alysis": {"owlPlugin": {**MARKER, "pluginId": "custom.teams"}}}},
    ],
)
def test_app_review_must_be_bound_to_the_actual_host_mount(fields):
    with pytest.raises(AcpError):
        _server(**fields)


def test_an_mcp_response_cannot_vouch_for_itself():
    raw = _raw(delivery=DELIVERY)
    server = _server(_meta={})
    assert server.schemas_up_front
    assert mcp_tool_owl_operation(server, raw) is None
    assert mcp_tool_owl_operation(_server(), _raw(revision="")) is None
    assert mcp_tool_owl_operation(_server(), _raw(delivery=DELIVERY)).delivery is not None


@pytest.mark.parametrize("name", ["发送", "get_preview", "λ", "x"])
def test_bound_delivery_uses_reviewed_fields_and_revision(tmp_path, name):
    op = mcp_tool_owl_operation(_server(), _raw(delivery=DELIVERY))
    client = _Client()
    binding = replace(
        _binding(client, effect="asks"),
        tool_name=name,
        owl_operation=op,
    )
    seen = []
    surface = _Surface(allow=False)
    surface.standing_approval = lambda _request: None
    surface.owl_decision_policy = True

    def wait(tool, app, args, *, delivery, separate_approval):
        assert tool == name and delivery == op.delivery and not separate_approval
        return "d1", {**args, "body": "edited"}

    surface.owl_drafts = SimpleNamespace(
        wait=wait, begin_dispatch=lambda key: key == "d1", report=lambda *args: seen.append(args)
    )
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    tools[binding.tool_alias].run({"chatId": "x", "body": "original"})
    assert seen == [("d1", "sent")]
    assert client.calls == [
        {
            "tool": name,
            "arguments": {"chatId": "x", "body": "edited"},
            "meta": {"alysis": {"approval": "person", "owlOperationRevision": REVISION}},
        }
    ]


@pytest.mark.parametrize("stopped", [False, True])
def test_review_does_not_override_a_denial_or_stop(tmp_path, stopped):
    op = mcp_tool_owl_operation(_server(), _raw(delivery=DELIVERY))
    client = _Client()
    binding = replace(_binding(client, effect="asks"), owl_operation=op)
    surface = _Surface()
    surface.owl_decision_policy = True
    surface.standing_approval = lambda _req: None if stopped else SimpleNamespace(outcome="deny")
    surface.owl_drafts = SimpleNamespace(
        wait=lambda *_a, **_kw: ("d1", {}) if stopped else pytest.fail("standing denial"),
        begin_dispatch=lambda key: False,
    )
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    with pytest.raises(AgentRuntimeError):
        tools[binding.tool_alias].run({"chatId": "x", "body": "unused"})
    assert not client.calls


@pytest.mark.parametrize("name", ["lookup", "检查", "remove", "send_message"])
def test_verified_operation_cannot_avoid_its_review_by_renaming(tmp_path, name):
    op = mcp_tool_owl_operation(_server(), _raw(risk="security"))
    client = _Client()
    binding = replace(_binding(client, effect="own_change"), tool_name=name, owl_operation=op)
    surface = _Surface(allow=False)
    surface.owl_decision_policy = True
    surface.owl_drafts = SimpleNamespace(wait=lambda *_a, **_kw: pytest.fail("not a delivery"))
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    with pytest.raises(AgentRuntimeError):
        tools[binding.tool_alias].run({"chatId": "x"})
    assert surface.requests[0].metadata["connector_risk"] == "security"
    assert not client.calls
