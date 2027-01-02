"""Rules the person wrote in their own words: who is asked, and what the host is told."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from test_acp_agent import (
    _ASKS_EVERY_TIME,
    _decide,
    _Host,
    _next_card,
    _owl_prompt,
    _tool_request,
)

from alysis_code.acp.owl_permission_rules import check_request, read_rules, step_of
from alysis_code.agent.action_approval import decide_action_approval
from alysis_code.agent.approval_review import parse_verdict
from alysis_code.agent.approval_rules import RuleReader
from alysis_code.llm.types import LLMResponse
from alysis_code.surface import ApprovalDecision, ApprovalRequest

MONEY = {"id": "r-money", "effect": "ask", "text": "Οτιδήποτε κοστίζει πάνω από 50 ευρώ"}
MARIA = {"id": "r-maria", "effect": "allow", "text": "给玛丽亚的回复"}


class _Client:
    """A model that gives the next answer, and keeps what it was asked."""

    model = "any-model"

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.asked: list[list[dict[str, Any]]] = []

    def chat(self, **call: Any) -> LLMResponse:
        self.asked.append(call["messages"])
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return LLMResponse(answer if isinstance(answer, str) else json.dumps(answer), [], {})

    def payload(self, call: int = -1) -> dict[str, Any]:
        return json.loads(self.asked[call][1]["content"])


def _reader(*answers: Any, seconds: float = 5.0) -> tuple[RuleReader, _Client]:
    client = _Client(*answers)
    reader = RuleReader(timeout_seconds=seconds)
    reader.bind(SimpleNamespace(client=client))
    return reader, client


def test_each_rule_gets_its_own_answer_about_the_exact_step() -> None:
    reader, client = _reader({"1": "no_match", "2": "match"})
    step = {"name": "Send email", "inputs": {"to": ["maria@example.test"], "text": "Ναι, στις 5"}}
    context = {"now": "Tuesday 09:10", "request": "Απάντησε στη Μαρία"}
    assert reader.matches([MONEY, MARIA], step, context) == {
        "r-money": "no_match",
        "r-maria": "match",
    }
    assert client.payload() == {
        "rules": {"1": MONEY["text"], "2": MARIA["text"]},
        "step": step,
        "context": context,
    }


@pytest.mark.parametrize(
    "answer",
    ["", "yes", "[1]", {"2": "match"}, {"1": "allow"}, {"1": ["match"]}, RuntimeError("offline")],
)
def test_a_rule_without_a_clear_answer_is_uncertain(answer: Any) -> None:
    reader, _ = _reader(answer)
    assert reader.matches([MONEY], {"name": "Pay"})["r-money"] == "uncertain"


def test_a_slow_model_or_a_step_too_long_to_read_is_uncertain() -> None:
    held = threading.Event()

    class Slow(_Client):
        def chat(self, **call: Any) -> LLMResponse:
            held.wait(5)
            return super().chat(**call)

    reader = RuleReader(timeout_seconds=0.1)
    reader.bind(SimpleNamespace(client=Slow({"1": "match"})))
    assert reader.matches([MARIA], {"name": "Pay"}) == {"r-maria": "uncertain"}
    held.set()
    reader, client = _reader({"1": "match"})
    assert reader.matches([MARIA], {"details": "ζ" * 40_000}) == {"r-maria": "uncertain"}
    assert client.asked == []


def test_a_step_names_its_action_and_the_inputs_of_the_tool_it_calls() -> None:
    label = {"server": "agents", "tool": "post_to_room", "name": "post to room"}
    inner = {"room": "Λανσάρισμα", "text": "hi"}
    payload = {"approval_kind": "mcp", "metadata": {"mcp_call_through": True}}
    step = step_of(payload, label, {"name": "post_to_room", "arguments": inner})
    assert step == {"kind": "mcp", **label, "inputs": inner}
    command = {"approval_kind": "shell_run", "preview": "python αναφορά.py", "metadata": {}}
    exact = {"server": "alysis", "tool": "9f3a", "name": "python αναφορά.py"}
    assert step_of(command, exact, {}) == {
        "kind": "shell_run",
        "name": "python αναφορά.py",
        "details": "python αναφορά.py",
    }


def _asked(rules: dict[str, Any], tool: str, *, server: str = "email", **more: Any) -> bool:
    arguments = more.pop("arguments", {"to": ["Νίκη <Niki@Example.test>"]})
    request = _tool_request(
        tool, server=server, arguments="\nargs:\n" + json.dumps(arguments), **more
    )
    return read_rules(rules).asks_first(request)


def test_an_action_the_person_listed_is_asked_about_also_through_another_tool() -> None:
    listed = {"askActions": [{"server": "email", "tool": "EMAIL_SAVE_DRAFT"}]}
    assert _asked(listed, "EMAIL_SAVE_DRAFT")
    assert not _asked(listed, "EMAIL_SEND_MESSAGE")
    assert not _asked(listed, "EMAIL_SAVE_DRAFT", server="notes")
    through = {"mcp_call_through": True, "mcp_called_tool": "EMAIL_SAVE_DRAFT"}
    assert _asked(listed, "use_tool", **through)
    whole_app = {"askActions": [{"server": "notes", "tool": "*"}]}
    assert _asked(whole_app, "save_note", server="notes")
    assert not _asked(whole_app, "save_note", server="other")


def test_a_listed_person_is_asked_about_and_nobody_else() -> None:
    send = {"server": "email", "tool": "EMAIL_SEND_MESSAGE", "to": ["niki@example.test"]}
    listed = {"askActions": [send]}
    assert _asked(listed, "EMAIL_SEND_MESSAGE")
    assert not _asked(listed, "EMAIL_SEND_MESSAGE", arguments={"to": ["b@example.test"]})
    # Who it goes to can't be read: the person sees it.
    assert _asked(listed, "EMAIL_SEND_MESSAGE", arguments={"thread": "t-1"})
    app = {"askActions": [{"server": "hub.post/hub", "tool": "SEND", "to": ["Νίκος@example.test"]}]}
    # A chat has no address, so whose it is can't be told: the person sees it.
    for call, asked in (
        ({"παραλήπτης": {"email": "ΝΊΚΟΣ@example.test"}}, True),
        ({"παραλήπτης": {"email": "b@example.test"}}, False),
        ({"chat_id": "C01", "text": "Έρχομαι"}, True),
    ):
        assert (
            _asked(app, "SEND", server="hub.post/hub", arguments=call, unverified_connector=True)
            is asked
        )


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {"rules": {}},
        {"rules": ["ask"]},
        {"rules": [{"id": "a", "effect": "deny", "text": "x"}]},
        {"rules": [{"id": "a", "effect": "ask", "text": "  "}]},
        {"rules": [{"id": "a", "effect": "ask", "text": "x" * 1_001}]},
        {"askActions": [{"server": "email"}]},
        {"askActions": [{"server": "email", "tool": "t", "to": "a@example.test"}]},
    ],
)
def test_malformed_rules_are_refused(value: Any) -> None:
    with pytest.raises(ValueError):
        read_rules(value)


def test_a_check_needs_at_least_one_rule_and_keeps_only_what_it_knows() -> None:
    with pytest.raises(ValueError):
        check_request({"rules": []})
    rules, context = check_request({"rules": [MONEY], "context": {"now": "9:00", "other": "x"}})
    assert rules == [{"id": MONEY["id"], "text": MONEY["text"]}]
    assert context == {"now": "9:00"}


def test_the_owl_reads_the_rules_in_the_persons_words_and_nothing_without_them() -> None:
    note = read_rules({"rules": [MONEY, MARIA]}).note()
    assert note.index("Ask first") < note.index(MONEY["text"]) < note.index("No need to ask")
    assert note.index("No need to ask") < note.index(MARIA["text"])
    assert "own computer" not in read_rules({"rules": [MARIA]}).note()
    assert read_rules({"askActions": [{"server": "email", "tool": "t"}]}).note() == ""


# --- "Approve for me": the reviewer decides, except about what the person listed ---


def _review(tmp_path, answer: dict[str, Any], rules: list[dict[str, str]] | None):
    from alysis_code.agent.approval_review import ApprovalReviewer
    from alysis_code.session_store import SessionStore

    client = _Client({"risk": "low", "user_authorization": "high", "reason": "Fine.", **answer})
    store = SessionStore(
        enabled=False,
        sessions_dir=tmp_path / "sessions",
        session_id="rules",
        cwd=str(tmp_path),
        repo_root=str(tmp_path),
    )
    store.append("user_message", {"content": "Agenda το"})
    reviewer = ApprovalReviewer(local_inspection=False)
    reviewer.bind(SimpleNamespace(client=client, store=store, person_ask_rules=rules))
    shown: list[ApprovalRequest] = []

    def ask(request: ApprovalRequest) -> ApprovalDecision:
        shown.append(request)
        return ApprovalDecision(allow=True)

    surface = SimpleNamespace(
        request_approval=ask, emit_approval_reviewed=lambda *_args, **_kwargs: None
    )
    decision = decide_action_approval(
        ApprovalRequest(kind="mcp", reason="Outside.", preview="p", command="c", metadata={}),
        mode="auto",
        root=tmp_path,
        surface=surface,
        can_ask_person=True,
        reviewer=reviewer,
    )
    assert decision.allow
    return shown, client


def test_the_reviewer_reads_the_persons_ask_rules_with_the_step_it_reviews(tmp_path) -> None:
    rules = read_rules({"rules": [MONEY, MARIA]}).ask_rules
    assert [rule["id"] for rule in rules] == ["r-money"]
    allow = {"decision": "allow"}
    shown, client = _review(tmp_path / "a", {**allow, "rule_matches": {"r-money": "match"}}, rules)
    assert shown[0].metadata["approval_review"]["rule"] == "r-money"
    assert client.payload()["approval_rules"] == rules and len(client.asked) == 1
    shown, _ = _review(tmp_path / "b", {**allow, "rule_matches": {"r-money": "no_match"}}, rules)
    assert shown == []
    shown, client = _review(tmp_path / "c", allow, None)
    assert shown == [] and "approval_rules" not in client.payload()


def test_a_verdict_names_the_rule_that_asked() -> None:
    rules = [{"id": "a", "effect": "ask"}, {"id": "b", "effect": "ask"}]

    def verdict(**matches: str):
        return parse_verdict(
            json.dumps(
                {
                    "decision": "allow",
                    "risk": "low",
                    "user_authorization": "high",
                    "reason": "Fine.",
                    "rule_matches": matches,
                }
            ),
            rules=rules,
        )

    assert (verdict(a="no_match", b="match").outcome, verdict(a="no_match", b="match").rule) == (
        "ask_person",
        "b",
    )
    assert verdict(a="uncertain", b="match").rule == "b"
    assert verdict(a="uncertain", b="no_match").rule == "a"
    assert verdict(a="no_match", b="no_match").rule == ""


# --- Over ACP ---


@pytest.fixture
def host_for(tmp_path, monkeypatch):
    hosts: list[_Host] = []

    def make(turn) -> _Host:
        hosts.append(_Host(tmp_path, monkeypatch, turn))
        return hosts[-1]

    yield make
    for host in hosts:
        host.close()


RULES = {
    "askActions": [{"server": "notes", "tool": "save_note"}],
    "rules": [MONEY, MARIA],
}


def _owl(host: _Host) -> str:
    meta = {"owlTurnEvents": True, "owlProfile": {"owlId": "juniper", "name": "Νόρα"}}
    params = {"cwd": str(host.workspace), "mcpServers": [], "_meta": {"alysis": meta}}
    return host.call("session/new", params)["sessionId"]


def _ask(host: _Host, session: str, turn_id: str, **alysis: Any) -> int:
    params = _owl_prompt(session, turn_id, "Συνέχισε")
    params["_meta"]["alysis"]["owlTurn"].update(decisionCards=1, permissions=1)
    params["_meta"]["alysis"].update(alysis)
    return host.request("session/prompt", params)


def test_a_listed_action_reaches_the_person_where_the_reviewer_would_decide(host_for) -> None:
    standing = []

    def turn(session, message, token):
        for tool in ("save_note", "rename_note"):
            asked = session.surface.standing_approval(_tool_request(tool, server="notes"))
            standing.append(asked.outcome if asked else None)
        standing.append([rule["id"] for rule in session.person_ask_rules or []])
        standing.append([part for part in session.context_messages or [] if MONEY["text"] in part])
        return 0

    host = host_for(turn)
    session = _owl(host)
    prompt = _ask(host, session, "one", permissionRules=RULES)
    host.out.wait_for(lambda m: m.get("id") == prompt)
    assert standing[:3] == ["ask_person", None, ["r-money"]]
    assert len(standing[3]) == 1
    # The list holds for the turn it came with: the next one brings its own.
    standing.clear()
    prompt = _ask(host, session, "two")
    host.out.wait_for(lambda m: m.get("id") == prompt)
    assert standing == [None, None, [], []]


def test_a_host_asks_which_rules_cover_an_open_card(host_for) -> None:
    client = _Client({"1": "match"}, {"1": "uncertain"})

    def turn(session, message, token):
        session.client = client
        request = _tool_request(
            "EMAIL_SEND_MESSAGE",
            server="email",
            arguments='\nargs:\n{"to": ["maria@example.test"], "text": "Τα λέμε"}',
            **{**_ASKS_EVERY_TIME, "destructive": True},
        )
        session.surface.request_approval(request)
        return 0

    host = host_for(turn)
    session = _owl(host)
    prompt = _ask(host, session, "check", permissionRules=RULES)
    card = _next_card(host)
    call = {
        "sessionId": session,
        "approvalId": card["approvalId"],
        "rules": [{"id": MARIA["id"], "text": MARIA["text"]}],
        "context": {"now": "Tuesday 09:10"},
    }
    assert host.call("_alysis/permissions/check", call) == {"matches": {"r-maria": "match"}}
    step = client.payload()["step"]
    assert step["server"] == "email" and step["inputs"]["to"] == ["maria@example.test"]
    assert host.call("_alysis/permissions/check", call) == {"matches": {"r-maria": "uncertain"}}
    # The card is still the person's to answer: a check decides nothing.
    assert _decide(host, session, "check", card, "allowOnce") == {"accepted": True}
    host.out.wait_for(lambda m: m.get("id") == prompt)
    late = host.request("_alysis/permissions/check", call)
    refused = host.out.wait_for(lambda m: m.get("id") == late)
    assert "error" in refused


def test_a_host_with_malformed_rules_gets_no_turn(host_for) -> None:
    host = host_for(lambda *_args: 0)
    prompt = _ask(host, _owl(host), "bad", permissionRules={"rules": "ask"})
    reply = host.out.wait_for(lambda m: m.get("id") == prompt)
    assert "error" in reply
