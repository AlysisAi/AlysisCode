from __future__ import annotations

import json
from pathlib import Path

from alysis_code.acp.updates import SessionUpdates, permission_tool_call


def _texts(updates: list[dict]) -> list[str]:
    return [update["content"]["text"] for update in updates]


def test_streamed_reply_is_sent_once() -> None:
    updates = SessionUpdates(Path("/work"))
    sent = []
    for piece in ("Οι τιμές ", "είναι €0, ", "€1, €5 και €15."):
        sent += updates.updates("message_delta", {"text": piece, "worker_id": None})
    sent += updates.updates("message_end", {"text": "Οι τιμές είναι €0, €1, €5 και €15."})
    assert [update["sessionUpdate"] for update in sent] == ["agent_message_chunk"] * 3
    assert "".join(_texts(sent)) == "Οι τιμές είναι €0, €1, €5 και €15."


def test_a_reply_that_was_not_streamed_is_sent_at_its_end() -> None:
    updates = SessionUpdates(Path("/work"))
    assert _texts(updates.updates("message_end", {"text": "done"})) == ["done"]
    # The next message starts on its own paragraph.
    assert _texts(updates.updates("message_delta", {"text": "next"})) == ["\n\nnext"]


def test_a_subagents_words_are_not_the_reply() -> None:
    updates = SessionUpdates(Path("/work"))
    assert updates.updates("message_delta", {"text": "child", "worker_id": "w1"}) == []
    assert updates.updates("message_end", {"text": "child", "worker_id": "w1"}) == []


def test_a_restarted_stream_that_repeats_itself_sends_only_the_new_part() -> None:
    updates = SessionUpdates(Path("/work"))
    sent = updates.updates("message_delta", {"text": "Hello wor"})
    sent += updates.updates("message_delta", {"text": "", "reset": True})
    sent += updates.updates("message_delta", {"text": "Hello"})
    sent += updates.updates("message_delta", {"text": " world, all."})
    sent += updates.updates("message_delta", {"text": " Bye."})
    sent += updates.updates("message_end", {"text": "Hello world, all. Bye."})
    assert "".join(_texts(sent)) == "Hello world, all. Bye."


def test_a_restarted_stream_that_changes_its_answer_ends_with_the_whole_new_answer() -> None:
    updates = SessionUpdates(Path("/work"))
    sent = updates.updates("message_delta", {"text": "Αύριο θα"})
    sent += updates.updates("message_delta", {"text": "", "reset": True})
    sent += updates.updates("message_delta", {"text": "Σήμερα είναι"})
    assert _texts(sent) == ["Αύριο θα"]
    sent += updates.updates("message_end", {"text": "Σήμερα είναι Πέμπτη."})
    assert _texts(sent) == ["Αύριο θα", "\n\nΣήμερα είναι Πέμπτη."]


def test_a_turn_that_ends_without_closing_its_message_still_delivers_it() -> None:
    updates = SessionUpdates(Path("/work"))
    updates.updates("message_delta", {"text": "partial"})
    updates.updates("message_delta", {"text": "", "reset": True})
    updates.updates("message_delta", {"text": "other"})
    assert _texts(updates.finish()) == ["\n\nother"]
    assert updates.finish() == []


def _stream(updates: SessionUpdates, text: str, *, pieces: int = 3) -> list[dict]:
    size = max(1, len(text) // pieces)
    sent: list[dict] = []
    for start in range(0, len(text), size):
        sent += updates.updates("message_delta", {"text": text[start : start + size]})
    return sent + updates.updates("message_end", {"text": text})


def test_an_answer_given_again_later_in_the_prompt_is_sent_once() -> None:
    updates = SessionUpdates(Path("/work"))
    answer = "- Free — €0\n- Beta — €1\n- Alpha — €5\n- Pro — €15"
    sent = _stream(updates, answer)
    # A check asked the model to look again; it gives the same answer, streamed and closed.
    sent += _stream(updates, answer + "\n")
    # The bridge closes the turn's final message once more, without streaming it.
    sent += updates.updates("message_end", {"text": answer})
    sent += updates.finish()
    assert "".join(_texts(sent)) == answer


def test_a_later_message_that_starts_the_same_but_goes_on_is_sent_whole() -> None:
    updates = SessionUpdates(Path("/work"))
    first = "Οι τιμές είναι €0, €1, €5 και €15."
    sent = _stream(updates, first)
    second = first + " Το Alpha προτείνεται."
    sent += _stream(updates, second)
    assert "".join(_texts(sent)) == first + "\n\n" + second


def test_a_later_message_that_differs_streams_as_usual() -> None:
    updates = SessionUpdates(Path("/work"))
    sent = _stream(updates, "Opening the page.")
    later = updates.updates("message_delta", {"text": "The page lists four plans."})
    assert _texts(later) == ["\n\nThe page lists four plans."]
    sent += later + updates.updates("message_end", {"text": "The page lists four plans."})
    assert "".join(_texts(sent)) == "Opening the page.\n\nThe page lists four plans."


def test_a_message_after_a_tool_call_starts_where_the_tool_left_off() -> None:
    updates = SessionUpdates(Path("/work"))
    _stream(updates, "Ανοίγω τη σελίδα.")
    updates.updates(
        "tool_call_started", {"call_id": "c1", "name": "fs_read", "arguments_preview": "{}"}
    )
    # The host shows the tool call between the two messages: no extra break.
    assert _texts(updates.updates("message_delta", {"text": "Η σελίδα"})) == ["Η σελίδα"]


def test_messages_in_a_row_never_run_together() -> None:
    updates = SessionUpdates(Path("/work"))
    sent = _stream(updates, "**Sum: 129**")
    # A check sends the model back; it says something new, then the turn's final message adds a note.
    sent += _stream(updates, "Checked both files again.")
    sent += updates.updates(
        "message_end", {"text": "Both files are correct.\n\nNot verified: one check."}
    )
    assert "".join(_texts(sent)) == (
        "**Sum: 129**\n\nChecked both files again.\n\nBoth files are correct.\n\nNot verified: one check."
    )


def test_the_next_prompt_may_say_the_same_again() -> None:
    updates = SessionUpdates(Path("/work"))
    _stream(updates, "Done.")
    updates.finish()
    assert "".join(_texts(_stream(updates, "Done."))) == "Done."


def test_reasoning_is_sent_as_thought() -> None:
    updates = SessionUpdates(Path("/work"))
    (thought,) = updates.updates("reasoning_delta", {"block_id": "b", "text": "Σκέφτομαι"})
    assert thought == {
        "sessionUpdate": "agent_thought_chunk",
        "content": {"type": "text", "text": "Σκέφτομαι"},
    }


def test_tool_calls_carry_kind_title_input_and_absolute_locations(tmp_path: Path) -> None:
    updates = SessionUpdates(tmp_path)
    (shell,) = updates.updates(
        "tool_call_started",
        {"call_id": "c1", "name": "shell_run", "arguments_preview": json.dumps({"command": "ls"})},
    )
    assert shell["kind"] == "execute"
    assert shell["status"] == "in_progress"
    assert shell["rawInput"] == {"command": "ls"}
    (read,) = updates.updates(
        "tool_call_started",
        {
            "call_id": "c2",
            "name": "fs_read",
            "arguments_preview": json.dumps({"path": "δεδομένα.csv"}),
        },
    )
    assert read["kind"] == "read"
    assert read["locations"] == [{"path": str(tmp_path / "δεδομένα.csv")}]
    assert "δεδομένα.csv" in read["title"]
    (mcp,) = updates.updates(
        "tool_call_started",
        {"call_id": "c3", "name": "mcp__computer__click", "arguments_preview": '{"x": 1, "y"'},
    )
    # Arguments cut short are not passed on as if they were whole.
    assert mcp["title"] == "mcp__computer__click" and "rawInput" not in mcp
    (done,) = updates.updates(
        "tool_call_completed", {"call_id": "c1", "success": True, "result_preview": "a.txt"}
    )
    assert done == {
        "sessionUpdate": "tool_call_update",
        "toolCallId": "c1",
        "status": "completed",
        "content": [{"type": "content", "content": {"type": "text", "text": "a.txt"}}],
    }
    (failed,) = updates.updates(
        "tool_call_completed", {"call_id": "c3", "success": False, "result_preview": ""}
    )
    assert failed["status"] == "failed" and "content" not in failed
    assert updates.updates("tool_call_completed", {"call_id": "unknown", "success": True}) == []


def test_permission_for_a_command_names_the_command(tmp_path: Path) -> None:
    call = permission_tool_call(
        {
            "approval_id": "a1",
            "approval_kind": "shell_run",
            "command": "rm -rf build",
            "preview": "rm -rf build",
            "reason": "review mode asks before commands",
            "files": ["build"],
            "tool_call_id": None,
        },
        known=None,
        workspace=tmp_path,
    )
    assert call["toolCallId"] == "approval-a1"
    assert call["kind"] == "execute"
    assert call["rawInput"] == {"command": "rm -rf build"}
    assert call["locations"] == [{"path": str(tmp_path / "build")}]
    assert call["content"][0]["content"]["text"] == "review mode asks before commands"


def test_permission_for_an_mcp_tool_keeps_its_name_and_is_not_a_command(tmp_path: Path) -> None:
    payload = {
        "approval_id": "a2",
        "approval_kind": "mcp_tool_run:computer/click",
        "command": "mcp__computer__click",
        "preview": "Run MCP tool\nserver: computer\ntool: click",
        "tool_call_id": "c9",
    }
    alone = permission_tool_call(payload, known=None, workspace=tmp_path)
    assert alone["toolCallId"] == "c9"
    assert alone["title"] == "mcp__computer__click"
    assert "rawInput" not in alone
    updates = SessionUpdates(tmp_path)
    updates.updates(
        "tool_call_started",
        {"call_id": "c9", "name": "mcp__computer__click", "arguments_preview": '{"x": 3}'},
    )
    known = permission_tool_call(payload, known=updates.tool("c9"), workspace=tmp_path)
    assert known["title"] == "mcp__computer__click"
    assert known["rawInput"] == {"x": 3}


def _checked() -> SessionUpdates:
    return SessionUpdates(Path("/work"), checked_answers=True)


def _run(updates: SessionUpdates, events: list[tuple[str, dict]]) -> list[dict]:
    sent: list[dict] = []
    for event_type, payload in events:
        sent += updates.updates(event_type, payload)
    return sent


def _message_text(sent: list[dict]) -> str:
    return "".join(
        update["content"]["text"]
        for update in sent
        if update["sessionUpdate"] == "agent_message_chunk"
    )


def test_a_checked_answer_is_shown_only_after_the_check_passes_it() -> None:
    updates = _checked()
    streaming = _run(
        updates,
        [
            ("message_delta", {"text": "Έφτιαξα το "}),
            ("message_delta", {"text": "primes.csv."}),
            ("reply_check", {"state": "started"}),
        ],
    )
    assert _message_text(streaming) == ""
    assert streaming[-1]["sessionUpdate"] == "tool_call" and streaming[-1]["kind"] == "think"
    done = _run(
        updates,
        [
            ("reply_check", {"state": "finished", "outcome": "final"}),
            ("message_end", {"text": "Έφτιαξα το primes.csv."}),
        ],
    )
    assert done[0] == {
        "sessionUpdate": "tool_call_update",
        "toolCallId": streaming[-1]["toolCallId"],
        "status": "completed",
        "_meta": {"alysis": {"traceVisibility": "internal"}},
    }
    assert _message_text(done) == "Έφτιαξα το primes.csv."
    assert updates.finish() == []


def test_a_draft_the_check_sends_back_is_never_shown() -> None:
    updates = _checked()
    sent = _run(
        updates,
        [
            ("message_delta", {"text": "I created primes.csv and summary.txt."}),
            ("reply_check", {"state": "started"}),
            ("reply_check", {"state": "finished", "outcome": "revise"}),
            ("message_delta", {"text": "", "reset": True}),
            ("tool_call_started", {"call_id": "w2", "name": "fs_write", "arguments_preview": "{}"}),
            ("tool_call_completed", {"call_id": "w2", "success": True}),
            ("message_delta", {"text": "Both files are saved."}),
            ("reply_check", {"state": "started"}),
            ("reply_check", {"state": "finished", "outcome": "final"}),
            ("message_end", {"text": "Both files are saved."}),
        ],
    )
    assert "summary.txt" not in _message_text(sent)
    assert _message_text(sent).strip() == "Both files are saved."
    assert [u["toolCallId"] for u in sent if u["sessionUpdate"] == "tool_call"] == [
        "reply-check-1",
        "w2",
        "reply-check-2",
    ]


def test_words_before_a_tool_call_are_shown_with_it() -> None:
    updates = _checked()
    sent = _run(
        updates,
        [
            ("message_delta", {"text": "Ανοίγω τη σελίδα."}),
            ("message_end", {"text": "Ανοίγω τη σελίδα."}),
            (
                "tool_call_started",
                {"call_id": "b1", "name": "browser_open", "arguments_preview": "{}"},
            ),
        ],
    )
    assert _message_text(sent) == "Ανοίγω τη σελίδα."
    assert sent[-1]["sessionUpdate"] == "tool_call"


def test_a_message_the_turn_goes_on_past_unchecked_is_not_shown() -> None:
    updates = _checked()
    sent = _run(
        updates,
        [
            ("message_delta", {"text": "Draft that a check sent back."}),
            ("message_end", {"text": "Draft that a check sent back."}),
            ("reasoning_delta", {"text": "Looking again."}),
            ("message_delta", {"text": "Final."}),
            ("reply_check", {"state": "started"}),
            ("reply_check", {"state": "finished", "outcome": "final"}),
            ("message_end", {"text": "Final."}),
        ],
    )
    assert _message_text(sent) == "Final."


def test_the_turns_last_unchecked_message_is_its_last_word() -> None:
    # The engine's own message (a turn that ran out, a check that gave no verdict) has no check.
    updates = _checked()
    _run(
        updates,
        [
            ("message_delta", {"text": "Draft."}),
            ("reply_check", {"state": "started"}),
            ("reply_check", {"state": "finished", "outcome": "unavailable"}),
            ("message_delta", {"text": "The answer could not be checked."}),
            ("message_end", {"text": "The answer could not be checked."}),
        ],
    )
    assert _message_text(updates.finish()) == "The answer could not be checked."


def test_a_draft_still_being_checked_when_the_turn_stops_is_dropped() -> None:
    updates = _checked()
    _run(
        updates,
        [
            ("message_delta", {"text": "Half an answer"}),
            ("reply_check", {"state": "started"}),
        ],
    )
    owed = updates.finish()
    assert _message_text(owed) == ""
    assert owed == [
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "reply-check-1",
            "status": "failed",
            "_meta": {"alysis": {"traceVisibility": "internal"}},
        }
    ]


def test_internal_owl_tools_are_marked_at_start_and_finish() -> None:
    updates = _checked()
    for call, name in (("plan", "update_plan"), ("memory", "read_memory"), ("file", "fs_read")):
        start = updates.updates("tool_call_started", {"call_id": call, "name": name})[-1]
        finish = updates.updates("tool_call_completed", {"call_id": call, "success": True})[-1]
        expected = {"alysis": {"traceVisibility": "internal"}} if call != "file" else None
        assert start.get("_meta") == finish.get("_meta") == expected


def test_a_session_without_checks_streams_as_before() -> None:
    updates = SessionUpdates(Path("/work"))
    sent = _run(
        updates,
        [
            ("message_delta", {"text": "Live"}),
            ("reply_check", {"state": "started"}),
        ],
    )
    assert _message_text(sent) == "Live"
    assert len(sent) == 1


def test_a_permission_that_needs_a_fresh_decision_says_so(tmp_path: Path) -> None:
    base = {
        "approval_id": "a3",
        "approval_kind": "mcp_tool_run:alysis-slack/slack_send_message",
        "command": "mcp__alysis-slack__slack_send_message",
        "preview": "Run MCP tool\nserver: alysis-slack\ntool: slack_send_message",
        "tool_call_id": "c10",
    }
    for flag in ("always_ask_person", "mandatory_explicit_approval", "allow_for_session_disabled"):
        call = permission_tool_call(
            {**base, "metadata": {flag: True}}, known=None, workspace=tmp_path
        )
        assert call["_meta"] == {"alysis": {"askEveryTime": True}}
    for metadata in (None, {}, {"always_ask_person": "yes"}, {"connector_effect": "own_change"}):
        payload = dict(base) if metadata is None else {**base, "metadata": metadata}
        assert "_meta" not in permission_tool_call(payload, known=None, workspace=tmp_path)


def test_an_mcp_tool_is_named_as_the_engine_s_own_events_carry_it(tmp_path: Path) -> None:
    # The engine's protocol events call every MCP tool just an external tool, with its full name
    # beside it; ACP hosts get the full name as the title, on the tool call and on its approval.
    from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface

    events: list[dict] = []
    surface = ProtocolEventSurface(context=EventContext("session"), emit=events.append)
    surface.emit_tool_call_started(
        "c1",
        "mcp__alysis_notion__notion_create_comment",
        json.dumps({"page_id": "p1", "markdown": "Ελέγχθηκε"}, ensure_ascii=False),
    )
    surface.emit_tool_call_started("c2", "fs_read", json.dumps({"path": "a.txt"}))
    started = [event["payload"] for event in events if event["type"] == "tool_call_started"]
    assert started[0]["name"] == "external_tool"
    assert started[0]["mcp_tool"] == "mcp__alysis_notion__notion_create_comment"
    assert started[1]["name"] == "fs_read" and "mcp_tool" not in started[1]

    updates = SessionUpdates(tmp_path)
    (mcp,) = updates.updates("tool_call_started", started[0])
    assert mcp["title"] == "mcp__alysis_notion__notion_create_comment"
    assert mcp["kind"] == "other"
    assert mcp["rawInput"] == {"page_id": "p1", "markdown": "Ελέγχθηκε"}
    call = permission_tool_call(
        {
            "approval_id": "a3",
            "approval_kind": "mcp",
            "command": "mcp__alysis_notion__notion_create_comment",
            "tool_call_id": "c1",
            "metadata": {"always_ask_person": True},
        },
        known=updates.tool("c1"),
        workspace=tmp_path,
    )
    assert call["title"] == "mcp__alysis_notion__notion_create_comment"
    assert call["_meta"] == {"alysis": {"askEveryTime": True}}
    # An event without the full name still gets a general title, never a made-up one.
    (bare,) = updates.updates(
        "tool_call_started", {"call_id": "c3", "name": "external_tool", "arguments_preview": "{}"}
    )
    assert bare["title"] == "Use connected tool"
