"""A chat is shortened by the size its provider counts, not by our own higher count of it."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from test_compaction_single_path import (
    _compact,
    _events,
    _size,
    _small_window_session,
)

from alysis_code.agent import between_turns
from alysis_code.agent_loop import AgentSession, create_session
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.output_limit import bind_request_context
from alysis_code.llm.types import InputTokenCount, LLMResponse, LLMUsage, UsageConfidence
from alysis_code.session_reopen import reopen_session
from alysis_code.token_budget import estimate_tokens

# Of the 40,000 tokens of the window: shortening starts at 36,000 and goes to 28,000.
TRIGGER, TARGET = 36_000, 28_000
TEXTS = [
    '{"ref":"e41","role":"κουμπί","name":"Αποστολή","box":[12,40,96,24]},',
    "Η συνάντηση της Παρασκευής μεταφέρθηκε, είπε η Μαρία. ",
    "会议改到星期五，玛丽亚说还需要新的数字。",
]


def _session(tmp_path: Path, **compaction: Any) -> AgentSession:
    return _small_window_session(
        tmp_path, profile="chat", cache_aware_compaction=False, max_chunk_messages=20, **compaction
    )


def _fill(session: AgentSession, text: str, tokens: int) -> None:
    """Exchanges until our own count of the request has this size."""
    n = len(session.messages)
    while _size(session) < tokens:
        session.messages += [
            {"role": "user", "content": f"{n}: {text * 4}"},
            {"role": "assistant", "content": f"{n}. {text * 12}"},
        ]
        n += 2


def _counted(session: AgentSession, tokens: int, *, answer: int = 0) -> None:
    """The provider answers the chat as it stands and says how large it was."""
    response = LLMResponse(
        content="",
        tool_calls=[],
        raw={},
        usage=LLMUsage(tokens, answer, tokens + answer, input_tokens_scope="request"),
    )
    record = session._record_llm_usage(
        client=session.client,
        response=response,
        messages=session.messages,
        tool_list=session.tool_list,
        operation="main_llm",
    )
    assert record is not None
    session.refresh_compactor_calibration_filters()


def _picture(session: AgentSession) -> None:
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    session.messages.append({"role": "user", "content": [image]})


@pytest.mark.parametrize("text", TEXTS)
def test_a_chat_isnt_shortened_while_the_provider_counts_it_below_the_start(tmp_path, text):
    session = _session(tmp_path)
    try:
        _fill(session, text, 50_000)
        _counted(session, 25_000)
        session.messages.append({"role": "user", "content": "Και τώρα;"})
        _messages, changed = _compact(session, "auto")
        [check] = _events(session, "compaction_check")
    finally:
        session.close()
    assert not changed
    assert check["used_tokens"] > TRIGGER > check["comparison_tokens"] >= 25_000


@pytest.mark.parametrize("text", TEXTS)
def test_a_chat_the_provider_counts_above_the_start_is_shortened_no_further_than_needed(
    tmp_path, text
):
    session = _session(tmp_path)
    try:
        _fill(session, text, 74_000)
        _counted(session, 37_000)
        before = _size(session)
        session.messages, changed = _compact(session, "auto")
        after = _size(session)
        summaries = _events(session, "conversation_summary_updated")
    finally:
        session.close()
    assert changed and len(summaries) == 1
    # In the provider's tokens: down to the target, plus the summary itself.
    assert TARGET * 0.9 < after * 37_000 / before < (TRIGGER + TARGET) / 2


@pytest.mark.parametrize("since", ["nothing", "a picture", "a tool"])
def test_pictures_the_provider_counted_dont_start_it_early(tmp_path, since):
    # Our count knows no size for a picture, so one the provider hasn't counted starts it sooner.
    session = _session(tmp_path)
    try:
        _picture(session)
        _fill(session, TEXTS[0], 40_000)
        _counted(session, 31_000)
        if since == "a picture":
            _picture(session)
        tools = list(session.tool_list)
        if since == "a tool":
            found = {"name": "found", "description": "Βρέθηκε.", "parameters": {"type": "object"}}
            session.tool_list = [*tools, {"type": "function", "function": found}]
        _messages, changed = _compact(session, "auto")
    finally:
        session.close()
    assert changed is (since == "a picture")


def test_the_count_of_another_model_says_nothing(tmp_path):
    session = _session(tmp_path)
    try:
        _fill(session, TEXTS[1], 50_000)
        _counted(session, 25_000)
        measured = session.request_context_measurement
        compactor = session.conversation_compactor
        size = {
            "messages": session.messages,
            "tool_list": session.tool_list,
            "local_tokens": 50_000,
            "calibrated_tokens": 50_000,
        }
        model = session.client.model
        assert compactor._request_size(main_model=model, **size).tokens < 26_000
        assert compactor._request_size(main_model="another", **size).tokens == 50_000
        object.__setattr__(measured, "source", "local_estimate")
        assert compactor._request_size(main_model=model, **size).tokens == 50_000
    finally:
        session.close()


def test_a_provider_that_counts_more_than_we_do_is_believed_too(tmp_path):
    session = _session(tmp_path)
    try:
        _fill(session, TEXTS[2], 30_000)
        _counted(session, 37_000)
        _messages, changed = _compact(session, "auto")
    finally:
        session.close()
    assert changed


@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("reported", [1, 900, 4_000])
def test_a_provider_that_reports_only_what_it_read_anew_doesnt_let_the_chat_outgrow_the_window(
    tmp_path, text, reported
):
    session = _session(tmp_path)
    try:
        _fill(session, text, 37_000)
        _counted(session, reported)
        session.messages.append({"role": "user", "content": "Και τώρα;"})
        messages, changed = _compact(session, "auto")
        session.messages = messages
        after = _size(session)
        [check, *_] = _events(session, "compaction_check")
    finally:
        session.close()
    assert check["comparison_tokens"] >= check["used_tokens"] > TRIGGER
    assert changed and after < (TRIGGER + TARGET) / 2


@pytest.mark.parametrize("counted", [25_000, 900, None])
def test_a_chat_opened_again_keeps_the_providers_count(tmp_path, counted):
    session = _session(tmp_path)
    for n, text in enumerate(TEXTS * 8):
        for role, event in (("user", "user_message"), ("assistant", "assistant_message")):
            session.messages.append({"role": role, "content": f"{n} {text * 25}"})
            session.store.append(event, {"content": f"{n} {text * 25}"})
    if counted:
        _counted(session, counted)
    session.close()

    again = create_session(
        cfg=session.cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=2,
        no_log=False,
        api_key_override="x",
        session_log_dir_override=tmp_path / "logs",
        session_id_override=session.store.session_id,
    )
    try:
        again.conversation_compactor.compactor_client = (
            session.conversation_compactor.compactor_client
        )
        reopen_session(again, transcript=False)
        assert _size(again) > TRIGGER
        again.refresh_compactor_calibration_filters()
        again.messages.append({"role": "user", "content": "Et maintenant ?"})
        _messages, changed = _compact(again, "auto")
    finally:
        again.close()
    # A count far too small to be the chat's is no count.
    assert changed is (counted != 25_000)


def _connected(session: AgentSession, *, refuses_the_first: bool = False) -> list[int]:
    """Put the chat on a real client; the reply limits its provider got, a refused one below 0.

    ``refuses_the_first``: the provider has no room for a request as large as the first."""
    limits: list[int] = []
    room = 40_000

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal room
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(404, json={})
        body = json.loads(request.content)
        # Half of what we count, as for the texts here.
        size = len(json.dumps(body["input"], ensure_ascii=False)) // 5
        limits.append(body["max_output_tokens"])
        if refuses_the_first and len(limits) == 1:
            room = size - 1
        if size > room:
            limits[-1] *= -1
            error = {"code": "context_length_exceeded", "message": "too long"}
            return httpx.Response(400, json={"error": error})
        text = {"type": "output_text", "text": "Σημειώθηκε.", "annotations": []}
        item = {"type": "message", "id": "m", "role": "assistant", "content": [text]}
        usage = {"input_tokens": size, "output_tokens": 9, "total_tokens": size + 9}
        reply = {"id": f"r{len(limits)}", "model": "gpt-5-nano", "status": "completed"}
        return httpx.Response(200, json={**reply, "output": [item], "usage": usage})

    session.stream = False
    session.client = OpenAIResponsesClient(
        base_url="https://provider.invalid/v1",
        api_key="k",
        model=session.client.model,
        provider_key=getattr(session.client, "provider_key", None),
        transport=httpx.MockTransport(provider),
    )
    bind_request_context(session.client, session.model_registry.get(session.client.model))
    session.client.set_declared_output_limit(9_000)
    return limits


@pytest.mark.parametrize("ours", [36_000, 50_000])
def test_a_reply_isnt_cut_short_by_our_own_higher_count_of_the_chat(tmp_path, ours):
    session = _session(tmp_path)
    try:
        limits = _connected(session)
        _fill(session, TEXTS[1], ours)
        _counted(session, ours // 2)
        assert session.run_turn("Και τώρα;") == 0
        forced = _events(session, "compaction_forced")
        # A summary, or anything else that asks the same client, has only its own size.
        with pytest.raises(Exception, match="no room"):
            session.client.chat(messages=[{"role": "user", "content": TEXTS[1] * 4_000}])
    finally:
        session.close()
    assert limits == [9_000]
    assert not forced


def test_a_turn_out_of_steps_still_gets_the_models_account_of_a_long_chat(tmp_path):
    session = _session(tmp_path)
    try:
        limits = _connected(session)
        _fill(session, TEXTS[1], 50_000)
        _counted(session, 25_000)
        account = session._emit_forced_final_summary_before_termination(
            reason="max_steps", termination_cause="no steps left", max_steps=1
        )
    finally:
        session.close()
    assert limits == [9_000]
    assert account == "Σημειώθηκε."


def test_a_chat_that_was_never_counted_goes_by_our_own_count(tmp_path):
    session = _session(tmp_path)
    try:
        limits = _connected(session)
        _fill(session, TEXTS[1], 30_000)
        assert session.run_turn("Και τώρα;") == 0
    finally:
        session.close()
    assert len(limits) == 1 and 0 < limits[0] < 8_000


def test_an_exact_count_before_the_request_is_what_the_reply_is_fitted_to(tmp_path):
    session = _session(tmp_path)
    try:
        limits = _connected(session)
        session.conversation_compactor._input_token_counter = lambda _messages, _tools: (
            InputTokenCount(25_000, confidence=UsageConfidence.AUTHORITATIVE)
        )
        _fill(session, TEXTS[1], 50_000)
        assert session.run_turn("Και τώρα;") == 0
        forced = _events(session, "compaction_forced")
    finally:
        session.close()
    assert limits == [9_000]
    assert not forced


def test_a_refusal_by_the_provider_is_still_answered_with_a_shorter_chat(tmp_path):
    session = _session(tmp_path)
    try:
        limits = _connected(session, refuses_the_first=True)
        _fill(session, TEXTS[1], 50_000)
        _counted(session, 25_000)
        assert session.run_turn("Και τώρα;") == 0
        forced = _events(session, "compaction_forced")
        recovered = _events(session, "context_overflow_recovered")
    finally:
        session.close()
    assert limits == [-9_000, 9_000]
    assert len(forced) == len(recovered) == 1


@pytest.mark.parametrize("text", TEXTS)
def test_a_chat_shortened_between_turns_isnt_shortened_again_by_the_next_message(
    tmp_path, monkeypatch, text
):
    monkeypatch.setattr(between_turns, "QUIET_SECONDS", 0)
    session = _session(tmp_path)
    try:
        limits = _connected(session)
        _fill(session, text, 68_000)
        _counted(session, 34_000)
        shorten = between_turns.ShortenBetweenTurns()
        shorten.start(session)
        shorten._run.join(20)
        assert len(_events(session, "conversation_summary_updated")) == 1
        assert _size(session) > TRIGGER
        assert session.run_turn("Και τώρα;") == 0
        assert len(_events(session, "conversation_summary_updated")) == 1
        assert limits == [9_000]
        # A cleared chat is another one: nothing is known of its text.
        session.invalidate_request_context(reason="conversation_cleared")
        session.conversation_compactor.reset_for_model_history_boundary()
        session.refresh_compactor_calibration_filters()
        assert session.measured_request_tokens(session.messages, None) is None
    finally:
        session.close()


@pytest.mark.parametrize("since", ["a tool's result", "a message", "an answer broken off"])
@pytest.mark.parametrize("text", TEXTS)
def test_what_came_after_the_last_count_is_no_part_of_it(tmp_path, text, since):
    session = _session(tmp_path)
    for n in range(6):
        for role, event in (("user", "user_message"), ("assistant", "assistant_message")):
            session.messages.append({"role": role, "content": f"{n} {text}"})
            session.store.append(event, {"content": f"{n} {text}"})
    asked = {"role": "user", "content": "Lis le fichier."}
    session.messages.append(asked)
    session.store.append("user_message", {"content": asked["content"]})
    _counted(session, 9_000, answer=5)
    call = {"id": "c1", "type": "function", "function": {"name": "fs_read", "arguments": "{}"}}
    answer = {"role": "assistant", "content": "", "tool_calls": [call]}
    long = text * 900
    if since == "a tool's result":
        session.store.append("assistant_message", {"content": "", "message": answer})
        session.store.append("tool_result", {"tool_call_id": "c1", "content": long})
    else:
        session.store.append("assistant_message", {"content": "Έτοιμο."})
        session.store.append("user_message", {"content": long})
        if since == "an answer broken off":
            session.store.append("assistant_message", {"content": "Je commence"})
    session.close()

    again = _reopened(session, tmp_path)
    try:
        size = _known_size(again)
    finally:
        again.close()
    assert size > 9_000 + estimate_tokens(long)


OWL = SimpleNamespace(owl_id="o1", host_worker_reports=False)


def _owl_turn(session: AgentSession, turn: str, request: str) -> None:
    source = {"turn": turn, "id": turn, "history": []}
    session.store.append("owl_turn_started", {"turn": turn})
    session.store.append("user_message", {"content": request, "_owl_source": source})


@pytest.mark.parametrize("text", TEXTS)
def test_a_workers_report_that_came_after_the_last_count_is_no_part_of_it(tmp_path, text):
    session = _session(tmp_path)
    _owl_turn(session, "t1", "Lis tout.")
    _counted(session, 9_000, answer=5)
    session.store.append("assistant_message", {"content": "Έτοιμο."})
    report = {"kind": "worker.done", "message_id": "w1", "text": text * 900}
    worker = {"id": "w1", "conversation_id": session.store.session_id, "owl_id": "o1"}
    session.store.append("owl_worker_event", {**report, "worker": {**worker, "state": "done"}})
    session.close()
    again = _reopened(session, tmp_path, OWL)
    try:
        added = str(again.messages[-1]["content"])
        size = _known_size(again)
    finally:
        again.close()
    assert text * 90 in added
    assert size > 9_000 + estimate_tokens(added)


def test_a_receipt_of_what_an_answer_remembered_is_no_message_added_since(tmp_path):
    session = _session(tmp_path)
    session.store.append("user_message", {"content": TEXTS[1] * 900})
    _counted(session, 20_000, answer=5)
    session.store.append("memory_delivery", {"id": "r1", "turn_id": "t1", "sources": []})
    session.store.append("assistant_message", {"content": "Έτοιμο."})
    session.close()
    again = _reopened(session, tmp_path)
    try:
        size = _known_size(again)
    finally:
        again.close()
    assert 20_005 <= size < 20_100


@pytest.mark.parametrize("ended", ["stopped", "looped", "answered_alone"])
def test_a_count_of_steps_that_left_the_chat_leaves_with_them(tmp_path, ended):
    session = _session(tmp_path)
    _owl_turn(session, "t1", "Γεια")
    _counted(session, 9_000, answer=5)
    session.store.append("assistant_message", {"content": "Γεια σου."})
    _owl_turn(session, "t2", "Lis tout.")
    call = {"id": "c1", "type": "function", "function": {"name": "fs_read", "arguments": "{}"}}
    step = {"role": "assistant", "content": "", "tool_calls": [call]}
    session.store.append("assistant_message", {"content": "", "message": step})
    session.store.append("tool_result", {"tool_call_id": "c1", "content": TEXTS[0] * 900})
    _counted(session, 35_500, answer=5)
    session.store.append("assistant_message", {"content": "Je ne sais pas."})
    how = {"text": "", "reference": "Lis tout.", "source_id": "t2"} if ended == "stopped" else {}
    session.store.append(f"owl_turn_{ended}", {"turn": "t2", **how})
    session.close()
    again = _reopened(session, tmp_path, OWL)
    try:
        assert not any(message["role"] == "tool" for message in again.messages)
        size = _known_size(again)
    finally:
        again.close()
    assert 9_005 < size < 10_000


@pytest.mark.parametrize("text", TEXTS)
def test_a_chat_opened_twice_without_an_answer_keeps_the_providers_count(tmp_path, text):
    session = _session(tmp_path)
    session.store.append("user_message", {"content": "Γεια"})
    _counted(session, 9_000, answer=5)
    session.store.append("assistant_message", {"content": "Γεια σου."})
    session.store.append("user_message", {"content": text * 900})
    session.close()
    said = ["Γεια", "Γεια σου.", text * 900]
    sizes = []
    for _time in range(3):
        again = _reopened(session, tmp_path)
        try:
            sizes.append(_known_size(again))
            # What the host's session.resume writes down each time.
            kept = [message for message in again.messages if message["content"] in said]
            again.store.append(
                "conversation_summary_updated", {"active_conversation_messages": kept}
            )
        finally:
            again.close()
    assert [message["content"] for message in kept] == said
    assert sizes == [sizes[0]] * 3 and sizes[0] > 9_000 + estimate_tokens(text * 900)


def test_a_count_from_before_the_chat_was_shortened_says_nothing(tmp_path):
    session = _session(tmp_path)
    session.store.append("user_message", {"content": f"Γεια. {TEXTS[0]}"})
    _counted(session, 9_000)
    kept = [{"role": "user", "content": "Γεια"}]
    session.store.append("conversation_summary_updated", {"active_conversation_messages": kept})
    session.close()
    again = _reopened(session, tmp_path)
    try:
        assert again.request_context_measurement is None
    finally:
        again.close()


def _known_size(session: AgentSession) -> int:
    """The size of the chat by the provider's count of it and what was added since."""
    measured = session.request_context_measurement
    assert measured is not None
    size, _whole = measured.size_now(
        messages=session.messages, tool_list=session.tool_list, local_used=_size(session)
    )
    return size


def _reopened(session: AgentSession, tmp_path: Path, profile: Any = None) -> AgentSession:
    again = create_session(
        cfg=session.cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=2,
        no_log=False,
        api_key_override="x",
        session_log_dir_override=tmp_path / "logs",
        session_id_override=session.store.session_id,
    )
    if profile is not None:
        again.owl_profile = profile
    reopen_session(again, transcript=False)
    return again
