"""Foreground app questions through ACP, with only the model and broker offline."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
from contextlib import closing
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from alysis_code import hub_apps
from alysis_code.acp.agent import AcpAgent
from alysis_code.acp.owl_connections import CONNECT_TOOL, OwlConnections
from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.agent.owl_messages import SEND
from alysis_code.agent.owl_outcome_check import OUTCOME_CHECK_INSTRUCTIONS
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.mcp.plugin_hub import hub_tool_name
from tests.test_acp_agent import _owl_events, _owl_prompt, _wait_owl_event
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owls_failures import _turn_event_validator

workspace = _workspace_fixture

_OPERATIONS = {
    "accepted": {"readOnly": True},
    "standard": {"readOnly": True},
    "write": {"create": True},
    "mixed": {"readOnly": True, "update": True},
    "destructive": {"readOnly": True, "destructive": True},
    "no_hints": {},
    "partial": {"readOnly": True},
    "error": {"readOnly": True},
    "unsent": {"readOnly": True},
    "refused": {"readOnly": True},
    "declined": {"readOnly": True},
    "untied": {"readOnly": True},
    "legacy": {"readOnly": True},
    "omitted": {"readOnly": True},
}


class Directory:
    def __init__(self, app, state):
        self.app = app
        self.state = state
        self.paths = []
        self.names = []
        self.operation = None
        self.dispatched = []

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        path = url.path.removeprefix("/account/apps")
        query = parse_qs(url.query)
        self.paths.append((request.method, path))
        if request.method == "POST" and path == "/connections/ca_work/call":
            assert self.operation in _OPERATIONS and self.state == "active"
            body = json.loads(request.data)
            self.dispatched.append((body["app"], body["tool"], body["arguments"]))
            if self.operation == "refused":
                raise urllib.error.HTTPError(
                    request.full_url, 409, "Conflict", {}, io.BytesIO(b'{"error":"not_connected"}')
                )
            value = {
                "schema_version": 1,
                "text": "Next appointment: noon",
                "is_error": self.operation == "error",
                "sent": self.operation != "unsent",
                "partial": self.operation == "partial",
                "connection_id": "ca_other" if self.operation == "untied" else "ca_work",
                "omitted_media": self.operation == "omitted",
            }
            if self.operation == "legacy":
                del value["is_error"]
            return io.BytesIO(json.dumps(value).encode())
        assert request.method == "GET"
        row = {"app": self.app, "id": "ca_work", "status": "active", "selected": True}
        entry = {"id": "hub." + self.app, "catalog_id": self.app, "name": self.app.title()}
        if path == "/catalog":
            self.names.append(query["query"])
            if self.state == "offline":
                raise urllib.error.URLError("private broker details")
            value = {"apps": [] if self.state == "unknown" else [entry]}
            if self.state == "ambiguous":
                value["apps"].append({**entry, "catalog_id": "planner_us", "id": "hub.planner_us"})
            if self.state == "bad_catalog":
                value = {}
        elif path == "/connections":
            rows = []
            if self.state in {"active", "missing", "unselected"}:
                rows = [{**row, "selected": self.state != "unselected"}]
            value = {"connections": rows, "account_selection": 1}
            if self.state == "bad_accounts":
                value = {}
        elif path == "/connections/ca_work/tools":
            assert query["app"] == [self.app]
            value = {
                **entry,
                "connection_id": "ca_work",
                "tested": self.operation in {None, "accepted"},
                "tools": []
                if self.state == "missing"
                else [
                    {
                        "name": self.app.upper() + "_READ",
                        "description": "Read one item",
                        "input_schema": {"type": "object"},
                        "hints": _OPERATIONS.get(self.operation, {"readOnly": True}),
                    }
                ],
            }
        else:
            pytest.fail("No sign-in, grant change or app action expected")
        return io.BytesIO(json.dumps({"schema_version": 1, **value}).encode())


def _prompt(sid, turn_id, text):
    params = _owl_prompt(sid, turn_id, text)
    params["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1, decisionCards=1)
    return params


@pytest.mark.parametrize(
    "app, state, check, status, answer",
    [
        ("gmail", "active", True, "connected", "Gmail is already connected."),
        ("github", "absent", True, "notConnected", "GitHub is available but not connected."),
        ("gmail", "active", False, "connected", "Το Gmail είναι ήδη συνδεδεμένο."),
        ("github", "absent", False, "dismissed", "GitHub was left disconnected."),
        ("planner", "unknown", True, "unavailable", "I couldn’t find that app in the list."),
        ("github", "excluded", False, "unavailable", "This owl has no access to GitHub."),
        ("gmail", "unselected", True, "unavailable", "Choose an account in Connect apps."),
        ("planner", "ambiguous", False, "unavailable", "Which one, planner or planner_us?"),
        ("planner", "missing", False, "unavailable", None),
        ("planner", "bad_catalog", True, "unavailable", None),
        ("planner", "bad_accounts", True, "unavailable", None),
        ("planner", "offline", True, "unavailable", None),
        ("planner", "accepted", False, "connected", "Your next appointment is at noon."),
        ("planner", "standard", False, "connected", "Your next appointment is at noon."),
        *[
            ("planner", operation, False, "connected", "The operation succeeded.")
            for operation in _OPERATIONS
            if operation not in {"accepted", "standard"}
        ],
        ("planner", "failed", False, "unavailable", None),
    ],
)
def test_direct_app_followup(workspace, monkeypatch, app, state, check, status, answer):
    directory = Directory(app, state)
    monkeypatch.setattr(hub_apps, "_tools_cache", {})
    monkeypatch.setattr(
        hub_apps.HubAppsClient,
        "from_saved_account",
        lambda **kw: hub_apps.HubAppsClient(
            "fixture", url="https://relay.example.invalid/account/apps", opener=directory.open, **kw
        ),
    )
    answer = answer or "I could not check that app."
    greek = answer.startswith("Το")
    first = (
        "Σύνδεσε το email μου."
        if greek
        else ("can you connect to my email?" if app == "gmail" else "can you connect to a plugin?")
    )
    clarify = "Ποια υπηρεσία;" if greek else "Which app?"
    ack = "Θα ελέγξω τη σύνδεση." if greek else "I’ll check whether the app can be connected."
    calls = [
        ToolCall("opening", SEND, {"kind": "ack", "text": ack}),
        ToolCall(
            "private-call",
            CONNECT_TOOL,
            {
                "app": app,
                "check_only": check,
                "benefit": "Έλεγχος email." if greek else "Check app access.",
            },
        ),
        ToolCall("answer", SEND, {"kind": "final", "text": answer}),
    ]
    offered, checked = [], []
    run_app = state in _OPERATIONS
    if run_app:
        directory.operation = state
        name = hub_tool_name("hub.planner", "PLANNER_READ")
        calls.insert(2, ToolCall("read", name, {}))

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            if messages[0]["content"] == OUTCOME_CHECK_INSTRUCTIONS:
                steps = json.loads(messages[1]["content"])["steps"]
                verdict = [
                    {"id": step["id"], "claims_done": True, "sentence": answer} for step in steps
                ]
                checked.extend(step["id"] for step in steps)
                return LLMResponse(json.dumps({"steps": verdict}), [], {})
            self.requests.append(json.loads(json.dumps(messages)))
            offered.append({t["function"]["name"] for t in kwargs["tools"] if "function" in t})
            if len(self.requests) == 1:
                return LLMResponse(clarify, [], {})
            if calls:
                return LLMResponse("", [calls.pop(0)], {})
            return LLMResponse(answer, [], {})

    model = Model(answer)
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            apps={"exclude": [app]} if state == "excluded" else True,
            owlTurnEvents=True,
            owlProfile={"owlId": "juniper", "name": "Alysis Owl", "generalAssistant": True},
        )
        sid = host.call("session/new", setup)["sessionId"]
        host.call("session/prompt", _prompt(sid, "start", first))
        assert _owl_events(host, sid)[-1]["summary"] == clarify
        assert not directory.names
        before = len(_owl_events(host, sid))
        job = host.request("session/prompt", _prompt(sid, "follow", app))
        card_expected = status == "dismissed" or run_app or state == "failed"
        if card_expected:
            card = _wait_owl_event(host, "connect.requested")
            command = {"type": "connect.dismiss", "requestId": card["requestId"]}
            if run_app or state == "failed":
                directory.state = "active" if run_app else "missing"
                command.update(type="connect.completed", app=card["app"])
            assert host.call(
                "_alysis/owls/command", {"sessionId": sid, "turnId": "follow", "command": command}
            ) == {"accepted": True}
        if run_app:
            permission = _wait_owl_event(host, "approval.requested")
            assert not directory.dispatched
            assert host.call(
                "_alysis/owls/command",
                {
                    "sessionId": sid,
                    "turnId": "follow",
                    "command": {
                        "type": "approval.decide",
                        "approvalId": permission["approvalId"],
                        "decision": "deny" if state == "declined" else "allowOnce",
                    },
                },
            ) == {"accepted": True}
        assert "error" not in host.answer(job)
        events = _owl_events(host, sid)[before:]
    assert CONNECT_TOOL in offered[2]
    if state == "declined":
        assert not directory.dispatched
        assert events[-1]["type"] == "turn.blocked" and not events[-1].get("proof")
        # The answer says the refused action happened, so it is never shown.
        assert checked and set(checked) == {"read"}
        assert answer not in repr(events)
        return
    assert len(model.requests) == 4 + int(run_app)
    assert directory.names == [[app]]
    assert [path for method, path in directory.paths if method != "GET"] == (
        ["/connections/ca_work/call"] if run_app else []
    )
    result = next(
        m["content"] for m in model.requests[-1] if m.get("tool_call_id") == "private-call"
    )
    assert status in str(result), result
    if state == "untied":
        assert "Next appointment" not in repr(model.requests[-1])
    assert sum(e["type"] == "connect.requested" for e in events) == int(card_expected)
    if state == "ambiguous":
        assert "planner_us" in result
    if state in {"ambiguous", "excluded", "unknown"}:
        assert directory.paths[-1] == ("GET", "/catalog")
    if run_app:
        assert directory.dispatched == [("planner", "PLANNER_READ", {})]
        assert sum(e["type"] == "approval.requested" for e in events) == 1
    assert "private-call" not in repr(events) and "ca_work" not in repr(events)
    terminal = events[-1]
    _turn_event_validator().validate(terminal)
    # What the app answered is what the owl saw: to an allowed read also when its reply was cut
    # short or its media left out, and to an allowed change. An error, an unsent or unreported
    # outcome, or another account's reply is not.
    if state in {"legacy", "untied", "error", "unsent", "refused"}:
        assert terminal["type"] in {"turn.blocked", "turn.failed"}, terminal
        assert not terminal.get("proof") and answer not in repr(events)
        return
    if state in {"bad_catalog", "bad_accounts", "offline", "missing", "failed"}:
        assert terminal["type"] == "turn.failed", terminal.get("reason")
        assert terminal["copy"]["title"]["key"] == "title.appUnavailable"
        assert not terminal.get("proof") and answer not in repr(events)
        assert "private broker details" not in repr(events)
        return
    assert terminal["type"] == "turn.done", (terminal.get("reason"), terminal.get("copy"))
    assert terminal["summary"] == answer
    assert [e["text"] for e in events if e["type"] == "message.delta"] == [ack, answer]
    assert [receipt["kind"] for receipt in terminal["proof"]] == ["observedRead"] * (
        2 if run_app else 1
    )


@pytest.mark.parametrize(
    "pages, delivered",
    [
        (("partial", "standard", "standard"), True),
        (("legacy_cut", "standard", "standard"), True),
        (("partial", "partial", "standard"), True),
        (("standard", "partial"), True),
        (("partial", "error"), False),
        (("partial", "omitted"), True),
        (("partial", "legacy"), False),
    ],
)
def test_approved_read_after_shortened_reply(workspace, monkeypatch, pages, delivered):
    class PagedDirectory(Directory):
        def open(self, request, timeout):
            if request.method == "POST":
                page = pages[len(self.dispatched)]
                self.operation = "standard" if page == "legacy_cut" else page
            response = super().open(request, timeout)
            if request.method == "POST" and page == "legacy_cut":
                value = json.loads(response.read())
                value["text"] = ('{"rows":["' + "dato " * 12000)[:60000]
                return io.BytesIO(json.dumps(value).encode())
            if request.method == "POST" and self.operation == "partial":
                value = json.loads(response.read())
                value["text"] = json.dumps(
                    {"partial_result": True, "start_excerpt": "dato " * 9000, "end_excerpt": "fin"}
                )
                return io.BytesIO(json.dumps(value).encode())
            if urlsplit(request.full_url).path.endswith("/tools"):
                value = json.loads(response.read())
                value["tools"][0]["input_schema"]["properties"] = {"limit": {"type": "integer"}}
                return io.BytesIO(json.dumps(value).encode())
            return response

    directory = PagedDirectory("planner", "active")
    directory.operation = "standard"
    monkeypatch.setattr(hub_apps, "_tools_cache", {})
    monkeypatch.setattr(
        hub_apps.HubAppsClient,
        "from_saved_account",
        lambda **kw: hub_apps.HubAppsClient(
            "fixture", url="https://relay.example.invalid/account/apps", opener=directory.open, **kw
        ),
    )
    name = hub_tool_name("hub.planner", "PLANNER_READ")
    answer = "La próxima cita es a mediodía."
    previewed = []
    calls = [
        ToolCall("opening", SEND, {"kind": "ack", "text": "Consultaré el calendario."}),
        *(ToolCall(f"read-{i}", name, {"limit": 10 - i}) for i in range(len(pages))),
        ToolCall("answer", SEND, {"kind": "final", "text": answer}),
    ]

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            self.requests.append(json.loads(json.dumps(messages)))
            if pages[0] == "legacy_cut" and calls and calls[0].id == "read-1" and not previewed:
                # The agent can inspect a cached page between two independently approved reads.
                fenced = next(m["content"] for m in messages if m.get("tool_call_id") == "read-0")
                stored = json.loads(fenced.split("\n", 1)[1][:-4])
                action = ToolCall("inspect", stored["artifact_reader"], stored["artifact_read"])
                previewed.append(action)
                return LLMResponse("", [action], {})
            if calls:
                return LLMResponse("", [calls.pop(0)], {})
            return LLMResponse(answer, [], {})

    with closing(_Engine(workspace, monkeypatch, Model(answer))) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            apps=True, owlTurnEvents=True, owlProfile={"owlId": "juniper", "name": "Juniper"}
        )
        sid = host.call("session/new", setup)["sessionId"]
        job = host.request("session/prompt", _prompt(sid, "page", "¿Cuándo es mi próxima cita?"))
        approved = set()
        for i in range(len(pages)):
            message = host.out.wait_for(
                lambda m: (
                    (e := m.get("params", {}).get("update", {}).get("event", {})).get("type")
                    == "approval.requested"
                    and e["approvalId"] not in approved
                )
            )
            aid = message["params"]["update"]["event"]["approvalId"]
            approved.add(aid)
            assert len(directory.dispatched) == i
            command = {"type": "approval.decide", "approvalId": aid, "decision": "allowOnce"}
            assert host.call(
                "_alysis/owls/command", {"sessionId": sid, "turnId": "page", "command": command}
            ) == {"accepted": True}
        assert "error" not in host.answer(job)
        events = _owl_events(host, sid)
    assert len(directory.dispatched) == len(pages)
    terminal = events[-1]
    _turn_event_validator().validate(terminal)
    if delivered:
        assert terminal["type"] == "turn.done", terminal
        assert terminal["summary"] == answer
        assert len(previewed) == int(pages[0] == "legacy_cut")
        # Each allowed read is what the owl saw, whole or cut short, and so is each look at a
        # cut reply's cached page.
        expected = len(pages) + len(previewed)
        assert [p["kind"] for p in terminal["proof"]] == ["observedRead"] * expected
    else:
        assert terminal["type"] in {"turn.blocked", "turn.failed"}
        assert not terminal.get("proof") and answer not in repr(events)


@pytest.mark.parametrize("case", ["same_batch", "different_mount", "write", "unrelated_read"])
def test_only_a_later_read_on_the_same_binding_can_replace_a_partial(case):
    events = []
    owl = OwlTurnStream(
        ("follow", "juniper"),
        lambda u: events.append(u["event"]),
        guarded=True,
        chat_messages=True,
    )
    name = "mcp__hub_planner__list"

    def finish_step(call, tool, receipt):
        owl.start_step({"call_id": call, "name": tool})
        if receipt:
            owl.host_receipts[call] = receipt
        owl.finish_step({"call_id": call, "success": True})

    finish_step("cut", name, {"kind": "partialRead", "readScope": "first", "round": 1})
    assert not owl.observed_reads
    if case == "write":
        finish_step("action", "mcp__hub_planner__update", None)
    if case == "unrelated_read":
        finish_step("preview", "session_artifact_read", {"kind": "read"})
    else:
        finish_step(
            "later",
            name,
            {
                "kind": "read",
                "readScope": "second" if case == "different_mount" else "first",
                "round": 1 if case == "same_batch" else 2,
            },
        )
    assert owl.work_needs_verification
    assert len(owl.observed_reads) == 1
    owl.answer_chunk("It is done.")
    owl.finish("completed", {})
    assert events[-1]["type"] == "turn.blocked"
    assert not events[-1].get("proof")
    assert "It is done." not in repr(events)


def test_ambiguous_names_need_an_explicit_unique_match(monkeypatch):
    cards = OwlConnections()
    reads = []
    cards.begin(lambda _: pytest.fail("No sign-in offer"), on_lookup=reads.append)
    names = ["planner", *(f"planner_{i}" for i in range(10))]
    rows = [{"id": "hub." + name, "catalog_id": name, "name": "Planner"} for name in names]
    client = SimpleNamespace(
        catalog=lambda _: {"apps": rows},
        connections=lambda: pytest.fail("Ambiguity must not read any accounts"),
    )
    monkeypatch.setattr(hub_apps.HubAppsClient, "from_saved_account", lambda **kw: client)
    request = {"app": "Planner", "benefit": "Check access."}
    result = cards.check(request)
    assert result["status"] == "unavailable"
    assert result["choices"] == names[:5]
    assert reads == [True]
    client.connections = lambda: {"connections": [], "account_selection": 1}
    assert cards.check({**request, "app": "planner_2", "check_only": True}) == {
        "status": "notConnected"
    }


@pytest.mark.parametrize("stage", ["catalog", "account", "refresh"])
def test_lookup_superseded_during_broker_io_cannot_supply_a_read(monkeypatch, stage):
    cards = OwlConnections()
    reads = []
    cards.begin(lambda _: pytest.fail("No card"), on_lookup=reads.append)

    def returned(where, response):
        if stage == where:
            cards.begin(lambda _: pytest.fail("No new card"), on_lookup=reads.append)
        return response

    entry = {"id": "hub.planner", "catalog_id": "planner", "name": "Planner"}
    row = {"id": "ca_work", "app": "planner", "selected": True, "status": "active"}
    client = SimpleNamespace(
        catalog=lambda _: returned("catalog", {"apps": [entry]}),
        connections=lambda: returned("account", {"connections": [row], "account_selection": 1}),
    )
    monkeypatch.setattr(hub_apps.HubAppsClient, "from_saved_account", lambda **kw: client)
    cards.refresh = lambda *_: returned("refresh", True)
    assert cards.check({"app": "Planner", "benefit": "Check access."}) == {"status": "canceled"}
    assert not reads


@pytest.mark.parametrize(
    "state", ["stale", "stopped", "stalled", "terminal", "unverified", "failed"]
)
def test_app_reads_belong_to_one_live_turn_and_never_clear_external_work(state):
    events = []
    owl = OwlTurnStream(
        ("follow", "juniper"),
        lambda u: events.append(u["event"]),
        guarded=True,
        chat_messages=True,
        requires_opening=True,
    )
    agent = AcpAgent(stdin=io.StringIO(), stdout=io.StringIO())
    agent._sessions["s"] = SimpleNamespace(
        session_id="s", prompt=SimpleNamespace(owl=owl), lock=threading.Lock()
    )
    owl.progress_note({"kind": "ack", "text": "I’ll check the app."})
    if state in {"stopped", "stalled", "terminal"}:
        setattr(owl, state, True)
    if state in {"unverified", "failed"}:
        owl.start_step({"call_id": "external", "name": "mcp__tasks__send"})
        owl.finish_step({"call_id": "external", "success": state == "unverified"})
    agent._on_event(
        {
            "type": "acp.owl_connection",
            "owner": object() if state == "stale" else owl,
            "session_id": "s",
            "payload": {"stage": "lookup", "observed": True},
        }
    )
    assert not owl.has_confirmed_actions
    if state in {"stopped", "stalled", "terminal", "stale"}:
        assert not owl.observed_reads
        return
    assert owl.observed_reads and owl.work_needs_verification
    owl.answer_chunk("The message was sent.")
    owl.finish("completed", {})
    assert events[-1]["type"] in {"turn.blocked", "turn.failed"}
    assert "The message was sent." not in repr(events)
