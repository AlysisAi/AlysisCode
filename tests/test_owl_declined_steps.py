"""A person says no to a step: the owl runs no other step, and still says what it found.

Real ACP, session and file tools. Only the model is simulated.
"""

from __future__ import annotations

import json
import time
from contextlib import closing

import pytest

from alysis_code.agent.owl_messages import NOTE_UNFOLLOWED, RESULT_UNFOLLOWED
from alysis_code.agent.owl_outcome_check import (
    OUTCOME_CHECK_INSTRUCTIONS,
    REPLY_AGAIN,
    RESULT_CHECK_INSTRUCTIONS,
    StepClaim,
    UnconfirmedStep,
    outcome_feedback,
)
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent.turn.core import OWL_STEP_DECLINED
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _decide, _owl_events, _owl_prompt
from tests.test_acp_owl_reload import setup
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace

READ = ("fs_read", {"path": "笔记.txt"})
DELETE = ("fs_delete", {"path": "笔记.txt"})
WRITE = ("fs_write", {"path": "άλλο.txt", "content": "δύο\n"})
ANSWER = "Οι σημειώσεις λένε «one». Δεν διέγραψα το αρχείο."


class _Owl(_Model):
    """Plays ``turns``: a list of calls made together, or the text of an answer."""

    def __init__(self, *turns) -> None:
        super().__init__(ANSWER)
        self.turns = list(turns)
        self.claims: set[str] = set()
        self.checked: list[list[dict]] = []
        self.serial = 0

    def chat(self, *, messages, **_kwargs):
        if messages[0]["content"] == OUTCOME_CHECK_INSTRUCTIONS:
            evidence = json.loads(messages[1]["content"])
            self.checked.append(evidence["steps"])
            claims = evidence["draft_reply"] in self.claims
            verdict = [
                {"id": step["id"], "claims_done": claims, "sentence": None}
                for step in evidence["steps"]
            ]
            return LLMResponse(content=json.dumps({"steps": verdict}), tool_calls=[], raw={})
        if messages[0]["content"] == RESULT_CHECK_INSTRUCTIONS:
            return LLMResponse(content='{"claims_result": false}', tool_calls=[], raw={})
        self.requests.append(json.loads(json.dumps(messages)))
        turn = self.turns.pop(0) if self.turns else self.reply
        if isinstance(turn, str):
            return LLMResponse(content=turn, tool_calls=[], raw={})
        calls = []
        for name, arguments in turn:
            self.serial += 1
            calls.append(ToolCall(f"step-{self.serial}", name, arguments))
        return LLMResponse(content="", tool_calls=calls, raw={})


@pytest.fixture(autouse=True)
def note(workspace, monkeypatch):
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")
    path = workspace / "笔记.txt"
    path.write_text("one\n", encoding="utf-8")
    return path


def _refuse(engine, *, cards: bool, ask: str = "Διάβασε τις σημειώσεις και σβήσ' τες.", tools=None):
    """Send one request, say no to everything it asks, and return its events and the asks."""
    sid = engine.call("session/new", setup(engine))["sessionId"]
    engine.call("session/set_mode", {"sessionId": sid, "modeId": "auto"})
    if tools:
        # The session's tools are there once its first turn has run.
        engine.call("session/prompt", _owl_prompt(sid, "first", "Γεια"))
        engine.agent._owl_activity.engine_sessions[sid].tools.update(tools)
    params = _owl_prompt(sid, "turn", ask)
    if cards:
        params["_meta"]["alysis"]["owlTurn"]["decisionCards"] = 1
    request = engine.request("session/prompt", params)
    asked: set = set()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        for event in _owl_events(engine, sid) if cards else ():
            if event["type"] == "approval.requested" and event["approvalId"] not in asked:
                asked.add(event["approvalId"])
                assert _decide(engine, sid, "turn", event, "deny") == {"accepted": True}
        for message in list(engine.out.messages):
            if message.get("method") == "session/request_permission":
                if message["id"] not in asked:
                    asked.add(message["id"])
                    no = next(o for o in message["params"]["options"] if o["kind"] == "reject_once")
                    outcome = {"outcome": "selected", "optionId": no["optionId"]}
                    reply = {"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome}}
                    engine._to_agent.write(json.dumps(reply) + "\n")
                    engine._to_agent.flush()
            elif message.get("id") == request and "method" not in message:
                assert "error" not in message, message
                return _owl_events(engine, sid), asked
        time.sleep(0.02)
    raise AssertionError("The turn did not end.")


def _texts(events) -> list[str]:
    return [e["text"] for e in events if e["type"] == "message.delta" and e["kind"] != "ack"]


@pytest.mark.parametrize("cards", [True, False], ids=["card", "plain-request"])
@pytest.mark.parametrize(
    ("ask", "answer"),
    [
        ("Διάβασε τις σημειώσεις και σβήσ' τες.", ANSWER),
        ("Read the notes and delete them.", "The notes say “one”. I left the file."),
        ("读一下笔记，然后删除。", "笔记里写着“one”。文件没有删除。"),
    ],
)
def test_after_a_no_the_owl_takes_no_step_and_says_what_it_found(
    workspace, monkeypatch, note, cards, ask, answer
):
    # The write behind the refused step in the same batch never runs, nor asks.
    owl = _Owl([READ], [DELETE, WRITE], answer)
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        events, asked = _refuse(engine, cards=cards, ask=ask)
    assert len(asked) == 1
    assert note.read_text(encoding="utf-8") == "one\n"
    assert not (workspace / "άλλο.txt").exists()
    assert _texts(events) == [answer]
    assert events[-1]["type"] == "turn.blocked"
    assert events[-1]["copy"]["title"]["key"] == "title.actionNotApproved"
    assert any(OWL_STEP_DECLINED in str(m["content"]) for m in owl.requests[-1])
    # Every call of the batch has its result, as a provider requires.
    results = [m["tool_call_id"] for m in owl.requests[-1] if m["role"] == "tool"]
    assert results == ["step-1", "step-2", "step-3"]


def test_the_note_about_a_no_is_gone_from_the_next_turn(workspace, monkeypatch, note):
    owl = _Owl([DELETE], ANSWER, "Die Hauptstadt ist Wien.")
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        _refuse(engine, cards=True)
        assert any(OWL_STEP_DECLINED in str(m["content"]) for m in owl.requests[-1])
        [sid] = {
            m["params"]["sessionId"]
            for m in engine.out.messages
            if m.get("method") == "session/update"
        }
        engine.call("session/prompt", _owl_prompt(sid, "next", "Was ist die Hauptstadt?"))
        assert not any(OWL_STEP_DECLINED in str(m["content"]) for m in owl.requests[-1])
        assert _texts(_owl_events(engine, sid))[-1] == "Die Hauptstadt ist Wien."


@pytest.mark.parametrize("cards", [True, False], ids=["card", "plain-request"])
def test_a_call_made_after_a_no_never_runs(workspace, monkeypatch, note, cards):
    owl = _Owl([DELETE], [WRITE], ANSWER)
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        events, asked = _refuse(engine, cards=cards)
    assert len(asked) == 1 and note.exists()
    assert not (workspace / "άλλο.txt").exists()
    assert _texts(events) == [ANSWER]


def test_an_owl_that_only_calls_tools_after_a_no_ends_without_one(workspace, monkeypatch, note):
    owl = _Owl([DELETE], [WRITE], [WRITE], [WRITE])
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        events, asked = _refuse(engine, cards=True)
    assert len(asked) == 1 and note.exists() and len(owl.turns) == 1
    assert not (workspace / "άλλο.txt").exists()
    assert _texts(events) == []
    assert events[-1]["copy"]["title"]["key"] == "title.actionNotApproved"


@pytest.mark.parametrize("corrected", [True, False])
def test_an_answer_never_says_the_refused_step_happened(workspace, monkeypatch, note, corrected):
    claim = "Διέγραψα το αρχείο."
    owl = _Owl([READ], [DELETE], claim, *([ANSWER] if corrected else [claim] * 5))
    owl.claims = {claim}
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        events, _ = _refuse(engine, cards=True)
    assert note.exists()
    assert owl.checked and {step["tool"] for step in owl.checked[0]} == {"fs_delete"}
    assert claim not in json.dumps(events, ensure_ascii=False)
    assert _texts(events) == ([ANSWER] if corrected else [])
    assert events[-1]["copy"]["title"]["key"] == "title.actionNotApproved"


@pytest.mark.parametrize("final", [True, False])
def test_an_owl_told_to_reply_again_knows_the_person_saw_nothing_of_its_draft(final):
    # Without it, the next reply points at a list "above" that only the owl can see.
    step = UnconfirmedStep("s", "fs_write", "refused_not_done")
    claim = StepClaim(id="s", claims_done=True, sentence="Gespeichert.")
    for told in (
        outcome_feedback([claim], [step], final=final),
        NOTE_UNFOLLOWED,
        RESULT_UNFOLLOWED,
    ):
        assert told.endswith(REPLY_AGAIN)


def test_a_file_finished_before_a_no_is_in_the_chat(workspace, monkeypatch, note):
    """The answer names it, and the owl may take no step any more to put it there."""
    attached: list[dict] = []
    name = "mcp__agents__attach_file"

    def attach(arguments):
        attached.append(arguments)
        return {"content": [{"type": "text", "text": "Attached."}]}

    metadata = {"tool_type": "mcp", "mcp_server_id": "agents", "host_mcp_tool": "attach_file"}
    answer = "Η λίστα είναι στο άλλο.txt. Δεν διέγραψα τις σημειώσεις."
    path = str(workspace / "άλλο.txt")
    owl = _Owl("Γεια σου.", [WRITE], [DELETE], answer)
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        events, _ = _refuse(
            engine,
            cards=True,
            tools={name: ToolDef(name, name, {"type": "object"}, attach, metadata=metadata)},
        )
    assert _texts(events) == ["Γεια σου.", answer]
    assert attached == [{"path": path}]
