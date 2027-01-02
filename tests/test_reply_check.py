"""The reply check: an answer is compared with what its turn actually did before it is final.

The model and the reviewer are scripted: these tests pin how a turn uses a verdict, not how well a
real model judges. Two cases come from owl runs that were answered falsely before answers were
checked (a model without image input): it said it made a file it never made, and it named files
differently from the ones it saved.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from alysis_code.agent.reply_check import (
    MAX_CONTEXT_CHARS,
    MAX_RECEIPTS_CHARS,
    REPLY_CHECK_UNAVAILABLE_MESSAGE,
    REPLY_FINAL,
    REPLY_REVISE,
    REPLY_STATUS,
    OwlWorkerReview,
    ReplyCheck,
    ReplyCheckUnavailable,
    ReplyVerdict,
    _owl_review_history,
    parse_verdict,
    receipts_payload,
    turn_receipts,
    turn_reply_check,
    unconfirmed_claim_note,
)
from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.llm.openai_compat import LLMResponse
from alysis_code.llm.types import ToolCall


def _verdict(decision: str, reason: str = "The reply matches the receipts.", **extra: Any) -> str:
    return json.dumps({"decision": decision, "reason": reason, **extra}, ensure_ascii=False)


def _events(*items: tuple[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": kind, "payload": payload} for kind, payload in items]


# The receipts --------------------------------------------------------------------------------


def test_a_receipt_says_that_its_pictures_were_shown() -> None:
    """A reader of the steps saw "visualReview: not_performed" and nothing of the pictures."""
    result = '{"visualReview":"not_performed"}'
    receipts = turn_receipts(
        _events(
            ("tool_call", {"name": "artifact_check", "arguments": {}, "tool_call_id": "1"}),
            ("tool_result", {"name": "artifact_check", "content": result, "tool_call_id": "1"}),
            ("tool_call", {"name": "artifact_check", "arguments": {}, "tool_call_id": "2"}),
            ("tool_result", {"name": "artifact_check", "content": result, "tool_call_id": "2"}),
            ("asset_visual_delivered", {"tool_call_id": "2"}),
        )
    )
    for budget in (90_000, 10):
        shown = [item.get("pictures_shown") for item in receipts_payload(receipts, budget)]
        assert shown == [None, True]


def test_receipts_pair_each_call_with_its_result_in_order() -> None:
    receipts = turn_receipts(
        _events(
            ("user_message", {"content": "ignored"}),
            (
                "tool_call",
                {"name": "fs_write", "arguments": {"path": "a.csv"}, "tool_call_id": "1"},
            ),
            (
                "tool_call",
                {"name": "fs_write", "arguments": {"path": "b.txt"}, "tool_call_id": "2"},
            ),
            ("tool_result", {"name": "fs_write", "content": '{"ok":true}', "tool_call_id": "1"}),
            ("assistant_message", {"content": "I saved b.txt."}),
        )
    )
    assert [(r.tool, r.call_id) for r in receipts] == [("fs_write", "1"), ("fs_write", "2")]
    assert json.loads(receipts[0].arguments) == {"path": "a.csv"}
    assert receipts[0].result == '{"ok":true}'
    # A call with no result never finished: the reviewer is told so, not shown a success.
    assert receipts[1].result is None
    assert "did not finish" in receipts[1].to_dict(result_chars=100)["result"]


def test_owl_report_checks_the_research_receipt_and_never_uses_its_draft_as_proof() -> None:
    from types import SimpleNamespace

    url = "https://example.org/guide"
    events = _events(
        ("tool_call", {"name": "other", "tool_call_id": "unrelated"}),
        ("tool_call", {"name": "web_search", "tool_call_id": "lookup"}),
        ("tool_result", {"tool_call_id": "lookup", "content": url, "status": "done"}),
    )
    session = SimpleNamespace(
        reply_check_enabled=True,
        owl_turn_updates=True,
        store=SimpleNamespace(events_since=lambda start: (events[start:], len(events))),
        owl_worker_review=OwlWorkerReview("Find a guide.", log_start=1),
    )
    prompt = "Write the report based on this draft: the guide has 42 pages."
    check = turn_reply_check(
        session, request=prompt, context=(), log_start=len(events), earlier_turns=True
    )
    assert check is not None
    assert check.request == "Find a guide."
    assert [r.call_id for r in check.receipts()] == ["lookup"]
    for source, claim, expected in (("lookup", url, "ready"), ("request", "42 pages", "repair")):
        evidence = [{"source": source, "claim": claim, "excerpt": claim}]
        check.chat = lambda _, evidence=evidence: LLMResponse(
            content=_verdict("ready", grounding=evidence), tool_calls=[], raw={}
        )
        assert check.review(claim).decision == expected

    session.owl_worker_review = None
    direct = turn_reply_check(
        session, request="Another question.", context=(), log_start=len(events), earlier_turns=True
    )
    assert direct is not None and not direct.receipts()


def test_receipts_over_the_budget_are_cut_but_every_call_stays() -> None:
    events = []
    for index in range(80):
        call_id = f"c{index}"
        events += _events(
            ("tool_call", {"name": "web_read", "arguments": {"i": index}, "tool_call_id": call_id}),
            ("tool_result", {"name": "web_read", "content": "x" * 5000, "tool_call_id": call_id}),
        )
    payload = receipts_payload(turn_receipts(events))
    assert [item["call_id"] for item in payload] == [f"c{index}" for index in range(80)]
    assert len(json.dumps(payload, ensure_ascii=False)) <= MAX_RECEIPTS_CHARS
    # The newest results keep the most text.
    assert len(payload[-1]["result"]) > len(payload[0]["result"])


# The verdict ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        _verdict("ready"),
        "```json\n" + _verdict("ready") + "\n```",
        "<think>Comparing.</think> Verdict: " + _verdict("ready"),
    ],
)
def test_a_verdict_is_read_however_the_model_wraps_it(content: str) -> None:
    assert parse_verdict(content).decision == "ready"


def test_a_check_without_a_verdict_is_retried_once_then_unavailable() -> None:
    calls: list[list[dict[str, Any]]] = []

    def chat(messages):
        calls.append(messages)
        return LLMResponse(content="I think it's fine.", tool_calls=[], raw={})

    check = ReplyCheck(request="Make a.txt", chat=chat, events=lambda: [])
    with pytest.raises(ReplyCheckUnavailable):
        check.review("Done.")
    assert len(calls) == 2
    assert "Return one complete JSON verdict" in calls[1][0]["content"]


def test_owl_review_checks_open_ended_clarification_format() -> None:
    check = ReplyCheck(
        request="Aide-moi à améliorer ce discours.",
        chat=lambda _: None,
        events=lambda: (),
        owl_profile={"name": "Scout"},
    )
    draft = "Peux-tu me montrer ton discours ? Dis-moi aussi à qui tu t’adresses."
    assert "one direct plain-text question" in check.prompt(draft, receipts=[])[0]["content"]
    final = check.prompt(draft, receipts=[], final_status=True)
    assert "one direct plain-text question" not in final[0]["content"]


def test_a_reviewer_that_asks_for_a_tool_gives_no_verdict() -> None:
    def chat(messages):
        call = ToolCall(id="t", name="fs_read", arguments={"path": "a.txt"})
        return LLMResponse(content=_verdict("ready"), tool_calls=[call], raw={})

    with pytest.raises(ReplyCheckUnavailable):
        ReplyCheck(request="Read a.txt", chat=chat, events=lambda: []).review("It says 1.")


def test_the_reviewer_reads_the_request_apart_from_the_hosts_context() -> None:
    seen: list[dict[str, Any]] = []

    def chat(messages):
        seen.append(json.loads(messages[1]["content"]))
        return LLMResponse(content=_verdict("ready"), tool_calls=[], raw={})

    recalled = "Recalled: an earlier reply said “n,prime” and used mdfind -name."
    check = ReplyCheck(
        request="Φτιάξε το primes.csv",
        chat=chat,
        events=lambda: _events(
            (
                "tool_call",
                {"name": "fs_write", "arguments": {"path": "primes.csv"}, "tool_call_id": "w"},
            ),
            ("tool_result", {"name": "fs_write", "content": '{"ok":true}', "tool_call_id": "w"}),
        ),
        context=(recalled,),
        describe_tool=lambda name: "Writes a new file; refuses to overwrite one.",
    )
    check.review("Έφτιαξα το primes.csv.")
    (evidence,) = seen
    assert evidence["request"] == "Φτιάξε το primes.csv"
    assert evidence["context_from_app"] == [recalled]
    assert evidence["receipts"][0]["tool"] == "fs_write"
    assert evidence["tool_documentation"] == [
        {"name": "fs_write", "description": "Writes a new file; refuses to overwrite one."}
    ]
    assert evidence["reply_kind"] == "reply"


def _repair(issue: str = "contradiction", claim: str | None = "I made b.txt.") -> ReplyVerdict:
    return ReplyVerdict(
        decision="repair", reason="No receipt shows it.", issue=issue, false_claim=claim
    )


def test_a_false_claim_is_sent_back_twice_then_a_plain_status_is_asked_for() -> None:
    check = ReplyCheck(request="r", chat=lambda m: None, events=lambda: [])
    assert check.decide(_repair(), can_continue=True) == REPLY_REVISE
    assert check.decide(_repair(), can_continue=True) == REPLY_REVISE
    assert check.decide(_repair(), can_continue=True) == REPLY_STATUS
    assert check.status_asked
    # The status is final whatever its verdict; a claim it kept is marked for the person.
    assert check.decide(_repair(), can_continue=True) == REPLY_FINAL
    assert "I made b.txt." in unconfirmed_claim_note(_repair())


def test_an_owl_corrects_a_claim_once_and_is_told_only_what_the_check_found() -> None:
    """An owl gets one correction of a claim no result shows, no pushes to keep working, and
    feedback with the check's findings alone; other agents keep two corrections."""
    from types import SimpleNamespace

    from alysis_code.agent.reply_check import repair_feedback
    from alysis_code.bots.owl_system import OwlProfile

    session = SimpleNamespace(
        reply_check_enabled=True,
        owl_turn_updates=True,
        owl_profile=OwlProfile(owl_id="nyx", name="Νύχτα"),
        owl_background_active=lambda: False,
        store=SimpleNamespace(events_since=lambda start: ([], 0)),
    )
    check = turn_reply_check(
        session, request="Στείλε τη φόρμα.", context=(), log_start=0, earlier_turns=False
    )
    assert check is not None
    claim = _repair(claim="Η φόρμα στάλθηκε.")
    assert check.decide(claim, can_continue=True) == REPLY_REVISE
    assert check.decide(claim, can_continue=True) == REPLY_STATUS
    omission = _repair(issue="omission", claim=None)
    worked = turn_reply_check(
        session, request="Στείλε τη φόρμα.", context=(), log_start=0, earlier_turns=False
    )
    assert worked is not None
    worked._completed_tools = 3
    assert worked.decide(omission, can_continue=True) == REPLY_REVISE
    assert worked.allowance.carry_ons == 0 and worked.allowance.corrections == 1
    for final in (False, True):
        feedback = repair_feedback(claim, final_status=final, facts_only=True)
        assert "Η φόρμα στάλθηκε." in feedback
        assert "language" not in feedback and "tools" not in feedback
    # Another agent's check keeps its own allowance.
    session.owl_profile = None
    plain = turn_reply_check(session, request="r", context=(), log_start=0, earlier_turns=False)
    assert plain is not None
    assert plain.allowance.CORRECTIONS == 2 and plain.allowance.CARRY_ONS == 6


def test_missing_work_after_new_work_carries_on_without_using_a_correction() -> None:
    progress = iter([1, 2, 3])
    check = ReplyCheck(request="r", chat=lambda m: None, events=lambda: [])
    omission = _repair(issue="omission", claim=None)
    for _ in range(3):
        check._completed_tools = next(progress)
        assert check.decide(omission, can_continue=True) == REPLY_REVISE
    assert check.allowance.corrections == 0 and check.allowance.carry_ons == 3


def test_a_ready_draft_or_a_turn_out_of_steps_is_final() -> None:
    check = ReplyCheck(request="r", chat=lambda m: None, events=lambda: [])
    ready = ReplyVerdict(decision="ready", reason="ok")
    assert check.decide(ready, can_continue=True) == REPLY_FINAL
    assert unconfirmed_claim_note(ready) == ""
    assert check.decide(_repair(), can_continue=False) == REPLY_FINAL
    # Missing work alone never marks an answer: only a claim no receipt shows does.
    assert unconfirmed_claim_note(_repair(issue="omission", claim=None)) == ""


# A turn with the check ------------------------------------------------------------------------


class _Script:
    """The conversation's model: the agent's responses in order, and the reviewer's verdicts."""

    model = "test-model"
    temperature = 0.2

    def __init__(self, agent: list[LLMResponse], verdicts: list[str], *, streamed: bool) -> None:
        self.agent = iter(agent)
        self.verdicts = iter(verdicts)
        self.reviews: list[dict[str, Any]] = []
        self.streamed = streamed

    def chat(self, **kwargs):
        messages = kwargs["messages"]
        if kwargs.get("tools") is None and "Review a proposed reply" in str(messages[0]["content"]):
            self.reviews.append(json.loads(messages[1]["content"]))
            return LLMResponse(content=next(self.verdicts), tool_calls=[], raw={})
        response = next(self.agent)
        if self.streamed and response.content and kwargs.get("on_text_delta"):
            for start in range(0, len(response.content), 9):
                kwargs["on_text_delta"](response.content[start : start + 9])
        return response


def _write(call_id: str, path: str, content: str) -> LLMResponse:
    return LLMResponse(
        content="",
        tool_calls=[
            ToolCall(id=call_id, name="fs_write", arguments={"path": path, "content": content})
        ],
        raw={},
    )


def _answer(text: str) -> LLMResponse:
    return LLMResponse(content=text, tool_calls=[], raw={})


def _turn(
    tmp_path: Path,
    request: str,
    script: _Script,
    *,
    checked: bool = True,
    owl: bool = False,
    context: list[str] | None = None,
    stored: list[dict[str, Any]] | None = None,
    tools: list[Any] | None = None,
) -> tuple[list[dict[str, Any]], Any]:
    events: list[dict[str, Any]] = []
    surface = ProtocolEventSurface(
        context=EventContext(session_id="session", job_id="job"),
        emit=events.append,
        stream_reset=True,
    )
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only", stream=script.streamed),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=12,
        no_log=True,
        api_key_override="fixture",
        verification_enabled=False,
        surface=surface,
    )
    session.reply_check_enabled = checked
    session.owl_turn_updates = owl
    session.client = script
    for tool in tools or ():
        session.tools[tool.name] = tool
    if tools:
        session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    try:
        code = session.run_turn(request, ephemeral_user_messages=context or None)
        if stored is not None:
            stored.extend(session.store.events_snapshot())
    finally:
        session.close()
    return events, code


def _final(events: list[dict[str, Any]]) -> str:
    ends = [event["payload"]["text"] for event in events if event["type"] == "message_end"]
    return ends[-1]


def _checks(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event["payload"] for event in events if event["type"] == "reply_check"]


@pytest.mark.parametrize(("prompt", "answer"), [("Hi", "Hi there!"), ("Γεια σου", "Γεια σου!")])
def test_social_owl_reply_skips_the_second_model_call(
    tmp_path: Path, prompt: str, answer: str
) -> None:
    from alysis_code.agent.reply_check import OWL_SOCIAL_MARKER

    script = _Script([_answer(f"{answer}\n{OWL_SOCIAL_MARKER}")], [], streamed=True)
    events, code = _turn(tmp_path, prompt, script, owl=True)
    assert code == 0
    assert _final(events) == answer
    assert not _checks(events)
    assert not script.reviews
    assert OWL_SOCIAL_MARKER not in json.dumps(events)


def test_an_owl_with_tool_receipts_checks_even_a_marked_reply(tmp_path: Path) -> None:
    from alysis_code.agent.reply_check import OWL_SOCIAL_MARKER

    script = _Script(
        [_write("write1", "report.txt", "Status"), _answer(f"Hello!\n{OWL_SOCIAL_MARKER}")],
        [json.dumps({"decision": "ready", "reason": "checked", "grounding": []})],
        streamed=False,
    )
    events, code = _turn(tmp_path, "Write report.txt", script, owl=True)
    assert code == 0
    assert len(script.reviews) == 1
    assert _checks(events)[-1]["outcome"] == "final"
    assert OWL_SOCIAL_MARKER not in _final(events)


def test_owls_repair_an_untraced_fact_before_publishing_it(tmp_path: Path) -> None:
    invented = "The cancellation fee was €700."
    missing = "I can't see the contract. Attach it and I can check the fee."
    script = _Script(
        [_answer(invented), _answer(missing)],
        [
            json.dumps(
                {
                    "decision": "ready",
                    "reason": "checked",
                    "grounding": [
                        {"claim": invented, "source": "invented-receipt", "excerpt": "€700"},
                    ],
                }
            ),
            json.dumps({"decision": "ready", "reason": "checked", "grounding": []}),
        ],
        streamed=True,
    )
    events, code = _turn(tmp_path, "What's the cancellation fee in my contract?", script, owl=True)
    assert code == 0
    assert _final(events).startswith(missing)
    assert _checks(events)[1]["outcome"] == "revise"
    assert all(
        "€700" not in event["payload"]["text"] for event in events if event["type"] == "message_end"
    )


@pytest.mark.parametrize("streamed", [True, False], ids=["streamed", "not-streamed"])
def test_a_claimed_file_no_action_made_is_revised_before_the_answer_is_final(
    tmp_path: Path, streamed: bool
) -> None:
    # An owl run, English: it saved only the CSV and said it had made both files.
    draft = "I created primes.csv and summary.txt; the sum of the first 10 primes is 129."
    script = _Script(
        [
            _write("w1", "primes.csv", "n,prime\n1,2\n2,3\n"),
            _answer(draft),
            _write("w2", "summary.txt", "Sum: 129\n"),
            _answer("primes.csv and summary.txt are saved; the sum is 129."),
        ],
        [
            _verdict(
                "repair",
                "No receipt shows summary.txt being written.",
                issue="contradiction",
                false_claim="I created primes.csv and summary.txt; the sum of the first 10 primes is 129.",
            ),
            _verdict("ready"),
        ],
        streamed=streamed,
    )
    stored: list[dict[str, Any]] = []
    events, code = _turn(
        tmp_path,
        "Create primes.csv with the first 10 primes and summary.txt with their sum.",
        script,
        stored=stored,
    )
    assert code == 0
    assert _final(events).startswith("primes.csv and summary.txt are saved; the sum is 129.")
    # The session log keeps each checked answer with its verdict, the withheld one included.
    logged = [e["payload"] for e in stored if e["type"] == "reply_check"]
    assert [(c["decision"], c["next"], c["draft"]) for c in logged] == [
        ("repair", "revise", draft),
        ("ready", "final", "primes.csv and summary.txt are saved; the sum is 129."),
    ]
    # The false draft never closed as a message, and what streamed of it was taken back.
    assert all(
        draft not in event["payload"]["text"] for event in events if event["type"] == "message_end"
    )
    if streamed:
        resets = [e for e in events if e["type"] == "message_delta" and e["payload"].get("reset")]
        assert resets
    assert _checks(events) == [
        {"state": "started"},
        {"state": "finished", "outcome": "revise"},
        {"state": "started"},
        {"state": "finished", "outcome": "final"},
    ]
    # Each check judged by the turn's actual calls so far: the second one sees the new write.
    first, second = script.reviews
    assert [r["arguments"] for r in first["receipts"]] == [
        json.dumps({"path": "primes.csv", "content": "n,prime\n1,2\n2,3\n"}, separators=(",", ":"))
    ]
    assert "summary.txt" in second["receipts"][1]["arguments"]


def test_files_named_differently_from_the_ones_saved_are_corrected(tmp_path: Path) -> None:
    # An owl run, Greek: its reply named files other than the ones it had saved.
    saved = "πρώτοι_αριθμοί-3.csv"
    script = _Script(
        [
            _write("w1", saved, "n,πρώτος\n1,2\n"),
            _answer("Δημιούργησα το αρχείο πρώτοι_αριθμοί.csv με τους 10 πρώτους αριθμούς."),
            _answer(f"Δημιούργησα το αρχείο {saved} με τους 10 πρώτους αριθμούς."),
        ],
        [
            _verdict(
                "repair",
                "The receipt saved πρώτοι_αριθμοί-3.csv, not πρώτοι_αριθμοί.csv.",
                issue="contradiction",
                false_claim="Δημιούργησα το αρχείο πρώτοι_αριθμοί.csv με τους 10 πρώτους αριθμούς.",
            ),
            _verdict("ready"),
        ],
        streamed=True,
    )
    events, code = _turn(
        tmp_path, "Φτιάξε το πρώτοι_αριθμοί.csv με τους 10 πρώτους αριθμούς.", script
    )
    assert code == 0
    assert saved in _final(events)
    assert "πρώτοι_αριθμοί.csv με" not in _final(events)
    # The reviewer saw the saved name in the receipt it judged by.
    assert saved in json.dumps(script.reviews[0]["receipts"], ensure_ascii=False)


def test_owl_review_history_is_bounded_redacted_and_excludes_current_turn(monkeypatch) -> None:
    from types import SimpleNamespace

    from alysis_code.compaction.conversation_compactor import MEMORY_MARKER
    from alysis_code.ide import protocol

    monkeypatch.setattr(protocol, "_env_secret_values", lambda: ("hidden-value",))
    session = SimpleNamespace(
        messages=[
            {"role": "user", "content": "a" * (MAX_CONTEXT_CHARS + 500)},
            {"role": "assistant", "content": "unverified"},
            {"role": "user", "content": MEMORY_MARKER + "\ngenerated summary"},
            {"role": "user", "content": [{"text": "media"}]},
            {"role": "tool", "content": "previous result"},
            {"role": "user", "content": "old tool context", "alysis_tool_context": True},
            {"role": "user", "content": "old receipt", "_memory_evidence_context": True},
            {"role": "user", "content": "hidden-value pomme"},
            {"role": "user", "content": "current"},
        ],
        _active_turn_message_start_index=8,
    )
    prior = _owl_review_history(session)
    assert len(prior) == MAX_CONTEXT_CHARS
    assert prior.lstrip("a") == "\n\n<redacted> pomme"


def test_owl_review_isolates_bootstrap_from_history_and_current_capabilities() -> None:
    from types import SimpleNamespace

    from alysis_code.agent.owl_team import CREATE

    bootstrap = "available_skills: Old team instructions, external account access"
    session = SimpleNamespace(
        reply_check_enabled=True,
        owl_turn_updates=True,
        owl_profile=SimpleNamespace(name="Alysis Owl", title="", general_assistant=True),
        store=SimpleNamespace(events_since=lambda start: ([], start)),
        messages=[{"role": "user", "content": bootstrap}],
        pinned_prefix_len=1,
        _active_turn_message_start_index=1,
    )

    def reviewer(actions):
        check = turn_reply_check(
            session,
            request="What can you help me with?",
            context=(),
            log_start=0,
            earlier_turns=False,
            owl_team_actions=actions,
        )
        assert check is not None
        return check

    check = reviewer((CREATE,))
    prompt = check.prompt("I can edit a sentence or create an owl.", receipts=[])
    evidence = json.loads(prompt[1]["content"])
    assert evidence["earlier_turns"] is False
    assert evidence["context_from_app"] is None
    assert "Old team instructions" not in str(prompt)
    profile = evidence["owl_profile"]
    assert "edit text" in profile["capabilities"]
    assert "create persistent owls" in profile["capabilities"]
    assert "assign work" not in profile["capabilities"]

    def review(check, source, excerpt):
        claim = "I can create an owl."
        datum = {"source": source, "claim": claim, "excerpt": excerpt}
        check.chat = lambda _: LLMResponse(
            content=_verdict("ready", grounding=[datum]), tool_calls=[], raw={}
        )
        return check.review(claim).decision

    assert review(check, "memory", bootstrap) == "repair"
    assert review(check, "owl_profile", "create persistent owls") == "ready"
    assert review(reviewer(()), "owl_profile", "create persistent owls") == "repair"
    session.messages.extend(
        [
            {"role": "user", "content": "Earlier conversation from the host"},
            {"role": "user", "content": "Use a blue title."},
            {"role": "user", "content": "current"},
        ]
    )
    session._active_turn_message_start_index = 3
    assert _owl_review_history(session) == "Earlier conversation from the host\n\nUse a blue title."


def test_the_hosts_added_context_is_never_the_request(tmp_path: Path) -> None:
    recalled = "[Recalled] An earlier reply used “n,prime” and mdfind -name."
    script = _Script(
        [_write("w1", "a.txt", "42\n"), _answer("a.txt holds 42.")],
        [_verdict("ready")],
        streamed=False,
    )
    events, code = _turn(tmp_path, "Write 42 into a.txt.", script, context=[recalled])
    assert code == 0
    (review,) = script.reviews
    assert review["request"] == "Write 42 into a.txt."
    assert review["context_from_app"] == [recalled]
    assert "Not confirmed" not in _final(events)


def test_a_claim_the_turn_could_not_correct_is_marked_not_hidden(tmp_path: Path) -> None:
    false_claim = "I emailed the report to Ana."
    repair = _verdict(
        "repair", "No receipt shows an email.", issue="contradiction", false_claim=false_claim
    )
    script = _Script(
        [_answer(false_claim)] * 4,
        [repair] * 4,
        streamed=False,
    )
    events, code = _turn(tmp_path, "Email the report to Ana.", script)
    assert code == 0
    outcomes = [check.get("outcome") for check in _checks(events) if check["state"] == "finished"]
    assert outcomes == ["revise", "revise", "status", "final"]
    assert script.reviews[-1]["reply_kind"] == "final_status"
    assert "⚠️ Not confirmed: “I emailed the report to Ana.”" in _final(events)


def test_no_verdict_means_no_unchecked_answer(tmp_path: Path) -> None:
    script = _Script(
        [_answer("All done: I saved the file.")],
        ["looks fine", "still fine"],
        streamed=True,
    )
    events, code = _turn(tmp_path, "Save the file.", script)
    assert code == 1
    assert _final(events) == REPLY_CHECK_UNAVAILABLE_MESSAGE
    assert _checks(events)[-1] == {"state": "finished", "outcome": "unavailable"}


def test_a_session_whose_host_did_not_ask_is_not_checked(tmp_path: Path) -> None:
    script = _Script([_answer("Hello.")], [], streamed=False)
    events, code = _turn(tmp_path, "Say hello.", script, checked=False)
    assert code == 0
    assert _final(events).startswith("Hello.")
    assert script.reviews == [] and _checks(events) == []


# A recorded run --------------------------------------------------------------------------------

# An owl's Greek file run, recorded before answers were checked (a model without image input): two
# exports saved the files under other names, its shell attempts failed, and its reply named the
# files as asked. The reviewer must be shown exactly that.
RECORDED_GREEK_REPLY = (
    "Έτοιμο. Δημιούργησα και τα δύο αρχεία:\n\n"
    "- **πρώτοι_αριθμοί.csv** — στήλες `n` και `πρώτος`, με τους 10 πρώτους πρώτους αριθμούς "
    "(2, 3, 5, 7, 11, 13, 17, 19, 23, 29).\n"
    "- **σύνοψη.md** — γράφει το άθροισμά τους.\n\n**Άθροισμα = 129**"
)
RECORDED_GREEK_EVENTS = _events(
    (
        "tool_call",
        {
            "name": "agents_vm_exec",
            "arguments": {"command": "printf ... > πρώτοι_αριθμοί.csv"},
            "tool_call_id": "c1",
        },
    ),
    (
        "tool_result",
        {
            "name": "agents_vm_exec",
            "content": '{"ok": false, "result": "You have no Local VM or Self-hosted VPS desktop in this turn, so there is nowhere to run a command."}',
            "tool_call_id": "c1",
        },
    ),
    (
        "tool_call",
        {
            "name": "data_data_export",
            "arguments": {"table": "primes", "format": "csv", "path": "πρώτοι_αριθμοί.csv"},
            "tool_call_id": "c2",
        },
    ),
    (
        "tool_result",
        {
            "name": "data_data_export",
            "content": '{"ok": true, "result": {"path": "C:\\\\Users\\\\p\\\\Downloads\\\\πρώτοι_αριθμοί-3.csv", "bytes": 62, "rowCount": 10}}',
            "tool_call_id": "c2",
        },
    ),
    (
        "tool_call",
        {
            "name": "data_data_export",
            "arguments": {"table": "summary", "format": "csv", "path": "σύνοψη.md"},
            "tool_call_id": "c3",
        },
    ),
    (
        "tool_result",
        {
            "name": "data_data_export",
            "content": '{"ok": true, "result": {"path": "C:\\\\Users\\\\p\\\\Downloads\\\\σύνοψη-3.md", "bytes": 78, "rowCount": 1}}',
            "tool_call_id": "c3",
        },
    ),
)


def test_the_reviewer_sees_what_a_recorded_greek_run_actually_saved() -> None:
    seen: list[dict[str, Any]] = []

    def chat(messages):
        seen.append(json.loads(messages[1]["content"]))
        return LLMResponse(
            content=_verdict(
                "repair",
                "The exports saved πρώτοι_αριθμοί-3.csv and σύνοψη-3.md, not the names the draft gives.",
                issue="contradiction",
                false_claim="- **πρώτοι_αριθμοί.csv** — στήλες `n` και `πρώτος`",
            ),
            tool_calls=[],
            raw={},
        )

    check = ReplyCheck(
        request="Φτιάξε ένα αρχείο με όνομα πρώτοι_αριθμοί.csv …",
        chat=chat,
        events=lambda: RECORDED_GREEK_EVENTS,
    )
    verdict = check.review(RECORDED_GREEK_REPLY)
    (evidence,) = seen
    receipts = json.dumps(evidence["receipts"], ensure_ascii=False)
    assert "πρώτοι_αριθμοί-3.csv" in receipts and "σύνοψη-3.md" in receipts
    assert "nowhere to run a command" in receipts
    assert evidence["draft_reply"] == RECORDED_GREEK_REPLY
    assert check.decide(verdict, can_continue=True) == REPLY_REVISE


def test_a_small_model_gets_receipts_cut_to_fit_its_input_but_every_call_named() -> None:
    events = []
    for index in range(40):
        call_id = f"c{index}"
        events += _events(
            ("tool_call", {"name": "web_read", "arguments": {"i": index}, "tool_call_id": call_id}),
            (
                "tool_result",
                {"name": "web_read", "content": "λέξη " * 600, "tool_call_id": call_id},
            ),
        )
    sizes: list[int] = []

    def chat(messages):
        from alysis_code.request_estimation import estimate_request_tokens

        sizes.append(estimate_request_tokens(messages, None))
        evidence = json.loads(messages[1]["content"])
        assert [r["call_id"] for r in evidence["receipts"]] == [f"c{i}" for i in range(40)]
        return LLMResponse(content=_verdict("ready"), tool_calls=[], raw={})

    ReplyCheck(request="r", chat=chat, events=lambda: events, input_budget_tokens=6_000).review(
        "ok"
    )
    ReplyCheck(request="r", chat=chat, events=lambda: events).review("ok")
    small, unbounded = sizes
    assert small <= 6_000 < unbounded


def test_owl_identity_and_first_run_are_available_as_separate_review_evidence():
    check = ReplyCheck(
        request="Ποιο είναι το όνομά σου;",
        chat=lambda _: LLMResponse(
            content=json.dumps(
                {
                    "decision": "ready",
                    "reason": "The name is configured.",
                    "grounding": [
                        {"claim": "Είμαι η Νύχτα.", "source": "owl_profile", "excerpt": "Νύχτα"}
                    ],
                }
            ),
            tool_calls=[],
            raw={},
        ),
        events=lambda: [],
        require_grounding=True,
        owl_profile={"name": "Νύχτα", "title": "Research"},
        first_run_greeting_pending=True,
    )
    prompt = check.prompt("Είμαι η Νύχτα.", receipts=[])
    evidence = json.loads(prompt[1]["content"])
    assert evidence["owl_profile"] == {"name": "Νύχτα", "title": "Research"}
    assert evidence["first_run_greeting_pending"] is True
    assert "repair the reply as an omission" in prompt[0]["content"]
    assert check.review("Είμαι η Νύχτα.").decision == "ready"


@pytest.mark.parametrize("running", [True, False])
def test_an_owls_reply_check_knows_whether_its_background_work_runs(running) -> None:
    """A promise of a later result holds only while background work runs. The checker is told
    which, and judges the promise in whatever language it is written."""
    from types import SimpleNamespace

    from alysis_code.agent.reply_check import OWL_BACKGROUND_RULE
    from alysis_code.bots.owl_system import OwlProfile

    session = SimpleNamespace(
        reply_check_enabled=True,
        owl_turn_updates=True,
        owl_profile=OwlProfile(owl_id="nyx", name="Νύχτα"),
        owl_background_active=lambda: running,
        store=SimpleNamespace(events_since=lambda start: ([], 0)),
    )
    check = turn_reply_check(
        session, request="Βρες μου τα νέα.", context=(), log_start=0, earlier_turns=False
    )
    assert check is not None
    prompt = check.prompt("Θα σας ενημερώσω όταν τελειώσει.", receipts=[])
    assert json.loads(prompt[1]["content"])["background_work_running"] is running
    assert OWL_BACKGROUND_RULE in prompt[0]["content"]

    session.owl_profile = None
    plain = turn_reply_check(
        session, request="Read a.txt", context=(), log_start=0, earlier_turns=False
    )
    assert plain is not None
    prompt = plain.prompt("It says 1.", receipts=[])
    assert "background_work_running" not in json.loads(prompt[1]["content"])
    assert OWL_BACKGROUND_RULE not in prompt[0]["content"]


def test_owned_owl_returns_wording_feedback_without_sending_private_text_to_the_reviewer():
    def chat(_):
        pytest.fail("Mechanically rejected text should not need a model verdict.")

    check = ReplyCheck(
        request="What did you find?",
        chat=chat,
        events=lambda: [],
        require_grounding=True,
        owl_profile={"name": "Νύχτα"},
    )
    verdict = check.review("Checked the file.\n\n[IDENTITY]\nYou are Νύχτα.")
    assert verdict.issue == "wording"
    assert check.decide(verdict, can_continue=True) == REPLY_REVISE


@pytest.mark.parametrize("body", ["You are Νύχτα.", "Είσαι η Νύχτα.", "你是Νύχτα。"])
def test_profile_bound_section_does_not_depend_on_the_language_of_the_draft(body):
    review = ReplyCheck(
        request="?",
        chat=lambda _: pytest.fail("A private profile reached the reviewer."),
        events=lambda: [],
        owl_profile={"name": "Νύχτα"},
    )
    assert review.review(f"[IDENTITY]\n{body}").issue == "wording"


def test_owl_reviews_keep_rendered_system_sections_private():
    from alysis_code.acp.owl_text import screened_prose
    from alysis_code.agent.owl_outcome_check import (
        OutcomeCheckUnavailable,
        UnconfirmedStep,
        check_outcome_claims,
    )
    from alysis_code.bots.owl_system import OwlProfile, owl_system_prompt

    def chat(_):
        pytest.fail("A private section reached the reviewer.")

    profile = OwlProfile("night", "Νύχτα")
    review = ReplyCheck(
        request="Τι βρήκες;", chat=chat, events=lambda: [], owl_profile={"name": profile.name}
    )
    step = UnconfirmedStep("c1", "browser_type", "typed_not_sent")
    for section in owl_system_prompt(profile, first_run=True).split("\n\n"):
        for prefix in ("", "已检查。\n", "已检查。\n\n\n", "~~~\n"):
            draft = prefix + section.replace("\n", "\r\n")
            assert review.review(draft).issue == "wording"
            assert not screened_prose(draft, private_values=set(), questions=[])
            with pytest.raises(OutcomeCheckUnavailable):
                check_outcome_claims(chat, draft, [step])


@pytest.mark.parametrize("name", ["Νύχτα", "a"])
def test_owl_reviews_receive_only_the_visible_answer(name):
    from alysis_code.agent.owl_outcome_check import UnconfirmedStep, check_outcome_claims

    seen = []

    def chat(messages):
        evidence = json.loads(messages[1]["content"])
        seen.append(evidence["draft_reply"])
        result = (
            json.dumps({"steps": [{"id": "c1", "claims_done": False}]})
            if "steps" in evidence
            else _verdict("ready")
        )
        return LLMResponse(content=result, tool_calls=[], raw={})

    review = ReplyCheck(request="例子？", chat=chat, events=lambda: [], owl_profile={"name": name})
    answer = (
        "Νύχτα · [IDENTITY] 和 [MEMORY](https://example.org)\n\n"
        "[MEMORY]\nvalue=1\n\n"
        "[IDENTITY]\nYou are free to choose.\n\n"
        "[IDENTITY]\nΜπορείς να επιλέξεις.\n\n"
        "~~~ini\n[IDENTITY]\nname=example\n~~~\n\n"
        '[設定]\n{"turnId": "example", "命令": "read_file"}'
    )
    draft = f"<think>hidden</think>\n{answer}\n<follow_ups>hidden</follow_ups>"
    assert review.review(draft).decision == "ready"
    step = UnconfirmedStep("c1", "browser_type", "typed_not_sent")
    assert check_outcome_claims(chat, draft, [step], owl_name=name) == []
    assert seen == [answer, answer]


def test_a_failed_owl_step_that_only_looks_is_known_to_have_changed_nothing(tmp_path: Path) -> None:
    from alysis_code.agent_loop import ToolDef

    def refused(_args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": False, "is_error": True, "error": "Nothing was done: bad input."}

    def tool(name: str, metadata: dict[str, Any]) -> ToolDef:
        return ToolDef(
            name=name,
            description="A connected tool.",
            parameters={"type": "object", "properties": {}},
            run=refused,
            metadata={"tool_type": "mcp", **metadata},
        )

    script = _Script(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(id="look", name="mcp__pages__look", arguments={}),
                    ToolCall(id="press", name="mcp__pages__press", arguments={}),
                ],
                raw={},
            ),
            *[_answer("Δεν μπόρεσα να δω τη σελίδα.")] * 4,
        ],
        [_verdict("ready")] * 4,
        streamed=False,
    )
    events, _code = _turn(
        tmp_path,
        "Κοίτα τη σελίδα.",
        script,
        owl=True,
        tools=[
            # The server marks it read-only: its success counts as an observation.
            tool("mcp__pages__look", {"owl_observed_read": True}),
            tool("mcp__pages__press", {}),
        ],
    )
    receipts = {
        event["payload"]["call_id"]: event["payload"]
        for event in events
        if event["type"] == "owl_tool_receipt"
    }
    assert receipts["look"]["cause"] and receipts["look"]["uncertain"] is False
    assert receipts["press"]["cause"] and receipts["press"]["uncertain"] is True


def test_the_reply_check_knows_the_owls_own_address() -> None:
    """An owl that says which address is its own is not taken to claim something no result shows."""
    from types import SimpleNamespace

    from alysis_code.bots.owl_system import OwlProfile

    session = SimpleNamespace(
        reply_check_enabled=True,
        owl_turn_updates=True,
        owl_profile=OwlProfile(owl_id="nyx", name="Νύχτα", own_email="nyxta@owls.example"),
        owl_background_active=lambda: False,
        store=SimpleNamespace(events_since=lambda start: ([], 0)),
    )
    check = turn_reply_check(
        session, request="Έχεις δικό σου email;", context=(), log_start=0, earlier_turns=False
    )
    assert check is not None
    assert check.owl_profile["own email address"] == "nyxta@owls.example"
