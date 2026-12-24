"""An approval waits for the person, and never outlives the task that asked."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from alysis_code.ide import stdio_bridge
from alysis_code.ide.stdio_bridge import BridgeSessionCleanupError, StdioBridge
from alysis_code.surface.types import ApprovalRequest
from tests.test_ide_stdio_bridge import (
    _create_review_session,
    _json_lines,
    _request,
    _wait_for_line,
)


def _ask(path: str = "a.txt") -> ApprovalRequest:
    return ApprovalRequest(kind="fs_write", reason="write", preview="write", files=[path])


def _is_card(line: dict) -> bool:
    return (
        line.get("type") == "prompt_for_input" and line.get("payload", {}).get("kind") == "approval"
    )


def _seconds_left(card: dict) -> float:
    expires = datetime.fromisoformat(card["payload"]["expires_at"].replace("Z", "+00:00"))
    return (expires - datetime.now(UTC)).total_seconds()


class _Chat:
    """A chat on the bridge the app starts, with nothing about its approvals set by the test."""

    def __init__(self, tmp_path, monkeypatch, *, before_ask=lambda: None, path="a.txt") -> None:
        self.decisions: list = []
        self.finished = threading.Event()
        # The shared helper names a limit of its own; this one uses the bridge's.
        monkeypatch.setattr(
            "tests.test_ide_stdio_bridge.StdioBridge",
            lambda *, approval_timeout_seconds, **kwargs: StdioBridge(**kwargs),
        )

        def run_turn(surface, message):
            before_ask()
            try:
                self.decisions.append(surface.request_approval(_ask(path)))
                surface.emit_message_end("done")
            finally:
                self.finished.set()
            return 0

        self.out, self.bridge, self.session_id = _create_review_session(
            tmp_path, monkeypatch, run_turn
        )

    def call(self, method: str, request_id: str = "call", **params) -> dict:
        self.bridge.process_line(
            _request(method, {"session_id": self.session_id, **params}, request_id=request_id)
            + "\n"
        )
        return [line for line in _json_lines(self.out) if line.get("id") == request_id][-1]

    def card(self) -> dict:
        return _wait_for_line(self.out, _is_card)

    def cards(self) -> list[dict]:
        return [line for line in _json_lines(self.out) if _is_card(line)]


def _later(monkeypatch, seconds: float) -> None:
    real = time.monotonic
    monkeypatch.setattr(
        stdio_bridge,
        "time",
        SimpleNamespace(
            **{
                **{name: getattr(time, name) for name in dir(time) if not name.startswith("_")},
                "monotonic": lambda: real() + seconds,
            }
        ),
    )


@pytest.mark.parametrize("path", ["report.docx", "Αναφορά πωλήσεων.docx"])
@pytest.mark.parametrize("allow", [True, False])
def test_an_answer_that_comes_the_next_day_still_counts(tmp_path, monkeypatch, allow, path) -> None:
    chat = _Chat(tmp_path, monkeypatch, path=path)
    chat.call("chat.send", message="γράψε το")
    card = chat.card()
    _later(monkeypatch, 24 * 60 * 60)

    answer = chat.call(
        "approval.respond",
        "answer",
        approval_id=card["payload"]["approval_id"],
        allow=allow,
        allow_for_session=False,
        expires_at=card["payload"]["expires_at"],
    )

    assert answer.get("result"), answer
    assert answer["result"]["status"] == "applied"
    assert chat.finished.wait(5)
    assert [decision.allow for decision in chat.decisions] == [allow]


def test_the_wait_fits_every_timer_that_measures_it(tmp_path, monkeypatch) -> None:
    """Released apps set a JavaScript timer to the card's end. A longer one fires at once: the
    app forgot the request, the answer was lost and the task hung."""
    chat = _Chat(tmp_path, monkeypatch)
    chat.call("chat.send", message="write it")
    left = _seconds_left(chat.card())
    chat.bridge.close()

    javascript_timer = (2**31 - 1) / 1000
    windows_wait = (2**32 - 2) / 1000
    clock_correction = 24 * 60 * 60
    assert left + clock_correction < min(javascript_timer, windows_wait)


def test_stop_releases_a_waiting_approval_without_a_yes(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch)
    chat.call("chat.send", message="write it")
    card = chat.card()

    chat.call("session.cancel")

    assert chat.finished.wait(5)
    assert [decision.allow for decision in chat.decisions] == [False]
    late = chat.call(
        "approval.respond",
        "late",
        approval_id=card["payload"]["approval_id"],
        allow=True,
        allow_for_session=False,
    )
    assert late["result"]["status"] == "cancelled"
    assert late["result"]["allow"] is False


def test_closing_the_app_releases_a_waiting_approval_without_a_yes(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch)
    chat.call("chat.send", message="write it")
    chat.card()

    started = time.monotonic()
    chat.bridge.close()

    assert chat.finished.wait(5)
    assert time.monotonic() - started < 5
    assert [decision.allow for decision in chat.decisions] == [False]


@pytest.mark.parametrize("ending", ["stop", "close"])
def test_an_approval_asked_after_the_task_was_ended_is_not_shown(
    tmp_path, monkeypatch, ending
) -> None:
    asking, go_on = threading.Event(), threading.Event()

    def before_ask() -> None:
        asking.set()
        go_on.wait(5)

    chat = _Chat(tmp_path, monkeypatch, before_ask=before_ask)
    chat.bridge._shutdown_timeout_seconds = 0.05
    chat.call("chat.send", message="write it")
    assert asking.wait(5)
    if ending == "stop":
        chat.call("session.cancel")
    else:
        # The turn is still busy, which the bridge reports after its bounded wait.
        with pytest.raises(BridgeSessionCleanupError):
            chat.bridge.close()
    go_on.set()

    assert chat.finished.wait(5), "the ended task waits for an answer nobody can give"
    assert not any(decision.allow for decision in chat.decisions)
    assert chat.cards() == []


def test_a_task_started_with_nobody_there_keeps_its_limit(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(stdio_bridge, "UNATTENDED_APPROVAL_TIMEOUT_SECONDS", 0.3)
    chat = _Chat(tmp_path, monkeypatch)
    chat.call("chat.send", message="write it", unattended=True)

    assert _seconds_left(chat.card()) < 5
    assert chat.finished.wait(5)
    assert [(d.allow, d.status) for d in chat.decisions] == [(False, "expired")]


def test_the_limit_ends_with_the_turn_that_had_it(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(stdio_bridge, "UNATTENDED_APPROVAL_TIMEOUT_SECONDS", 0.3)
    chat = _Chat(tmp_path, monkeypatch)
    chat.call("chat.send", message="write it", unattended=True)
    chat.call("chat.send", "second", message="go on")
    deadline = time.monotonic() + 5
    while len(chat.cards()) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert _seconds_left(chat.cards()[1]) > 24 * 60 * 60
    chat.bridge.close()
    assert not any(decision.allow for decision in chat.decisions)


def test_a_value_that_is_not_yes_or_no_is_refused(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch)
    assert "error" in chat.call("chat.send", message="write it", unattended="soon")
