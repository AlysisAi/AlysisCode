"""Words the person's host hid for good leave the protocol bridge's own copies too: the prompts
it queued (in the database file and its write-ahead log) and the logs of conversations it
resumed into the chat."""

from __future__ import annotations

import io
import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_ide_stdio_bridge import _isolate_alysis_state, _send_bridge_request, _wait_for_job_workers

from alysis_code import hidden_words
from alysis_code.config import AppConfig
from alysis_code.ide import stdio_bridge
from alysis_code.ide.prompt_queue import DurablePromptQueue, PromptIdempotencyConflict
from alysis_code.ide.stdio_bridge import StdioBridge
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.session_store import SessionStore
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_owl_reload import setup
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace
from tests.test_hidden_words import HIDE, _hide_tool

SECRET = 'Kalimera-Ωmega7!"\\'
CODE = "583201"
OTHER = "zebracornflake9147"


def _queue_bytes(path: Path) -> bytes:
    return b"".join(
        candidate.read_bytes()
        for candidate in (
            path,
            path.with_name(path.name + "-wal"),
            path.with_name(path.name + "-shm"),
        )
        if candidate.exists()
    )


def _holds(raw: bytes, value: str) -> bool:
    return any(form.encode("utf-8") in raw for form in hidden_words.forms_of(value))


def test_hidden_words_leave_the_queued_prompts_of_that_chat_and_no_other(tmp_path):
    path = tmp_path / "queue.sqlite3"
    queue = DurablePromptQueue(path)
    said = {"message": f"Do today's lesson. My password is {SECRET} and the code {CODE}."}
    first = queue.enqueue(session_id="chat-a", idempotency_key="one", payload=said)
    waiting = queue.enqueue(
        session_id="chat-a",
        idempotency_key="two",
        payload={"message": f"Λέξη: {SECRET}", "images": [f"note {SECRET}"]},
    )
    elsewhere = queue.enqueue(
        session_id="chat-b", idempotency_key="one", payload={"message": f"{SECRET} {OTHER}"}
    )
    # A long prompt spills onto pages of its own, which are freed when it changes.
    long = queue.enqueue(
        session_id="chat-a",
        idempotency_key="three",
        payload={"message": "Σημειώσεις " * 2000 + SECRET + " τέλος"},
    )
    lease = queue.claim_next(session_id="chat-a", owner_id="worker")
    assert lease is not None and lease.item.prompt_id == first.item.prompt_id
    queue.mark_execution_started(
        session_id="chat-a", prompt_id=first.item.prompt_id, lease_token=lease.lease_token
    )
    queue.complete(
        session_id="chat-a", prompt_id=first.item.prompt_id, lease_token=lease.lease_token
    )
    assert _holds(_queue_bytes(path), SECRET)

    forms = hidden_words.spoken_forms(SECRET) + hidden_words.forms_of(CODE)
    # Another process has the database open, so its write-ahead log stays until it is emptied.
    other_process = sqlite3.connect(path)
    try:
        other_process.execute("SELECT COUNT(*) FROM prompt_queue_items").fetchone()
        assert queue.hide_words(session_ids=["chat-a"], forms=forms) is True
        raw = _queue_bytes(path)
    finally:
        other_process.close()

    stored = {item.prompt_id: item.payload for item in queue.list(session_id="chat-a", limit=10)}
    mask = hidden_words.MASK
    assert stored[first.item.prompt_id] == {
        "message": f"Do today's lesson. My password is {mask} and the code {mask}."
    }
    # A prompt still waiting runs with the words masked.
    assert stored[waiting.item.prompt_id] == {
        "message": f"Λέξη: {mask}",
        "images": [f"note {mask}"],
    }
    # Another chat's prompts are not this chat's words.
    assert queue.get(session_id="chat-b", prompt_id=elsewhere.item.prompt_id).payload == {
        "message": f"{SECRET} {OTHER}"
    }
    assert stored[long.item.prompt_id]["message"].endswith(f"{mask} τέλος")
    raw = b"".join(raw.split(json.dumps(f"{SECRET} {OTHER}", ensure_ascii=False).encode()))
    assert not _holds(raw, SECRET)
    assert not _holds(raw, CODE)

    # The same prompt sent again (a host that lost its acknowledgement) is still that prompt; a
    # prompt that differs where nothing was masked is another one.
    again = queue.enqueue(session_id="chat-a", idempotency_key="one", payload=said)
    assert again.created is False and again.item.prompt_id == first.item.prompt_id
    with pytest.raises(PromptIdempotencyConflict):
        queue.enqueue(
            session_id="chat-a",
            idempotency_key="one",
            payload={
                "message": f"Do tomorrow's lesson. My password is {SECRET} and the code {CODE}."
            },
        )
    with pytest.raises(PromptIdempotencyConflict):
        queue.enqueue(session_id="chat-a", idempotency_key="one", payload={"message": "other"})


class _EngineBefore(DurablePromptQueue):
    """The queue of an engine that left what it freed in the file as it was."""

    @contextmanager
    def _connection(self):
        with super()._connection() as connection:
            connection.execute("PRAGMA secure_delete = OFF")
            yield connection


@pytest.mark.parametrize("engine", [DurablePromptQueue, _EngineBefore])
@pytest.mark.parametrize(("earlier", "words", "later"), [(0, 150, 8), (3, 150, 1), (10, 20, 3)])
def test_no_old_copy_of_a_hidden_prompt_stays_in_the_queue_file(
    tmp_path, engine, earlier, words, later
):
    path = tmp_path / "queue.sqlite3"
    queue = engine(path)

    def turn(key, message):
        queue.enqueue(session_id="chat-a", idempotency_key=key, payload={"message": message})
        lease = queue.claim_next(session_id="chat-a", owner_id="worker")
        prompt = {"session_id": "chat-a", "prompt_id": lease.item.prompt_id}
        queue.mark_execution_started(**prompt, lease_token=lease.lease_token)
        queue.complete(**prompt, lease_token=lease.lease_token)

    for number in range(earlier):
        turn(f"earlier-{number}", "γεια " * words)
    turn("password", f"My password is {SECRET}. Say ok")
    for number in range(later):
        turn(f"later-{number}", "notes " * words)

    # Another process has the database open, so its write-ahead log stays until it is emptied.
    other_process = sqlite3.connect(path)
    try:
        other_process.execute("SELECT COUNT(*) FROM prompt_queue_items").fetchone()
        forms = hidden_words.spoken_forms(SECRET)
        assert DurablePromptQueue(path).hide_words(session_ids=["chat-a"], forms=forms) is True
        assert not _holds(_queue_bytes(path), SECRET)
    finally:
        other_process.close()
    said = [item.payload["message"] for item in queue.list(session_id="chat-a", limit=100)]
    assert len(said) == earlier + 1 + later
    assert said[earlier] == f"My password is {hidden_words.MASK}. Say ok"


def test_words_hidden_in_a_turn_leave_the_bridge_queue_and_the_resumed_conversation(
    tmp_path, monkeypatch
):
    _isolate_alysis_state(tmp_path, monkeypatch)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    # The person wrote the password in this chat before the app restarted: the conversation the
    # new session resumes holds it, and so does a long tool result kept beside that log.
    # The code is short: it also turns up by chance in what names and times each record.
    earlier = sessions / "earlier.jsonl"
    records = [
        {
            "type": "user_message",
            "ts": f"2026-12-29T10:20:30.{CODE}+00:00",
            "session_id": "earlier",
            "event_id": "earlier:1",
            "payload": {"role": "user", "content": f"password {SECRET} code {CODE}"},
        },
        {
            "type": "assistant_message",
            "ts": "2026-12-29T10:20:31.000001+00:00",
            "session_id": "earlier",
            "event_id": "earlier:2",
            "payload": {
                "role": "assistant",
                "content": "I'll hide it.",
                "tool_calls": [{"id": f"call_{CODE}", "type": "function"}],
            },
        },
    ]
    earlier.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    (sessions / "earlier").mkdir()
    (sessions / "earlier" / "result.json").write_text(
        json.dumps({"output": f"typed {SECRET}"}, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setattr(
        stdio_bridge,
        "load_config",
        lambda: AppConfig(model="test-model", session_log_dir=str(sessions)),
    )
    hidden: list[bool] = []

    class Session:
        def __init__(self, **kwargs):
            self.cfg, self.surface = kwargs["cfg"], kwargs["surface"]
            self.messages, self.startup_messages = [], []
            self.pinned_prefix_len = 0
            self.client = SimpleNamespace(model="test-model")
            self.tool_list = []
            self.conversation_compactor = SimpleNamespace(
                state=SimpleNamespace(history_chunk_index=0, pins=[])
            )
            self.store = SessionStore(
                sessions_dir=sessions,
                enabled=True,
                session_id=kwargs["session_id_override"],
                cwd=str(tmp_path),
                repo_root=None,
            )

        def run_turn(self, message):
            # The owl called the host's hide_secret step with the words the person wrote.
            assert SECRET in message
            hidden.append(hidden_words.hide(self, SECRET))
            hidden.append(hidden_words.hide(self, CODE))
            self.surface.emit_message_end("done")
            return 0

        def close(self):
            self.store.close()

    queue_path = tmp_path / "queue" / "prompt-queue.sqlite3"
    out = io.StringIO()
    bridge = StdioBridge(
        stdout=out,
        create_session_fn=lambda **kwargs: Session(**kwargs),
        prompt_queue=DurablePromptQueue(queue_path),
    )

    def send(method, params):
        response = _send_bridge_request(bridge, out, method, params)
        assert response["ok"], response
        return response["result"]

    try:
        send(
            "session.create", {"workspace": str(tmp_path), "session_id": "now", "mode": "readonly"}
        )
        send(
            "session.resume",
            {
                "session_id": "now",
                "target_session_id": "earlier",
                "full_history": True,
                "persist": False,
            },
        )
        send("chat.send", {"session_id": "now", "message": f"Again: my password is {SECRET}"})
        _wait_for_job_workers(bridge)
    finally:
        bridge.close()

    assert hidden == [True, True]
    assert not _holds(_queue_bytes(queue_path), SECRET)
    assert not _holds(earlier.read_bytes(), SECRET)
    assert "I'll hide it." in earlier.read_text(encoding="utf-8")
    resumed = [json.loads(line) for line in earlier.read_text(encoding="utf-8").splitlines()]
    mask = hidden_words.MASK
    assert resumed[0]["payload"]["content"] == f"password {mask} code {mask}"
    # Everything else reads back as it was written.
    resumed[0]["payload"]["content"] = records[0]["payload"]["content"]
    assert resumed == records
    assert not _holds((sessions / "earlier" / "result.json").read_bytes(), SECRET)


@pytest.mark.parametrize("helper_is", ["not started", "working", "waiting", "closed"])
def test_words_hidden_in_a_chat_leave_the_helper_it_told_them(
    workspace, monkeypatch, tmp_path, helper_is
):
    """The owl's background worker runs in a session of its own, with its own log and prompt."""
    brief = f"Look up how the shop works. The login is maria / {SECRET}"
    asked, answered, hidden = threading.Event(), threading.Event(), threading.Event()
    parent_steps = [
        ToolCall("work", "start_owl_worker", {"brief": brief}),
        ToolCall("hide", HIDE, {"text": SECRET}),
    ]
    model = _Model("unused")

    def chat(*, messages, tools=None, **_kwargs):
        if "Work only on the latest brief" in str(messages):
            asked.set()
            assert helper_is != "working" or hidden.wait(15)
            return LLMResponse(content="Η έκθεση είναι έτοιμη.", tool_calls=[], raw={})
        if len(parent_steps) == 1:
            if helper_is != "not started":
                assert (asked if helper_is == "working" else answered).wait(15)
        elif not parent_steps:
            hidden.set()
            return LLMResponse(content="Έγινε.", tool_calls=[], raw={})
        return LLMResponse(content="", tool_calls=[parent_steps.pop(0)], raw={})

    model.chat = chat
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid = host.call("session/new", setup(host))["sessionId"]
        activity = host.agent._owl_activity
        finish = activity.finish
        helpers = []

        def finished(worker, state):
            finish(worker, state)
            child = host.agent._session_or_none(worker.child_id)
            helpers.append(activity.engine_sessions[worker.child_id])
            if helper_is == "closed":
                activity.idle.pop(worker.id)
                host.agent._retire(child)
            answered.set()

        def open_later(*args, **kwargs):
            assert helper_is != "not started" or hidden.wait(15)
            return open_session(*args, **kwargs)

        open_session = host.agent._open_session
        monkeypatch.setattr(host.agent, "_open_session", open_later)
        monkeypatch.setattr(activity, "finish", finished)
        activity.engine_sessions[sid].tools[HIDE] = _hide_tool([])
        request = _owl_prompt(sid, "reply-1", f"Research this shop. My password is {SECRET}")
        request["_meta"]["alysis"]["owlSource"] = {"id": "source-1"}
        host.call("session/prompt", request)
        assert answered.wait(15)
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        assert not parent_steps
        (helper,) = helpers
        if helper_is != "closed":
            # A follow-up goes on in the same conversation; it starts without the words.
            hidden_words.forget_in_conversation(helper)
            assert brief.partition(" The login")[0] in str(helper.messages)
            assert not _holds(str(helper.messages).encode(), SECRET)
        log = Path(helper.store.path)
        assert log.name.startswith("acp-owl-") and "Look up how the shop" in log.read_text("utf-8")
    left = [
        path for path in tmp_path.rglob("*") if path.is_file() and _holds(path.read_bytes(), SECRET)
    ]
    assert left == []
