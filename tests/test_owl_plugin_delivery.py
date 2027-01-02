"""Plugin output keeps its origin, limits and outcome across Owl readers."""

import json
from types import SimpleNamespace

import pytest

from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.agent.tool_discovery import install_tool_discovery, model_visible
from alysis_code.agent.turn.exploration import OWL_RESULT_READER
from alysis_code.agent_loop import ToolDef
from alysis_code.bots.repeat_guard import RepeatGuard
from alysis_code.bots.store import NotFound
from alysis_code.config import AppConfig
from alysis_code.hub_apps import ApprovedHubRead, HubCallResult
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.mcp.manager import McpToolBinding
from tests.test_agent_loop_provider_behaviors import _event_payloads, _ScriptedClient, _session
from tests.test_mcp_up_front_budget import _owl_tools
from tests.test_plugin_hub import _catalog, _Surface, _tools
from tests.test_plugin_hub import client as _client

client = _client


@pytest.mark.parametrize("binding", [None, "ca_work", "added-mail", "added-other"])
def test_untested_app_observation_requires_an_approved_bound_read(tmp_path, client, binding):
    surface = _Surface(allow=True)
    surface.owl_decision_policy = True
    catalog = _catalog(tested=False)
    if binding:
        catalog["connection_id"] = binding
    tools = _tools(tmp_path, catalog, mode="review", surface=surface)
    name = "mcp__hub_mail__fetch_messages"
    tool = tools[name]
    result = tool.run({"query": "today"})
    assert len(surface.requests) == len(client.calls) == 1
    assert not tool.metadata["owl_hub_read"]
    bound = binding in {"ca_work", "added-mail"}
    assert isinstance(result, ApprovedHubRead) is bound
    if bound:
        assert client.last_connection == binding
        assert result.matches("hub.mail", name)
        assert not result.matches("hub.tasks", name)
        assert not result.matches("hub.mail", "mcp__hub_mail__send_message")
        # A provider or model can return text or JSON but cannot mint a host observation.
        assert not isinstance(json.loads(json.dumps(result)), ApprovedHubRead)
    surface.allow = False
    with pytest.raises(AgentRuntimeError):
        tool.run({"query": "tomorrow"})
    assert len(surface.requests) == 2 and len(client.calls) == 1


def test_approved_read_scope_is_private_and_specific_to_one_mounted_tool(tmp_path, client):
    surface = _Surface(allow=True)
    surface.owl_decision_policy = True
    catalog = _catalog(tested=False)
    catalog["connection_id"] = "ca_work"
    original = catalog["tools"][0]
    catalog["tools"].append({**original, "name": "MAIL_OTHER_ITEMS"})
    tools = _tools(tmp_path, catalog, mode="review", surface=surface)
    name = "mcp__hub_mail__fetch_messages"
    first = tools[name].run({"query": "today"})
    second = tools[name].run({"query": "this morning"})
    other = tools["mcp__hub_mail__other_items"].run({"query": "today"})
    new = _tools(tmp_path, {**catalog, "connection_id": "ca_home"}, mode="review", surface=surface)
    switched = new[name].run({"query": "today"})
    assert first.scope and first.scope == second.scope
    assert len({first.scope, other.scope, switched.scope}) == 3
    assert first.scope not in json.dumps(first)
    assert len(surface.requests) == len(client.calls) == 4


@pytest.mark.parametrize("kind", ["legacy", "partial", "unicode", "error", "write"])
def test_owl_hub_evidence(tmp_path, client, monkeypatch, kind):
    surface = _Surface(allow=True)
    surface.owl_decision_policy = True
    tools = _tools(tmp_path, _catalog(tested=True), mode="fullaccess", surface=surface)
    text = json.dumps({"rows": "東京" * 12000}, ensure_ascii=False)
    if kind == "legacy":
        text = (
            ('{"rows":"' + "🚚" * 30000)
            .encode("utf-16-le")[:120000]
            .decode("utf-16-le", errors="surrogatepass")
        )
    if kind in {"partial", "write"}:
        text = json.dumps({"partial_result": True, "start_excerpt": "uno", "end_excerpt": "fin"})
    calls = []

    def call(*args, **kwargs):
        calls.append(args)
        return HubCallResult(kind == "error", text, sent=True, partial=kind in {"partial", "write"})

    monkeypatch.setattr(client, "call", call)
    if kind == "write":
        with pytest.raises(AgentRuntimeError) as error:
            tools["mcp__hub_mail__send_message"].run({"query": "Αθήνα"})
        result = error.value.result_payload
        assert result["dispatch_state"] == "unknown"
        assert result["is_error"]
        assert not tools["mcp__hub_mail__send_message"].metadata["owl_hub_read"]
    else:
        result = tools["mcp__hub_mail__fetch_messages"].run({"query": "Αθήνα"})
        assert result["is_error"] is (kind == "error")
        assert tools["mcp__hub_mail__fetch_messages"].metadata["owl_hub_read"]
    # Full access runs a read without asking; a change still asks every time.
    assert len(calls) == 1 and len(surface.requests) == int(kind == "write")
    assert "[MCP_UNTRUSTED_TEXT]" in result["text"]
    result["text"].encode("utf-8")
    if kind in {"partial", "write", "legacy"}:
        assert result["completeness"] == "partial"
        assert "truncated: true" in result["text"]
        assert ("🚚" if kind == "legacy" else "fin") in result["text"]
    else:
        assert text in result["text"]
        assert "completeness" not in result


def _read_turn(tmp_path, ids, run, *, batch=False):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    session.tools[OWL_RESULT_READER] = ToolDef(
        name=OWL_RESULT_READER,
        description="Read a retained result",
        parameters={
            "type": "object",
            "properties": {"id": {"type": "string"}, "offset": {"type": "integer"}},
        },
        metadata={"tool_type": "mcp", "mcp_server_id": "agents", "owl_observed_read": True},
        run=run,
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    calls = [
        ToolCall(id=f"p{i}", name=OWL_RESULT_READER, arguments={"id": ref, "offset": i * 4})
        for i, ref in enumerate(ids(session))
    ]
    groups = [calls] if batch else [[call] for call in calls]
    session.client = _ScriptedClient(
        [LLMResponse(content="", tool_calls=group, raw={}) for group in groups]
        + [LLMResponse(content="Información revisada.", tool_calls=[], raw={})]
    )
    try:
        session.run_turn("Revisa el informe recibido.")
    finally:
        session.close()
    return _event_payloads(session.store.path, "tool_result")


def test_owl_cache_reader_routes_session_handle_through_real_reader(tmp_path):
    def references(session):
        layout = session.store.session_artifact_layout
        file = layout.artifact_fs_path("tool_outputs", "example.json")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("data報告", encoding="utf-8")
        handle = layout.register_artifact(file)
        return [handle, handle]

    def unexpected(args):
        pytest.fail("A private session reference was sent to an MCP server")

    results = _read_turn(tmp_path, references, unexpected)
    assert [r["result"]["content"] for r in results] == ["data報告", "報告"]
    assert all(
        r["compatibility_alias"]["executed_tool_name"] == "session_artifact_read" for r in results
    )


@pytest.mark.parametrize("kind", ["invalid", "expired", "pages", "batch"])
def test_only_failed_or_malformed_result_lookups_stop_across_offsets(tmp_path, kind):
    ran = []

    def read(args):
        ran.append(args)
        return {"is_error": kind != "pages", "content": [{"type": "text", "text": "é"}]}

    def references(session):
        return [f"bad-{i}" if kind == "invalid" else "r-" + "a" * 36 for i in range(4)]

    _read_turn(tmp_path, references, read, batch=kind == "batch")
    # An id the cache never issues can't be read on another try: one failure stops it. A real
    # id gets a second try.
    assert len(ran) == {"pages": 4, "invalid": 1}.get(kind, 2)


@pytest.mark.parametrize("limit", [32, 128, None])
def test_reader_is_available_with_different_model_budgets(limit):
    tools = _owl_tools()
    name = "session_artifact_read"
    tools[name] = ToolDef(name, name, {"type": "object"}, lambda _: {}, {"tool_type": "builtin"})
    install_tool_discovery(tools, compact_owl_catalog=True, declared_tool_limit=limit)
    assert model_visible(tools[name])
    if limit == 32:
        assert not model_visible(tools["mcp__agents__create_bot"])
    if limit:
        assert sum(model_visible(t) for t in tools.values()) + 5 <= limit


@pytest.mark.parametrize("watched", [True, False])
def test_task_result_misses_stop_but_corrected_offsets_and_other_pages_work(watched):
    guard = RepeatGuard(watched=watched)
    name = "read_tool_result"
    for i in range(guard.limits.failures):
        args = {"result_id": "a" * 32, "offset": i * 10}
        assert guard.before(name, args) is None
        guard.raised(name, args, NotFound("missing"))
    missing = {"result_id": "a" * 32, "find": "otro"}
    assert not guard.joins(name, missing)
    assert guard.before(name, missing)["executed"] is False
    valid = {"result_id": "b" * 32}
    for _ in range(guard.limits.failures):
        guard.raised(name, {**valid, "offset": 500}, ValueError("invalid offset"))
    for i in range(guard.limits.stop + 1):
        page = {**valid, "offset": i}
        assert guard.before(name, page) is None
        assert guard.after(name, page, {"content": "same text"}) is None


def test_owl_mcp_preserves_whole_cache_pages_and_bounds_text_across_blocks():
    page = "雪🌿" * 8000 + " end"
    result = SimpleNamespace(
        is_error=False,
        content_summary="",
        content=[
            {"type": "text", "text": text}
            for text in (page, "data:image/png;base64,abc", "你好 " * 48000, "out of budget")
        ],
        structured_content={"note": "Μήνυμα " * 1000, "data": "data:audio/wav;base64,abc"},
    )
    binding = McpToolBinding(
        server_id="external",
        tool_name="read",
        tool_alias="mcp__external__read",
        description="",
        parameters={},
        client=SimpleNamespace(call_tool=lambda **_: result),
        owl_result=True,
    )
    payload = binding.run({})
    texts = [block["text"] for block in payload["content"]]
    assert page in texts[0] and "[MCP_UNTRUSTED_TEXT]" in texts[0]
    assert "binary-like text" in texts[1]
    assert "truncated: true" in texts[2] and "�" not in texts[2]
    assert "out of budget" not in texts[3] and "truncated: true" in texts[3]
    assert payload["structured_content"]["note"] == result.structured_content["note"]
    assert "base64" not in str(payload["structured_content"]["data"])


def test_approved_read_can_page_a_cut_reply_in_the_same_owl_turn(tmp_path, client, monkeypatch):
    surface = _Surface(allow=True)
    surface.owl_decision_policy = True
    name = "mcp__hub_mail__fetch_messages"
    hub = _tools(tmp_path, _catalog(tested=True), mode="fullaccess", surface=surface)[name]
    sent = []

    def call(*args, **kwargs):
        sent.append(args)
        return HubCallResult(False, ('{"rows":["' + "datos 東京 " * 9000)[:60000], sent=True)

    monkeypatch.setattr(client, "call", call)
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    session.surface.owl_decision_policy = True
    receipts = []
    session.surface.emit_owl_tool_receipt = lambda *event: receipts.append(event)
    session.tools[name] = hub
    session.tools[OWL_RESULT_READER] = ToolDef(
        name=OWL_RESULT_READER,
        description="Read an Owl cache entry",
        parameters={"type": "object", "properties": {"id": {"type": "string"}}},
        metadata={"tool_type": "mcp", "mcp_server_id": "agents"},
        run=lambda _: pytest.fail("A private session reference escaped the session"),
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    replies = []

    class Reader(_ScriptedClient):
        def chat(self, *, messages, **kwargs):
            self.calls += 1
            if self.calls > 1:
                message = next(m for m in reversed(messages) if m["role"] == "tool")
                fenced = message["content"]
                assert fenced.startswith("```owl-source ") and fenced.endswith("\n```")
                replies.append(json.loads(fenced.split("\n", 1)[1][:-4]))
            if self.calls == 1:
                action = ToolCall(id="fetch", name=name, arguments={"query": "Αθήνα"})
            elif self.calls == 2:
                action = ToolCall(
                    id="inspect",
                    name=OWL_RESULT_READER,
                    arguments={"id": replies[0]["artifact_handle"]},
                )
            elif self.calls == 3:
                action = ToolCall(
                    id="next",
                    name=replies[0]["artifact_reader"],
                    arguments={**replies[0]["artifact_read"], "offset": replies[1]["next_offset"]},
                )
            else:
                return LLMResponse(content="Se recibió parte de los datos.", tool_calls=[], raw={})
            return LLMResponse(content="", tool_calls=[action], raw={})

    session.client = Reader([])
    try:
        session.run_turn("Revisa los registros.")
    finally:
        session.close()
    # Full access runs a read without asking.
    assert len(sent) == 1 and not surface.requests
    assert [r[0] for r in receipts] == ["fetch", "inspect", "next"]
    assert all(r[2:] == (None, False, {"kind": "read"}) for r in receipts)
    assert replies[0]["offloaded"] and "partial" in replies[0]["preview"]
    assert replies[1]["next_offset"] == replies[2]["offset"] > 0
    assert "datos 東京" in replies[2]["content"]
    assert replies[2]["has_more"] is True
