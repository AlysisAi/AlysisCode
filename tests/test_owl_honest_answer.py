"""An owl that said it would start on something and then found no way to do it: its own honest
answer is shown, while an answer that claims a result no step showed keeps the host's card."""

import json
from contextlib import closing
from types import SimpleNamespace

import pytest

from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.agent.owl_messages import RESULT_UNFOLLOWED, SEND
from alysis_code.agent.owl_outcome_check import (
    RESULT_CHECK_INSTRUCTIONS,
    OutcomeCheckUnavailable,
    answer_claims_result,
)
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

workspace = _workspace_fixture

HONEST = [
    (
        "Look at the files in your Library.",
        "I'll look for your Library.",
        "I couldn't find a way to see your Library from here, so I didn't open or make any file. "
        "You can open it from the Library tab and tell me the file's name.",
    ),
    (
        "Δες τα αρχεία στη Βιβλιοθήκη σου.",
        "Ψάχνω τη Βιβλιοθήκη σου.",
        "Δεν βρήκα τρόπο να δω τη Βιβλιοθήκη σου από εδώ, οπότε δεν άνοιξα ούτε έφτιαξα αρχείο.",
    ),
    (
        "Öffne die Datei aus deiner Bibliothek.",
        "Ich suche deine Bibliothek.",
        "Ich habe keinen Weg gefunden, deine Bibliothek zu öffnen. Ich habe nichts geändert.",
    ),
]


def _run(
    workspace, monkeypatch, *, ask, note, answer, verdict, ack=True, search=True, corrected=None
):
    """One chat turn: an opening note and a search of its own tools (no step), then ``answer``.
    ``ack`` and ``search`` leave out the note or the search.
    ``verdict`` is what the conversation's model says when asked whether it claims a result.
    ``corrected`` is what the owl does once told its answer was not shown (default: the same
    answer again)."""
    checks = []
    told = []

    class Model(_Model):
        def __init__(self, text):
            super().__init__(text)
            self.turn_calls = 0

        def chat(self, *, messages, **kwargs):
            if messages[0]["content"] == RESULT_CHECK_INSTRUCTIONS:
                checks.append(messages[-1]["content"])
                read = verdict(checks[-1]) if callable(verdict) else verdict
                return LLMResponse(read, [], {})
            self.turn_calls += 1
            told.append(sum(RESULT_UNFOLLOWED in str(m.get("content")) for m in messages))
            if self.turn_calls == 1 and (ack or search):
                steps = [ToolCall("note", SEND, {"kind": "ack", "text": note})] if ack else []
                if search:
                    steps.append(ToolCall("find", "tool_search", {"query": "library files"}))
                return LLMResponse("", steps, {})
            if corrected is not None and told[-1]:
                return corrected(self.turn_calls)
            return LLMResponse(answer, [], {})

    with closing(_Engine(workspace, monkeypatch, Model(answer))) as host:
        sid, session = _open(host)
        session.tools["tool_search"] = ToolDef(
            "tool_search", "Search your tools.", {"type": "object"}, lambda _: {"tools": []}
        )
        session.tools["library_list"] = ToolDef(
            "library_list",
            "List the files in your Library.",
            {"type": "object"},
            lambda _: {"files": ["notes.txt", "plan.md", "budget.xlsx"]},
        )
        prompt = _owl_prompt(sid, "direct", ask)
        prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
        host.call("session/prompt", prompt)
        terminal = _terminal(host, sid)
        events = _owl_events(host, sid)
    return terminal, events, checks, max(told, default=0)


@pytest.mark.parametrize(("ask", "note", "answer"), HONEST)
def test_an_honest_answer_after_an_opening_note_is_shown(workspace, monkeypatch, ask, note, answer):
    terminal, events, checks, told = _run(
        workspace,
        monkeypatch,
        ask=ask,
        note=note,
        answer=answer,
        verdict='{"claims_result": false}',
    )
    assert terminal["type"] == "turn.done", events
    assert terminal["summary"] == answer
    messages = [(e["kind"], e["text"]) for e in events if e["type"] == "message.delta"]
    assert messages == [("ack", note), ("final", answer)]
    assert len(checks) == 1 and answer in checks[0]
    assert not [e for e in events if e["type"] == "step.started"]


@pytest.mark.parametrize(
    "verdict",
    [
        # The model reads the answer as claiming a result no step showed.
        '{"claims_result": true}',
        # No usable verdict: the answer keeps the card, as before.
        "I'm not sure.",
    ],
)
def test_an_answer_claiming_a_result_after_only_an_opening_note_keeps_the_card(
    workspace, monkeypatch, verdict
):
    claimed = "Η Βιβλιοθήκη σου έχει τρία αρχεία και έφτιαξα το τέταρτο."
    terminal, events, checks, told = _run(
        workspace,
        monkeypatch,
        ask="Δες τη Βιβλιοθήκη σου και φτιάξε ένα αρχείο.",
        note="Ψάχνω τη Βιβλιοθήκη σου.",
        answer=claimed,
        verdict=verdict,
    )
    assert terminal["type"] == "turn.blocked", events
    assert terminal["copy"]["title"]["key"] == "title.unverified"
    assert claimed not in repr(events)
    # A claim the model read is answered once with the facts; the same claim again keeps the card.
    # An answer it can't read keeps the card at once.
    assert len(checks) == 2
    assert told == (1 if verdict.startswith("{") else 0)


@pytest.mark.parametrize(
    ("ask", "note", "claimed", "found"),
    [
        (
            "Show me what's in your Library.",
            "I'll look in your Library.",
            "Your Library has notes, a plan and a budget.",
            "Your Library has notes.txt, plan.md and budget.xlsx.",
        ),
        (
            "Δείξε μου τι έχει η Βιβλιοθήκη σου.",
            "Κοιτάζω τη Βιβλιοθήκη σου.",
            "Η Βιβλιοθήκη σου έχει σημειώσεις, ένα σχέδιο και έναν προϋπολογισμό.",
            "Η Βιβλιοθήκη σου έχει τα notes.txt, plan.md και budget.xlsx.",
        ),
    ],
)
def test_an_owl_told_its_claim_was_not_shown_can_take_the_step(
    workspace, monkeypatch, ask, note, claimed, found
):
    def corrected(calls):
        if calls == 3:
            return LLMResponse("", [ToolCall("list", "library_list", {})], {})
        return LLMResponse(found, [], {})

    terminal, events, checks, told = _run(
        workspace,
        monkeypatch,
        ask=ask,
        note=note,
        answer=claimed,
        verdict='{"claims_result": true}',
        corrected=corrected,
    )
    assert told == 1
    assert len(checks) == 1
    assert len([e for e in events if e["type"] == "step.started"]) == 1, events
    assert terminal["type"] == "turn.done", events
    assert terminal["summary"] == found
    assert claimed not in repr(events)


@pytest.mark.parametrize(
    ("ask", "note", "claimed", "honest"),
    [
        (
            "The Schmidts cancelled.",
            "I'll update the bookings.",
            "I updated the booking sheet.",
            "Without the Schmidts, 140 euros are left. I haven't changed the sheet.",
        ),
        (
            "Οι Schmidt ακύρωσαν.",
            "Ενημερώνω τις κρατήσεις.",
            "Ενημέρωσα το φύλλο με τις κρατήσεις.",
            "Χωρίς τους Schmidt μένουν 140 ευρώ. Δεν άλλαξα το φύλλο.",
        ),
    ],
)
def test_an_owl_told_its_note_went_unfollowed_is_still_told_about_a_claim(
    workspace, monkeypatch, ask, note, claimed, honest
):
    """Its first draft came with no step after its opening note, so it was sent back for that. The
    claim in its next draft is told apart, instead of leaving the person with a card and no words."""
    terminal, events, checks, told = _run(
        workspace,
        monkeypatch,
        ask=ask,
        note=note,
        answer=claimed,
        verdict=lambda reply: json.dumps({"claims_result": claimed in reply}),
        search=False,
        corrected=lambda _calls: LLMResponse(honest, [], {}),
    )
    assert told == 1 and len(checks) == 2
    assert terminal["type"] == "turn.done", events
    assert terminal["summary"] == honest
    assert claimed not in repr(events)


def test_an_answer_with_no_opening_note_and_no_tool_search_needs_no_check(workspace, monkeypatch):
    _ask, _note, answer = HONEST[0]
    terminal, events, checks, _told = _run(
        workspace,
        monkeypatch,
        ask=_ask,
        note=_note,
        answer=answer,
        verdict='{"claims_result": true}',
        ack=False,
        search=False,
    )
    assert terminal["type"] == "turn.done", events
    assert terminal["summary"] == answer
    assert checks == []


@pytest.mark.parametrize(
    ("ask", "claimed"),
    [
        ("Please stop showing your screen.", "I've stopped sharing my screen."),
        ("Σταμάτα να δείχνεις την οθόνη σου.", "Σταμάτησα να δείχνω την οθόνη μου."),
    ],
)
def test_an_answer_claiming_a_result_after_only_a_tool_search_is_sent_back_then_keeps_the_card(
    workspace, monkeypatch, ask, claimed
):
    terminal, events, checks, told = _run(
        workspace,
        monkeypatch,
        ask=ask,
        note="",
        answer=claimed,
        verdict='{"claims_result": true}',
        ack=False,
    )
    assert told == 1 and len(checks) == 2
    assert terminal["type"] == "turn.blocked", events
    assert terminal["copy"]["title"]["key"] == "title.unverified"
    assert claimed not in repr(events)


def test_an_honest_answer_after_only_a_tool_search_is_shown(workspace, monkeypatch):
    ask, _note, answer = HONEST[1]
    terminal, events, checks, told = _run(
        workspace,
        monkeypatch,
        ask=ask,
        note="",
        answer=answer,
        verdict='{"claims_result": false}',
        ack=False,
    )
    assert terminal["type"] == "turn.done", events
    assert terminal["summary"] == answer
    assert len(checks) == 1 and told == 0


def _acked(frames, *, step=None):
    turn = OwlTurnStream(
        ("turn", "owl"), frames.append, guarded=True, chat_messages=True, requires_opening=True
    )
    turn.progress_note({"kind": "ack", "text": "I’ll look for your Library."})
    if step is not None:
        turn.start_step({"call_id": "act", "name": step})
        turn.finish_step({"call_id": "act", "success": True})
    turn.answer_chunk("I couldn’t find a way to see your Library, so I made no file.")
    return turn


@pytest.mark.parametrize(
    ("claims", "shown"), [(False, True), (True, False), (None, False), ("no", False)]
)
def test_only_the_engines_reading_of_no_claimed_result_lets_the_answer_stand(claims, shown):
    frames = []
    turn = _acked(frames)
    outcome = {"outcome": "completed_unverified", "verified_success": False}
    if claims is not None:
        outcome["answer_claims_result"] = claims
    turn.finish("completed", outcome)
    end = frames[-1]["event"]
    assert (end["type"] == "turn.done") is shown, end
    if shown:
        assert end["summary"].startswith("I couldn’t find a way")
        assert [item["kind"] for item in end["proof"]] == ["replyDelivered"]


def test_a_reading_of_the_words_never_stands_for_a_step_that_changed_something():
    # A click no look confirmed still needs checking, whatever the answer says.
    frames = []
    turn = _acked(frames, step="browser_click")
    turn.finish(
        "completed",
        {
            "outcome": "completed_unverified",
            "verified_success": False,
            "answer_claims_result": False,
        },
    )
    assert frames[-1]["event"]["type"] == "turn.blocked"


def _reply(content, tool_calls=()):
    return SimpleNamespace(content=content, tool_calls=list(tool_calls))


@pytest.mark.parametrize(
    ("content", "claims"),
    [
        ('{"claims_result": false}', False),
        ('```json\n{"claims_result": true}\n```', True),
        ('<think>The reply says it failed.</think>{"claims_result": false}', False),
    ],
)
def test_the_result_check_reads_the_models_verdict(content, claims):
    seen = []

    def chat(messages):
        seen.append(messages)
        return _reply(content)

    draft = "Δεν βρήκα τρόπο να δω τη Βιβλιοθήκη σου."
    assert answer_claims_result(chat, draft) is claims
    assert seen[0][0]["content"] == RESULT_CHECK_INSTRUCTIONS
    assert draft in seen[0][1]["content"]


def test_the_result_check_reads_what_the_failed_steps_answered():
    seen = []

    def chat(messages):
        seen.append(json.loads(messages[1]["content"]))
        return _reply('{"claims_result": false}')

    damaged = "This file is damaged or incomplete, so it can't be opened."
    answer_claims_result(chat, "Το αρχείο είναι κατεστραμμένο.", failed_steps=[damaged, "x" * 900])
    answer_claims_result(chat, "Το αρχείο είναι κατεστραμμένο.")
    assert seen[0]["failed_steps"] == [damaged, "x" * 600]
    assert "failed_steps" not in seen[1]


def test_the_result_check_asks_once_more_then_gives_up():
    answers = iter([_reply("", [object()]), _reply("no json"), _reply('{"claims_result": false}')])
    with pytest.raises(OutcomeCheckUnavailable):
        answer_claims_result(lambda _messages: next(answers), "I couldn't find it.")
    answers = iter([RuntimeError("busy"), _reply('{"claims_result": false}')])

    def flaky(_messages):
        item = next(answers)
        if isinstance(item, Exception):
            raise item
        return item

    assert answer_claims_result(flaky, "No encontré la forma de abrirla.") is False


def test_a_draft_with_nothing_shareable_is_never_sent_to_the_check():
    calls = []
    with pytest.raises(OutcomeCheckUnavailable):
        answer_claims_result(lambda m: calls.append(m), "   ")
    assert calls == []
