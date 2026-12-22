"""An owl whose steps all failed before doing anything and that then answered in its own words
leaves no trail of those steps for its next turn: a model that sees itself try a lookup before
answering tries the same lookup again on the next message, even with nothing to look up. The
next turn sees the request and the answer, live and after the session is reopened; the person
still sees every step. A step that went through stays. Tool searches that loaded no tool (it
asked for a tool it already had, or nothing matched) leave no trail either; a search that loaded
one stays. A lookup of a saved result by an id the result cache never issues is tried once, not
twice."""

from contextlib import closing
from pathlib import Path

import pytest

from alysis_code.agent.owl_messages import RESULT_UNFOLLOWED
from alysis_code.agent.owl_outcome_check import RESULT_CHECK_INSTRUCTIONS
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent.turn.exploration import OWL_RESULT_READER
from alysis_code.cli_impl.commands.chat_resume_helpers import _load_chat_resume_messages
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.session_reopen import _owl_history
from alysis_code.session_store import read_session_events
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open

workspace = _workspace_fixture

READER_META = {"tool_type": "mcp", "mcp_server_id": "agents", "owl_observed_read": True}


def _steps_in(messages):
    return [
        m
        for m in messages
        if isinstance(m, dict)
        and (m.get("role") == "tool" or m.get("role") == "assistant" and m.get("tool_calls"))
    ]


def _terminals(events):
    kinds = {"turn.done", "turn.failed", "turn.blocked", "turn.stopped"}
    return [e for e in events if e["type"] in kinds]


def _two_turns(workspace, monkeypatch, *, first, second, lookup, answers, reads=1):
    """``first`` is answered after ``reads`` lookups of a saved result by a made-up id (each
    returning ``lookup``), then ``answers[0]``; ``second`` gets ``answers[1]`` at once. Returns
    the conversation the second turn's model saw, the events, the session log and how many
    lookups ran."""
    seen = {}
    ran = []

    class Model(_Model):
        def __init__(self, text):
            super().__init__(text)
            self.calls = 0

        def chat(self, *, messages, **kwargs):
            if messages[0]["content"] == RESULT_CHECK_INSTRUCTIONS:
                return LLMResponse('{"claims_result": false}', [], {})
            assert not any(RESULT_UNFOLLOWED in str(m.get("content")) for m in messages)
            last = next(m for m in reversed(messages) if m.get("role") == "user")
            if second in str(last.get("content")):
                seen["second"] = [dict(m) for m in messages]
                return LLMResponse(answers[1], [], {})
            self.calls += 1
            if self.calls <= reads:
                call = ToolCall(f"read-{self.calls}", OWL_RESULT_READER, {"id": "x"})
                return LLMResponse("", [call], {})
            return LLMResponse(answers[0], [], {})

    def read(arguments):
        ran.append(arguments)
        return lookup

    with closing(_Engine(workspace, monkeypatch, Model(answers[0]))) as host:
        sid, session = _open(host)
        session.tools[OWL_RESULT_READER] = ToolDef(
            OWL_RESULT_READER,
            "Read a saved result by its id.",
            {"type": "object"},
            read,
            READER_META,
        )
        for turn, text in (("first", first), ("second", second)):
            prompt = _owl_prompt(sid, turn, text)
            prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
            host.call("session/prompt", prompt)
        events = _owl_events(host, sid)
        log = list(read_session_events(Path(session.store.path)))
    return seen["second"], events, log, ran


FAILED = {"error": "Only an id this cache issued can be read here.", "recoverable": True}


@pytest.mark.parametrize(
    ("first", "second", "answers"),
    [
        (
            "Escribe una nota de agradecimiento para mi vecina por cuidar a mi perro.",
            "Hazla un poco más divertida.",
            (
                "Querida Marta: ¡gracias por cuidar a mi perro!",
                "Querida Marta: ¡mi perro ya te llama jefa!",
            ),
        ),
        (
            "Γράψε μου ένα σύντομο μήνυμα γενεθλίων για τον αδερφό μου.",
            "Now translate it to English.",
            ("Χρόνια πολλά, αδερφέ μου!", "Happy birthday, brother!"),
        ),
    ],
)
def test_failed_lookups_before_an_answer_in_its_own_words_leave_no_trail(
    workspace, monkeypatch, first, second, answers
):
    history, events, log, ran = _two_turns(
        workspace, monkeypatch, first=first, second=second, lookup=FAILED, answers=answers
    )
    assert [e["type"] for e in _terminals(events)] == ["turn.done", "turn.done"]
    assert len(ran) == 1
    # The person saw the lookup that failed.
    assert any(e["type"] == "step.started" for e in events)
    # The next turn sees the request and the answer, never the lookup.
    text = str(history)
    assert text.index(first) < text.index(answers[0]) < text.index(second)
    assert _steps_in(history) == []
    assert '"id": "x"' not in text and "this cache issued" not in text
    # So does a session reopened from its log, while its transcript keeps every step.
    live, shown = _owl_history(log)
    replay = _load_chat_resume_messages(None, event_records=live)
    assert _steps_in(replay) == []
    assert [m["content"] for m in replay if m["role"] == "assistant"] == list(answers)
    assert _steps_in(_load_chat_resume_messages(None, event_records=shown))


def test_a_lookup_that_went_through_stays_for_the_next_turn(workspace, monkeypatch):
    found = {"content": [{"type": "text", "text": "Opening hours: 9:00-17:00."}]}
    history, events, log, ran = _two_turns(
        workspace,
        monkeypatch,
        first="¿A qué hora abre el museo?",
        second="¿Y el domingo?",
        lookup=found,
        answers=("Abre a las 9:00.", "El domingo también abre a las 9:00."),
    )
    assert [e["type"] for e in _terminals(events)][-1] == "turn.done"
    assert len(_steps_in(history)) == 2 and "Opening hours" in str(history)
    live, _shown = _owl_history(log)
    assert len(_steps_in(_load_chat_resume_messages(None, event_records=live))) == 2


def test_a_saved_result_id_the_cache_never_issues_is_read_once(workspace, monkeypatch):
    history, events, _log, ran = _two_turns(
        workspace,
        monkeypatch,
        first="Traduce la nota al griego.",
        second="Gracias.",
        lookup=FAILED,
        answers=("Αγαπητή Μάρθα, ευχαριστώ!", "¡De nada!"),
        reads=3,
    )
    # The first read by a made-up id fails; the ones after it are held without running.
    assert len(ran) == 1
    assert [e["type"] for e in _terminals(events)] == ["turn.done", "turn.done"]
    assert _steps_in(history) == []


def _searched_turns(workspace, monkeypatch, *, first, second, answers, results, after=None):
    """``first`` is answered after one tool search per entry of ``results`` (what each search
    returns), then ``after`` (a step that went through) when given, then ``answers[0]``;
    ``second`` gets ``answers[1]`` at once. Returns the conversation the second turn's model
    saw, the events and the session log."""
    seen = {}
    searches = list(results)

    class Model(_Model):
        def __init__(self, text):
            super().__init__(text)
            self.calls = 0

        def chat(self, *, messages, **kwargs):
            if messages[0]["content"] == RESULT_CHECK_INSTRUCTIONS:
                return LLMResponse('{"claims_result": false}', [], {})
            last = next(m for m in reversed(messages) if m.get("role") == "user")
            if second in str(last.get("content")):
                seen["second"] = [dict(m) for m in messages]
                return LLMResponse(answers[1], [], {})
            self.calls += 1
            if self.calls <= len(results):
                query = {"names": ["send_owl_message"], "limit": 1}
                return LLMResponse("", [ToolCall(f"search-{self.calls}", "tool_search", query)], {})
            if after is not None and self.calls == len(results) + 1:
                return LLMResponse("", [ToolCall("look", OWL_RESULT_READER, {"id": "r-1"})], {})
            return LLMResponse(answers[0], [], {})

    with closing(_Engine(workspace, monkeypatch, Model(answers[0]))) as host:
        sid, session = _open(host)
        session.tools["tool_search"] = ToolDef(
            "tool_search",
            "Discover and load tools.",
            {"type": "object"},
            lambda arguments: searches.pop(0),
            {"tool_type": "builtin"},
        )
        session.tools[OWL_RESULT_READER] = ToolDef(
            OWL_RESULT_READER,
            "Read a saved result by its id.",
            {"type": "object"},
            lambda arguments: after,
            READER_META,
        )
        for turn, text in (("first", first), ("second", second)):
            prompt = _owl_prompt(sid, turn, text)
            prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
            host.call("session/prompt", prompt)
        events = _owl_events(host, sid)
        log = list(read_session_events(Path(session.store.path)))
    return seen["second"], events, log


ALREADY_THERE = {
    "tools": [],
    "matched_count": 0,
    "next_offset": None,
    "already_available": [{"name": "send_owl_message", "inputs": ["kind", "text"]}],
}
NO_MATCH = {"tools": [], "matched_count": 0, "next_offset": None}
LOADED = {"tools": [{"name": "calendar_events", "inputs": ["day"]}], "matched_count": 1}


@pytest.mark.parametrize(
    ("first", "second", "answers", "results"),
    [
        (
            "Escribe una nota de agradecimiento para mi vecina por dar de comer a mi gato.",
            "Ahora tradúcela al griego.",
            (
                "Eleni, ¡muchísimas gracias por darle de comer a mi gato!",
                "Ελένη, ευχαριστώ πολύ που τάισες τη γάτα μου!",
            ),
            [ALREADY_THERE, ALREADY_THERE],
        ),
        (
            "Δώσε μου τρεις ιδέες για δώρο κάτω από 15 ευρώ.",
            "Make them cheaper.",
            ("Σοκολατάκια, ένα φυτό, ένα κερί.", "Chocolate, a postcard, a candle."),
            [NO_MATCH],
        ),
    ],
)
def test_tool_searches_that_load_nothing_before_an_answer_leave_no_trail(
    workspace, monkeypatch, first, second, answers, results
):
    history, events, log = _searched_turns(
        workspace, monkeypatch, first=first, second=second, answers=answers, results=results
    )
    assert [e["type"] for e in _terminals(events)] == ["turn.done", "turn.done"]
    text = str(history)
    assert text.index(first) < text.index(answers[0]) < text.index(second)
    assert _steps_in(history) == []
    assert "already_available" not in text and "matched_count" not in text
    live, shown = _owl_history(log)
    replay = _load_chat_resume_messages(None, event_records=live)
    assert _steps_in(replay) == []
    assert [m["content"] for m in replay if m["role"] == "assistant"] == list(answers)
    assert _steps_in(_load_chat_resume_messages(None, event_records=shown))


@pytest.mark.parametrize(
    ("results", "after", "kept"),
    [
        # A search that loaded a tool changed what the owl can do.
        ([LOADED], None, 2),
        # A step that went through after a search that loaded nothing: the turn rests on it.
        ([NO_MATCH], {"content": [{"type": "text", "text": "Opening hours: 9:00-17:00."}]}, 4),
    ],
)
def test_a_search_that_loaded_a_tool_or_a_step_after_it_stays(
    workspace, monkeypatch, results, after, kept
):
    history, events, log = _searched_turns(
        workspace,
        monkeypatch,
        first="¿A qué hora abre el museo?",
        second="¿Y el domingo?",
        answers=("Abre a las 9:00.", "El domingo también abre a las 9:00."),
        results=results,
        after=after,
    )
    assert [e["type"] for e in _terminals(events)][-1] == "turn.done"
    assert len(_steps_in(history)) == kept
    live, _shown = _owl_history(log)
    assert len(_steps_in(_load_chat_resume_messages(None, event_records=live))) == kept
