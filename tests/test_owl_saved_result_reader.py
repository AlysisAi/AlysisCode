"""An owl is offered its saved-result reader only once the conversation holds a result the reader
can open. Offered from the first message, with nothing saved to read, a model called it with an
id it made up before answering everyday requests. A step that saves a result offers the reader
from the next request on, and a later turn keeps it while that result is in the conversation."""

from contextlib import closing
from uuid import uuid4

import pytest

from alysis_code.agent.owl_outcome_check import RESULT_CHECK_INSTRUCTIONS
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent.turn.exploration import OWL_RESULT_READER, owl_saved_result_in
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open

workspace = _workspace_fixture

AGENTS = {"tool_type": "mcp", "mcp_server_id": "agents", "owl_observed_read": True}
SEARCH = "mcp__agents__session_search"


def _offered(kwargs) -> bool:
    return OWL_RESULT_READER in {
        tool["function"]["name"] for tool in kwargs.get("tools") or () if "function" in tool
    }


def _run(workspace, monkeypatch, turns, script):
    """Each turn's model steps come from ``script(turn, step, messages)``; returns, per request
    of the owl's model, its turn and whether the reader was offered, and the reads that ran."""
    offered, reads, steps = [], [], {}

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            if messages[0]["content"] == RESULT_CHECK_INSTRUCTIONS:
                return LLMResponse('{"claims_result": false}', [], {})
            last = next(m for m in reversed(messages) if m.get("role") == "user")
            turn = next(t for t, text in turns if text in str(last.get("content")))
            steps[turn] = steps.get(turn, 0) + 1
            offered.append((turn, _offered(kwargs)))
            return script(turn, steps[turn])

    with closing(_Engine(workspace, monkeypatch, Model(""))) as host:
        sid, session = _open(host)
        session.tools[OWL_RESULT_READER] = ToolDef(
            OWL_RESULT_READER,
            "Read the rest of a saved result by the id in its notice.",
            {"type": "object"},
            lambda arguments: (
                reads.append(arguments) or {"content": [{"type": "text", "text": "…end."}]}
            ),
            AGENTS,
        )
        session.tools[SEARCH] = ToolDef(
            SEARCH,
            "Search earlier conversations.",
            {"type": "object"},
            lambda arguments: {"content": [{"type": "text", "text": NOTICE}]},
            AGENTS,
        )
        for turn, text in turns:
            prompt = _owl_prompt(sid, turn, text)
            prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
            host.call("session/prompt", prompt)
        events = _owl_events(host, sid)
    return offered, reads, events


SAVED = f"r-{uuid4()}"
NOTICE = f"Notes 1-40 of 90. The rest is saved: read it with id {SAVED} from offset 4000."


@pytest.mark.parametrize(
    "request_text",
    [
        "Escribe una nota de agradecimiento para mi vecina por dar de comer a mi gato.",
        "Γράψε μου ένα σύντομο μήνυμα γενεθλίων για τον αδερφό μου.",
    ],
)
def test_an_everyday_request_is_not_offered_the_reader(workspace, monkeypatch, request_text):
    offered, reads, events = _run(
        workspace,
        monkeypatch,
        [("first", request_text)],
        lambda turn, step: LLMResponse("¡Gracias! / Χρόνια πολλά!", [], {}),
    )
    assert offered == [("first", False)]
    assert reads == []
    assert [e["type"] for e in events if e["type"].startswith("turn.")][-1] == "turn.done"


def test_a_saved_result_offers_the_reader_from_the_next_request_and_later_turns(
    workspace, monkeypatch
):
    def script(turn, step):
        if turn == "first" and step == 1:
            return LLMResponse("", [ToolCall("look", SEARCH, {"query": "reunión"})], {})
        if turn == "first" and step == 2:
            return LLMResponse(
                "", [ToolCall("rest", OWL_RESULT_READER, {"id": SAVED, "offset": 4000})], {}
            )
        return LLMResponse("Las notas de la reunión: …", [], {})

    offered, reads, _events = _run(
        workspace,
        monkeypatch,
        [
            ("first", "Busca las notas de la reunión del martes."),
            ("second", "¿Y qué se decidió al final?"),
        ],
        script,
    )
    assert offered == [("first", False), ("first", True), ("first", True), ("second", True)]
    assert reads == [{"id": SAVED, "offset": 4000}]


def test_what_counts_as_something_to_read():
    call = {"id": "c", "type": "function", "function": {"name": OWL_RESULT_READER}}
    assert owl_saved_result_in([{"role": "tool", "content": NOTICE}])
    assert owl_saved_result_in([{"role": "tool", "content": [{"type": "text", "text": NOTICE}]}])
    assert owl_saved_result_in(
        [{"role": "tool", "content": "Saved as artifact:0123456789abcdef0123."}]
    )
    # A conversation that already called the reader keeps it, so its history stays valid.
    assert owl_saved_result_in([{"role": "assistant", "content": "", "tool_calls": [call]}])
    assert not owl_saved_result_in(
        [
            {"role": "user", "content": "Ελένη, ευχαριστώ! Order r-42 arrives 3-5 May."},
            {"role": "assistant", "content": "¡De nada!"},
        ]
    )
