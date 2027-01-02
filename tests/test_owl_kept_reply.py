"""A reply the owl leaves as it is after another look still reaches the person."""

from contextlib import closing

import pytest

from alysis_code.acp.updates import SessionUpdates
from alysis_code.agent.finish_facts import REPLY_STANDS
from alysis_code.llm.protocols import ReasoningOutputKind, ReasoningTraceCapability
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

workspace = _workspace_fixture
READ = ToolCall("read", "fs_read", {"path": "απόθεμα.txt"}, "{}")
# A declaration that is refused, so the file counts as named and not there.
FILES = {"paths": [{"name": "stock.txt", "directory": "elsewhere", "role": "existing_input"}]}
DECLARE = ToolCall("declare", "task_artifacts", FILES, "{}")


@pytest.mark.parametrize("thinks", [False, True])
@pytest.mark.parametrize("routine", [False, True])
# Nothing at all, asked twice more, leaves the reply as it is too.
@pytest.mark.parametrize("last", [REPLY_STANDS, "Η ζάχαρη τελείωσε.", ""])
def test_the_reply_arrives_once(workspace, monkeypatch, thinks, routine, last):
    (workspace / "απόθεμα.txt").write_text("ζάχαρη: 3", encoding="utf-8")
    # The file named isn't there, so the engine asks for another look at the reply.
    first = "Η ζάχαρη είναι 3."
    answers = [DECLARE, READ, first, last]
    asked = []

    class Model(_Model):
        reasoning_trace_capability = ReasoningTraceCapability(
            output_kind=ReasoningOutputKind.SUMMARY,
            supports_streaming=True,
            supports_buffered=True,
        )

        def chat(self, *, messages, on_text_delta=None, on_reasoning_delta=None, **kwargs):
            asked.append(messages[-1])
            answer = answers[min(len(asked), len(answers)) - 1]
            if thinks:
                on_reasoning_delta("Looking again.")
            if isinstance(answer, ToolCall):
                return LLMResponse("", [answer], {})
            if on_text_delta is not None:
                on_text_delta(answer)
            return LLMResponse(answer, [], {})

    with closing(_Engine(workspace, monkeypatch, Model(first))) as host:
        sid, _ = _open(host)
        prompt = _owl_prompt(
            sid, "run", "Διάβασε το shop/stock.txt και πες μου τι είναι κάτω από 5."
        )
        if routine:
            prompt["_meta"]["alysis"]["owlRoutine"] = True
        host.call("session/prompt", prompt)
        shown = [e["text"] for e in _owl_events(host, sid) if e["type"] == "message.delta"]
        terminal = _terminal(host, sid)
    assert len(asked) == (4 if last else 6)
    assert terminal["type"] == "turn.done"
    assert shown == [first if last in {REPLY_STANDS, ""} else last]


def test_a_reply_given_again_with_a_note_is_sent_once(tmp_path):
    updates = SessionUpdates(tmp_path, checked_answers=True)
    reply, noted = "Έτοιμο.", "Έτοιμο.\n\nNot verified."
    updates.updates("message_delta", {"text": reply})
    updates.updates("message_end", {"text": reply})
    updates.updates("reply_check", {"state": "started"})
    updates.updates("reply_check", {"state": "finished", "outcome": "final"})
    sent = [*updates.updates("message_end", {"text": noted}), *updates.finish()]
    assert [update["content"]["text"] for update in sent] == [noted]
