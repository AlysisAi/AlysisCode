"""A host that cannot take provider request phases never stops the turn, and is reported."""

from __future__ import annotations

import logging
from pathlib import Path

from alysis_code.agent.llm_calls import RequestPhaseFailures, _main_agent_chat
from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.llm.openai_compat import LLMResponse, ToolCall

LOGGER = "alysis_code.agent.llm_calls"


class _Provider:
    model = "test-model"

    def __init__(self, reply):
        self.reply = reply

    def chat(self, **kwargs):
        return self.reply


def _broken(phase):
    raise BrokenPipeError("the host went away")


def _logged(caplog, level):
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == level]


def _chat(provider, **kwargs):
    return _main_agent_chat(
        client=provider, messages=[], tools=None, stream=False, on_text_delta=None, **kwargs
    )


def test_failed_phase_callback_is_logged_with_its_traceback_and_the_request_returns(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    assert _chat(_Provider("still delivered"), on_request_phase=_broken) == "still delivered"
    warnings = _logged(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert warnings[0].exc_info[0] is BrokenPipeError
    assert "'started'" in warnings[0].getMessage()
    # The request's later phase failed as well; that one is kept at debug level.
    assert [r.exc_info[0] for r in _logged(caplog, logging.DEBUG)] == [BrokenPipeError]


def test_one_reporter_warns_once_across_its_requests(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    failures = RequestPhaseFailures()
    for _ in range(3):
        result = _chat(_Provider("ok"), on_request_phase=_broken, request_phase_failures=failures)
        assert result == "ok"
    # Three requests, two phases each: one warning, the rest at debug level.
    assert len(_logged(caplog, logging.WARNING)) == 1
    assert len(_logged(caplog, logging.DEBUG)) == 5


class _ToolThenAnswer:
    """Lists the workspace, then answers: two model requests in each turn."""

    model = "test-model"

    def __init__(self):
        self.calls = 0

    def chat(self, *, messages, tools=None, stream=False, on_text_delta=None, temperature=None):
        self.calls += 1
        last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
        listed = any(m.get("role") == "tool" for m in messages[last_user + 1 :])
        if tools and not listed:
            return LLMResponse(
                content="Πρώτα κοιτάζω τον φάκελο.",
                tool_calls=[
                    ToolCall(id=f"call-{self.calls}", name="fs_list", arguments={"path": "."})
                ],
                raw={},
            )
        return LLMResponse(content="Ο φάκελος περιέχει ένα αρχείο.", tool_calls=[], raw={})


def test_turn_finishes_and_warns_once_a_turn_when_the_host_cannot_take_phases(
    tmp_path: Path, caplog
):
    from alysis_code.agent_loop import create_session
    from alysis_code.config import AppConfig

    (tmp_path / "notes.txt").write_text("σημειώσεις\n", encoding="utf-8")
    retained = []
    sink_calls = []

    def broken_sink(envelope):
        sink_calls.append(envelope["payload"]["phase"])
        raise BrokenPipeError("the host went away")

    surface = ProtocolEventSurface(
        context=EventContext(session_id="test"),
        emit=retained.append,
        emit_provider_request_phase=broken_sink,
    ).with_job("job-real")
    session = create_session(
        cfg=AppConfig(model="test-model"),
        root=tmp_path,
        mode="review",
        yes=True,
        max_steps=6,
        no_log=False,
        api_key_override="synthetic",
        surface=surface,
        session_log_dir_override=tmp_path / "sessions",
        verification_enabled=False,
    )
    client = _ToolThenAnswer()
    session.client = client
    caplog.set_level(logging.WARNING, logger=LOGGER)
    try:
        assert session.run_turn("Τι υπάρχει σε αυτόν τον φάκελο;") == 0
        first_turn_requests = client.calls
        first_turn_warnings = len(_logged(caplog, logging.WARNING))
        assert session.run_turn("Και τώρα;") == 0
    finally:
        session.close()

    # Each turn made more than one request, every phase reached the broken host,
    # and the turns still delivered their answers.
    assert first_turn_requests >= 2 and client.calls >= 2 * first_turn_requests
    assert sink_calls.count("started") == client.calls
    answers = [m.get("content") for m in session.messages if m.get("role") == "assistant"]
    assert answers.count("Ο φάκελος περιέχει ένα αρχείο.") == 2
    # One warning a turn, each with the host's error attached.
    assert first_turn_warnings == 1
    warnings = _logged(caplog, logging.WARNING)
    assert len(warnings) == 2
    assert all(w.exc_info[0] is BrokenPipeError for w in warnings)
