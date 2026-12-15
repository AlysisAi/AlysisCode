"""Multi-call responses can group app status reads, never decisions or other actions."""

from contextlib import closing

import pytest

from alysis_code import hub_apps
from alysis_code.acp.owl_connections import CONNECT_TOOL, connection_batch
from alysis_code.agent.owl_messages import SEND
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _wait_owl_event
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_app_followups import _prompt

workspace = _workspace_fixture


class Directory:
    def __init__(self):
        self.lookups = []

    def catalog(self, query):
        self.lookups.append(query)
        name = query.lower()
        if name == "missing":
            return {"apps": []}
        return {"apps": [{"id": f"hub.{name}", "catalog_id": name, "name": query}]}

    def connections(self):
        return {
            "connections": [
                {"id": "ca_work", "app": "gmail", "selected": True, "status": "active"}
            ],
            "account_selection": 1,
        }


def _call(tag, i):
    app = {"gmail": "Gmail", "missing": "Missing"}.get(tag, "GitHub")
    if tag == "discover":
        return ToolCall(str(i), "tool_search", {"query": "calendar"})
    if tag in {"ack", "update", "final"}:
        return ToolCall(str(i), SEND, {"kind": tag, "text": "I’ll check the apps."})
    if tag in {"ask_owl_question", "mcp__tasks__send", "web_search"}:
        return ToolCall(str(i), tag, {})
    args = {"app": app, "benefit": "Check access."}
    if tag != "connect":
        args["check_only"] = "true" if tag == "invalid" else tag != "offer"
    return ToolCall(str(i), CONNECT_TOOL, args)


def test_only_one_well_formed_opening_note_may_accompany_a_card():
    ack = _call("ack", 0)
    card = _call("connect", 1)
    assert not connection_batch([ack, card], opening=False)
    assert not connection_batch([ack, _call("connect", 0)], opening=True)
    for fields in ({"text": ""}, {"unexpected": True}, {"kind": "update"}):
        note = ToolCall("0", SEND, {**ack.arguments, **fields})
        assert not connection_batch([note, card], opening=True)
    for fields in ({"check_only": 1}, {"app": ""}, {"benefit": None}, {"unexpected": True}):
        malformed = ToolCall("1", CONNECT_TOOL, {**card.arguments, **fields})
        assert not connection_batch([ack, malformed], opening=True)


def test_status_lookup_accepts_only_valid_builtin_discovery():
    check = _call("gmail", 0)
    search = _call("discover", 1)
    builtin = ToolDef(
        name="tool_search",
        description="",
        parameters={},
        run=lambda _: pytest.fail("Validation must not dispatch"),
        metadata={"tool_type": "builtin", "discovery_state": {}},
    )
    assert not connection_batch([check, search], opening=True)
    assert connection_batch([check, search], opening=True, discovery=builtin)
    assert not connection_batch([search, _call("discover", 2)], opening=True, discovery=builtin)
    assert not connection_batch(
        [check, search, _call("discover", 2)], opening=True, discovery=builtin
    )
    for fields in ({"query": 1}, {"offset": -1}, {"names": [None]}, {"limit": False}, {"extra": 1}):
        malformed = ToolCall("1", "tool_search", fields)
        assert not connection_batch([check, malformed], opening=True, discovery=builtin)
    builtin.metadata["tool_type"] = "mcp"
    assert not connection_batch([check, search], opening=True, discovery=builtin)


@pytest.mark.parametrize(
    "batch,expected",
    [
        ("gmail", ["Gmail"]),
        ("gmail github", ["Gmail", "GitHub"]),
        ("ack gmail github", ["Gmail", "GitHub"]),
        ("ack gmail", ["Gmail"]),
        ("discover gmail", ["Gmail"]),
        ("gmail discover", ["Gmail"]),
        ("ack discover gmail github", ["Gmail", "GitHub"]),
        ("discover offer", []),
        ("connect discover", []),
        ("discover gmail mcp__tasks__send", []),
        ("ack connect", ["GitHub"]),
        ("ack offer", ["GitHub"]),
        ("connect gmail", []),
        ("ack gmail offer", []),
        ("gmail invalid", []),
        ("offer connect", []),
        ("ack ask_owl_question", []),
        ("ask_owl_question gmail", []),
        ("gmail mcp__tasks__send", []),
        ("ack gmail web_search", []),
        ("ack ack gmail", []),
        ("gmail ack", []),
        ("update gmail", []),
        ("final gmail", []),
    ],
)
def test_app_batches_preserve_decision_boundaries(workspace, monkeypatch, batch, expected):
    directory = Directory()
    monkeypatch.setattr(hub_apps.HubAppsClient, "from_saved_account", lambda **kw: directory)
    monkeypatch.setattr(hub_apps, "load_hub_catalogs", lambda **kwargs: ([], {"loaded": 0}))
    interactive = batch in {"ack connect", "ack offer"}
    answer = "GitHub was left disconnected." if interactive else "Gmail is already connected."
    if len(expected) == 2:
        answer += " GitHub is not connected."

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            super().chat(messages=messages, **kwargs)
            if len(self.requests) == 1:
                schemas = {
                    t["function"]["name"]: t["function"] for t in kwargs["tools"] if "function" in t
                }
                assert "short app name" in schemas[CONNECT_TOOL]["description"]
                assert "capabilities actually available" in schemas[CONNECT_TOOL]["description"]
                assert "promise to check" in schemas[SEND]["description"]
                calls = [_call(tag, i) for i, tag in enumerate(batch.split())]
                return LLMResponse("", calls, {})
            return LLMResponse("", [ToolCall("reply", SEND, {"kind": "final", "text": answer})], {})

    model = Model(answer)
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            apps=True,
            owlTurnEvents=True,
            owlProfile={"owlId": "juniper", "name": "Alysis Owl", "generalAssistant": True},
        )
        sid = host.call("session/new", setup)["sessionId"]
        prompt = "Connect GitHub." if interactive else "Are Gmail and GitHub connected? Just check."
        job = host.request("session/prompt", _prompt(sid, "both", prompt))
        if interactive:
            card = _wait_owl_event(host, "connect.requested")
            assert host.call(
                "_alysis/owls/command",
                {
                    "sessionId": sid,
                    "turnId": "both",
                    "command": {"type": "connect.dismiss", "requestId": card["requestId"]},
                },
            ) == {"accepted": True}
        assert "error" not in host.answer(job)
        events = _owl_events(host, sid)
    assert directory.lookups == expected
    assert not any(
        e["type"] in {"step.started", "approval.requested", "question.asked"} for e in events
    )
    assert sum(e["type"] == "connect.requested" for e in events) == int(interactive)
    if not expected:
        assert events[-1]["type"] == "turn.blocked"
        assert not any(e["type"] == "message.delta" and e["kind"] == "ack" for e in events)
        return
    assert len(model.requests) == 2
    if "discover" in batch:
        assert any(
            m.get("tool_call_id") == str(batch.split().index("discover"))
            and "matched_count" in m["content"]
            for m in model.requests[-1]
        )
    assert events[-1]["type"] == "turn.done"
    assert events[-1]["summary"] == answer
    assert {p["kind"] for p in events[-1]["proof"]} == {"observedRead"}
    if len(expected) == 2:
        results = [m["content"] for m in model.requests[-1] if m.get("role") == "tool"]
        assert any('"status":"connected"' in r for r in results)
        assert any('"status":"notConnected"' in r for r in results)
    if batch.startswith("ack"):
        assert [e["kind"] for e in events if e["type"] == "message.delta"] == ["ack", "final"]


@pytest.mark.parametrize(
    "first,allowed",
    [
        ("github", True),
        ("gmail github", True),
        ("ack github", False),
        ("offer", False),
        ("missing", False),
        ("invalid", False),
    ],
)
def test_opening_note_with_one_offer_after_only_app_status_reads(
    workspace, monkeypatch, first, allowed
):
    directory = Directory()
    monkeypatch.setattr(hub_apps.HubAppsClient, "from_saved_account", lambda **kw: directory)
    monkeypatch.setattr(hub_apps, "load_hub_catalogs", lambda **kwargs: ([], {"loaded": 0}))
    batches = [
        [_call(tag, i) for i, tag in enumerate(first.split())],
        [_call("ack", 3), _call("offer", 4)],
    ]

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            final = super().chat(messages=messages, **kwargs)
            return LLMResponse("", batches.pop(0), {}) if batches else final

    model = Model("GitHub was left disconnected.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            apps=True,
            owlTurnEvents=True,
            owlProfile={"owlId": "juniper", "name": "Alysis Owl", "generalAssistant": True},
        )
        sid = host.call("session/new", setup)["sessionId"]
        job = host.request("session/prompt", _prompt(sid, "offer", "Please connect GitHub."))
        if allowed or first == "offer":
            message = host.out.wait_for(
                lambda m: (
                    m.get("params", {}).get("update", {}).get("event", {}).get("type")
                    in {"connect.requested", "turn.blocked", "turn.failed"}
                )
            )
            card = message["params"]["update"]["event"]
            assert card["type"] == "connect.requested", card
            command = {
                "sessionId": sid,
                "turnId": "offer",
                "command": {"type": "connect.dismiss", "requestId": card["requestId"]},
            }
            assert host.call("_alysis/owls/command", command) == {"accepted": True}
            assert host.call("_alysis/owls/command", command) == {"accepted": False}
        assert "error" not in host.answer(job)
        events = _owl_events(host, sid)
    assert sum(e["type"] == "connect.requested" for e in events) == int(allowed or first == "offer")
    assert not any(e["type"] in {"step.started", "approval.requested"} for e in events)
    prior_checks = {"gmail github": 2, "invalid": 0}.get(first, 1)
    assert len(directory.lookups) == prior_checks + int(allowed)
    assert sum(e.get("kind") == "ack" for e in events if e["type"] == "message.delta") == int(
        allowed or first == "ack github"
    )
    if allowed:
        assert events[-1]["type"] == "turn.done"
        assert events[-1]["summary"] == model.reply
    else:
        assert events[-1]["type"] == "turn.blocked"
