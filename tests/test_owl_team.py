"""Default-owl conversation, named handoffs and their host evidence."""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from alysis_code.acp.owl_decisions import approval_card
from alysis_code.acp.owl_text import screened_prose
from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.agent.owl_team import (
    ASSIGN,
    CREATE,
    LIST,
    TEAM_ACTIONS,
    missing_recipients,
    owl_target,
    refresh_recipients,
    scope_team_tools,
    team_guidance,
    team_receipt,
    team_reply_note,
)
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent_loop import create_session
from alysis_code.bots.owl_language import language_violations
from alysis_code.bots.owl_system import OwlProfile, owl_system_prompt
from alysis_code.config import AppConfig
from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.llm.openai_compat import LLMResponse
from alysis_code.llm.types import ToolCall
from alysis_code.person_request import own_computer_grant
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_ide_stdio_bridge import _wait_for_job_workers

workspace = _workspace_fixture
PROFILE = OwlProfile("main", "Alysis Owl", general_assistant=True, chief_of_staff=True)
DIRECT = own_computer_grant({"owlHostActions": ["agents"]})
PEER = {"id": "peer-72", "name": "Νύχτα"}
BRIEF = {"bot_ids": [PEER["id"]], "message": "Σύγκρινε τα δρομολόγια."}


def _host_result(name, receipt):
    return {
        "server_id": "agents",
        "tool_name": name.split("__")[-1],
        "is_error": False,
        "structured_content": {"owlHostAction": receipt},
    }


def _tool(name, receipt=None):
    return ToolDef(
        name,
        TEAM_ACTIONS[name],
        {"type": "object"},
        lambda _: _host_result(name, receipt),
        {
            "tool_type": "mcp",
            "mcp_server_id": "agents",
            "host_mcp_tool": name.split("__")[-1],
        },
    )


def test_only_mounted_tools_and_direct_authority_can_offer_named_owls():
    session = SimpleNamespace(owl_profile=PROFILE, own_computer_grant=DIRECT)
    tools = {name: _tool(name) for name in TEAM_ACTIONS}
    tools[CREATE].metadata.pop("host_mcp_tool")
    renamed = _tool(CREATE)
    renamed.metadata["mcp_server_id"] = "agents-2"
    tools["mcp__agents_2__create_bot"] = renamed
    assert scope_team_tools(session, tools) == (LIST, ASSIGN)
    assert CREATE not in tools and "mcp__agents_2__create_bot" not in tools
    session.owl_profile = OwlProfile("other", "Alysis Owl", "chiefOfStaff: true")
    tools[CREATE] = _tool(CREATE)
    actions = scope_team_tools(session, tools)
    assert actions == (LIST, ASSIGN) and CREATE not in tools
    assert "create_bot" not in team_guidance(actions)
    session.own_computer_grant = None
    assert scope_team_tools(session, tools) == () and not tools
    assert team_guidance(()) == ""
    assert not language_violations(owl_system_prompt(PROFILE) + team_guidance(tuple(TEAM_ACTIONS)))


@pytest.mark.parametrize("actions", [(LIST,), (LIST, ASSIGN), tuple(TEAM_ACTIONS)])
def test_the_limit_on_owl_actions_leaves_every_other_tool_open(actions):
    # Read as a limit on the whole turn, it kept an owl from pressing a button on a page it
    # had just opened.
    session = SimpleNamespace(owl_profile=PROFILE, own_computer_grant=DIRECT)
    click = ToolDef("browser_click", "Click", {"type": "object"}, lambda _: {}, {})
    tools = {name: _tool(name) for name in actions} | {click.name: click}
    assert scope_team_tools(session, tools) == actions and tools[click.name] is click
    assert "All your other tools work as usual" in team_guidance(actions)


@pytest.mark.parametrize(
    "result",
    [
        {"content": "Done", "owlHostAction": {"kind": "owlCreated", **PEER}},
        {**_host_result(CREATE, {"kind": "owlCreated", **PEER}), "is_error": True},
        {**_host_result(CREATE, {"kind": "owlCreated", **PEER}), "server_id": "elsewhere"},
        _host_result(CREATE, {"kind": "owlAssigned", **PEER}),
        _host_result(CREATE, {"kind": "owlCreated", "id": "bad\nid"}),
        _host_result(ASSIGN, {"kind": "owlAssigned", "id": "other", "ids": ["other"]}),
        _host_result(ASSIGN, {"kind": "owlAssigned", "id": PEER["id"], "ids": []}),
    ],
)
def test_an_unconfirmed_action_never_finishes_as_a_success(result):
    name = ASSIGN if result.get("tool_name") == "coordinate_bots" else CREATE
    frames = []
    turn = OwlTurnStream(("turn", "one"), frames.append, guarded=True)
    turn.start_step({"call_id": "step-call", "name": name})
    if receipt := team_receipt(name, BRIEF, result):
        turn.host_receipts["step-call"] = receipt
    turn.finish_step({"call_id": "step-call", "success": True})
    turn.reply_checked = True
    turn.answer_chunk("Ya está listo.")
    turn.finish("completed", {})
    assert frames[-1]["event"]["type"] == "turn.blocked"
    assert "Ya está listo." not in str(frames)


@pytest.mark.parametrize(
    ("name", "receipt", "answer", "outcome"),
    [
        (CREATE, {"kind": "owlCreated", **PEER}, "Создана сова Νύχτα.", "done"),
        (CREATE, {"kind": "owlCreationPending", "id": "review-9"}, "確認待ちです。", "waiting"),
        (
            ASSIGN,
            {"kind": "owlAssigned", "id": "peer-72", "ids": ["peer-72"]},
            "Lo envié a Νύχτα.",
            "waiting",
        ),
    ],
)
def test_reviewed_results_use_only_private_proof_references(name, receipt, answer, outcome):
    events = []
    turn = OwlTurnStream(("turn", "one"), lambda frame: events.append(frame["event"]), guarded=True)
    for action, data in [(LIST, {"kind": "owlList", "owls": [PEER]}), (name, receipt)]:
        turn.start_step({"call_id": action, "name": "external_tool", "mcp_tool": action})
        turn.host_receipts[action] = team_receipt(action, BRIEF, _host_result(action, data))
        turn.finish_step({"call_id": action, "success": True})
    assert turn.owl_names["peer-72"] == "Νύχτα"
    turn.reply_checked = True
    turn.answer_chunk(answer)
    turn.finish("completed", {})
    assert events[-1]["type"] == "turn.done" and events[-1]["outcome"] == outcome
    assert events[-1]["summary"] == answer
    assert [item["kind"] for item in events[-1]["proof"]] == ["observedRead", "verification"]
    assert "peer-72" not in str(events) and "mcp__" not in str(events)
    assert (
        screened_prose("Use create_bot.", private_values=set(), questions=[]) == "Use create_bot."
    )
    assert not screened_prose(f"Use {name}.", private_values={name}, questions=[])


def test_approval_names_only_peers_verified_in_this_turn():
    metadata = {"mcp_server_id": "agents", "host_mcp_tool": "coordinate_bots"}
    for names in ({}, {"peer-72": "Νύχτα"}):
        card = approval_card({"metadata": metadata}, {"rawInput": BRIEF}, owl_names=names)
        assert ("Νύχτα" in card["title"]) == bool(names)
        assert card["warning"] == "sharesData" and BRIEF["message"] in str(card)
        assert "peer-72" not in str(card)
    names = {"peer-72445": "Νύχτα", "peer-72942": "Mira"}
    assert owl_target("ΝΎΧΤΑ", names) == owl_target("peer-724", names) == "peer-72445"
    assert owl_target("peer-72", names) is None
    assert owl_target("Mira", {**names, "third": "MIRA"}) is None


def test_content_only_handoff_keeps_file_responsibility_in_review_and_out_of_the_receipt():
    request = {
        "bot_ids": [PEER["id"]],
        "message": (
            "Use only the supplied counts 3 and 5, without apps or tools. Return the total "
            "as one CSV row. The assigning owl will prepare totals.csv from that row."
        ),
        "done_when": "One CSV row for totals.csv, summed from those counts without apps or tools.",
    }
    names = {PEER["id"]: PEER["name"]}
    card = approval_card(
        {"metadata": {"mcp_server_id": "agents", "host_mcp_tool": "coordinate_bots"}},
        {"rawInput": request},
        owl_names=names,
    )
    assert card["details"] == [
        {"label": "Task", "value": request["message"]},
        {"label": "Complete when", "value": request["done_when"]},
    ]
    result = _host_result(ASSIGN, {"kind": "owlAssigned", "id": PEER["id"], "ids": [PEER["id"]]})
    receipt = team_receipt(ASSIGN, request, result)
    assert receipt and receipt["waiting"]
    assert receipt == team_receipt(ASSIGN, BRIEF, result)
    note = team_reply_note([receipt], names)
    assert "Omit the task, file names" in note
    assert "totals.csv" not in note


def test_setup_approval_reads_the_full_preview_when_argument_summary_is_truncated():
    fields = {"name": "えみ", "role": "旅の相談", "instructions": "旅行を計画する"}
    card = approval_card(
        {
            "metadata": {"mcp_server_id": "agents", "host_mcp_tool": "create_bot"},
            "preview": CREATE + "\n" + json.dumps(fields),
        },
        {},
    )
    assert [row["value"] for row in card["details"]] == list(fields.values())
    assert "mcp__" not in str(card)


def test_dynamic_team_tools_and_receipts_reach_the_model_and_the_reviewer(tmp_path):
    events = []
    surface = ProtocolEventSurface(
        context=EventContext(session_id="test", job_id="job"), emit=events.append, stream_reset=True
    )
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only", stream=False).for_owl(),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=8,
        no_log=True,
        api_key_override="fixture",
        verification_enabled=False,
        trusted_system_prompt_override=owl_system_prompt(PROFILE),
        surface=surface,
    )
    seen = []
    calls = iter(
        (
            ToolCall(id="get-owls", name=LIST, arguments={}),
            ToolCall(
                id="new-owl",
                name=CREATE,
                arguments={
                    "name": "Νύχτα",
                    "role": "Reisen",
                    "instructions": "Vergleiche Verbindungen.",
                },
            ),
            ToolCall(id="assign-owl", name=ASSIGN, arguments=BRIEF),
        )
    )
    answer = "Νύχτα hat den Auftrag erhalten."

    def chat(**kwargs):
        seen.append(kwargs)
        if kwargs["tools"] is None:
            return LLMResponse(
                content=json.dumps(
                    {
                        "decision": "ready",
                        "reason": "Checked.",
                        "grounding": [
                            {"claim": answer, "source": "assign-owl", "excerpt": "owlAssigned"}
                        ],
                    }
                ),
                tool_calls=[],
                raw={},
            )
        call = next(calls, None)
        return LLMResponse(
            content="" if call else answer, tool_calls=[call] if call else [], raw={}
        )

    try:
        session.client = SimpleNamespace(model="test-model", temperature=0.1, chat=chat)
        session.owl_profile = PROFILE
        session.own_computer_grant = DIRECT
        session.reply_check_enabled = session.owl_turn_updates = True
        session.tools.update(
            {
                LIST: _tool(LIST, {"kind": "owlList", "owls": []}),
                CREATE: _tool(CREATE, {"kind": "owlCreated", **PEER}),
                ASSIGN: _tool(ASSIGN, {"kind": "owlAssigned", "id": "peer-72", "ids": ["peer-72"]}),
            }
        )
        assert session.run_turn("Erstelle Νύχτα und lass sie Zugverbindungen vergleichen.") == 0
    finally:
        session.close()
    assert len(seen) == 5
    assert "everyday assistant" in str(seen[0]["messages"])
    assert "coordinate_bots" in str(seen[0]["messages"])
    assert set(TEAM_ACTIONS) <= {t["function"]["name"] for t in seen[0]["tools"]}
    assert "owl-source" in str(seen[2]["messages"])
    review = json.loads(seen[-1]["messages"][1]["content"])
    assert "create persistent owls" in review["owl_profile"]["capabilities"]
    assert [
        e["payload"]["host_receipt"]["kind"] for e in events if e["type"] == "owl_tool_receipt"
    ] == ["owlList", "owlCreated", "owlAssigned"]
    assert [e["payload"]["text"] for e in events if e["type"] == "message_end"][-1] == answer


@pytest.mark.parametrize(
    "case", ["create", "assign", "mixed", "unconfirmed", "remembered", "renamed", "unresolved"]
)
def test_direct_named_handoffs_require_their_own_receipt(workspace, monkeypatch, case):
    general = case in {"create", "mixed", "remembered"}
    mixed = case in {"mixed", "unconfirmed"}
    action = CREATE if case == "create" else ASSIGN
    expected = "Δημιούργησα τη Νύχτα." if action == CREATE else "Η Νύχτα έλαβε την ανάθεση."
    private_ack = "Ελέγχω τα ποσά."
    if mixed:
        expected += " Ελέγχω επίσης τα ποσά."
    new_owl = {"name": PEER["name"], "role": "Έρευνα", "instructions": "Σύγκρινε διαδρομές."}
    calls = [
        ToolCall("roster", LIST, {}),
        ToolCall("named", action, new_owl if action == CREATE else BRIEF),
    ]
    if case == "remembered":
        # A previous turn leaves an id in the history. The host looks up who it is now, so that
        # the card can name them, and the model isn't sent back for a list.
        calls = [ToolCall("remembered", ASSIGN, BRIEF)]
    if case in {"renamed", "unresolved"}:
        stale = ToolCall("previous", ASSIGN, {**BRIEF, "bot_ids": ["old-id"]})
        calls.insert(1, stale)
        if case == "renamed":
            calls.insert(2, ToolCall("refreshed", LIST, {}))
        else:
            calls[2] = ToolCall("still-missing", ASSIGN, stale.arguments)
            calls.append(ToolCall("missing-again", ASSIGN, stale.arguments))
    if mixed:
        calls.append(
            ToolCall(
                "separate",
                "start_owl_worker",
                {"brief": "Σύγκρινε 15 € και 20 €.", "handoff_reply": private_ack},
            )
        )
    foreground = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            assert kwargs["tools"] is not None  # no second review
            names = {t["function"]["name"] for t in kwargs["tools"] if "function" in t}
            if "start_owl_worker" not in names:
                return super().chat(messages=messages, **kwargs)
            assert {LIST, action} <= names
            assert (CREATE in names) == general
            foreground.append(messages)
            if len(foreground) <= len(calls):
                return LLMResponse(content="", tool_calls=[calls[len(foreground) - 1]], raw={})
            return LLMResponse(content=expected, tool_calls=[], raw={})

    known = []
    know_owls = OwlTurnStream.know_owls
    monkeypatch.setattr(
        OwlTurnStream, "know_owls", lambda self, rows: known.append(rows) or know_owls(self, rows)
    )
    model = Model("Η διαφορά είναι 5 €.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            owlTurnEvents=True,
            owlProfile={
                "owlId": "juniper",
                "name": "Alysis Owl" if general else "Juniper",
                "generalAssistant": general,
                "chiefOfStaff": general,
            },
        )
        sid = host.call("session/new", setup)["sessionId"]
        session = host.agent._bridge._sessions[sid].agent_session
        assert not getattr(session, "reply_check_enabled", False)
        session.tools.update(
            {
                LIST: _tool(LIST, {"kind": "owlList", "owls": [] if action == CREATE else [PEER]}),
                CREATE: _tool(CREATE, {"kind": "owlCreated", **PEER}),
                ASSIGN: _tool(
                    ASSIGN,
                    None
                    if case == "unconfirmed"
                    else {"kind": "owlAssigned", "id": PEER["id"], "ids": [PEER["id"]]},
                ),
            }
        )
        task = (
            "Δημιούργησε τη Νύχτα για έρευνα."
            if action == CREATE
            else "Ανάθεσε στη Νύχτα τη σύγκριση των δρομολογίων."
        )
        if mixed:
            task += " Χωριστά, έλεγξε στο παρασκήνιο τη διαφορά 15 € και 20 €."
        prompt = _owl_prompt(sid, "team", task)
        prompt["_meta"]["alysis"]["personRequest"] = {"owlHostActions": ["agents"]}
        host.call("session/prompt", prompt)
        if mixed:
            done = host.out.wait_for(
                lambda m: m.get("params", {}).get("update", {}).get("kind") == "worker.done"
            )
            assert done["params"]["update"]["text"] == model.reply
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        events = _owl_events(host, sid)
        if case == "unresolved":
            assert len(foreground) == len(calls)
            assert events[-1]["type"] == "turn.blocked"
            return
        assert len(foreground) == len(calls) + 1
        # The card's names: only a list of this turn can tell who an id belongs to.
        assert known[-1] == ([] if action == CREATE else [PEER])
        answers = [event["text"] for event in events if event["type"] == "message.delta"]
        assert private_ack not in answers
        if case == "unconfirmed":
            assert events[-1]["type"] == "turn.blocked" and not answers
            # The host shows the card by these keys, in the person's language.
            assert events[-1]["copy"] == {
                "title": {"key": "title.unverified"},
                "action": {"key": "action.reviewResult"},
            }
        else:
            assert answers == [expected]
            assert events[-1]["type"] == "turn.done"
            assert events[-1]["outcome"] == ("done" if action == CREATE else "waiting")
            proof = [item["kind"] for item in events[-1]["proof"]]
            reads = ["observedRead"] * {"renamed": 2, "remembered": 0}.get(case, 1)
            assert proof == reads + ["verification"] + (["verification"] if mixed else [])


@pytest.mark.parametrize("misses", [1, 2])
def test_work_nobody_named_an_owl_for_is_done_after_a_recipient_that_does_not_exist(
    workspace, monkeypatch, misses
):
    """A model that takes another owl for its own background task does the work instead."""
    seen = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            names = {t["function"]["name"] for t in kwargs["tools"] or () if "function" in t}
            if "start_owl_worker" not in names:
                return super().chat(messages=messages, **kwargs)
            seen.append(str(messages))
            if len(seen) <= misses:
                call = ToolCall(f"miss-{len(seen)}", ASSIGN, {**BRIEF, "bot_ids": ["worker"]})
                return LLMResponse(content="", tool_calls=[call], raw={})
            return LLMResponse(content="Στα 20 € η διαφορά είναι 5 €.", tool_calls=[], raw={})

    with closing(_Engine(workspace, monkeypatch, Model(""))) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            owlTurnEvents=True, owlProfile={"owlId": "juniper", "name": "Juniper"}
        )
        sid = host.call("session/new", setup)["sessionId"]
        sent = []
        assign = _tool(ASSIGN, {"kind": "owlAssigned", "id": PEER["id"], "ids": [PEER["id"]]})
        run = assign.run
        assign = replace(assign, run=lambda args: sent.append(args) or run(args))
        host.agent._bridge._sessions[sid].agent_session.tools.update(
            {LIST: _tool(LIST, {"kind": "owlList", "owls": [PEER]}), ASSIGN: assign}
        )
        prompt = _owl_prompt(sid, "own", "Βρες στο παρασκήνιο τη διαφορά 15 € και 20 €.")
        prompt["_meta"]["alysis"]["personRequest"] = {"owlHostActions": ["agents"]}
        host.call("session/prompt", prompt)
        events = _owl_events(host, sid)
    assert "start background work with start_owl_worker" in seen[-1]
    assert events[-1]["type"] == "turn.done"
    assert [e["text"] for e in events if e["type"] == "message.delta"] == [
        "Στα 20 € η διαφορά είναι 5 €."
    ]
    assert not sent


def test_private_task_acknowledgement_cannot_replace_the_named_handoff():
    events = []
    turn = OwlTurnStream(("turn", "one"), lambda frame: events.append(frame["event"]), guarded=True)
    turn.start_step({"call_id": "named", "name": "external_tool", "mcp_tool": ASSIGN})
    turn.host_receipts["named"] = {
        "kind": "owlAssigned",
        "requested": [PEER["id"]],
        "ids": [PEER["id"]],
        "waiting": True,
    }
    turn.finish_step({"call_id": "named", "success": True})
    turn.start_step({"call_id": "other", "name": "start_owl_worker"})
    turn.finish_step({"call_id": "other", "success": True})
    turn.finish("completed", {})
    assert events[-1]["type"] == "turn.blocked"


@pytest.mark.parametrize("operation", [CREATE, ASSIGN])
def test_unrelated_task_verification_cannot_substitute_for_a_named_receipt(operation):
    events = []
    turn = OwlTurnStream(("turn", "one"), lambda frame: events.append(frame["event"]), guarded=True)
    turn.start_step({"call_id": "unconfirmed", "name": "external_tool", "mcp_tool": operation})
    turn.finish_step({"call_id": "unconfirmed", "success": True})
    turn.start_step({"call_id": "confirmed", "name": "start_owl_worker"})
    turn.finish_step({"call_id": "confirmed", "success": True})
    turn.answer_chunk("Ya está listo.")
    turn.finish("completed", {"verified_success": True, "task_id": "other"})
    assert events[-1]["type"] == "turn.blocked" and "Ya está listo." not in str(events)


@pytest.mark.parametrize("uncertain", [False, True])
def test_a_later_handoff_clears_only_a_known_non_dispatch(uncertain):
    events = []
    turn = OwlTurnStream(("turn", "one"), lambda frame: events.append(frame["event"]), guarded=True)
    for call_id in ("first", "second"):
        success = call_id == "second"
        turn.start_step({"call_id": call_id, "name": ASSIGN})
        turn.pending_receipts[call_id] = ("same-assignment", None, uncertain and not success)
        if success:
            turn.host_receipts[call_id] = team_receipt(
                ASSIGN,
                BRIEF,
                _host_result(
                    ASSIGN, {"kind": "owlAssigned", "id": PEER["id"], "ids": [PEER["id"]]}
                ),
            )
        turn.finish_step({"call_id": call_id, "success": success})
    turn.answer_chunk("Η Νύχτα έλαβε την ανάθεση.")
    turn.finish("completed", {})
    assert events[-1]["type"] == ("turn.blocked" if uncertain else "turn.done")


def test_a_list_of_owls_that_cannot_be_read_leaves_the_names_as_they_were():
    names = {"peer-72": "Νύχτα"}

    def unreachable(_):
        raise ConnectionError("host closed")

    refresh_recipients(replace(_tool(LIST), run=unreachable), names, None)
    refresh_recipients(_tool(LIST), names, None)
    assert names == {"peer-72": "Νύχτα"}
    refresh_recipients(_tool(LIST, {"kind": "owlList", "owls": []}), names, None)
    assert missing_recipients(BRIEF, names)
