"""A file left out of a stopped message must not reach the model again.

The desktop app sends the message again without it and records in the chat's log which
attachments it took out; a resume then rebuilds the conversation without the tries that had them.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta

import pytest
from test_acp_session_load import _Model
from test_conversation_compaction import _append_turns, _FakeCompactorClient, _summary
from test_lifecycle_desktop_resume_memory import (
    CONSTRAINT,
    NEXT_MESSAGE,
    SAVED_SESSION,
    _check_memory,
    _check_no_orphan,
    _Desktop,
    _offline,  # noqa: F401 - fixture
    _seed,
    workspace,  # noqa: F401 - fixture
)
from test_session_reopen import _session

from alysis_code.agent.plan_state import restore_plan_from_events
from alysis_code.memory_artifacts import _registry
from alysis_code.memory_evidence import session_receipts, stored_receipts
from alysis_code.memory_sources import _local_index
from alysis_code.taken_out_files import left_the_conversation, without_files_taken_out
from alysis_code.tools.artifacts import SessionArtifactReadError

KEPT, TAKEN = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
SECRET = "Μυστικό περιεχόμενο 4711"
COPY = "/chat/.alysis_images/file-abc/συμβόλαιο.docx"


def _message(text: str, *references: str) -> tuple[str, dict]:
    items = [
        f"[Attached item]\nUser attached file: /home/me/{reference[:4]}.docx\n"
        f"Attachment snapshot: {reference}\nCopy for reading: {COPY}\n{SECRET}"
        for reference in references
    ]
    return "user_message", {
        "content": "\n".join([text, *items]),
        "images": [{"path": f"{COPY}.jpg", "mime": "image/jpeg", "bytes": 3}],
    }


def _reading(call_id: str) -> list[tuple[str, dict]]:
    arguments = {"action": "read", "path": COPY}
    call = {
        "id": call_id,
        "type": "function",
        "function": {"name": "document_operation", "arguments": json.dumps(arguments)},
    }
    return [
        (
            "assistant_message",
            {"message": {"role": "assistant", "content": SECRET, "tool_calls": [call]}},
        ),
        ("tool_call", {"name": "document_operation", "arguments": arguments, "step": 1}),
        (
            "tool_result",
            {"name": "document_operation", "tool_call_id": call_id, "result": {"text": SECRET}},
        ),
        ("turn_interrupted", {"reason": "cancelled_by_user"}),
    ]


TAKEN_OUT = ("files_taken_out", {"attachments": [TAKEN]})


def _write(workspace, events) -> None:  # noqa: F811
    chat = _session(workspace, SAVED_SESSION, _Model("Acknowledged."))
    try:
        for kind, payload in events:
            chat.store.append(kind, payload)
    finally:
        chat.close()


def _next_request(workspace, monkeypatch, *, same_session=True) -> list[dict]:  # noqa: F811
    desktop = _Desktop(workspace, monkeypatch)
    try:
        session_id, _ = desktop.resume(same_session=same_session, full_history=True)
        return desktop.send_next(session_id)
    finally:
        desktop.close()


def _clean(request: list[dict]) -> None:
    text = json.dumps(request, ensure_ascii=False)
    for trace in (SECRET, COPY, TAKEN):
        assert trace not in text
    _check_no_orphan(request)


@pytest.mark.parametrize("same_session", [True, False], ids=["app-chat", "other-session"])
def test_nothing_of_the_tries_with_the_file_reaches_the_model(workspace, monkeypatch, same_session):  # noqa: F811
    _write(
        workspace,
        [
            ("user_message", {"content": "Πρώτη ερώτηση"}),
            ("assistant_message", {"content": "Πρώτη απάντηση"}),
            _message("Compare them", KEPT, TAKEN),
            *_reading("a"),
            _message("Compare them", KEPT, TAKEN),
            *_reading("b"),
            TAKEN_OUT,
        ],
    )
    request = _next_request(workspace, monkeypatch, same_session=same_session)
    _clean(request)
    contents = [message.get("content") for message in request]
    assert "Πρώτη ερώτηση" in contents and "Πρώτη απάντηση" in contents
    assert NEXT_MESSAGE in contents


def test_it_stays_away_when_the_chat_is_opened_again(workspace, monkeypatch):  # noqa: F811
    _write(workspace, [_message("Read it", TAKEN), *_reading("a")])
    # The second try resumed the chat, which saves the conversation so far, file and all.
    assert SECRET in json.dumps(_next_request(workspace, monkeypatch), ensure_ascii=False)
    _write(workspace, [_message("Read it", TAKEN), *_reading("b"), TAKEN_OUT])
    for _ in range(2):
        _clean(_next_request(workspace, monkeypatch))


def test_the_same_file_in_another_message_stays(workspace, monkeypatch):  # noqa: F811
    """Attached to an earlier, answered message, or put back into a later one."""
    _write(
        workspace,
        [
            _message("Earlier message", KEPT),
            ("assistant_message", {"content": "Answered."}),
            _message("Read it", TAKEN),
            *_reading("a"),
            TAKEN_OUT,
            _message("Later message", "33333333-3333-4333-8333-333333333333"),
        ],
    )
    text = json.dumps(_next_request(workspace, monkeypatch), ensure_ascii=False)
    assert "Earlier message" in text and "Later message" in text and SECRET in text
    assert TAKEN not in text


def test_what_the_person_added_in_words_meanwhile_stays(workspace, monkeypatch):  # noqa: F811
    _, with_file = _message("Und diese Datei", TAKEN)
    added = "Μόνο τις τιμές, παρακαλώ"
    for call_id in ("a", "b"):
        call, tool_call, result, stopped = _reading(call_id)
        steered = {"step": 1, "messages": [added, with_file["content"]]}
        _write(
            workspace,
            [
                _message("Compare them", KEPT, TAKEN),
                *(call, tool_call, result),
                ("steer_message_delivered", steered if call_id == "a" else {"step": 1}),
                stopped,
            ],
        )
    _write(workspace, [TAKEN_OUT])
    for _ in range(2):
        request = _next_request(workspace, monkeypatch)
        _clean(request)
        said = [str(message["content"]) for message in request if message["role"] == "user"]
        assert sum(added in text for text in said) == 1
        assert NEXT_MESSAGE in said[-1]


def test_a_summary_made_during_such_a_try_goes_and_the_one_before_it_stays(workspace, monkeypatch):  # noqa: F811
    _seed(workspace, messages_after=4)
    chat = _session(workspace, SAVED_SESSION, _Model("Acknowledged."))
    try:
        for kind, payload in (_message("Read it", TAKEN), *_reading("a")):
            chat.store.append(kind, payload)
        chat.messages.append({"role": "user", "content": SECRET})
        _append_turns(chat, count=14, prefix="more")
        summary = _summary(decisions=[])
        summary["constraints"] = [SECRET]
        compactor = chat.conversation_compactor
        compactor.compactor_client = _FakeCompactorClient([summary])
        _, changed = compactor.compact_now(
            messages=chat.messages, tool_list=chat.tool_list, main_model="test-model"
        )
        assert changed
        chat.store.append(*TAKEN_OUT)
    finally:
        chat.close()
    desktop = _Desktop(workspace, monkeypatch)
    try:
        session_id, _ = desktop.resume(same_session=True, full_history=True)
        state = desktop.agent(session_id).conversation_compactor.state
        assert SECRET not in json.dumps([state.summary, state.pins], ensure_ascii=False)
        request = desktop.send_next(session_id)
    finally:
        desktop.close()
    _clean(request)
    _check_memory(request)
    assert CONSTRAINT in json.dumps(request, ensure_ascii=False)


def test_a_plan_made_in_such_a_try_goes_with_it():
    def plan(text):
        items = [{"id": "1", "text": text, "status": "pending"}]
        return {
            "type": "plan_updated",
            "payload": {"version": 1, "revision": 1, "items": items},
        }

    kind, payload = _message("Read it", TAKEN)
    events = [plan("before"), {"type": kind, "payload": payload}, plan(SECRET)]
    assert restore_plan_from_events(events).items[0].text == SECRET
    taken_out = {"type": TAKEN_OUT[0], "payload": TAKEN_OUT[1]}
    assert restore_plan_from_events([*events, taken_out]).items[0].text == "before"


def test_only_a_message_that_names_the_file_starts_a_try():
    said = {"type": "user_message", "payload": {"content": f"What is {TAKEN}?"}}
    kind, payload = _message("Read it", TAKEN)
    settings = {"type": "session_start", "payload": {"mode": "auto"}}
    events = [said, {"type": kind, "payload": payload}, settings]
    taken_out = {"type": TAKEN_OUT[0], "payload": TAKEN_OUT[1]}
    assert without_files_taken_out([*events, taken_out]) == [said, settings]
    for damaged in (None, [], {}, {"attachments": "x"}, {"attachments": [None, ""]}):
        assert without_files_taken_out([*events, {**taken_out, "payload": damaged}]) == events


def test_what_memory_gave_such_a_try_is_no_longer_named(workspace):  # noqa: F811
    receipts = [
        {"id": name, "turn_id": "t", "sources": [{"scope": "general", "records": []}]}
        for name in ("before", "during")
    ]
    before, during = (("memory_delivery", receipt) for receipt in receipts)
    source = ("memory_source:during", {"scope": "general"})
    artifact = {"locator": "during", "scope": "general"}
    _write(
        workspace,
        [
            before,
            _message("Read it", TAKEN),
            during,
            source,
            ("memory_artifact_created", artifact),
            TAKEN_OUT,
        ],
    )
    chat = _session(workspace, SAVED_SESSION, _Model("Acknowledged."))
    try:
        assert [item["id"] for item in stored_receipts(chat.store)] == ["before"]
        assert [item["id"] for item in session_receipts(chat)] == ["before"]
        assert set(_local_index(chat)["receipts"]) == {"before"}
        assert not _local_index(chat)["sources"]
        assert not _registry(chat)
    finally:
        chat.close()


def _store_file(chat, name: str, text: str) -> str:
    """A long result or an older part of the chat, kept beside the log as the engine does."""
    path = chat.store.runtime_artifact_path(*name.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)  # a file's time can lie a tick behind the clock of the log
    path.write_text(json.dumps({"text": text}, ensure_ascii=False), encoding="utf-8")
    return chat.store.session_artifact_layout.register_artifact(path)


@pytest.mark.parametrize("boundary", [TAKEN_OUT, ("conversation_cleared", {})], ids=lambda b: b[0])
def test_what_such_a_try_stored_is_neither_found_nor_read(workspace, boundary):  # noqa: F811
    names = ("tool_outputs/step1_document_operation_a.json", "history/chunk_0001.jsonl")
    chat = _session(workspace, SAVED_SESSION, _Model("Acknowledged."))
    try:
        find = chat.tools["history_search"].run
        read = chat.tools["session_artifact_read"].run
        before = _store_file(chat, "tool_outputs/step1_fs_read_before.json", "Μυστικό before")
        kind, payload = _message("Read it", TAKEN)
        chat.store.append(kind, payload)
        during = [_store_file(chat, name, SECRET) for name in (*names, "memory/summary.json")]
        assert SECRET in json.dumps(find({"pattern": "Μυστικό"}), ensure_ascii=False)
        assert SECRET in read({"handle": during[0]})["content"]

        time.sleep(0.05)
        chat.store.append(*boundary)
        after = _store_file(chat, "tool_outputs/step1_fs_read_after.json", "Μυστικό after")
        # A file with the same name, written again since, holds what is new.
        _store_file(chat, names[1], "Μυστικό again")
        shown = [after] if boundary[0] == "conversation_cleared" else [before, after]

        found = json.dumps(find({"pattern": "Μυστικό"}), ensure_ascii=False)
        assert "Μυστικό after" in found and "Μυστικό again" in found and SECRET not in found
        assert ("Μυστικό before" in found) is (before in shown)
        listed = [item["handle"] for item in read({"list_handles": True})["available_handles"]]
        assert set(shown) <= set(listed) and not set(during) & set(listed)
        for handle in shown:
            assert "Μυστικό" in read({"handle": handle})["content"]
        locator = chat.store.session_artifact_layout.artifact_locator(names[0])
        for reference in ({"handle": during[0]}, {"locator": locator}):
            with pytest.raises(SessionArtifactReadError) as refused:
                read(reference)
            assert during[0] not in json.dumps(refused.value.result_payload)
    finally:
        chat.close()


def test_a_period_needs_both_its_ends(tmp_path):
    """The app writes its record itself, in milliseconds and with a Z."""
    now = datetime.now(UTC)
    stored = tmp_path / "chunk_0001.jsonl"
    stored.write_text("{}")
    os.utime(stored, (now.timestamp(), now.timestamp()))
    kind, payload = _message("Read it", TAKEN)
    begin = (now - timedelta(minutes=1)).isoformat()
    end = (now + timedelta(minutes=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def left(start, stop, references=(TAKEN,)):
        taken_out = {"type": TAKEN_OUT[0], "ts": stop, "payload": {"attachments": [*references]}}
        return left_the_conversation([{"type": kind, "ts": start, "payload": payload}, taken_out])(
            stored
        )

    assert left(begin, end)
    assert not left(begin, begin) and not left(end, end)
    assert not left(begin, end, references=[KEPT])
    for damaged in (None, "", "yesterday"):
        assert not left(damaged, end) and not left(begin, damaged)
