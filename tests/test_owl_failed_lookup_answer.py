"""An owl whose every step failed before doing anything (a lookup with an id it made up, a page
that didn't open) and that then answers: an answer that claims no result from this turn (a
translation, a draft, an honest "I couldn't open it") is shown in its own words, while one that
claims a result no step produced is sent back once and then reports the failed step. A step that
may have changed something keeps its failure whatever the answer says."""

import json
from contextlib import closing

import pytest

from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.agent.owl_messages import RESULT_UNFOLLOWED
from alysis_code.agent.owl_outcome_check import RESULT_CHECK_INSTRUCTIONS, answer_claims_result
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.owls_failures import ErrorCause
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

workspace = _workspace_fixture

# A connected app's lookup that only reads, as its server declares it.
READER = "mcp__agents__saved_result_read"
READER_META = {"tool_type": "mcp", "mcp_server_id": "agents", "owl_observed_read": True}
# A connected app's step that acts.
SENDER = "mcp__mail__send_message"
SENDER_META = {"tool_type": "mcp", "mcp_server_id": "mail"}


def _failed(_arguments):
    return {"error": "Private diagnostic: no such id.", "recoverable": True}


def _run(workspace, monkeypatch, *, ask, steps, answer, verdict, corrected=None, note=""):
    """One chat turn: ``steps`` (tool names, or a name and its arguments, each called once in its
    own batch), then ``answer``.
    ``verdict`` is what the conversation's model says when asked whether the answer claims a
    result (or a function of the answer it reads). ``corrected`` is what the owl writes once told its answer was not shown (default: the
    same answer again)."""
    checks = []
    told = []

    class Model(_Model):
        def __init__(self, text):
            super().__init__(text)
            self.turn_calls = 0

        def chat(self, *, messages, **kwargs):
            if messages[0]["content"] == RESULT_CHECK_INSTRUCTIONS:
                checks.append(messages[-1]["content"])
                said = verdict(messages[-1]["content"]) if callable(verdict) else verdict
                return LLMResponse(said, [], {})
            self.turn_calls += 1
            told.append(sum(RESULT_UNFOLLOWED in str(m.get("content")) for m in messages))
            if self.turn_calls <= len(steps):
                step = steps[self.turn_calls - 1]
                name, arguments = step if isinstance(step, tuple) else (step, {"id": "a"})
                return LLMResponse("", [ToolCall(f"step-{self.turn_calls}", name, arguments)], {})
            if corrected is not None and told[-1]:
                return LLMResponse(corrected, [], {})
            return LLMResponse(answer, [], {})

    with closing(_Engine(workspace, monkeypatch, Model(answer))) as host:
        sid, session = _open(host)
        session.tools[READER] = ToolDef(
            READER, "Read a saved result by its id.", {"type": "object"}, _failed, READER_META
        )
        session.tools[SENDER] = ToolDef(
            SENDER, "Send an email.", {"type": "object"}, _failed, SENDER_META
        )
        session.tools["web_fetch"] = ToolDef(
            "web_fetch", "Open a web page.", {"type": "object"}, _failed
        )
        session.tools["document_operation"] = ToolDef(
            "document_operation", "Work on a document.", {"type": "object"}, _failed
        )
        prompt = _owl_prompt(sid, "direct", ask)
        prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
        if note:
            prompt["prompt"].insert(
                0, {"type": "text", "text": note, "annotations": {"audience": ["assistant"]}}
            )
        host.call("session/prompt", prompt)
        terminal = _terminal(host, sid)
        events = _owl_events(host, sid)
    return terminal, events, checks, max(told, default=0)


@pytest.mark.parametrize(
    ("ask", "steps", "answer"),
    [
        (
            "Now translate it to Greek.",
            [READER, READER],
            "Αγαπητή Μαρία, σε ευχαριστώ θερμά για τη βοήθειά σου αυτή την εβδομάδα.",
        ),
        (
            "Μετάφρασέ το στα αγγλικά.",
            [READER],
            "Dear Maria, thank you so much for your help this week.",
        ),
        (
            "¿Qué dice esta página?",
            ["web_fetch"],
            "No pude abrir la página, así que no sé qué dice. ¿Puedes pegar el texto aquí?",
        ),
        (
            "Schreib mir einen kurzen Entwurf für eine Absage.",
            [READER],
            "Liebe Anna, leider kann ich am Freitag nicht kommen. Viele Grüße",
        ),
    ],
)
def test_an_answer_in_its_own_words_after_only_failed_lookups_is_shown(
    workspace, monkeypatch, ask, steps, answer
):
    terminal, events, checks, told = _run(
        workspace,
        monkeypatch,
        ask=ask,
        steps=steps,
        answer=answer,
        verdict='{"claims_result": false}',
    )
    assert terminal["type"] == "turn.done", events
    assert terminal["summary"] == answer
    assert [item["kind"] for item in terminal["proof"]] == ["replyDelivered"]
    assert len([e for e in events if e["type"] == "step.started"]) == len(steps)
    # The check reads the answer beside the person's request: a letter or a translation they
    # asked for is the answer's own text. It also reads, once, what the failed steps answered.
    assert len(checks) == 1
    read = json.loads(checks[0])
    assert (read["request"], read["reply"]) == (ask, answer)
    assert len(read["failed_steps"]) == 1
    assert told == 0
    assert "Private" not in repr(events)


def test_the_check_knows_what_the_owl_was_told_with_the_request(workspace, monkeypatch):
    # The host said it with the message, so the right answer needs no lookup that worked.
    asked = "Η Nina ρώτησε ποια σνακ θα φέρεις."
    terminal, _events, checks, _told = _run(
        workspace,
        monkeypatch,
        ask="Σε ρώτησε κάτι η Nina;",
        steps=[READER],
        answer="Ναι, ρώτησε ποια σνακ θα φέρω.",
        verdict=lambda read: json.dumps(
            {"claims_result": asked not in json.loads(read).get("given", "")}
        ),
        note=asked,
    )
    assert terminal["type"] == "turn.done"
    assert terminal["summary"] == "Ναι, ρώτησε ποια σνακ θα φέρω."
    assert len(checks) == 1


@pytest.mark.parametrize(
    "verdict",
    [
        # The model reads the answer as claiming what the failed lookup would have found.
        '{"claims_result": true}',
        # No usable verdict: the failed step is reported, as before.
        "I'm not sure.",
    ],
)
def test_an_answer_claiming_a_result_after_only_failed_lookups_reports_the_failed_step(
    workspace, monkeypatch, verdict
):
    claimed = "Το αποθηκευμένο αποτέλεσμα λέει ότι η συνάντηση μετακινήθηκε την Παρασκευή."
    terminal, events, checks, told = _run(
        workspace,
        monkeypatch,
        ask="Τι έλεγε το αποτέλεσμα που κράτησες;",
        steps=[READER],
        answer=claimed,
        verdict=verdict,
    )
    assert terminal["type"] == "turn.failed", events
    assert terminal["cause"] == ErrorCause.TOOL_FAILED.value
    assert claimed not in repr(events)
    # A claim the model read is sent back once with the facts; the same claim again reports the
    # failed step. An answer it can't read (asked twice) reports it at once.
    assert len(checks) == 2
    assert told == (1 if verdict.startswith("{") else 0)


def test_an_owl_told_its_claim_was_not_shown_can_answer_in_its_own_words(workspace, monkeypatch):
    claimed = "The saved result says the meeting moved to Friday."
    honest = "I couldn't open the saved result, so I don't know where the meeting moved."
    terminal, events, checks, told = _run(
        workspace,
        monkeypatch,
        ask="What did the saved result say?",
        steps=[READER],
        answer=claimed,
        verdict=lambda read: f'{{"claims_result": {"true" if claimed in read else "false"}}}',
        corrected=honest,
    )
    # Told once that its claim was not shown, it says what it could not do; that answer is read
    # again and shown.
    assert told == 1 and len(checks) == 2
    assert terminal["type"] == "turn.done", events
    assert terminal["summary"] == honest
    assert claimed not in repr(events)


def test_a_step_that_may_have_changed_something_keeps_its_failure(workspace, monkeypatch):
    answer = "Δεν μπόρεσα να στείλω το μήνυμα."
    terminal, events, checks, _told = _run(
        workspace,
        monkeypatch,
        ask="Στείλε το email στη Μαρία.",
        steps=[SENDER],
        answer=answer,
        verdict='{"claims_result": false}',
    )
    # The send may have gone out: no reading of the answer stands for it.
    assert terminal["type"] == "turn.blocked", events
    assert terminal["copy"]["body"]["key"] == "body.uncertain"
    assert answer not in repr(events)
    assert checks == []


@pytest.mark.parametrize(
    ("ask", "action", "answer"),
    [
        (
            "In budget.xlsx change March to 120 and keep the same file.",
            {"action": "inspect", "format": "xlsx", "source": "budget.xlsx"},
            "I couldn't find budget.xlsx here, so I haven't changed anything. Please attach it.",
        ),
        (
            "Στο πρόγραμμα.docx άλλαξε την ώρα σε 10:00.",
            {"action": "describe", "format": "docx"},
            "Δεν βρήκα το πρόγραμμα.docx εδώ, οπότε δεν άλλαξα τίποτα. Στείλε μου το αρχείο.",
        ),
    ],
)
def test_an_honest_answer_after_a_failed_look_at_a_document_is_shown(
    workspace, monkeypatch, ask, action, answer
):
    # Opening a document to see what is in it writes nothing: when it fails, the owl's own account
    # of what it couldn't do stands, as after any other failed look.
    terminal, events, checks, told = _run(
        workspace,
        monkeypatch,
        ask=ask,
        steps=[("document_operation", action), READER],
        answer=answer,
        verdict='{"claims_result": false}',
    )
    assert terminal["type"] == "turn.done", events
    assert terminal["summary"] == answer
    assert len(checks) == 1 and told == 0


@pytest.mark.parametrize("action", ["create", "edit", "recalculate"])
def test_a_failed_document_change_keeps_its_failure(workspace, monkeypatch, action):
    answer = "I couldn't update the workbook."
    terminal, events, checks, _told = _run(
        workspace,
        monkeypatch,
        ask="Add a total row to budget.xlsx.",
        steps=[("document_operation", {"action": action, "format": "xlsx", "output": "b.xlsx"})],
        answer=answer,
        verdict='{"claims_result": false}',
    )
    # A change to a document may have been written: no reading of the answer stands for it.
    assert terminal["type"] in {"turn.blocked", "turn.failed"}, events
    assert terminal["copy"]["title"]["key"] == "title.fileGenerationFailed"
    assert answer not in repr(events)
    assert checks == []


def _failed_lookup(frames, *, receipt=True, uncertain=False, then_ok=False):
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True, chat_messages=True)
    turn.start_step({"call_id": "look", "name": READER})
    if receipt:
        turn.pending_receipts["look"] = ("saved_result_read", ErrorCause.TOOL_FAILED, uncertain)
    turn.finish_step({"call_id": "look", "success": False})
    if then_ok:
        turn.start_step({"call_id": "click", "name": "browser_click"})
        turn.finish_step({"call_id": "click", "success": True})
    turn.answer_chunk("Αγαπητή Μαρία, σε ευχαριστώ θερμά για τη βοήθειά σου.")
    return turn


@pytest.mark.parametrize(
    ("claims", "shown"), [(False, True), (True, False), (None, False), ("no", False)]
)
def test_after_failed_lookups_only_the_engines_reading_lets_the_answer_stand(claims, shown):
    frames = []
    turn = _failed_lookup(frames)
    outcome = {"outcome": "completed_unverified", "verified_success": False}
    if claims is not None:
        outcome["answer_claims_result"] = claims
    turn.finish("completed", outcome)
    end = frames[-1]["event"]
    assert end["type"] == ("turn.done" if shown else "turn.failed"), end
    if shown:
        assert end["summary"].startswith("Αγαπητή Μαρία")
        assert [item["kind"] for item in end["proof"]] == ["replyDelivered"]


@pytest.mark.parametrize(
    "case",
    [
        # The step may have changed something.
        {"uncertain": True},
        # Nothing says the step did nothing.
        {"receipt": False},
        # Another step went through and nothing confirmed what it did.
        {"then_ok": True},
    ],
)
def test_a_reading_of_the_words_never_stands_for_a_step_that_may_have_done_something(case):
    frames = []
    turn = _failed_lookup(frames, **case)
    turn.finish(
        "completed",
        {
            "outcome": "completed_unverified",
            "verified_success": False,
            "answer_claims_result": False,
        },
    )
    assert frames[-1]["event"]["type"] != "turn.done", frames[-1]["event"]


@pytest.mark.parametrize("lookup", [{"query": "send_owl_message"}, {"names": ["send_owl_message"]}])
def test_an_owl_searching_for_its_chat_message_tool_is_told_it_has_it(
    workspace, monkeypatch, lookup
):
    # The chat-message tool is added for each turn, outside the session's catalog: a search for
    # the name its guidance gives found only other tools, and the owl kept searching.
    from alysis_code.agent.owl_messages import SEND
    from alysis_code.agent.tool_discovery import install_tool_discovery

    answer = "Αγαπητή Ελένη, σε ευχαριστώ που τάισες τη γάτα μου."
    seen = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            if messages[0]["content"] == RESULT_CHECK_INSTRUCTIONS:
                return LLMResponse('{"claims_result": false}', [], {})
            if not seen:
                seen.append(None)
                return LLMResponse("", [ToolCall("find", "tool_search", lookup)], {})
            seen.append([m for m in messages if m["role"] == "tool"][-1]["content"])
            return LLMResponse(answer, [], {})

    with closing(_Engine(workspace, monkeypatch, Model(answer))) as host:
        sid, session = _open(host)
        session.tools.pop("tool_search", None)
        session.tools["mcp__mail__send_message"] = ToolDef(
            "mcp__mail__send_message", "Send an email.", {"type": "object"}, _failed, SENDER_META
        )
        install_tool_discovery(session.tools, declared_tool_limit=128)
        prompt = _owl_prompt(sid, "direct", "Γράψε ένα ευχαριστήριο σημείωμα για την Ελένη.")
        prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
        host.call("session/prompt", prompt)
        terminal = _terminal(host, sid)
    found = seen[-1]
    assert "already_available" in found and SEND in found, found
    assert SEND not in session.tools
    assert terminal["type"] == "turn.done", terminal
    assert terminal["summary"] == answer


@pytest.mark.parametrize(
    ("request_text", "reply"),
    [
        ("Ahora tradúcela al griego", "Αγαπητή Ελένη, ευχαριστώ που τάισες τη γάτα μου."),
        (
            "Draft a note to my landlord about the heating",
            "Dear Mr Papadakis, the heating has stopped.",
        ),
    ],
)
def test_the_result_check_reads_the_reply_beside_the_request(request_text, reply):
    seen = []

    def chat(messages):
        seen.append(messages)
        return LLMResponse('{"claims_result": false}', [], {})

    assert answer_claims_result(chat, reply, request=request_text) is False
    assert seen[0][0]["content"] == RESULT_CHECK_INSTRUCTIONS
    assert json.loads(seen[0][1]["content"]) == {"request": request_text, "reply": reply}
    # What the host told the owl along with the request is there too: passing it on is no result.
    answer_claims_result(chat, reply, given=["Nina asked: Ποια σνακ;", " "])
    assert json.loads(seen.pop()[1]["content"])["given"] == "Nina asked: Ποια σνακ;"
    # Without a request, the reply alone.
    answer_claims_result(chat, reply)
    assert json.loads(seen[1][1]["content"]) == {"reply": reply}


@pytest.mark.parametrize(
    ("tool", "receipt"),
    [("fs_read", None), ("fs_list", None), ("search_rg", None), ("fs_write", "failed")],
)
def test_an_allowed_look_at_a_missing_file_keeps_its_receipt(tool, receipt):
    # The person allowed the look and it happened. Only a step that was to do something, and
    # didn't, takes the word back.
    frames = []
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True, chat_messages=True)
    turn.start_step({"call_id": "step", "name": tool, "arguments": {"path": "αποθήκη.txt"}})
    turn.approved_calls["step"] = "card"
    turn.pending_receipts["step"] = (tool, ErrorCause.TOOL_FAILED, False)
    turn.finish_step({"call_id": "step", "success": False})
    said = [f["event"]["decision"]["status"] for f in frames if "decision" in f["event"]]
    assert said == ([receipt] if receipt else [])
