"""LC-02 (F2) on the desktop path: a bounded resume keeps the conversation's memory and whole turns.

After a compaction, the session log holds a snapshot of the model's view that starts with the
pins (what the user said, word for word) and the summary. The app resumes a chat with
``session.resume`` and ``max_messages`` 500, and that bound is what the app is shown. The model
gets the same bound, but its share keeps the memory at the head and starts the newest turns where
a turn starts, so:

- a requirement the user stated before the compaction is still in the next request, at 501 and
  at 5,000 messages, for the app's own chat and for a resume into a new session;
- no tool result arrives without the call it answers;
- what the host is shown is unchanged: the last ``max_messages`` messages;
- a resume into a new session takes the summary and pins along, so the next compaction keeps them.

ACP ``session/load`` (``session_reopen``) replays everything and is the control.

Offline and deterministic: a scripted model, a scripted summariser, no network.
"""

from __future__ import annotations

import io
import json
import socket

import pytest
from test_acp_session_load import _Model
from test_acp_session_load import workspace as _workspace_fixture
from test_conversation_compaction import _append_turns, _FakeCompactorClient, _summary
from test_ide_stdio_bridge import _json_lines, _send_bridge_request, _wait_for_job_workers
from test_session_reopen import _session

from alysis_code.cli_impl.commands.chat_resume_helpers import (
    _chat_resume_model_window,
    _is_chat_resume_context_message,
    _load_chat_resume_messages,
)
from alysis_code.compaction.conversation_compactor import MEMORY_MARKER, PINS_MARKER
from alysis_code.ide.stdio_bridge import StdioBridge
from alysis_code.memory_evidence import HISTORY_KEY
from alysis_code.session_reopen import reopen_session
from alysis_code.token_budget import estimate_tokens

workspace = _workspace_fixture

# The requirement is in Greek: nothing here may depend on the language it is written in.
CONSTRAINT = "Κράτα ιδιωτική τη στήλη Λ-742 σε κάθε αναφορά."
# What the desktop app sends (electron/runtime/ideRuntimeBridge.ts, session.resume).
APP_MAX_MESSAGES = 500
SAVED_SESSION = "retained"
NEXT_MESSAGE = "Continue."


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    attempted = []
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def local_only(method):
        def connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                attempted.append(address)
                raise AssertionError("Unexpected network connection in an offline lifecycle case")
            return method(sock, address)

        return connect

    monkeypatch.setattr(socket.socket, "connect", local_only(original_connect))
    monkeypatch.setattr(socket.socket, "connect_ex", local_only(original_connect_ex))
    yield
    assert not attempted, f"Offline lifecycle case attempted network connections: {attempted!r}"


def _is_memory(message: dict) -> bool:
    content = message.get("content")
    return (
        message.get("role") == "user"
        and isinstance(content, str)
        and content.startswith((MEMORY_MARKER, PINS_MARKER))
    )


def _kept_memory(messages: list[dict]) -> tuple[list[list[str]], list[list[str]]]:
    """The summary constraints and the pin texts each memory message in ``messages`` carries."""
    summaries, pins = [], []
    for message in messages:
        if not _is_memory(message):
            continue
        marker, payload = str(message["content"]).split("\n", 1)
        if marker == MEMORY_MARKER:
            summaries.append(json.loads(payload).get("constraints", []))
        else:
            pins.append([pin["text"] for pin in json.loads(payload)["pins"]])
    return summaries, pins


def _check_memory(messages: list[dict]) -> None:
    summaries, pins = _kept_memory(messages)
    assert len(summaries) == 1 and CONSTRAINT in summaries[0], summaries
    assert len(pins) == 1 and CONSTRAINT in pins[0], pins


def _check_no_orphan(messages: list[dict]) -> None:
    """Every tool result answers a call made before it, and every call is answered."""
    open_calls: set[str] = set()
    for message in messages:
        if message.get("role") == "assistant":
            open_calls.update(call["id"] for call in message.get("tool_calls") or [])
        if message.get("role") == "tool":
            assert message["tool_call_id"] in open_calls, message
            open_calls.remove(message["tool_call_id"])
    assert not open_calls


def _tool_turn(call_id: str):
    yield "user_message", {"content": "Τι γράφει το αρχείο καταγραφής;"}
    yield (
        "assistant_message",
        {
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "noop_probe", "arguments": "{}"},
                    }
                ],
            }
        },
    )
    yield "tool_result", {"tool_call_id": call_id, "result": {"ok": True}}
    yield "assistant_message", {"content": "Τίποτα νέο."}


def _seed(workspace, *, messages_after: int, tool_result_at: int | None = None) -> None:
    """A saved chat: the requirement, a compaction that keeps it, then more conversation.

    ``tool_result_at`` puts a tool turn in the conversation so that its result is that many
    messages from the end (1 is the last), right after its call: a cut of the newest
    ``tool_result_at`` messages would keep the result and lose the call.
    """
    first = _session(workspace, SAVED_SESSION, _Model("Acknowledged."))
    try:
        assert first.run_turn(CONSTRAINT) == 0
        _append_turns(first, count=14, prefix="later")
        summary = _summary(decisions=[])
        summary["constraints"] = [CONSTRAINT]
        compactor = first.conversation_compactor
        compactor.compactor_client = _FakeCompactorClient([summary])
        compacted, changed = compactor.compact_now(
            messages=first.messages, tool_list=first.tool_list, main_model="test-model"
        )
        assert changed
        # The compaction kept the requirement in both places; only a resume may lose it.
        assert not any(m.get("content") == CONSTRAINT for m in compacted)
        _check_memory(compacted)
        events = [
            event
            for index in range(messages_after // 2)
            for event in (
                ("user_message", {"content": f"question {index}"}),
                ("assistant_message", {"content": f"answer {index}"}),
            )
        ]
        if tool_result_at is not None:
            # The tool turn is four messages; its result is the third.
            at = len(events) + 2 - tool_result_at
            events[at:at] = list(_tool_turn("probe-1"))
        for kind, payload in events:
            first.store.append(kind, payload)
    finally:
        first.close()


def _next_request(model: _Model) -> list[dict]:
    # Auxiliary requests (classifiers) carry no session history.
    requests = [r for r in model.requests if any(m.get("content") == NEXT_MESSAGE for m in r)]
    assert requests, "the resumed session made no request for the next message"
    return requests[0]


class _Desktop:
    """The engine's desktop bridge with a scripted model, as the app drives it."""

    def __init__(self, workspace, monkeypatch) -> None:
        self.model = _Model("Acknowledged.")
        monkeypatch.setattr(
            "alysis_code.agent.session._make_session_llm_client", lambda **_: self.model
        )
        self.out = io.StringIO()
        self.bridge = StdioBridge(stdout=self.out)
        self.workspace = workspace

    def call(self, method: str, **params):
        reply = _send_bridge_request(self.bridge, self.out, method, params)
        assert reply["ok"], reply
        return reply["result"]

    def resume(self, *, same_session: bool, **params) -> tuple[str, dict]:
        """``same_session`` is the app's chat path: the new engine session takes the chat's own
        id and resumes its own log. Otherwise a new id adopts the saved log (``/resume``)."""
        session_id = self.call(
            "session.create",
            workspace=str(self.workspace),
            mode="readonly",
            session_dir=str(self.workspace / "sessions"),
            **({"session_id": SAVED_SESSION} if same_session else {}),
        )["session_id"]
        assert (session_id == SAVED_SESSION) is same_session
        resumed = self.call(
            "session.resume",
            session_id=session_id,
            target_session_id=SAVED_SESSION,
            **{"max_messages": APP_MAX_MESSAGES, "emit_history": False, **params},
        )
        return session_id, resumed

    def send_next(self, session_id: str) -> list[dict]:
        self.call("chat.send", session_id=session_id, message=NEXT_MESSAGE)
        _wait_for_job_workers(self.bridge)
        return _next_request(self.model)

    def agent(self, session_id: str):
        return self.bridge._sessions[session_id].agent_session

    def shown(self) -> list[tuple[str, str]]:
        lines = [line for line in _json_lines(self.out) if line.get("type") == "message_end"]
        return [(line["payload"]["role"], line["payload"]["text"]) for line in lines]

    def close(self) -> None:
        self.bridge.close()


@pytest.mark.parametrize(
    ("messages_after", "same_session", "full_history", "bounded"),
    [
        pytest.param(120, True, False, False, id="short-tail-control"),
        pytest.param(520, True, False, True, id="app-chat-501"),
        pytest.param(520, False, False, True, id="other-session-501"),
        pytest.param(520, True, True, False, id="full-history-control"),
        pytest.param(5000, True, False, True, id="app-chat-5000"),
        pytest.param(5000, False, False, True, id="other-session-5000"),
    ],
)
def test_lc02_desktop_resume_keeps_the_memory_and_whole_turns(
    workspace, monkeypatch, messages_after, same_session, full_history, bounded
):
    _seed(workspace, messages_after=messages_after)
    desktop = _Desktop(workspace, monkeypatch)
    try:
        session_id, resumed = desktop.resume(
            same_session=same_session, **({"full_history": True} if full_history else {})
        )
        request = desktop.send_next(session_id)
    finally:
        desktop.close()

    assert resumed["bounded"] is bounded
    assert (resumed["history_count_total"] > APP_MAX_MESSAGES) is (messages_after > 500)
    # What the host is told it was shown is unchanged by the model's share.
    assert resumed["history_count"] == (
        resumed["history_count_total"] if not bounded else APP_MAX_MESSAGES
    )
    if bounded:
        # The model's share stays within the same bound.
        assert resumed["messages_after"] - resumed["messages_before"] <= APP_MAX_MESSAGES
    assert any(m.get("content") == f"answer {messages_after // 2 - 1}" for m in request)
    _check_memory(request)
    _check_no_orphan(request)


@pytest.mark.parametrize("same_session", [True, False], ids=["app-chat", "other-session"])
@pytest.mark.parametrize("limit", [200, 499, 500])
def test_lc02_a_bounded_resume_never_starts_inside_a_tool_turn(
    workspace, monkeypatch, same_session, limit
):
    # The model's share keeps the snapshot's two memory messages, which leaves room for the
    # newest ``limit - 2``: the tool result is the first of them, its call just outside.
    _seed(workspace, messages_after=516, tool_result_at=limit - 2)
    (log,) = (workspace / "sessions").rglob(f"{SAVED_SESSION}.jsonl")
    saved = _load_chat_resume_messages(log)
    assert saved[-(limit - 2)]["role"] == "tool" and saved[-(limit - 1)]["tool_calls"]
    desktop = _Desktop(workspace, monkeypatch)
    try:
        session_id, resumed = desktop.resume(same_session=same_session, max_messages=limit)
        request = desktop.send_next(session_id)
    finally:
        desktop.close()

    assert resumed["bounded"] is True
    assert resumed["history_count"] == limit
    assert resumed["messages_after"] - resumed["messages_before"] <= limit
    _check_no_orphan(request)
    _check_memory(request)
    assert any(m.get("content") == "answer 257" for m in request)


def test_a_second_resume_starts_from_what_the_first_one_saved(workspace, monkeypatch):
    # The app's chat path saves the resumed conversation as the log's newest snapshot; the
    # next resume starts from it, so the memory must be in it.
    _seed(workspace, messages_after=520)
    first = _Desktop(workspace, monkeypatch)
    try:
        first.resume(same_session=True)
    finally:
        first.close()
    second = _Desktop(workspace, monkeypatch)
    try:
        session_id, resumed = second.resume(same_session=True)
        request = second.send_next(session_id)
    finally:
        second.close()

    assert resumed["history_count_total"] <= APP_MAX_MESSAGES
    _check_memory(request)
    _check_no_orphan(request)


def test_a_chat_resumed_again_and_again_carries_one_background_of_its_past(workspace, monkeypatch):
    # The app resumes a chat after every restart, and whenever its settings or tools changed.
    _seed(workspace, messages_after=20)
    requests = []
    for _ in range(3):
        desktop = _Desktop(workspace, monkeypatch)
        try:
            session_id, _resumed = desktop.resume(same_session=True)
            requests.append(desktop.send_next(session_id))
        finally:
            desktop.close()

    assert [sum(_is_chat_resume_context_message(m) for m in r) for r in requests] == [1, 1, 1]
    # Only what was said since is added.
    assert [len(r) - len(requests[0]) for r in requests] == [0, 2, 4]
    # The memory still leads the saved conversation, where a bounded resume looks for it.
    (log,) = (workspace / "sessions").rglob(f"{SAVED_SESSION}.jsonl")
    head: list[int] = []
    _check_memory(_load_chat_resume_messages(log, memory_head=head)[: head[0]])


@pytest.mark.parametrize("window", [24_000, 200_000])
def test_the_background_of_a_resumed_chat_leaves_a_small_window_room_to_answer(
    workspace, monkeypatch, window
):
    # The background is never compacted, so on a small window it must not take what the
    # conversation needs. Greek and Chinese take several times the tokens of English.
    monkeypatch.setenv("ALYSIS_CONTEXT_WINDOW", str(window))
    long_text = "Κράτα ιδιωτική κάθε στήλη. 请保留这份表格的每一列。" * 20
    first = _session(workspace, SAVED_SESSION, _Model(long_text))
    try:
        for index in range(6):
            assert first.run_turn(f"{index}: {long_text}") == 0
    finally:
        first.close()
    desktop = _Desktop(workspace, monkeypatch)
    try:
        session_id, _resumed = desktop.resume(same_session=True)
        request = desktop.send_next(session_id)
    finally:
        desktop.close()

    (background,) = [m["content"] for m in request if _is_chat_resume_context_message(m)]
    assert estimate_tokens(background) <= window // 20 + 1
    # A model with room for all of it still gets all of it.
    assert ("TRUNCATED" in background) is (window == 24_000)
    assert background.endswith("</resume_context>\n")


def test_the_host_is_shown_the_same_bounded_history(workspace, monkeypatch):
    _seed(workspace, messages_after=520)
    (log,) = (workspace / "sessions").rglob(f"{SAVED_SESSION}.jsonl")
    saved = _load_chat_resume_messages(log)
    expected = [
        (m["role"], m["content"])
        for m in saved[-APP_MAX_MESSAGES:]
        if m.get("role") in {"user", "assistant"} and isinstance(m.get("content"), str)
    ]
    desktop = _Desktop(workspace, monkeypatch)
    try:
        session_id, resumed = desktop.resume(same_session=True, emit_history=True)
        shown = desktop.shown()
        model_view = desktop.agent(session_id).messages
    finally:
        desktop.close()

    assert resumed["history_count"] == APP_MAX_MESSAGES
    # The host sees the last 500 messages, as before; the memory is the model's, not the host's.
    assert shown == expected
    assert not any(text.startswith((MEMORY_MARKER, PINS_MARKER)) for _role, text in shown)
    _check_memory(model_view)


@pytest.mark.parametrize("messages_after", [120, 520], ids=["whole", "bounded"])
def test_a_resume_into_a_new_session_keeps_the_memory_through_the_next_compaction(
    workspace, monkeypatch, messages_after
):
    _seed(workspace, messages_after=messages_after)
    desktop = _Desktop(workspace, monkeypatch)
    try:
        session_id, _resumed = desktop.resume(same_session=False)
        agent = desktop.agent(session_id)
        compactor = agent.conversation_compactor
        # The new session's own artifact folder is empty; the memory came from the replay.
        assert CONSTRAINT in compactor.state.summary["constraints"]
        adopted_pins = [pin["text"] for pin in compactor.state.pins]
        assert CONSTRAINT in adopted_pins
        # The summariser is given the previous summary and leaves its constraints as they are.
        refreshed = _summary(decisions=["carry on"])
        del refreshed["constraints"]
        compactor.compactor_client = summariser = _FakeCompactorClient([refreshed])
        _append_turns(agent, count=14, prefix="after")
        compacted, changed = compactor.compact_now(
            messages=agent.messages, tool_list=agent.tool_list, main_model="test-model"
        )
        events = list(_events_of(agent))
    finally:
        desktop.close()

    assert changed
    assert CONSTRAINT in json.dumps(summariser.captured_payloads, ensure_ascii=False)
    summaries, _pins = _kept_memory(compacted)
    assert len(summaries) == 1 and CONSTRAINT in summaries[0]
    (adopted,) = [e for e in events if e.get("type") == "compaction_state_adopted"]
    assert adopted["payload"] == {"summary_restored": True, "pins_count": len(adopted_pins)}


def _events_of(agent):
    from alysis_code.session_store import read_session_events

    return read_session_events(agent.store.path)


@pytest.mark.parametrize("messages_after", [520, 5000])
def test_lc02_acp_reopen_keeps_the_memory_control(workspace, messages_after):
    _seed(workspace, messages_after=messages_after, tool_result_at=APP_MAX_MESSAGES - 2)
    model = _Model("Acknowledged.")

    second = _session(workspace, SAVED_SESSION, model)
    try:
        reopened = reopen_session(second, transcript=False)
        assert reopened.model_messages > APP_MAX_MESSAGES
        assert second.run_turn(NEXT_MESSAGE) == 0
    finally:
        second.close()

    request = _next_request(model)
    _check_memory(request)
    _check_no_orphan(request)


# -- the model's share of a bounded replay ---------------------------------------------------


def _model_window(messages: list[dict], *, head_length: int, max_messages: int) -> list[dict]:
    head, start = _chat_resume_model_window(
        messages, head_length=head_length, max_messages=max_messages
    )
    return [*messages[:head], *messages[start:]]


_HEAD = [
    {"role": "user", "content": f"{PINS_MARKER}\n{{}}"},
    {"role": "user", "content": f"{MEMORY_MARKER}\n{{}}"},
]


def _turn(index: int, *, tools: int = 0) -> list[dict]:
    calls = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": f"c{index}-{n}"}]}
        for n in range(tools)
    ]
    messages = [{"role": "user", "content": f"u{index}"}]
    for call in calls:
        messages += [call, {"role": "tool", "tool_call_id": call["tool_calls"][0]["id"]}]
    return [*messages, {"role": "assistant", "content": f"a{index}"}]


@pytest.mark.parametrize("bound", [3, 7, 8, 9, 10, 50])
def test_the_model_window_keeps_the_head_and_starts_at_a_turn(bound):
    turns = [m for index in range(10) for m in _turn(index, tools=index % 3)]
    window = _model_window([*_HEAD, *turns], head_length=2, max_messages=bound)

    assert len(window) <= bound
    assert window[:2] == _HEAD
    rest = window[2:]
    assert rest == turns[len(turns) - len(rest) :]
    # A turn starts it whenever one starts within the room left after the head.
    room = turns[len(turns) - (bound - 2) :]
    assert rest[0]["role"] == ("user" if any(m["role"] == "user" for m in room) else "assistant")
    _check_no_orphan(rest)


def test_a_turn_longer_than_the_bound_starts_after_its_tool_results():
    turns = _turn(0, tools=20)
    window = _model_window([*_HEAD, *turns], head_length=2, max_messages=12)

    assert len(window) <= 12
    assert window[2]["role"] == "assistant"
    _check_no_orphan(window[2:])


def test_a_bound_smaller_than_the_head_is_still_kept():
    window = _model_window([*_HEAD, *_turn(0)], head_length=2, max_messages=1)
    assert window == _HEAD[:1]


def test_only_a_compaction_snapshot_starts_with_memory(tmp_path):
    log = tmp_path / "log.jsonl"

    def write(*events) -> None:
        with log.open("a", encoding="utf-8") as handle:
            for kind, payload in events:
                print(json.dumps({"type": kind, "payload": payload}), file=handle)

    def head_of_log() -> tuple[list[dict], int]:
        head: list[int] = []
        messages = _load_chat_resume_messages(log, memory_head=head)
        return messages, head[0]

    # A user's own message that starts like a memory message is a turn, not memory.
    write(
        ("user_message", {"content": f"{MEMORY_MARKER}\n{{}}"}),
        ("assistant_message", {"content": "ok"}),
    )
    assert head_of_log()[1] == 0

    write(
        ("conversation_summary_updated", {"active_conversation_messages": [*_HEAD, *_turn(1)]}),
        ("user_message", {"content": "next"}),
    )
    assert head_of_log()[1] == 2

    # A snapshot a resume saved may start with the memory receipts record (host-only).
    receipts = {"role": "system", "content": "Historical memory input receipts."}
    receipts[HISTORY_KEY] = []
    write(
        (
            "conversation_summary_updated",
            {"active_conversation_messages": [receipts, *_HEAD, *_turn(2)]},
        ),
    )
    assert head_of_log()[1] == 3

    # A clear starts a new conversation: the memory before it is not brought back.
    write(("conversation_cleared", {}), ("user_message", {"content": "after the clear"}))
    messages, head = head_of_log()
    assert [m["content"] for m in messages] == ["after the clear"]
    assert head == 0
