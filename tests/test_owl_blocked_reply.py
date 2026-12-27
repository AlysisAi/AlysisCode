"""A blocked turn can explain its blocker without becoming a successful action."""

from contextlib import closing

import pytest

from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.owls_failures import ErrorCause
from alysis_code.run_outcome import task_outcome_record
from tests.test_acp_agent import _owl_events, _owl_prompt, _voice_session
from tests.test_acp_agent import host_for as _host_fixture
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal
from tests.test_owls_failures import _turn_event_validator

host_for = _host_fixture
workspace = _workspace_fixture


@pytest.mark.parametrize(
    ("answer", "read"),
    [
        ("Ich brauche noch die zweite Seite.", False),
        ("Λείπει η δεύτερη σελίδα.", True),
        ("还需要第二页。", False),
        ("I can only see the first page.", True),
        (
            "I stopped because the site asked for a human check. "
            "You can take control of your computer to pass it yourself.",
            True,
        ),
    ],
)
def test_blocked_acp_reply_is_one_screened_message(host_for, answer, read):
    def turn(session, message, token):
        surface = session.surface
        if read:
            surface.emit_owl_progress_note("ack", "…")
            surface.emit_tool_call_started("lookup", "fs_read", "{}")
            surface.emit_tool_call_completed("lookup", True, "ok")
        surface.emit_message_delta(answer[:3])
        surface.emit_message_delta(answer[3:])
        surface.emit_message_end(answer)
        session.last_turn_outcome = task_outcome_record(exit_code=0, reason="blocked")
        return 0

    host = host_for(turn)
    sid = _voice_session(host)
    response = host.call("session/prompt", _owl_prompt(sid, "pages", "1 + 2"))
    assert response["_meta"]["alysis"]["finish"]["status"] == "blocked"
    events = _owl_events(host, sid)
    validator = _turn_event_validator()
    for event in events:
        validator.validate(event)
    assert events[-1]["type"] == "turn.blocked"
    assert "proof" not in events[-1] and answer not in repr(events[-1])
    messages = [e for e in events if e["type"].startswith("message.")]
    assert [(e["kind"], e["text"]) for e in messages if e["type"] == "message.delta"] == (
        [("ack", "…"), ("final", answer)] if read else [("reply", answer)]
    )
    assert [e["type"] for e in messages] == ["message.delta", "message.done"] * (1 + read)
    assert messages[-2]["messageId"] == messages[-1]["messageId"]
    assert messages[-1]["seq"] < events[-1]["seq"]
    assert not any(u["sessionUpdate"] == "agent_message_chunk" for u in host.updates(sid))


@pytest.mark.parametrize("operation", ["failed", "uncertain", "unverified", "pending", "refused"])
def test_blocked_acp_turn_cannot_claim_a_write(host_for, operation):
    answer = "已完成。"

    def turn(session, message, token):
        surface = session.surface
        surface.emit_tool_call_started("change", "fs_write", "{}")
        if operation in {"failed", "uncertain", "refused"}:
            surface.emit_owl_tool_receipt(
                "change",
                "fs_write",
                ErrorCause.TOOL_FAILED.value,
                operation == "uncertain",
                {"kind": "notPerformed"} if operation == "refused" else None,
            )
        if operation != "pending":
            surface.emit_tool_call_completed("change", operation == "unverified", "ok")
        surface.emit_message_end(answer)
        session.last_turn_outcome = task_outcome_record(exit_code=0, reason="blocked")
        return 0

    host = host_for(turn)
    sid = _voice_session(host)
    host.call("session/prompt", _owl_prompt(sid, "write", "保存。"))
    events = _owl_events(host, sid)
    assert events[-1]["type"] in {"turn.blocked", "turn.failed"}
    assert answer not in repr(host.updates(sid))
    assert not any(e["type"].startswith("message.") for e in events)


@pytest.mark.parametrize(
    ("status", "reason", "code"),
    [
        ("completed", "approval_declined", 0),
        ("completed", "prompt_blocked", 0),
        ("completed", "blocked", 1),
        ("completed", "output_token_limit", 0),
        ("completed", "cancelled", 0),
        ("cancelled", "blocked", 0),
        ("failed", "blocked", 1),
        ("completed", "provider_failure", 1),
    ],
)
def test_rejected_failed_and_unfinished_turns_do_not_publish_drafts(status, reason, code):
    events = []
    turn = OwlTurnStream(("first", "juniper"), lambda f: events.append(f["event"]), guarded=True)
    turn.answer_chunk("Εσωτερικό προσχέδιο.")
    turn.finish(status, task_outcome_record(exit_code=code, reason=reason))
    assert events[-1]["type"] in {"turn.failed", "turn.stopped", "turn.blocked"}
    assert "προσχέδιο" not in repr(events)
    assert not any(e["type"].startswith("message.") for e in events)


@pytest.mark.parametrize(
    "raw",
    [
        "Traceback (most recent call last):\nRuntimeError: Private detail",
        "[OWL_NO_CHANGES]",
        "тук [OWL_NO_CHANGES]",
        "Private detail тук",
        '{"turnId":"тук","message":"Private detail"}',
    ],
)
def test_screened_blocker_never_substitutes_a_handoff_receipt(raw):
    events = []
    turn = OwlTurnStream(("first", "juniper"), lambda f: events.append(f["event"]), guarded=True)
    turn.start_step({"call_id": "job", "name": "start_owl_worker"})
    turn.finish_step({"call_id": "job", "success": True})
    turn.private_values.add("тук")
    turn.answer_chunk(raw[:4])
    turn.answer_chunk(raw[4:])
    turn.finish("completed", {"outcome": "blocked"})
    assert events[-1]["type"] == "turn.blocked"
    assert "Private detail" not in repr(events)
    assert turn.handoff_receipt and turn.handoff_receipt not in repr(events[-1])
    assert not any(e["type"].startswith("message.") for e in events)


def test_blocked_authored_report_may_quote_a_quiet_marker():
    events = []
    turn = OwlTurnStream(("first", "juniper"), lambda f: events.append(f["event"]), guarded=True)
    turn.start_step({"call_id": "job", "name": "start_owl_worker"})
    turn.finish_step({"call_id": "job", "success": True})
    report = "Λείπει η τιμή για [OWL_NO_CHANGES]."
    turn.answer_chunk(report)
    turn.finish("completed", {"outcome": "blocked"})
    assert [e["text"] for e in events if e["type"] == "message.delta"] == [report]
    assert events[-1]["type"] == "turn.blocked"
    assert not turn.routine_quiet


def test_engine_refusal_of_a_mixed_decision_batch_is_not_an_authored_reply(workspace, monkeypatch):
    class MixedDecision(_Model):
        def chat(self, **kwargs):
            calls = [
                ToolCall("decision", "ask_owl_question", {}),
                ToolCall("other", "tool_search", {}),
            ]
            return LLMResponse(content="", tool_calls=calls, raw={})

    with closing(_Engine(workspace, monkeypatch, MixedDecision(""))) as host:
        sid, session = _open(host)
        host.call("session/prompt", _owl_prompt(sid, "mixed", "Ποια επιλογή;"))
        assert session.last_turn_outcome["reason"] == "blocked"
        assert session.last_turn_outcome["exit_code"] == 1
        assert _terminal(host, sid)["copy"]["title"]["key"] == "title.noResult"
        assert not any(e["type"].startswith("message.") for e in _owl_events(host, sid))
        assert not any(u["sessionUpdate"] == "agent_message_chunk" for u in host.updates(sid))


@pytest.mark.parametrize("guarded", [True, False])
def test_finishing_a_blocker_twice_never_repeats_a_reply(guarded):
    events, legacy = [], []
    turn = OwlTurnStream(
        ("first", "juniper"),
        lambda f: events.append(f["event"]),
        guarded=guarded,
        legacy_answer=legacy.append,
    )
    answer = "Me falta la hora."
    turn.answer_chunk(answer, end=True)
    turn.end_answer()
    for _ in range(2):
        turn.finish("completed", {"outcome": "blocked"})
    assert [e["text"] for e in events if e["type"] == "message.delta"] == [answer]
    assert [e["type"] for e in events if e["type"] != "owl.state"] == [
        "message.delta",
        "message.done",
        "turn.blocked",
    ]
    assert legacy == ([] if guarded else [answer])


@pytest.mark.parametrize(
    "pending",
    [
        {"approval_id": "approval", "decisions": True},
        {"approved_calls": {"pending": "approval"}},
        {"draft_id": "draft"},
    ],
)
def test_held_or_unfinished_approval_never_releases_blocked_text(pending):
    events = []
    turn = OwlTurnStream(
        ("first", "juniper"), lambda f: events.append(f["event"]), guarded=True, **pending
    )
    turn.answer_chunk("Εστάλη.")
    turn.finish("completed", {"outcome": "blocked"})
    assert events[-1]["type"] == "turn.blocked"
    assert "Εστάλη." not in repr(events)


@pytest.mark.parametrize("denied", [True, False])
def test_a_held_approval_shows_only_what_the_owl_wrote_after_it(denied):
    events = []
    turn = OwlTurnStream(("first", "juniper"), lambda f: events.append(f["event"]), guarded=True)
    turn.answer_chunk("Εστάλη.")
    turn.hold(denied=denied)
    account = "Διάβασα τα εισερχόμενα. Η απάντηση δεν εγκρίθηκε, οπότε δεν στάλθηκε."
    turn.answer_chunk(account)
    turn.finish("completed", task_outcome_record(exit_code=1, reason="approval_declined"))
    assert "Εστάλη." not in repr(events)
    assert [e["text"] for e in events if e["type"] == "message.delta"] == [account]
    assert events[-1]["type"] == "turn.blocked"
    assert events[-1]["copy"]["title"]["key"] == (
        "title.actionNotApproved" if denied else "title.actionHeld"
    )
    assert account not in repr(events[-1])


def test_a_held_approval_with_nothing_written_after_it_shows_only_the_card():
    events = []
    turn = OwlTurnStream(("first", "juniper"), lambda f: events.append(f["event"]), guarded=True)
    turn.answer_chunk("Εστάλη.")
    turn.hold(denied=False)
    turn.finish("completed", {"outcome": "blocked"})
    assert not any(e["type"].startswith("message.") for e in events)
    assert events[-1]["type"] == "turn.blocked"


def _busy_after(steps):
    """A turn whose model is busy after ``steps``: (call id, tool, success, uncertain, receipt)."""
    from alysis_code.owls_failures import ErrorCause

    events = []
    turn = OwlTurnStream(("first", "juniper"), lambda f: events.append(f["event"]), guarded=True)
    for call_id, name, ok, uncertain, receipt in steps:
        turn.start_step({"call_id": call_id, "name": name})
        if not ok:
            turn.pending_receipts[call_id] = ("browser", ErrorCause.TIMEOUT, uncertain)
        if receipt is not None:
            turn.host_receipts[call_id] = receipt
        turn.finish_step({"call_id": call_id, "success": ok})
    turn.fail(ErrorCause.PROVIDER_RATE_LIMITED)
    return events[-1]


INPUT = {"kind": "ownComputerInput", "ownComputer": True}
LOOK = {"kind": "read", "ownComputer": True, "screen": True}


@pytest.mark.parametrize(
    "steps",
    [
        # A search typed and sent whose outcome is unknown, even once a look showed the page.
        [
            ("type", "browser_type", False, True, INPUT),
            ("look", "browser_observe", True, False, LOOK),
        ],
        # Typing on its own computer that went through, seen or not.
        [("type", "browser_type", True, False, {**INPUT, "looked": True})],
    ],
)
def test_a_busy_model_never_offers_to_run_again_what_may_have_acted(steps):
    terminal = _busy_after(steps)
    # Running the whole request again could send it twice: the card offers to review the run.
    assert terminal["type"] == "turn.blocked"
    assert terminal["unblock"]["action"] == "review"
    assert terminal["copy"]["action"]["key"] == "action.reviewRun"


def test_a_busy_model_after_only_looking_offers_to_try_again():
    terminal = _busy_after([("look", "browser_observe", True, False, LOOK)])
    assert terminal["type"] == "turn.failed" and terminal["cause"] == "providerRateLimited"
    assert terminal["retryable"] is True
