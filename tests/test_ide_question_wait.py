"""A question waits for the person who started the task, and never for somebody who can't see it.

The real bridge, session and question tools, with an in-process model.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import pytest

from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.user_questions import QUESTION_TIMEOUT_SECONDS, UserQuestionBroker
from tests.test_ide_interrupted_chats import CHAT, _Model, engines  # noqa: F401

DAY = 24 * 60 * 60
QUESTIONS = {
    "Ποιο χρώμα;": ["Μπλε", "Κόκκινο"],
    "Which format?": ["PDF", "Word"],
    "用哪个标题？": ["简单", "详细"],
}


class _Asking:
    """A chat whose model asks ``questions`` one after the other and then answers."""

    def __init__(self, engines, *questions: str, waits: bool = True) -> None:  # noqa: F811
        self.model = _Model()
        self.engine = engines(self.model)
        self.results: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []
        self._questions = list(questions)
        self._called = ""
        self._waits = waits
        self.model.during = self._turn
        self.engine.create(user_questions=True)
        self.broker = self.engine.bridge._sessions[CHAT].surface.user_questions
        self._later = 0.0
        self.broker._clock = lambda: time.monotonic() + self._later

    def _turn(self, *, messages, **_kwargs) -> LLMResponse | None:
        if self._called:
            last = json.loads([m for m in messages if m["role"] == "tool"][-1]["content"])
            if self._called == "ask":
                self.replies.append(last)
                self.meanwhile()
                self._called = "wait" if self._waits else ""
                if not self._waits:
                    return None
                call = ToolCall("wait", "wait_user_input", {"request_id": last["request_id"]})
                return LLMResponse(content="", tool_calls=[call], raw={})
            self.results.append(last)
            self._called = ""
        if not self._questions:
            return None
        text = self._questions.pop(0)
        self._called = "ask"
        question = {"id": "q", "question": text, "kind": "single", "options": QUESTIONS[text]}
        call = ToolCall("ask", "request_user_input", {"questions": [question]})
        return LLMResponse(content="", tool_calls=[call], raw={})

    def meanwhile(self) -> None:
        """What happens while the model works on after asking."""

    def send(self, **params: Any) -> str:
        return self.engine.call("chat.send", session_id=CHAT, message="Φτιάξε το", **params)[
            "job_id"
        ]

    def read(self, job_id: str) -> list[dict[str, Any]]:
        return self.engine.call("session.userQuestions.get", session_id=CHAT, job_id=job_id)[
            "questions"
        ]

    def until(self, ready: Callable[[], Any]) -> Any:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if value := ready():
                return value
            time.sleep(0.01)
        raise AssertionError("it did not happen")

    def shown(self, job_id: str, text: str) -> dict[str, Any]:
        """The question the way the app gets it: it reads until one is there."""
        return self.until(
            lambda: next(
                (
                    row
                    for row in self.read(job_id)
                    if row["status"] == "pending" and row["questions"][0]["question"] == text
                ),
                None,
            )
        )

    def pass_time(self, seconds: float) -> None:
        self._later += seconds

    def answer(self, job_id: str, row: dict[str, Any]) -> dict[str, Any]:
        return self.engine.ask(
            "session.userQuestions.answer",
            session_id=CHAT,
            job_id=job_id,
            request_id=row["request_id"],
            answers=[{"id": "q", "selected": [row["questions"][0]["options"][1]], "text": ""}],
        )


@pytest.mark.parametrize("text", QUESTIONS)
def test_an_answer_that_comes_days_later_still_counts(engines, text) -> None:  # noqa: F811
    chat = _Asking(engines, text)
    job_id = chat.send()
    row = chat.shown(job_id, text)
    chat.until(lambda: chat.read(job_id)[-1]["waiting"])
    chat.pass_time(5 * DAY)

    assert chat.read(job_id)[-1]["status"] == "pending"
    assert chat.answer(job_id, row)["ok"]

    assert chat.engine.settled(job_id)["status"] == "completed"
    assert [r["status"] for r in chat.results] == ["answered"]
    assert chat.results[0]["answers"][0]["selected"] == [QUESTIONS[text][1]]
    assert chat.replies[0]["timeout_seconds"] > 5 * DAY


def test_opening_a_waiting_question_does_not_shorten_its_wait(engines) -> None:  # noqa: F811
    chat = _Asking(engines, "Which format?")
    job_id = chat.send()
    row = chat.shown(job_id, "Which format?")
    chat.engine.call(
        "session.userQuestions.touch",
        session_id=CHAT,
        job_id=job_id,
        request_id=row["request_id"],
    )
    chat.pass_time(5 * DAY)
    assert chat.answer(job_id, row)["ok"]
    assert chat.engine.settled(job_id)["status"] == "completed"


def test_a_task_started_with_nobody_there_goes_on_without_an_answer(engines) -> None:  # noqa: F811
    chat = _Asking(engines, "Ποιο χρώμα;")
    job_id = chat.send(unattended=True)
    row = chat.shown(job_id, "Ποιο χρώμα;")
    assert row["remaining_seconds"] <= QUESTION_TIMEOUT_SECONDS
    chat.pass_time(QUESTION_TIMEOUT_SECONDS)

    assert chat.engine.settled(job_id)["status"] == "completed"
    assert [r["status"] for r in chat.results] == ["timed_out"]
    late = chat.answer(job_id, row)
    assert not late["ok"] and late["error"]["code"] == "question_unavailable"


def test_the_limit_ends_with_the_turn_that_had_it(engines) -> None:  # noqa: F811
    chat = _Asking(engines, "Ποιο χρώμα;", "Which format?")
    first = chat.send(unattended=True)
    chat.shown(first, "Ποιο χρώμα;")
    chat._questions, second_question = [], chat._questions
    chat.pass_time(QUESTION_TIMEOUT_SECONDS)
    chat.engine.settled(first)

    chat._questions = second_question
    second = chat.send()
    row = chat.shown(second, "Which format?")
    assert row["remaining_seconds"] > DAY
    assert chat.answer(second, row)["ok"]
    chat.engine.settled(second)
    assert [r["status"] for r in chat.results] == ["timed_out", "answered"]


def test_a_question_no_app_shows_does_not_hold_the_task(engines) -> None:  # noqa: F811
    chat = _Asking(engines, "Which format?")
    job_id = chat.send()
    chat.until(lambda: chat.replies)
    chat.pass_time(QUESTION_TIMEOUT_SECONDS)

    assert chat.engine.settled(job_id)["status"] == "completed"
    assert [r["status"] for r in chat.results] == ["timed_out"]


def test_the_question_after_one_closed_by_a_message_is_shown(engines) -> None:  # noqa: F811
    chat = _Asking(engines, "Ποιο χρώμα;", "用哪个标题？")
    job_id = chat.send()
    chat.shown(job_id, "Ποιο χρώμα;")
    # The model waits by now, so the message is what ends the wait.
    chat.until(lambda: chat._called == "wait")
    chat.engine.call("chat.steer", session_id=CHAT, message="Διάλεξε εσύ")

    row = chat.shown(job_id, "用哪个标题？")
    # The only states the app takes; another one makes it refuse every question of the turn.
    known = {"pending", "answered", "timed_out", "cancelled"}
    assert {question["status"] for question in chat.read(job_id)} <= known
    assert chat.answer(job_id, row)["ok"]
    assert chat.engine.settled(job_id)["status"] == "completed"


@pytest.mark.parametrize("message", ["Διάλεξε εσύ", "You choose", "你来选"])
def test_a_reply_after_a_message_does_not_wait_for_the_question(engines, message) -> None:  # noqa: F811
    chat = _Asking(engines, "Which format?", waits=False)
    seen: list[str] = []
    written: list[bool] = []

    def write_once() -> None:
        # Written while the model still works: it reads the message before it finishes.
        if chat.broker.outstanding and not written:
            written.append(True)
            chat.engine.call("chat.steer", session_id=CHAT, message=message)

    chat.broker._on_change = write_once
    chat.meanwhile = lambda: seen.append(json.dumps(chat.model.requests[-1], ensure_ascii=False))
    started = time.monotonic()
    job_id = chat.send()

    assert chat.engine.settled(job_id)["status"] == "completed"
    assert time.monotonic() - started < QUESTION_TIMEOUT_SECONDS / 4
    assert message in seen[0]


def test_a_question_is_not_longer_than_the_app_can_show() -> None:
    """The app measures text in UTF-16 and refuses a longer one, which would never be shown."""

    def ask(text: str) -> dict[str, Any]:
        question = {"id": "q", "question": text, "kind": "text", "options": []}
        return UserQuestionBroker().request({"questions": [question]})

    assert ask("🎨" * 500)["status"] == ask("δ" * 1000)["status"] == "pending"
    assert ask("🎨" * 501)["status"] == "invalid"


@pytest.mark.parametrize("ending", ["stop", "close"])
def test_a_waiting_question_ends_with_its_task(engines, ending) -> None:  # noqa: F811
    chat = _Asking(engines, "Which format?")
    job_id = chat.send()
    chat.shown(job_id, "Which format?")
    started = time.monotonic()
    if ending == "stop":
        chat.engine.call("session.cancel", session_id=CHAT)
        chat.engine.settled(job_id)
        assert chat.read(job_id)[-1]["status"] == "cancelled"
    else:
        chat.engine.close()
    assert time.monotonic() - started < 5
    assert not chat.results
