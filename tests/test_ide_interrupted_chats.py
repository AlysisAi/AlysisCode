"""A person changes their mind or the engine dies: the chat goes on where it was.

The real bridge, session, log and queue, with an in-process model.
"""

from __future__ import annotations

import io
import json
import os
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from alysis_code import token_budget
from alysis_code.agent.llm_calls import without_host_message_keys
from alysis_code.agent.steering import build_steer_messages
from alysis_code.compaction.spans import (
    UNFINISHED_REPLY_CUT_OFF,
    UNFINISHED_REPLY_KEY,
)
from alysis_code.config import AppConfig
from alysis_code.ide import stdio_bridge
from alysis_code.ide.prompt_queue import DurablePromptQueue
from alysis_code.ide.stdio_bridge import StdioBridge
from alysis_code.llm.http_cancellation import raise_if_cancelled
from alysis_code.llm.types import LLMError, LLMResponse, ToolCall
from alysis_code.user_questions import QUESTION_TIMEOUT_SECONDS

CHAT = "saved-chat"


class _Model:
    """Answers every request with ``reply``; ``during`` runs first, for what happens meanwhile."""

    temperature = 0.2

    def __init__(self, reply: str = "Έγινε.") -> None:
        self.model = "test-model"
        self.reply = reply
        self.requests: list[list[dict[str, Any]]] = []
        self.during: Callable[..., LLMResponse | None] | None = None

    def chat(self, *, messages, **kwargs):
        self.requests.append(json.loads(json.dumps(messages)))
        if self.during is not None:
            response = self.during(messages=messages, **kwargs)
            if response is not None:
                return response
        return LLMResponse(content=self.reply, tool_calls=[], raw={})


class _Engine:
    """One ``alysis ide-bridge`` process of a host that keeps its chats in one folder."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
        monkeypatch.setattr("alysis_code.agent.session._make_session_llm_client", lambda **_: model)
        self.workspace = tmp_path / "work"
        self.logs = tmp_path / "chats"
        self.out = io.StringIO()
        self.queue = DurablePromptQueue(tmp_path / "queue.sqlite3")
        self.bridge = StdioBridge(stdout=self.out, prompt_queue=self.queue)
        self._ids = 0

    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.out.getvalue().splitlines()]

    def ask(self, method: str, **params: Any) -> dict[str, Any]:
        self._ids += 1
        request = {"protocol_version": "1", "id": self._ids, "method": method, "params": params}
        self.bridge.process_line(json.dumps(request) + "\n")
        return next(line for line in self.lines() if line.get("id") == self._ids)

    def call(self, method: str, **params: Any) -> dict[str, Any]:
        reply = self.ask(method, **params)
        assert reply["ok"], reply
        return reply["result"]

    def create(self, **params: Any) -> dict[str, Any]:
        return self.call(
            "session.create",
            session_id=CHAT,
            workspace=os.fspath(self.workspace),
            session_dir=os.fspath(self.logs),
            mode="auto",
            **params,
        )

    def resume(self) -> dict[str, Any]:
        return self.call("session.resume", session_id=CHAT, target_session_id=CHAT)

    def send(self, message: str) -> str:
        return self.call("chat.send", session_id=CHAT, message=message)["job_id"]

    def settled(self, job_id: str, timeout: float = 20.0) -> dict[str, Any]:
        """The finished job, once its worker has let the session go."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.bridge._jobs.get(job_id)
            if job is not None and job.status in stdio_bridge.FINAL_JOB_STATUSES:
                if job.thread is not None:
                    job.thread.join(timeout)
                return self.call("job.status", job_id=job_id)
            time.sleep(0.01)
        raise AssertionError(f"job {job_id} did not finish")

    def close(self) -> None:
        self.bridge.close()


@pytest.fixture
def engines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(tmp_path / "data"))
    monkeypatch.setenv("ALYSIS_IDE_SESSION_DIR_ROOT", os.fspath(tmp_path / "chats"))
    monkeypatch.setenv("ALYSIS_API_KEY", "fixture")
    monkeypatch.setattr(token_budget, "_token_encoder", lambda: None)
    monkeypatch.setattr(stdio_bridge, "_checkpointing_supported", lambda _: False)
    monkeypatch.setattr(
        stdio_bridge,
        "load_config",
        lambda: AppConfig(model="test-model", web_search_mode="off", stream=False),
    )
    (tmp_path / "work").mkdir()
    (tmp_path / "chats").mkdir()
    started: list[_Engine] = []

    def start(model: Any) -> _Engine:
        started.append(_Engine(tmp_path, monkeypatch, model))
        return started[-1]

    yield start
    for engine in started:
        engine.close()


def _said(messages: list[dict[str, Any]], *known: str) -> list[str]:
    """The conversation as the model got it, without what the engine sets up before it."""
    turns = [m for m in messages if m["role"] in {"user", "assistant", "tool"}]
    start = next(i for i, m in enumerate(turns) if m["content"] == known[0])
    return [str(m["content"]) for m in turns[start:]]


def _last_request(messages: list[dict[str, Any]]) -> str:
    return str([m for m in messages if m["role"] == "user"][-1]["content"])


def test_a_message_left_waiting_by_a_crash_is_answered_with_its_conversation(engines) -> None:
    model = _Model()
    first = engines(model)
    first.create()
    first.settled(first.send("Θυμήσου: το σκυλί λέγεται Αργύρης 🐕"))
    first.close()
    # The engine died before it could start this one.
    first.queue.enqueue(
        session_id=CHAT,
        idempotency_key="left-waiting",
        payload={"message": "Πώς λέγεται το σκυλί;", "image_paths": []},
    )

    second = engines(model)
    second.create()
    second.resume()
    second.settled(second.send("Ευχαριστώ"))

    assert _said(model.requests[-1], "Θυμήσου: το σκυλί λέγεται Αργύρης 🐕") == [
        "Θυμήσου: το σκυλί λέγεται Αργύρης 🐕",
        "Έγινε.",
        "Πώς λέγεται το σκυλί;",
        "Έγινε.",
        "Ευχαριστώ",
    ]
    answered = next(r for r in model.requests if "Πώς λέγεται το σκυλί;" == _last_request(r))
    assert "Θυμήσου: το σκυλί λέγεται Αργύρης 🐕" in [m["content"] for m in answered]


def test_a_waiting_message_without_a_saved_conversation_still_starts_by_itself(engines) -> None:
    model = _Model()
    engine = engines(model)
    waiting = engine.queue.enqueue(
        session_id=CHAT,
        idempotency_key="left-waiting",
        payload={"message": "Hello", "image_paths": []},
    ).item

    engine.create()

    assert engine.settled(waiting.prompt_id)["status"] == "completed"


def _stream_then_stop(engine: _Engine, model: _Model, *parts: str) -> None:
    """The model shows ``parts``; the person presses Stop before the next word."""

    def during(*, on_text_delta=None, **_kwargs):
        for part in parts:
            on_text_delta(part)
        model.during = None
        engine.call("session.cancel", session_id=CHAT)
        on_text_delta(" never shown")
        raise AssertionError("the stop did not reach the stream")

    model.during = during


@pytest.mark.parametrize("reopened", [False, True])
@pytest.mark.parametrize(
    "parts", [("Μια φορά κι έναν", " καιρό 🦉"), ("昔々、", "あるところに"), ("Once upon",)]
)
def test_the_part_of_a_reply_seen_before_stop_stays_in_the_conversation(
    engines, parts: tuple[str, ...], reopened: bool
) -> None:
    model = _Model()
    engine = engines(model)
    engine.create(stream=True)
    _stream_then_stop(engine, model, *parts)
    assert engine.settled(engine.send("Tell me a story"))["status"] == "cancelled"
    if reopened:
        engine.close()
        engine = engines(model)
        engine.create(stream=True)
        engine.resume()

    engine.settled(engine.send("Go on from there"))

    *before, asked = _said(model.requests[-1], "Tell me a story")
    assert before == ["Tell me a story", "".join(parts)]
    assert "the user stopped it" in asked and asked.endswith("\n\nGo on from there")


def _stream_then_fail(
    model: _Model, *attempts: tuple[str, ...], error: str = "LLM request failed: disconnected"
) -> None:
    """The connection breaks in the middle of the reply, once for each attempt, and stays away."""

    def during(*, on_text_delta=None, **_kwargs):
        for number, parts in enumerate(attempts):
            if number:
                on_text_delta.stream_restart()
            for part in parts:
                on_text_delta(part)
        model.during = None
        raise LLMError(error)

    model.during = during


@pytest.mark.parametrize("reopened", [False, True])
@pytest.mark.parametrize(
    ("attempts", "seen"),
    [
        ([("Ο φαροφύλακας", " λεγόταν Μάρκος 🗼 και")], "Ο φαροφύλακας λεγόταν Μάρκος 🗼 και"),
        ([("灯台守の名前は", "健太で、")], "灯台守の名前は健太で、"),
        ([("The keeper was Mark", " and")], "The keeper was Mark and"),
        # The new attempts never write: what the first one wrote is still on the screen.
        ([("Ο Μάρκος",), (), ("\n",)], "Ο Μάρκος"),
        ([("Ο Μάρκος",), ("Η", " Ελένη")], "Η Ελένη"),
    ],
)
def test_the_part_of_a_reply_seen_before_it_failed_stays_in_the_conversation(
    engines, attempts, seen: str, reopened: bool
) -> None:
    model = _Model()
    engine = engines(model)
    engine.create(stream=True)
    _stream_then_fail(model, *attempts)
    assert engine.settled(engine.send("Tell me a story"))["status"] == "failed"
    if reopened:
        engine.close()
        engine = engines(model)
        engine.create(stream=True)
        engine.resume()

    engine.settled(engine.send("Πώς τον έλεγαν;"))
    engine.settled(engine.send("Ευχαριστώ"))

    first, later = (_said(r, "Tell me a story") for r in model.requests[-2:])
    assert first[:2] == ["Tell me a story", seen]
    assert "cut off by an error" in first[2] and first[2].endswith("\n\nΠώς τον έλεγαν;")
    assert later == [*first, "Έγινε.", "Ευχαριστώ"], "said once, and the same in every request"
    assert not any("_alysis_unfinished_reply" in m for m in model.requests[-1])


def test_a_reply_that_failed_before_anything_was_shown_adds_nothing(engines) -> None:
    model = _Model()
    engine = engines(model)
    engine.create(stream=True)
    _stream_then_fail(model, ("\n", " "))
    engine.settled(engine.send("First"))

    engine.settled(engine.send("Second"))

    assert _said(model.requests[-1], "First") == ["First", "Second"]


def test_the_note_on_an_unfinished_reply_goes_with_a_message_that_has_images() -> None:
    picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    history = [
        {"role": "assistant", "content": "Ο Μάρ", UNFINISHED_REPLY_KEY: UNFINISHED_REPLY_CUT_OFF},
        {"role": "system", "content": "setup"},
        {"role": "user", "content": [{"type": "text", "text": "Και αυτός;"}, picture]},
    ]

    sent = without_host_message_keys(history)

    assert sent[:2] == [{"role": "assistant", "content": "Ο Μάρ"}, history[1]]
    note, *rest = sent[2]["content"]
    assert note["type"] == "text" and "unfinished" in note["text"]
    assert rest == history[2]["content"]


def test_a_reply_stopped_before_anything_was_shown_adds_nothing(engines) -> None:
    model = _Model()
    engine = engines(model)
    engine.create(stream=True)
    _stream_then_stop(engine, model, "\n", " ")
    engine.settled(engine.send("First"))

    engine.settled(engine.send("Second"))

    assert _said(model.requests[-1], "First") == ["First", "Second"]


def test_a_stop_during_a_tool_keeps_the_words_before_it_once(engines, monkeypatch) -> None:
    model = _Model()
    engine = engines(model)
    engine.create(stream=True)

    def during(*, on_text_delta=None, **_kwargs):
        on_text_delta("Κοιτάζω.")
        model.during = None
        call = ToolCall(id="call-1", name="fs_list", arguments={"path": "."})
        return LLMResponse(content="Κοιτάζω.", tool_calls=[call], raw={})

    model.during = during
    session = engine.bridge._sessions[CHAT].agent_session
    tool = session.tools["fs_list"]

    def stopped_list(_arguments):
        engine.call("session.cancel", session_id=CHAT)
        return {"entries": []}

    monkeypatch.setitem(session.tools, "fs_list", replace(tool, run=stopped_list))
    engine.settled(engine.send("Τι έχει εδώ;"))

    engine.settled(engine.send("Λοιπόν;"))

    said = _said(model.requests[-1], "Τι έχει εδώ;")
    assert said[1] == "Κοιτάζω." and said.count("Κοιτάζω.") == 1
    assert said[-1] == "Λοιπόν;"


def test_a_stop_after_the_chat_was_shortened_repeats_no_earlier_words(engines, monkeypatch) -> None:
    model = _Model()
    engine = engines(model)
    engine.create(stream=True)
    for number in range(4):
        engine.settled(engine.send(f"ερώτηση {number}"))
    compactor = engine.bridge._sessions[CHAT].agent_session.conversation_compactor

    def shorten_after_the_tool(*, messages, **_kwargs):
        if messages[-1]["role"] != "tool":
            return messages, False
        contents = [message.get("content") for message in messages]
        start, end = contents.index("ερώτηση 0"), contents.index("Κάν' το")
        summary = {"role": "user", "content": "[περίληψη]"}
        return [*messages[:start], summary, *messages[end:]], True

    monkeypatch.setattr(compactor, "maybe_compact", shorten_after_the_tool)

    def during(*, on_text_delta=None, **_kwargs):
        if len(model.requests) == 5:
            on_text_delta("Κοιτάζω.")
            call = ToolCall(id="call-1", name="fs_list", arguments={"path": "."})
            return LLMResponse(content="Κοιτάζω.", tool_calls=[call], raw={})
        model.during = None
        engine.call("session.cancel", session_id=CHAT)
        on_text_delta("never shown")
        raise AssertionError("the stop did not reach the stream")

    model.during = during
    assert engine.settled(engine.send("Κάν' το"))["status"] == "cancelled"
    engine.settled(engine.send("Λοιπόν;"))

    said = _said(model.requests[-1], "[περίληψη]")
    assert said.count("Κοιτάζω.") == 1 and said[-1] == "Λοιπόν;"


@pytest.mark.parametrize("waits", [True, False], ids=["waits", "tries-to-finish"])
@pytest.mark.parametrize(
    "message", ["Άσε τις ερωτήσεις, κάν' το πράσινο 🟢", "緑にして", "Green please"]
)
def test_a_message_written_instead_of_an_answer_is_read_at_once(engines, message, waits) -> None:
    question = {"id": "color", "question": "Ποιο χρώμα;", "kind": "single", "options": ["Α", "Β"]}
    model = _Model()
    engine = engines(model)
    engine.create(user_questions=True)

    def during(*, messages, **_kwargs):
        if len(model.requests) == 1:
            call = ToolCall("ask", "request_user_input", {"questions": [question]})
            return LLMResponse(content="", tool_calls=[call], raw={})
        if len(model.requests) == 2:
            engine.call("chat.steer", session_id=CHAT, message=message)
            if waits:
                asked = json.loads(next(m for m in messages if m["role"] == "tool")["content"])[
                    "request_id"
                ]
                call = ToolCall("wait", "wait_user_input", {"request_id": asked})
                return LLMResponse(content="", tool_calls=[call], raw={})
        return None

    model.during = during
    started = time.monotonic()
    job_id = engine.send("Βάψε το")
    assert engine.settled(job_id)["status"] == "completed"

    # Well inside the time an unanswered question is kept open.
    assert time.monotonic() - started < QUESTION_TIMEOUT_SECONDS / 4
    assert _last_request(model.requests[2]) == build_steer_messages([message])[0]["content"]
    closed = engine.call("session.userQuestions.get", session_id=CHAT, job_id=job_id)["questions"]
    # One of the four states the app knows: it refuses the whole reply for another one, and would
    # then never show the turn's next question.
    assert [(q["status"], q["answers"]) for q in closed] == [("cancelled", [])]


@pytest.mark.parametrize("reopened", [False, True], ids=["live", "reopened"])
@pytest.mark.parametrize(
    "secret", ["Ο κωδικός είναι γλάρος 🐦", "合言葉はカモメ", "The word is gull"]
)
def test_a_cleared_chat_starts_over_with_its_instructions(engines, secret, reopened) -> None:
    model = _Model("Εντάξει.")
    engine = engines(model)
    engine.create()
    engine.settled(engine.send(secret))
    instructions = model.requests[0][: [m["content"] for m in model.requests[0]].index(secret)]

    engine.call("session.clear", session_id=CHAT)
    if reopened:
        engine.close()
        engine = engines(model)
        engine.create()
        engine.resume()
    engine.settled(engine.send("Τι ξέρεις;"))

    asked = model.requests[-1]
    assert _said(asked, "Τι ξέρεις;") == ["Τι ξέρεις;"]
    assert secret not in json.dumps(asked, ensure_ascii=False)
    systems = [m["content"] for m in instructions if m["role"] == "system"]
    assert systems and all(text in [m["content"] for m in asked] for text in systems)


@pytest.mark.parametrize("words", ["κείμενο ", "長い文章", "some text "], ids=["el", "ja", "en"])
def test_stop_ends_the_summary_of_a_long_chat_at_once(engines, monkeypatch, words) -> None:
    window = {"test-model": {"context_window_tokens": 60_000, "max_output_tokens": 2_000}}
    cfg = AppConfig(model="test-model", web_search_mode="off", stream=False)
    cfg.extra_fields = {"model_metadata_overrides": {"models": window}}
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: cfg.model_copy(deep=True))
    model = _Model()
    engine = engines(model)
    engine.create()
    summarizing: list[float] = []

    def during(*, tools=None, cancellation_token=None, **_kwargs):
        if tools:
            return None
        # The summary takes long. A provider client gives up only when it is told of the stop.
        summarizing.append(time.monotonic())
        engine.call("session.cancel", session_id=CHAT, reason="cancelled_by_user")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            raise_if_cancelled(cancellation_token)
            time.sleep(0.01)
        return LLMResponse(content='{"goal": "x"}', tool_calls=[], raw={})

    model.during = during
    for number in range(40):
        said = (f"{number} " + words * (12_000 // len(words))).strip()
        job = engine.settled(engine.send(said))
        if summarizing:
            break
    assert summarizing, "the chat never got long enough to be summarized"
    assert job["status"] == "cancelled"
    assert time.monotonic() - summarizing[0] < 2.5

    model.during = None
    assert engine.settled(engine.send("Συνέχισε"))["status"] == "completed"
    assert said in _said(model.requests[-1], said)
