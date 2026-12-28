"""An answer the app can't show in full is written again, not lost."""

from contextlib import closing

import pytest

from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.llm.types import LLMResponse
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

workspace = _workspace_fixture


def _run(workspace, monkeypatch, *answers):
    """One chat turn whose model gives ``answers`` in turn, and what it read before each."""
    read = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            read.append("\n".join(str(m.get("content")) for m in messages[1:]))
            return LLMResponse(answers[min(len(read), len(answers)) - 1], [], {})

    with closing(_Engine(workspace, monkeypatch, Model(answers[0]))) as host:
        sid, _ = _open(host)
        prompt = _owl_prompt(sid, "direct", "?")
        prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
        host.call("session/prompt", prompt)
        terminal = _terminal(host, sid)
        shown = [e["text"] for e in _owl_events(host, sid) if e["type"] == "message.delta"]
    return terminal, shown, read


@pytest.mark.parametrize(
    "answer",
    [
        r"Your downloads are in `C:\Users\maria\Downloads`.",
        "Στο Mac ο φάκελος είναι `/Users/maria/Λήψεις`.",
        "Wechsle mit `cd /var/www/html` in den Ordner.",
        "录音保存为 session_20261226.m4a。",
        "The list is call_center_2026_q4.xlsx.",
    ],
)
def test_a_folder_or_a_file_name_does_not_cost_the_answer(workspace, monkeypatch, answer):
    terminal, shown, read = _run(workspace, monkeypatch, answer)
    assert terminal["type"] == "turn.done"
    assert shown == [answer]
    assert len(read) == 1


@pytest.mark.parametrize(
    ("draft", "found", "answer"),
    [
        ("mcp__calendar__events", "a sentence that says", "Το βρήκα στο ημερολόγιο."),
        ("Das Modell nutzt `<think>`.", "<think>", "Das Modell denkt erst nach."),
        ('{"ώρα": "09:00"}', "a sentence that says", 'Η ώρα:\n\n```json\n{"ώρα": "09:00"}\n```'),
        ("HTTP 503", "error report", "The site is busy. Try later."),
    ],
)
def test_an_answer_that_cannot_be_shown_is_written_again_once(
    workspace, monkeypatch, draft, found, answer
):
    terminal, shown, read = _run(workspace, monkeypatch, draft, answer)
    assert terminal["type"] == "turn.done"
    assert shown == [answer]
    assert len(read) == 2 and found in read[1]
    assert "Your reply was not shown yet" in read[1]


def test_a_second_answer_that_cannot_be_shown_ends_the_turn(workspace, monkeypatch):
    terminal, shown, read = _run(workspace, monkeypatch, "mcp__calendar__events")
    assert terminal["type"] == "turn.blocked"
    assert "mcp__" not in repr(shown)
    assert len(read) == 2


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[OWL_NO_CHANGES]",
        "Done.",
        "~/notes.md is ready.",
        "TOKEN=abcdef123456 ist gesetzt.",
        "/home/me/private",
        "Το βρήκα με mcp__calendar__events.",
        "It stopped:\nHTTP 503\nTry later.",
    ],
)
def test_nothing_is_said_of_an_answer_that_can_be_shown(text):
    stream = OwlTurnStream(("t", "owl"), lambda _: None, guarded=True, chat_messages=True)
    assert stream.answer_held_back(text) is None


@pytest.mark.parametrize("text", ["call_00_ab12cd34ef", '{"path": "/home/me"}', "HTTP 503"])
def test_a_bare_record_is_still_held_back(text):
    stream = OwlTurnStream(("t", "owl"), lambda _: None, guarded=True, chat_messages=True)
    assert stream.answer_held_back(text) is not None
    assert not stream.checked_text(text)
