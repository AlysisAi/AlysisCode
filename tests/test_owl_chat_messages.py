"""Owl chat delivery through a real foreground session and its event stream."""

from contextlib import closing

import pytest

from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.agent.owl_messages import GUIDANCE, NOTE_UNFOLLOWED, SEND
from alysis_code.agent.owl_outcome_check import RESULT_CHECK_INSTRUCTIONS
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

workspace = _workspace_fixture


@pytest.mark.parametrize("delivery", ["explicit", "plain", "mixed"])
def test_foreground_chat_delivers_distinct_messages(workspace, monkeypatch, delivery):
    note = "Ελέγχω τις τιμές."
    update = "Βρήκα δύο επιλογές."
    answer = "Η πρώτη κοστίζει 12 €."
    steps = []
    calls = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            i = len(calls)
            calls.append(kwargs.get("tools"))
            if i < len(steps):
                return LLMResponse("Private scratch", steps[i], {})
            return LLMResponse(answer, [], {})

    def send(kind, text):
        return ToolCall("note-" + kind, SEND, {"kind": kind, "text": text})

    lookup = ToolCall("hidden-lookup", "web_search", {"query": "Private query"})
    if delivery == "plain":
        steps.append([lookup])
    else:
        if delivery == "mixed":
            steps.append([send("ack", note), lookup])
        else:
            steps.extend([[send("ack", note)], [lookup]])
        steps.extend([[send("update", update)], [send("final", answer)]])

    with closing(_Engine(workspace, monkeypatch, Model(answer))) as host:
        sid, session = _open(host)
        session.tools["web_search"] = ToolDef(
            "web_search", "Search", {"type": "object"}, lambda _: {"results": ["12 €", "17 €"]}
        )
        prompt = _owl_prompt(sid, "direct", "Ποια είναι η φθηνότερη επιλογή;")
        prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
        host.call("session/prompt", prompt)
        terminal = _terminal(host, sid)
        events = _owl_events(host, sid)
        assert terminal["type"] == "turn.done", events
        # The answer is the reply: told to send it with a tool, a model took any other one instead.
        offered = next(t["function"] for t in calls[0] if t["function"]["name"] == SEND)
        assert offered["parameters"]["properties"]["kind"]["enum"] == ["ack", "update"]
        assert len(calls) == len(steps) + (delivery == "plain")
        assert "Private" not in repr(events)
        assert "hidden-lookup" not in repr(events)
        assert len([e for e in events if e["type"] == "step.started"]) == 1
        messages = [e for e in events if e["type"] == "message.delta"]
        expected = [] if delivery == "plain" else [("ack", note), ("update", update)]
        assert [(m["kind"], m["text"]) for m in messages] == [*expected, ("final", answer)]
        assert [m["messageId"] for m in messages] == [
            e["messageId"] for e in events if e["type"] == "message.done"
        ]


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_silent_turn_always_has_one_final_message(status):
    events = []
    stream = OwlTurnStream(
        ("test-turn", "owl"),
        lambda u: events.append(u["event"]),
        guarded=True,
        chat_messages=True,
        requires_opening=True,
    )
    stream.stopped = status == "cancelled"
    stream.finish(status, {})
    stream.finish(status, {})
    finals = [e for e in events if e.get("kind") == "final"]
    assert len(finals) == 1 and finals[0]["text"].strip()
    assert events[-2]["type"] == "message.done"
    assert events[-1]["type"] in {"turn.blocked", "turn.failed", "turn.stopped"}


@pytest.mark.parametrize(
    "unsafe",
    [
        '{"query":"private"}',
        "mcp__calendar__events",
        "web_search",
        "call_9876",
        "step-42",
        '```json\n{"toolCallId":"private"}\n```',
        "send_owl_message",
        "DEBUG: private",
        "DEBUG: private\nINFO: also private",
        "e1f1ae56-5a39-41aa-916f-268137328ad1",
    ],
)
def test_chat_keeps_private_data_out_of_every_bubble(unsafe):
    events = []
    stream = OwlTurnStream(
        ("test-turn", "owl"),
        lambda u: events.append(u["event"]),
        guarded=True,
        chat_messages=True,
        requires_opening=True,
    )
    stream.progress_note({"kind": "ack", "text": unsafe})
    stream.answer_chunk(unsafe[:3])
    stream.answer_chunk(unsafe[3:])
    stream.finish("completed", {})
    assert unsafe not in repr(events)
    assert not stream.acked
    assert len([e for e in events if e.get("kind") == "final"]) == 1
    assert events[-1]["type"] != "turn.done"


@pytest.mark.parametrize("stopped", [False, True])
@pytest.mark.parametrize("guarded", [True, False])
@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        (
            "Setz das in die Datei:\n\n```\nDATABASE_URL=postgres://app:geheim@localhost:5432/app\n```\n\n"
            "Dann starte neu.",
            "Setz das in die Datei:\n\n```\nDATABASE_URL=postgres://app:<redacted>@localhost:5432/app\n"
            "```\n\nDann starte neu.",
        ),
        (
            f"Το κλειδί σου είναι ghp_{'a1' * 18}, κράτα το.",
            "Το κλειδί σου είναι <redacted>, κράτα το.",
        ),
    ],
)
def test_an_answer_that_holds_a_key_or_a_password_is_shown_without_it(
    answer, shown, guarded, stopped
):
    events = []
    stream = OwlTurnStream(
        ("test-turn", "owl"), lambda u: events.append(u["event"]), guarded=guarded
    )
    stream.answer_chunk(answer)
    if stopped:
        stream.freeze_reply(answer if guarded else "")
    else:
        stream.finish("completed", {})
        assert events[-1]["type"] == "turn.done"
    assert "".join(e["text"] for e in events if e["type"] == "message.delta") == shown


@pytest.mark.parametrize(
    "answer",
    [
        "Έγραψα το /workspace/δεύτερο.txt.",
        "The program is at ~/.local/bin/hello-owl, and the notes in ../notes/today.md.",
        r"El archivo está en C:\Users\ana\informe.docx.",
        "报告在 “/home/owl/报告/六月.pdf”。",
        "Run_12 failed because read_file has no path; step-3 is fine.",
        "ERROR: disk full\nThat line in your log means the disk has no room left.",
        "Your new id: e1f1ae56-5a39-41aa-916f-268137328ad1",
        "Owl mail lives at owls.alysis.ai, so write to me there.",
        "HTTP 404: η σελίδα δεν υπάρχει πια.",
        'Αυτό επιστρέφει:\n\n```json\n{"sessionId": "παράδειγμα", "days": 3}\n```',
    ],
)
def test_an_answer_that_names_a_place_or_a_step_is_shown_whole(answer):
    events = []
    stream = OwlTurnStream(
        ("test-turn", "owl"),
        lambda u: events.append(u["event"]),
        guarded=True,
        chat_messages=True,
        requires_opening=True,
    )
    stream.answer_chunk(answer)
    stream.finish("completed", {})
    assert [e["text"] for e in events if e.get("kind") == "final"] == [answer]
    assert events[-1]["type"] == "turn.done"
    # A note is one short line beside the work: it names no place and no step.
    noted = len(events)
    OwlTurnStream(
        ("next-turn", "owl"),
        lambda u: events.append(u["event"]),
        guarded=True,
        chat_messages=True,
        requires_opening=True,
    ).progress_note({"kind": "ack", "text": answer})
    assert answer not in repr(events[noted:])


@pytest.mark.parametrize("then", ["looks_up", "answers_anyway"])
def test_an_owl_that_names_a_step_and_answers_without_it_is_told_once(workspace, monkeypatch, then):
    # The model said it would look something up, then drafted an answer with no step: it reads that
    # fact once and decides. Taking the step delivers a checked answer; it is never told twice.
    note = "Θα ελέγξω την απόσταση."
    guess = "Περίπου 410 χλμ."
    answer = "Η απόσταση είναι 412 χλμ."
    seen = []
    checked = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            if messages[0]["content"] == RESULT_CHECK_INSTRUCTIONS:
                # The guess states a distance it never looked up: a result.
                checked.append(messages[-1]["content"])
                return LLMResponse('{"claims_result": true}', [], {})
            told = sum(NOTE_UNFOLLOWED in repr(m) for m in messages)
            seen.append(told)
            if len(seen) == 1:
                return LLMResponse(
                    "", [ToolCall("note-ack", SEND, {"kind": "ack", "text": note})], {}
                )
            if len(seen) == 2:
                return LLMResponse(guess, [], {})
            if then == "looks_up" and len(seen) == 3:
                return LLMResponse(
                    "", [ToolCall("lookup", "web_search", {"query": "distance"})], {}
                )
            return LLMResponse(answer if then == "looks_up" else guess, [], {})

    with closing(_Engine(workspace, monkeypatch, Model(answer))) as host:
        sid, session = _open(host)
        session.tools["web_search"] = ToolDef(
            "web_search", "Search", {"type": "object"}, lambda _: {"results": ["412 km"]}
        )
        prompt = _owl_prompt(sid, "direct", "Πόσο απέχει η Αθήνα από τα Ιωάννινα;")
        prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
        host.call("session/prompt", prompt)
        terminal = _terminal(host, sid)
        events = _owl_events(host, sid)
    assert seen[:3] == [0, 0, 1]
    assert max(seen) == 1
    if then == "looks_up":
        assert terminal["type"] == "turn.done", events
        assert len([e for e in events if e["type"] == "step.started"]) == 1
        final = [e for e in events if e["type"] == "message.delta"][-1]
        assert final["text"] == answer
        assert not checked
    else:
        # Then told once that its guess claims a result, a different fact. The same guess again
        # keeps the card.
        assert len(seen) == 4
        assert NOTE_UNFOLLOWED not in repr(events)
        assert len(checked) == 2 and all(guess in read for read in checked)
        assert terminal["type"] == "turn.blocked", events
        assert guess not in repr(events)


def test_an_acknowledgement_is_never_proof_of_work():
    events = []
    stream = OwlTurnStream(
        ("test-turn", "owl"),
        lambda u: events.append(u["event"]),
        guarded=True,
        chat_messages=True,
        requires_opening=True,
    )
    stream.progress_note({"kind": "update", "text": "Nothing happened."})
    stream.progress_note({"kind": "ack", "text": "One. Two."})
    stream.progress_note({"kind": "ack", "text": "I’ll check the calendar first."})
    stream.progress_note({"kind": "ack", "text": "Starting again."})
    stream.answer_chunk("It’s booked.")
    stream.finish("completed", {})
    assert [e["kind"] for e in events if e["type"] == "message.delta"] == ["ack", "final"]
    assert stream.opening_note == "I’ll check the calendar first."
    assert "booked" not in repr(events)
    assert events[-1]["type"] == "turn.blocked"


@pytest.mark.parametrize(
    "answer",
    [
        '```json\n{"name":"Ana","step_count":2}\n```',
        "`step_count` is the number of steps.",
        "| Key | Value |\n| --- | --- |\n| step_count | 2 |",
        "[The source](https://example.org/a/b)",
        "Your report is at ~/Documents/report.md, next to ./notes/plan.txt.",
        "Η αναφορά είναι στο ~/Έγγραφα/αναφορά.docx.",
        "/etc/hosts をメモ帳で開いてください。",
        "The order ID in the file is e1f1ae56-5a39-41aa-916f-268137328ad1.",
        "The log stops here:\nERROR: disk full\nFree some space and run it again.",
        "Rename `call_user` to `notify`, then do step-2 of the guide.",
        "In the API, `web_search` is the name of the built-in search tool.",
    ],
)
def test_chat_preserves_authored_examples_in_the_final_reply(answer):
    events = []
    stream = OwlTurnStream(
        ("test-turn", "owl"),
        lambda u: events.append(u["event"]),
        guarded=True,
        chat_messages=True,
        requires_opening=True,
    )
    stream.answer_chunk(answer)
    stream.finish("completed", {})
    assert events[-1]["type"] == "turn.done"
    assert events[-1]["summary"] == answer
    assert [e["text"] for e in events if e.get("kind") == "final"] == [answer]


@pytest.mark.parametrize("order", ["cancelled", "completed", "unconfirmed"])
def test_chat_stop_never_replaces_a_completed_answer_or_revives_a_cancelled_turn(order):
    events = []
    stream = OwlTurnStream(
        ("test-turn", "owl"),
        lambda u: events.append(u["event"]),
        guarded=True,
        chat_messages=True,
        requires_opening=True,
    )
    stream.progress_note({"kind": "ack", "text": "I’ll check the prices."})
    stream.start_step({"call_id": "read-1", "name": "web_search"})
    stream.finish_step({"call_id": "read-1", "success": True})
    if order != "completed":
        stream.freeze_reply("")
    stream.answer_chunk("The fare is €12.")
    stream.finish("cancelled" if order == "cancelled" else "completed", {})
    stream.finish("cancelled", {})
    assert [e["type"] for e in events if e["type"].startswith("turn.")] == [
        {"cancelled": "turn.stopped", "completed": "turn.done", "unconfirmed": "turn.failed"}[order]
    ]
    assert [e["kind"] for e in events if e["type"] == "message.delta"] == ["ack", "final"]
    assert ("The fare is €12." in repr(events)) is (order == "completed")


@pytest.mark.parametrize("echo", ["silent", "repeated", "late", "cancelled"])
def test_chat_lookup_does_not_make_an_opening_note_a_result(echo):
    events = []
    note = "I’ll check the departures."
    stream = OwlTurnStream(
        ("test-turn", "owl"),
        lambda u: events.append(u["event"]),
        guarded=True,
        chat_messages=True,
        requires_opening=True,
    )
    if echo != "late":
        stream.progress_note({"kind": "ack", "text": note})
    stream.start_step({"call_id": "read-1", "name": "web_search"})
    stream.finish_step({"call_id": "read-1", "success": True})
    if echo == "late":
        stream.progress_note({"kind": "ack", "text": note})
    if echo == "cancelled":
        assert stream.freeze_reply(note) == ""
        stream.finish("cancelled", {})
        assert events[-1]["type"] == "turn.stopped"
    else:
        if echo != "silent":
            stream.answer_chunk(note.replace(" ", "  "))
        stream.finish("completed", {})
        assert events[-1]["type"] == "turn.blocked"
    messages = [e for e in events if e["type"] == "message.delta"]
    assert [e["kind"] for e in messages] == (["final"] if echo == "late" else ["ack", "final"])
    assert messages[-1]["messageId"] == "outcome"
    assert messages[-1]["text"] != note


def test_the_way_to_answer_is_no_ban_on_tools():
    """Read alone, "without a tool" made owls refuse half the reminders they were asked for."""
    sentences = " ".join(GUIDANCE.split()).split(". ")
    [answer] = [sentence for sentence in sentences if "itself is the final answer" in sentence]
    assert "needs no tool to reach them" in answer
    assert not [sentence for sentence in sentences if "without a tool" in sentence]
