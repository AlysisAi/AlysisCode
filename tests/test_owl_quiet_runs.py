"""A routine's run that says it has nothing to report is asked once whether it looked."""

from contextlib import closing

import pytest

from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.bots.owl_system import ROUTINE_QUIET
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

workspace = _workspace_fixture
ASKED = "no step has run in it"
LOOK = ToolCall("look", "fs_list", {"root_path": "."}, "{}")


def _run(workspace, monkeypatch, *answers, **host_says):
    """One turn whose model gives ``answers`` in turn, and what it read before each."""
    read = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            read.append("\n".join(str(m.get("content")) for m in messages[1:]))
            answer = answers[min(len(read), len(answers)) - 1]
            if isinstance(answer, ToolCall):
                return LLMResponse("", [answer], {})
            return LLMResponse(answer, [], {})

    with closing(_Engine(workspace, monkeypatch, Model(ROUTINE_QUIET))) as host:
        sid, _ = _open(host)
        prompt = _owl_prompt(sid, "run", "Κάθε πρωί: αν λείπει το βιβλίο, φτιάξε το.")
        prompt["_meta"]["alysis"].update(host_says)
        result = host.call("session/prompt", prompt)
        quiet = result["_meta"]["alysis"].get("owlRoutineQuiet", False)
        shown = [e["text"] for e in _owl_events(host, sid) if e["type"] == "message.delta"]
        return _terminal(host, sid), quiet, shown, read


def test_a_quiet_run_without_a_look_takes_one(workspace, monkeypatch):
    terminal, quiet, shown, read = _run(
        workspace, monkeypatch, ROUTINE_QUIET, LOOK, ROUTINE_QUIET, owlRoutine=True
    )
    assert terminal["type"] == "turn.done" and quiet and not shown
    assert [ASKED in text for text in read] == [False, True, True]


def test_what_the_owl_finds_on_that_look_is_the_report(workspace, monkeypatch):
    report = "Το βιβλίο λείπει."
    terminal, quiet, shown, _ = _run(
        workspace, monkeypatch, ROUTINE_QUIET, LOOK, report, owlRoutine=True
    )
    assert terminal["type"] == "turn.done" and not quiet
    assert shown == [report]


def test_a_run_its_date_settles_ends_quietly_once_the_owl_says_so_again(workspace, monkeypatch):
    terminal, quiet, shown, read = _run(workspace, monkeypatch, ROUTINE_QUIET, owlRoutine=True)
    assert terminal["type"] == "turn.done" and quiet and not shown
    assert terminal["proof"] == [{"kind": "observedRead", "ref": "routine-run"}]
    assert len(read) == 2


@pytest.mark.parametrize(
    ("answers", "host_says", "requests"),
    [
        ((LOOK, ROUTINE_QUIET), {"owlRoutine": True}, 2),
        ((ROUTINE_QUIET,), {"owlRoutine": True, "owlRoutineEvent": True}, 1),
        (("Nichts Neues.",), {"owlRoutine": True}, 1),
        ((ROUTINE_QUIET,), {}, 1),
    ],
)
def test_nothing_else_is_asked(workspace, monkeypatch, answers, host_says, requests):
    # A run that looked, one whose event came with it, a report in words, and a person's chat.
    *_, read = _run(workspace, monkeypatch, *answers, **host_says)
    assert len(read) == requests
    assert not any(ASKED in text for text in read)


@pytest.mark.parametrize("routine", [False, True])
def test_only_a_persons_message_is_called_saved(routine):
    updates = []
    stream = OwlTurnStream(("t", "owl"), updates.append, guarded=True, routine=routine)
    stream.finish("completed", {})
    end = updates[-1]["event"]
    assert end["type"] == "turn.blocked"
    assert ("message is saved" in end["reason"]) is not routine
    assert ("body" in end["copy"]) is not routine
