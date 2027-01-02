"""Exercise owned history through the ACP bridge and a real, offline Chat transport."""

import json
import threading
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from alysis_code.agent.tool_definition import ToolDef
from alysis_code.compaction.conversation_compactor import MEMORY_MARKER, PINS_MARKER
from alysis_code.ide import stdio_bridge
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.request_estimation import estimate_request_tokens
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_owl_reload import load, setup
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace
from tests.test_acp_turn_readiness import _cancel
from tests.test_conversation_compaction import _FakeCompactorClient, _summary
from tests.test_hidden_words import HIDE, _hide_tool, _holds
from tests.test_ide_stdio_bridge import _wait_for_job_workers
from tests.test_owl_request_context import owned

ORIGINAL = "Επιλογή 2 Marigold fee 91 EUR."
CORRECTION = "Correction sur le deuxième devis Marigold, frais 37 EUR."
REVISED = "Marigold, second bid, 37 EUR."
QUESTION = "选择第二个方案。Ποια είναι η σωστή τιμή; 完整回答。"


@pytest.fixture
def wire(workspace, monkeypatch):
    config = stdio_bridge.load_config

    def windows():
        cfg = config()
        cfg.extra_fields["model_metadata_overrides"] = {
            "models": {
                model: {"context_window_tokens": size, "max_output_tokens": 1024}
                for model, size in (("test-model", 52000), ("narrow", 25000))
            }
        }
        return cfg

    monkeypatch.setattr(stdio_bridge, "load_config", windows)
    requests = []
    entered, finish = threading.Event(), threading.Event()
    finish.set()

    def respond(request):
        requests.append(json.loads(request.content))
        if not finish.is_set():
            entered.set()
            assert finish.wait(15)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "Σημειώθηκε."},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    def start():
        model = OpenAICompatClient(
            base_url="https://offline.invalid/v1",
            api_key="fixture",
            model="test-model",
            transport=httpx.MockTransport(respond),
        )
        return closing(_Engine(workspace, monkeypatch, model))

    return start, requests, entered, finish


def session(host, sid):
    return host.agent._bridge._sessions[sid].agent_session


def prompt(sid, n, text):
    request = _owl_prompt(sid, f"reply-{n}", text)
    request["_meta"]["alysis"]["owlSource"] = {"id": f"source-{n}"}
    return request


def ask(host, sid, n, text):
    assert host.call("session/prompt", prompt(sid, n, text))["stopReason"] == "end_turn"
    _wait_for_job_workers(host.agent._bridge, timeout=5)


def summaries(*decisions):
    return _FakeCompactorClient(
        [
            dict(_summary(decisions=[decision]), open_threads=["Confirm shipping"])
            for decision in decisions
        ]
    )


def notes(n):
    return f"Unit {n}. " + " price data for scenario" * 280


def test_two_folds_live_reload_restart_and_smaller_window(wire):
    start, requests, entered, finish = wire
    with start() as host:
        sid = host.call("session/new", setup(host))["sessionId"]
        comp = session(host, sid).conversation_compactor
        model = comp.compactor_client = summaries("Marigold, second bid, 91 EUR.", REVISED)
        ask(host, sid, 0, ORIGINAL)
        for i in range(1, 40):
            ask(host, sid, i, CORRECTION if i == 10 else notes(i))
            if comp.compactions_applied >= 2:
                break
        assert comp.compactions_applied == 2
        assert ORIGINAL in str(model.captured_payloads[0]) and CORRECTION not in str(
            model.captured_payloads[0]
        )
        assert any(CORRECTION in str(p) and "91 EUR" in str(p) for p in model.captured_payloads[1:])
        retention = comp.owl_retention
        assert retention and retention["through"] == f"source-{i}"
        finish.clear()
        pending = host.request("session/prompt", prompt(sid, "review", "Continue."))
        try:
            assert entered.wait(10)
            live = load(host, sid, setup(host))
            assert session(host, sid).conversation_compactor is comp
        finally:
            finish.set()
        assert host.answer(pending)["result"]["stopReason"] == "end_turn"
        _wait_for_job_workers(host.agent._bridge, timeout=5)

    with start() as host:
        assert load(host, sid, setup(host))["_meta"]["alysis"]["owlRetention"] == retention
        comp = session(host, sid).conversation_compactor
        comp.compactor_client = summaries(REVISED)
        ask(host, sid, "resume", "Which bids remain?")
        resumed = str(requests[-1])
        assert "91 EUR" not in resumed and resumed.count(CORRECTION) == 1
        for source in retention["ids"]:
            n = int(source.split("-")[-1])
            assert resumed.count(CORRECTION if n == 10 else f"Unit {n}. ") == 1
        host.call("session/set_model", {"sessionId": sid, "modelId": "narrow"})
        ask(host, sid, "question", QUESTION)
        final = requests[-1]
        assert final["model"] == "narrow" and comp.compactions_applied > 0
        text = str(final)
        assert text.count(MEMORY_MARKER) == 1 and "91 EUR" not in text
        for item in (REVISED, QUESTION, "Confirm shipping"):
            assert text.count(item) == 1
        assert not any(key in text for key in ("source-10", "reply-10", "_owl_source"))
    assert live["_meta"]["alysis"].get("owlRetention") == retention


def test_opening_a_saved_chat_says_where_the_time_went(wire):
    start, *_ = wire
    with start() as host:
        sid = host.call("session/new", setup(host))["sessionId"]
        ask(host, sid, 1, "Hello")
    with start() as host:
        opened = load(host, sid, setup(host))["_meta"]["alysis"]["openedMs"]
    assert set(opened) == {"sources", "apps", "engine", "servers", "conversation"}
    assert all(type(ms) is int and 0 <= ms < 60_000 for ms in opened.values())
    assert opened["servers"] <= opened["engine"]


def test_interrupted_first_fold_never_replays_uncommitted_artifacts(wire, monkeypatch):
    start, requests, _, _ = wire
    with start() as host:
        sid = host.call("session/new", setup(host))["sessionId"]
        engine = session(host, sid)
        comp = engine.conversation_compactor
        comp.compactor_client = summaries("Uncommitted fee 306 EUR.")
        for n in range(10):
            ask(host, sid, n, ORIGINAL if not n else notes(n))
        append = engine.store.append

        def interrupt(name, *args, **kwargs):
            if name == "conversation_summary_updated":
                raise InterruptedError
            return append(name, *args, **kwargs)

        monkeypatch.setattr(engine.store, "append", interrupt)
        with pytest.raises(InterruptedError):
            comp.compact_now(
                messages=engine.messages, tool_list=engine.tool_list, main_model="test-model"
            )
        assert comp.summary_path.exists() and comp.pins_path.exists()
    with start() as host:
        assert "owlRetention" not in load(host, sid, setup(host))["_meta"]["alysis"]
        ask(host, sid, "next", QUESTION)
        text = str(requests[-1])
        assert "306 EUR" not in text and PINS_MARKER not in text
        assert text.count("Unit 1. ") == text.count(QUESTION) == 1


@pytest.mark.parametrize("filler", ["", " Παρατήρηση για τον πίνακα." * 450], ids=["short", "long"])
def test_stopped_request_is_reference_only_live_and_reopened(wire, filler):
    start, requests, entered, finish = wire
    with start() as host:
        sid = host.call("session/new", setup(host))["sessionId"]
        ask(host, sid, "first", "First edition Coral-718")
        query = prompt(sid, "second", "Send the table" + filler + " as Lichen-284")
        query["prompt"].append(
            {
                "type": "text",
                "text": "Private transient note",
                "annotations": {"audience": ["assistant"]},
            }
        )
        finish.clear()
        pending = host.request("session/prompt", query)
        try:
            assert entered.wait(10)
            job = host.agent._bridge._sessions[sid].active_job
            _cancel(host, sid)
            assert job.cancellation_event.wait(10)
        finally:
            finish.set()
        assert host.answer(pending)["result"]["stopReason"] == "cancelled"
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        ask(host, sid, "next", "What were both codes in order?")
        live = requests[-1]["messages"]
    with start() as host:
        load(host, sid, setup(host))
        ask(host, sid, "again", "Repeat the codes only.")
        reopened = requests[-1]["messages"]
    assert len(requests) == 4
    for messages in (live, reopened):
        body = str(messages)
        assert body.count("Coral-718") == body.count("Lichen-284") == 1
        assert body.index("Coral-718") < body.index("Lichen-284")
        assert "Private transient note" not in body
        reference = next(m["content"] for m in messages if "Lichen-284" in str(m))
        assert "owl-source" in reference and "stopped" in reference.lower()
        assert "Send the table" + filler + " as Lichen-284" in reference


def test_stop_after_a_fold_restores_pre_turn_history_and_retention(wire):
    start, requests, entered, finish = wire
    with start() as host:
        sid = host.call("session/new", setup(host))["sessionId"]
        engine = session(host, sid)
        comp = engine.conversation_compactor
        comp.compactor_client = summaries(REVISED)
        for n in range(10):
            ask(host, sid, n, ORIGINAL if n == 0 else CORRECTION if n == 6 else notes(n))
        assert not comp.owl_retention
        finish.clear()
        pending = host.request(
            "session/prompt",
            # Leave room for platform differences in the tools offered to the model.
            # Cross the automatic fold threshold even with the smaller Linux catalog.
            prompt(sid, "stopped", "Cancelled turn. " + " price data for scenario" * 2100),
        )
        try:
            assert entered.wait(10)
            assert comp.owl_retention and comp.owl_retention["through"] == "source-stopped"
            job = host.agent._bridge._sessions[sid].active_job
            _cancel(host, sid)
            assert job.cancellation_event.wait(10)
        finally:
            finish.set()
        assert host.answer(pending)["result"]["stopReason"] == "cancelled"
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        assert not comp.owl_retention and not comp.state.summary and not comp.state.pins
        assert str(engine.messages).count(CORRECTION) == 1
        assert "owl-source" in engine.messages[-1]["content"]
        assert engine.messages[-1]["content"].count("Cancelled turn.") == 1
        assert not any(
            u.get("_meta", {}).get("alysis", {}).get("compacted") for u in host.updates(sid)
        )
    with start() as host:
        assert "owlRetention" not in load(host, sid, setup(host))["_meta"]["alysis"]
        engine = session(host, sid)
        assert str(engine.messages).count("Cancelled turn.") == 1
        assert MEMORY_MARKER not in str(engine.messages)
        engine.conversation_compactor.compactor_client = summaries(REVISED)
        ask(host, sid, "after", "Continue.")
        assert str(requests[-1]).count("Cancelled turn.") == 1


@pytest.mark.parametrize("role, workers", [(False, False), (True, True)])
def test_investigations_require_a_lead_without_workers(wire, role, workers):
    start, requests, _, _ = wire
    with start() as host:
        params = owned(host)
        params["_meta"]["alysis"]["owlProfile"]["chiefOfStaff"] = role
        sid = host.call("session/new", params)["sessionId"]
        query = prompt(sid, "review", "A helper timed out.")
        query["_meta"]["alysis"].update(owlInvestigation=True, owlWorkers=workers)
        assert "error" in host.answer(host.request("session/prompt", query))
        assert not requests


def test_lead_owl_investigation_uses_one_tool_free_request_and_no_other_history(wire):
    start, requests, _, _ = wire
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        ask(host, sid, "first", "Unrelated private draft 284")
        query = prompt(sid, "review", "A helper timed out while opening a page.")
        query["_meta"]["alysis"].update(owlInvestigation=True, owlWorkers=False)
        query["prompt"].append(
            {"type": "text", "text": "Other chat 718", "annotations": {"audience": ["assistant"]}}
        )
        result = host.call("session/prompt", query)
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        assert result["stopReason"] == "end_turn"
        assert len(requests) == 2
        review = requests[-1]
        assert not review.get("tools")
        assert "timed out while opening a page" in str(review)
        assert "private draft 284" not in str(review) and "Other chat 718" not in str(review)
        assert any(
            "investigate" in row["content"].lower()
            for row in review["messages"]
            if row["role"] == "system"
        )
        events = [
            item["event"]
            for item in host.updates(sid)
            if item.get("sessionUpdate") == "alysis_owl_turn_event"
            and item["event"]["turnId"] == "reply-review"
        ]
        # The host binds the review only on this event, however soon the model answers.
        assert (events[0]["type"], events[0].get("state")) == ("owl.state", "thinking")
        assert [
            event["type"]
            for event in events
            if event["type"].startswith("turn.") and event["type"] != "turn.ack"
        ] == ["turn.done"]
        assert events[-1]["summary"] == "Σημειώθηκε."
        ask(host, sid, "last", "owlInvestigation=True is ordinary text")
        assert requests[-1].get("tools")


def test_owl_checks_tools_and_one_turn_notes_before_sending_to_smaller_model(wire):
    start, requests, _, _ = wire
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        ask(host, sid, "first", REVISED)
        comp = session(host, sid).conversation_compactor
        comp.compactor_client = summaries(REVISED)
        host.call("session/set_model", {"sessionId": sid, "modelId": "narrow"})
        question = "Beginning. " + " data" * 5500 + " Final instruction."
        note = "Private reference. " + " note" * 6000
        query = prompt(sid, "oversized", question)
        query["prompt"].append(
            {"type": "text", "text": note, "annotations": {"audience": ["assistant"]}}
        )
        host.answer(host.request("session/prompt", query))
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        assert len(requests) == 1
        terminal = _owl_events(host, sid)[-1]
        assert terminal["type"] == "turn.failed"
        assert terminal["copy"]["title"]["key"] == "title.tooLarge"
        assert not terminal["retryable"] and terminal["next"]["action"] == "editMessage"
        assert not comp.owl_retention
        host.call("session/set_model", {"sessionId": sid, "modelId": "test-model"})
        ask(host, sid, "after", "Continue.")
        assert REVISED in str(requests[-1]) and note not in str(requests[-1])
        assert str(requests[-1]).count(question) == 1


def test_owl_does_not_replace_an_indivisible_exchange_with_a_clipped_summary(wire):
    start, requests, _, _ = wire
    prior = "Opening " + " word" * 12500 + CORRECTION + " word" * 12500 + " Closing."
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        engine = session(host, sid)
        comp = engine.conversation_compactor
        model = comp.compactor_client = summaries("Only the old bid was visible.")
        ask(host, sid, "one", prior)
        for i in range(2):
            ask(host, sid, i, "Discuss delivery " + str(i) + " item" * 1400)
        assert not comp.owl_retention
        host.call("session/set_model", {"sessionId": sid, "modelId": "narrow"})
        host.answer(host.request("session/prompt", prompt(sid, "fold", QUESTION)))
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        assert not model.calls and not comp.owl_retention
        assert prior in str(engine.messages)
        assert not any(r["model"] == "narrow" for r in requests)
    with start() as host:
        load(host, sid, owned(host))
        ask(host, sid, "resume", "Continue with that correction.")
        assert str(requests[-1]).count(prior) == 1
        assert MEMORY_MARKER not in str(requests[-1])


def test_owl_window_fold_preserves_whole_exchanges_and_open_tasks(wire):
    start, requests, _, _ = wire
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        engine = session(host, sid)
        comp = engine.conversation_compactor
        pending = "Approval of the item remains open."
        model = comp.compactor_client = _FakeCompactorClient(
            [dict(_summary(decisions=[REVISED]), open_threads=["Confirm shipping", pending])]
        )
        ask(host, sid, "first", ORIGINAL)
        engine.messages.extend(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-42",
                            "type": "function",
                            "function": {"name": "review_item", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call-42",
                    "content": "Review requested, approval still pending.",
                },
            ]
        )
        # The older group is larger than one summarizer request after the switch;
        # each exchange still fits intact. Put the correction in the middle.
        for i in range(14):
            padding = " item" * (1380 if i < 7 else 160)
            ask(
                host,
                sid,
                i,
                "start "
                + padding
                + f" middle-{i}! "
                + (CORRECTION if i == 1 else "")
                + padding
                + " end",
            )
        assert not comp.owl_retention
        host.call("session/set_model", {"sessionId": sid, "modelId": "narrow"})
        ask(host, sid, "fold", QUESTION)
        payloads = model.captured_payloads
        assert len(payloads) >= 2
        assert not any("TRUNCATED FOR TOKEN BUDGET" in str(p) for p in payloads)
        assert any(CORRECTION in str(p) for p in payloads)
        # No tool result may become an orphan or confer authority on the next turn.
        paired = [
            [
                message
                for message in p["new_messages"]
                if message.get("tool_calls") or message.get("tool_call_id")
            ]
            for p in payloads
        ]
        (pair,) = [items for items in paired if items]
        call, result = pair
        assert call["tool_calls"][0]["id"] == result["tool_call_id"] == "call-42"
        assert result["content"] == "Review requested, approval still pending."
        assert not host.agent._permissions
        final = requests[-1]
        assert final["model"] == "narrow"
        assert estimate_request_tokens(
            final["messages"], final["tools"]
        ) <= comp._advertised_input_budget("narrow")
        active = [
            msg for msg in final["messages"] if not msg.get("content", "").startswith(PINS_MARKER)
        ]
        for i in range(14):
            assert sum(str(p).count(f"middle-{i}!") for p in [*payloads, active]) == 1
        for expected in (MEMORY_MARKER, REVISED, "Confirm shipping", pending, QUESTION):
            assert str(final).count(expected) == 1


@pytest.mark.parametrize("restart", [False, True])
def test_interrupted_second_fold_keeps_committed_decision_with_unknown_window(
    wire, monkeypatch, restart
):
    start, requests, _, _ = wire

    def compact(engine):
        comp = engine.conversation_compactor
        engine.messages, changed = comp.compact_now(
            messages=engine.messages, tool_list=engine.tool_list, main_model=engine.client.model
        )
        assert changed

    def recover(host, sid, retention):
        engine = session(host, sid)
        comp = engine.conversation_compactor
        assert comp.owl_retention == retention
        host.call("session/set_model", {"sessionId": sid, "modelId": "no-catalog-window"})
        assert (
            comp._model_registry.get("no-catalog-window").field_sources["context_window_tokens"]
            == "fallback"
        )
        model = comp.compactor_client = summaries(REVISED)
        ask(host, sid, "recover", QUESTION)
        final = requests[-1]
        assert final["model"] == "no-catalog-window"
        for text in (MEMORY_MARKER, REVISED, "Confirm shipping", QUESTION):
            assert str(final).count(text) == 1
        assert "uncommitted" not in str(final)
        compact(engine)
        assert model.captured_payloads[0]["existing_summary"]["decisions"] == [REVISED]
        assert comp.owl_retention["revision"] > retention["revision"] + 1

    with start() as host:
        sid = host.call("session/new", setup(host))["sessionId"]
        engine = session(host, sid)
        comp = engine.conversation_compactor
        comp.compactor_client = summaries(REVISED)
        for i in range(10):
            ask(host, sid, i, ORIGINAL if i == 0 else CORRECTION if i == 1 else notes(i))
        compact(engine)
        retention = comp.owl_retention
        for i in range(10, 15):
            ask(host, sid, i, notes(i))
        comp.compactor_client = summaries("uncommitted")
        append = engine.store.append

        def fail(name, *args, **kwargs):
            if name == "conversation_summary_updated":
                raise InterruptedError
            return append(name, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(engine.store, "append", fail)
            with pytest.raises(InterruptedError):
                compact(engine)
        if not restart:
            recover(host, sid, retention)
            return
    with start() as host:
        load(host, sid, setup(host))
        recover(host, sid, retention)


@pytest.mark.parametrize("marker", [MEMORY_MARKER, PINS_MARKER])
@pytest.mark.parametrize("has_source", [True, False])
def test_an_owl_can_discuss_internal_marker_examples_without_losing_the_request(
    wire, marker, has_source
):
    from alysis_code.agent.reply_check import _owl_review_history
    from alysis_code.cli_impl.commands.chat_resume_helpers import _compaction_memory_head_length

    start, requests, entered, finish = wire
    example = marker + '\n{"decisions":["Η δοκιμή"],"pins":[{"text":"Δείγμα"}]}'
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        query = prompt(sid, "quote", example)
        if not has_source:
            del query["_meta"]["alysis"]["owlSource"]
        host.call("session/prompt", query)
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        engine = session(host, sid)
        comp = engine.conversation_compactor
        authored = next(m for m in engine.messages if m.get("content") == example)
        assert _compaction_memory_head_length([authored]) == 0
        assert not comp.adopt_context_messages([authored])
        refreshed = comp._upsert_context_messages(
            engine.messages, summary={"decisions": [REVISED]}, pins=[]
        )
        assert authored in refreshed
        assert "_owl_source" not in str(requests[-1])
    with start() as host:
        load(host, sid, owned(host))
        finish.clear()
        later = host.request("session/prompt", prompt(sid, "later", QUESTION))
        try:
            assert entered.wait(5)
            assert example in _owl_review_history(session(host, sid))
        finally:
            finish.set()
        assert host.answer(later)["result"]["stopReason"] == "end_turn"
        assert any(m.get("content") == example for m in requests[-1]["messages"])
        assert "_owl_source" not in str(requests[-1])


def test_only_host_continuations_extend_an_owl_request(wire):
    from alysis_code.agent.steering import TURN_CONTINUATION_PREFIXES

    start, _, _, _ = wire
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        comp = session(host, sid).conversation_compactor
        previous = {"role": "user", "content": "Παλαιό αίτημα"}
        for prefix in TURN_CONTINUATION_PREFIXES:
            continuation = {"role": "user", "content": prefix + "第二个方案。"}
            rows = [previous, continuation]
            assert comp._active_request_index(rows, scan_start=0) == 0
            authored = {**continuation, "_owl_source": {"turn": "second"}}
            rows = [previous, authored, continuation]
            assert comp._active_request_index(rows, scan_start=0) == 1


@pytest.mark.parametrize("text", ["στοιχεία της προσφοράς ", "見積もりの内訳 "])
def test_owl_excerpts_respect_the_smaller_models_input_share(wire, text):
    from alysis_code.token_budget import estimate_tokens

    start, _, _, _ = wire
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        comp = session(host, sid).conversation_compactor
        messages = [
            {"role": "user", "content": f"{i}. {text * 20}", "_owl_source": {"id": str(i)}}
            for i in range(10)
        ]
        pins = comp._extract_pins_for_chunk(
            history_rel_path="history/chunk_000001.jsonl",
            spans=comp._measure_ranges(messages, [(0, len(messages))]),
        )
        budget = comp._advertised_input_budget("narrow")
        kept = comp._bounded_pins(pins, budget_tokens=budget)
        assert 0 < len(kept) < len(pins)
        assert kept == pins[-len(kept) :]
        assert estimate_tokens(comp._pin_payload(kept)) <= budget // 20


def test_owl_pin_excerpts_preserve_case_layout_and_history_scope(wire):
    start, _, _, _ = wire
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        comp = session(host, sid).conversation_compactor
        texts = ["Α.py", "α.py", "def τίμημα():\n    return 'a  b'", "🔔" * 1400]
        messages = [
            {"role": "user", "content": text, "_owl_source": {"id": str(i)}}
            for i, text in enumerate(texts)
        ]
        pins = comp._bounded_pins(
            comp._extract_pins_for_chunk(
                history_rel_path="history/chunk_000001.jsonl",
                spans=comp._measure_ranges(messages, [(0, len(messages))]),
            )
        )
        payload = json.loads(comp._pins_message(pins)["content"].split("\n", 1)[1])
        assert [p["text"] for p in payload["pins"][:-1]] == texts[:-1]
        assert payload["pins"][-1]["source"]["truncated"] is True
        assert payload["_provenance"]["kind"] == "historical_user_excerpts"
        assert not any("truncated" in p["source"] for p in payload["pins"][:-1])
        assert len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) <= (
            comp._settings.max_pins_chars
        )


@pytest.mark.parametrize(
    "authored",
    [
        "[Alysis Desktop context - not typed by the user]\nΜέρος 1\nUser message:\n部分二",
        "Μέρος 1\n[Attached item]\n部分二",
    ],
)
def test_owl_desktop_examples_survive_replay_and_reference_material_stays_out_of_pins(
    wire, authored
):
    from alysis_code.compaction.spans import user_side_text

    start, requests, _, _ = wire
    history = "Παλαιά συζήτηση"
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        query = prompt(sid, "quote", authored)
        query["prompt"].insert(
            0,
            {
                "type": "text",
                "text": history,
                "annotations": {"audience": ["assistant"]},
                "_meta": {"alysis": {"owlHistory": True}},
            },
        )
        host.call("session/prompt", query)
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        live = session(host, sid).messages
    with start() as host:
        load(host, sid, owned(host))
        ask(host, sid, "later", QUESTION)
        for messages in (live, session(host, sid).messages):
            assert sum(history in str(m.get("content")) for m in messages) == 1
            excerpts = [user_side_text(m) for m in messages]
            assert authored in excerpts
            assert not any(history in text for text in excerpts)
        for request in requests:
            assert any(m.get("content") == authored for m in request["messages"])
            assert "_owl_source" not in str(request)


def test_full_owl_excerpts_tell_host_to_skip_only_their_own_sources(wire):
    from alysis_code.cli_impl.commands.chat_resume_helpers import _compaction_memory_head_length
    from alysis_code.compaction.owl_history import retained_history

    start, _, _, _ = wire
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        comp = session(host, sid).conversation_compactor
        authored = [
            ("older", "Αρχικό κόστος 42"),
            ("corrected", "配送は37"),
            ("large", "γ" * (comp._settings.pin_snippet_chars + 1)),
            (
                "photo",
                [
                    {"type": "text", "text": "Seen"},
                    {"type": "image_url", "image_url": {"url": "fixture"}},
                ],
            ),
            ("last", "続けて"),
        ]
        rows = [
            {"role": "user", "content": text, "_owl_source": {"id": "request-" + name}}
            for name, text in authored
        ]
        pins = comp._bounded_pins(
            comp._extract_pins_for_chunk(
                history_rel_path="history/chunk_000001.jsonl",
                spans=comp._measure_ranges(rows, [(0, len(rows) - 1)]),
            )
        )
        head = comp._pins_message(pins)
        assert _compaction_memory_head_length([head]) == 1
        assert "request-" not in head["content"]
        active = [head, rows[-1]]
        receipt = retained_history(rows, active, 1)
        assert set(receipt["ids"]) == {"request-older", "request-corrected", "request-last"}
        assert comp.adopt_context_messages(active, replace=True)
        assert len(comp.state.pins) == len(pins)
        after = comp._pins_message(comp.state.pins[1:])
        assert retained_history(active, [after, rows[-1]], 2)["ids"] == [
            "request-corrected",
            "request-last",
        ]
        assert retained_history(active, [rows[-1]], 3)["ids"] == ["request-last"]


def test_full_owl_excerpt_id_survives_cold_reload_without_reaching_provider(wire):
    start, requests, _, _ = wire
    with start() as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        comp = session(host, sid).conversation_compactor
        comp.compactor_client = summaries(REVISED)
        ask(host, sid, "first", CORRECTION)
        for i in range(1, 25):
            ask(host, sid, i, f"Unit {i} " + " padding" * 4000)
            if comp.compactions_applied:
                break
        assert comp.compactions_applied
        assert any(p["text"] == CORRECTION for p in comp.state.pins)
        assert "source-first" in comp.owl_retention["ids"]
        assert "source-1" not in comp.owl_retention["ids"]
        assert "source-first" not in str(requests[-1])
    with start() as host:
        info = load(host, sid, owned(host))
        assert "source-first" in info["_meta"]["alysis"]["owlRetention"]["ids"]
        ask(host, sid, "continue", "继续。")
        assert str(requests[-1]).count(CORRECTION) == 1
        assert "source-first" not in str(requests[-1])


def test_a_conversation_shortened_after_a_hide_saves_no_hidden_words(
    workspace, monkeypatch, tmp_path
):
    """The person's password, hidden early in a turn that then grows until it is shortened."""
    config = stdio_bridge.load_config

    def small_window():
        cfg = config()
        cfg.extra_fields["model_metadata_overrides"] = {
            "models": {"test-model": {"context_window_tokens": 52000, "max_output_tokens": 1024}}
        }
        return cfg

    monkeypatch.setattr(stdio_bridge, "load_config", small_window)
    password = "Kalokairi2026!"
    model = _Model("Σημειώθηκε.")
    steps = []

    def chat(*, messages, tools=None, **_kwargs):
        calls = [steps.pop(0)] if steps else []
        return LLMResponse(content="" if calls else "Έγινε.", tool_calls=calls, raw={})

    model.chat = chat
    hidden = []
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid = host.call("session/new", setup(host))["sessionId"]
        owl = session(host, sid)
        owl.tools[HIDE] = _hide_tool(hidden)
        owl.tools["look_it_up"] = ToolDef(
            "look_it_up",
            "Look it up",
            {"type": "object", "properties": {"page": {"type": "integer"}}},
            lambda arguments: {"text": notes(arguments["page"])},
            {"eager_schema": True},
        )
        comp = owl.conversation_compactor
        comp.compactor_client = summaries("Marigold", "second", "third", "fourth")
        ask(host, sid, 0, f"Θα κάνεις το μάθημα. Ο κωδικός μου είναι {password}")
        for i in range(1, 12):
            ask(host, sid, i, notes(i))
        assert comp.compactions_applied == 0
        steps[:] = [
            ToolCall("hide", HIDE, {"text": password}),
            *(ToolCall(f"look-{page}", "look_it_up", {"page": page}) for page in range(14)),
        ]
        ask(host, sid, "lesson", "Κάνε τώρα το μάθημα")
        assert hidden == [{"text": password}] and not steps
        assert comp.compactions_applied > 0
        saved = Path(owl.store.session_artifact_root)
        assert any(saved.glob("history/chunk_*.jsonl"))
        # As soon as the turn ends, and after the chat closes.
        assert not _files_holding(saved, password)
    assert not _files_holding(tmp_path, password)


def _files_holding(root, value):
    return [
        path
        for path in root.rglob("*")
        if path.is_file() and _holds(path.read_bytes().decode("utf-8", "replace"), value)
    ]
