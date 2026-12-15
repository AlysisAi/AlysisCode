"""The plan tool in a real session: what the model is shown, when, and what the session keeps.

Offline and deterministic: the engine and its session log are real; the model is a script that
records every request it is sent.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from test_conversation_compaction import _append_turns, _FakeCompactorClient, _summary

from alysis_code.agent.plan_context import (
    PLAN_BLOCK_TAG,
    PLAN_REMINDER_MIN_ROUNDS,
    PLAN_REMINDER_ROUNDS,
    PLAN_REMINDER_TOKENS,
)
from alysis_code.agent.plan_tool import PLAN_TOOL_ENV, PLAN_TOOL_NAME
from alysis_code.agent.plan_wiring import OUTCOME_UNFINISHED_KEY, PlanWiring, plan_after_compaction
from alysis_code.compaction.tool_output_offload import ToolOutputOffloader
from alysis_code.config import AppConfig
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.request_estimation import estimate_message_tokens
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_reopen import reopen_session
from alysis_code.session_store import read_session_events
from alysis_code.surface import NoopSurface

# Greek throughout: nothing here may depend on the language the plan is written in.
ASK = "Διόρθωσε τον αναλυτή ημερομηνιών."
STEPS = ("Διάβασε τον αναλυτή ημερομηνιών", "Πρόσθεσε δοκιμές για UTC")
REQUIREMENT = "Η μορφή εξόδου μένει ίδια"
PLAN_ARGS = {"items": [{"text": text} for text in STEPS], "constraints": [REQUIREMENT]}
REPLY = "Εντάξει."
TURN_LINE_START = "Plan revision "


@pytest.fixture(autouse=True)
def _setting_from_config_only(monkeypatch):
    monkeypatch.delenv(PLAN_TOOL_ENV, raising=False)


class _Model:
    """Answers from a script, then with the same reply; keeps each request as it was sent."""

    model = "test-model"
    temperature = 0.2

    def __init__(self, *script: LLMResponse) -> None:
        self.script = list(script)
        self.requests: list[list[dict]] = []

    def chat(self, *, messages, **_kwargs):
        self.requests.append(json.loads(json.dumps(messages, ensure_ascii=False)))
        if self.script:
            return self.script.pop(0)
        return LLMResponse(content=REPLY, tool_calls=[], raw={})


def _call(name: str, arguments: dict, call_id: str) -> LLMResponse:
    return LLMResponse(
        content="", tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)], raw={}
    )


def _plan(call_id: str = "plan-1", arguments: dict = PLAN_ARGS) -> LLMResponse:
    return _call(PLAN_TOOL_NAME, arguments, call_id)


def _session(
    root: Path,
    model: _Model,
    *,
    plan: bool = True,
    mode: str = "readonly",
    session_id: str = "plan-session",
    surface=None,
):
    from alysis_code.agent.session import create_session

    with patch("alysis_code.agent.session._make_session_llm_client", return_value=model):
        return create_session(
            cfg=AppConfig(
                model=model.model,
                stream=False,
                routing_mode="code_only",
                skills_enabled=False,
                plan_tool_enabled=plan,
            ),
            root=root,
            mode=mode,
            yes=False,
            max_steps=24,
            no_log=False,
            surface=surface or NoopSurface(),
            runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
            non_interactive=True,
            verification_enabled=False,
            subagents_enabled=False,
            api_key_override="test-key",
            session_log_dir_override=root / "sessions",
            session_id_override=session_id,
        )


def _text(message: dict) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else ""


def _blocks(messages: list[dict]) -> list[str]:
    """The full plan blocks in ``messages`` (not reminders)."""
    return [
        _text(m)
        for m in messages
        if m.get("role") == "user"
        and _text(m).startswith(f"<{PLAN_BLOCK_TAG} ")
        and 'part="unfinished"' not in _text(m).split("\n", 1)[0]
    ]


def _reminders(messages: list[dict]) -> list[str]:
    return [
        _text(m)
        for m in messages
        if m.get("role") == "user" and 'part="unfinished"' in _text(m).split("\n", 1)[0]
    ]


def _turn_lines(messages: list[dict]) -> list[str]:
    return [
        _text(m)
        for m in messages
        if m.get("role") == "user" and _text(m).startswith(TURN_LINE_START)
    ]


def _log_text(session) -> str:
    return Path(session.store.path).read_text(encoding="utf-8")


def _outcomes(session) -> list[dict]:
    """Each turn's final outcome (the log also has a non-terminal one as each turn starts)."""
    return [
        event["payload"]
        for event in read_session_events(Path(session.store.path))
        if event["type"] == "turn_outcome" and event["payload"].get("terminal") is True
    ]


def test_with_the_setting_off_a_session_has_no_plan(tmp_path):
    model = _Model()
    session = _session(tmp_path, model, plan=False)
    try:
        assert session.run_turn(ASK) == 0
        assert PLAN_TOOL_NAME not in session.tools
        assert PLAN_TOOL_NAME not in json.dumps(session.tool_list)
        assert session.plan_wiring is None
    finally:
        session.close()

    assert PLAN_BLOCK_TAG not in json.dumps(model.requests, ensure_ascii=False)
    assert not _turn_lines(model.requests[-1])
    assert OUTCOME_UNFINISHED_KEY not in _outcomes(session)[-1]


def test_the_turn_line_ends_the_first_request_of_a_turn_and_is_never_kept(tmp_path):
    (tmp_path / "notes.txt").write_text("μία γραμμή\n", encoding="utf-8")
    later = "Και κράτα τα αρχεία καταγραφής όπως είναι."
    model = _Model(
        _plan(),
        LLMResponse(content=REPLY, tool_calls=[], raw={}),
        # The second turn is answered at once; the third reads a file first.
        LLMResponse(content=REPLY, tool_calls=[], raw={}),
        _call("fs_read", {"path": "notes.txt"}, "read-1"),
    )
    session = _session(tmp_path, model)
    try:
        assert session.run_turn(ASK) == 0
        assert session.run_turn(later) == 0
        assert session.run_turn("Συνέχισε.") == 0
        kept = list(session.messages)
    finally:
        session.close()

    first_turn, _after_plan, second_turn, third_turn, after_read = model.requests
    # No line while there is no plan.
    assert not _turn_lines(first_turn)
    # With unfinished steps, the line is the very last message of the request that answers the
    # new message, right after what the user just wrote.
    line = _text(second_turn[-1])
    assert line == (
        "Plan revision 1: 0 of 2 steps done. If this message changes the task, update the plan."
    )
    assert second_turn[-1]["role"] == "user"
    assert [_text(m) for m in second_turn if _text(m) == later]
    assert _turn_lines(third_turn) == [line]
    # Later rounds of the turn go without it.
    assert not _turn_lines(after_read)
    # The line went with the requests only: neither the conversation nor the log keeps it.
    assert not _turn_lines(kept)
    assert TURN_LINE_START not in _log_text(session)


def test_the_reminder_comes_after_eight_small_rounds_and_is_never_kept(tmp_path):
    (tmp_path / "notes.txt").write_text("μία γραμμή\n", encoding="utf-8")
    rounds = [
        _call("fs_read", {"path": "notes.txt"}, f"read-{index}")
        for index in range(PLAN_REMINDER_ROUNDS + 1)
    ]
    model = _Model(_plan(), *rounds)
    session = _session(tmp_path, model)
    try:
        assert session.run_turn(ASK) == 0
        kept = list(session.messages)
    finally:
        session.close()

    # Request 0 asked; request 1 followed the plan call; request 1 + k followed k small reads.
    with_reminder = [index for index, r in enumerate(model.requests) if _reminders(r)]
    assert with_reminder == [1 + PLAN_REMINDER_ROUNDS]
    (reminder,) = _reminders(model.requests[1 + PLAN_REMINDER_ROUNDS])
    assert model.requests[1 + PLAN_REMINDER_ROUNDS][-1]["content"] == reminder
    for step in STEPS:
        assert step in reminder
    assert "0 of 2 steps done" in reminder
    assert not _reminders(kept)
    assert 'part="unfinished"' not in _log_text(session)


def _round(text: str, index: int) -> list[dict]:
    call_id = f"read-{index}"
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "fs_read", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": text},
    ]


def _words_for_round_tokens(low: int, high: int) -> int:
    """How many words make one round that the engine estimates at ``low`` to ``high`` tokens."""
    words_low, words_high = 1, 50_000
    while words_low < words_high:
        words = (words_low + words_high) // 2
        tokens = estimate_message_tokens(_round("λέξη " * words, 0))
        if tokens < low:
            words_low = words + 1
        elif tokens >= high:
            words_high = words
        else:
            return words
    raise AssertionError(f"no round size between {low} and {high} tokens")


def _rounds_until_reminder(words_per_round: int) -> tuple[int | None, int]:
    wiring = PlanWiring(record=lambda *_: None)
    assert wiring.store.update(PLAN_ARGS)["ok"] is True
    messages = [{"role": "user", "content": ASK}]
    wiring.turn_started(messages)
    per_round = 0
    for index in range(1, 2 * PLAN_REMINDER_ROUNDS):
        appended = _round("λέξη " * words_per_round, index)
        per_round = estimate_message_tokens(appended)
        messages.extend(appended)
        wiring.after_tool_round(messages, ["fs_read"])
        if _reminders(wiring.request_suffix([])):
            return index, per_round
    return None, per_round


def test_the_reminder_counts_the_engines_estimate_of_what_each_round_appended():
    # Small rounds: due by the round count alone.
    small, small_tokens = _rounds_until_reminder(10)
    assert small_tokens * PLAN_REMINDER_ROUNDS < PLAN_REMINDER_TOKENS
    assert small == PLAN_REMINDER_ROUNDS
    # Fat rounds: due once the appended text reaches the token mark, but never before the
    # minimum number of rounds.
    fat, fat_tokens = _rounds_until_reminder(
        _words_for_round_tokens(PLAN_REMINDER_TOKENS, 2 * PLAN_REMINDER_TOKENS)
    )
    assert fat_tokens >= PLAN_REMINDER_TOKENS
    assert fat == PLAN_REMINDER_MIN_ROUNDS
    # In between: due on the round where the sum first reaches the mark (here the sixth).
    middle, middle_tokens = _rounds_until_reminder(
        _words_for_round_tokens(PLAN_REMINDER_TOKENS // 6 + 1, PLAN_REMINDER_TOKENS // 5)
    )
    assert 5 * middle_tokens < PLAN_REMINDER_TOKENS <= 6 * middle_tokens
    assert middle == 6


def test_the_turn_outcome_records_the_unfinished_steps_as_a_number(tmp_path):
    model = _Model(
        _plan(),
        LLMResponse(content=REPLY, tool_calls=[], raw={}),
        _plan(
            "plan-2",
            {"mark": [{"id": "1", "status": "completed"}, {"id": "2", "status": "completed"}]},
        ),
        LLMResponse(content=REPLY, tool_calls=[], raw={}),
    )
    session = _session(tmp_path, model)
    try:
        assert session.run_turn(ASK) == 0
        after_plan = len(model.requests)
        assert session.run_turn("Τελείωσε.") == 0
    finally:
        session.close()

    first, second = _outcomes(session)
    assert first[OUTCOME_UNFINISHED_KEY] == 2 and type(first[OUTCOME_UNFINISHED_KEY]) is int
    assert second[OUTCOME_UNFINISHED_KEY] == 0
    # Recording it costs no model round: the first turn made exactly its two scripted requests.
    assert after_plan == 2
    assert len(model.requests) == 4


def test_a_session_without_a_plan_records_no_count(tmp_path):
    session = _session(tmp_path, _Model())
    try:
        assert session.run_turn(ASK) == 0
    finally:
        session.close()

    assert OUTCOME_UNFINISHED_KEY not in _outcomes(session)[-1]


class _NoApprovals(NoopSurface):
    def __init__(self) -> None:
        super().__init__()
        self.asked: list = []

    def request_approval(self, request):
        self.asked.append(request)
        return super().request_approval(request)


@pytest.mark.parametrize("mode", ["readonly", "fullaccess"])
def test_planning_asks_for_no_approval_and_is_not_a_workspace_write(tmp_path, mode):
    surface = _NoApprovals()
    model = _Model(_plan())
    session = _session(tmp_path, model, mode=mode, surface=surface)
    try:
        assert PLAN_TOOL_NAME in session.tools
        assert session.run_turn(ASK) == 0
    finally:
        session.close()

    assert surface.asked == []
    tool_results = [m for m in model.requests[1] if m.get("role") == "tool"]
    assert json.loads(tool_results[-1]["content"])["ok"] is True
    (outcome,) = _outcomes(session)
    assert outcome["generation"] == 0
    assert outcome["material_paths"] == []


def _tiny_offloader(session, root: Path) -> None:
    # Every other tool result is now replaced by a preview; the plan's never is.
    session.tool_output_offloader = ToolOutputOffloader(
        artifact_layout=session.store.session_artifact_layout,
        workspace_root=root,
        threshold_chars=1,
        preview_chars=1,
        workspace_artifacts_enabled=True,
    )


def _force_compaction_once(session, monkeypatch) -> list:
    compactor = session.conversation_compactor
    summarizer = _FakeCompactorClient([_summary(decisions=[]), _summary(decisions=[])])
    compactor.compactor_client = summarizer
    compactions = []

    def compact_now_once(**kwargs):
        if compactions:
            return kwargs["messages"], False
        compactions.append(True)
        kwargs.pop("cache_policy", None)
        kwargs.pop("request_messages_builder", None)
        return compactor.compact_now(**kwargs)

    monkeypatch.setattr(compactor, "maybe_compact", compact_now_once)
    return compactions


def test_a_compaction_leaves_one_block_that_is_never_pinned(tmp_path, monkeypatch):
    (tmp_path / "notes.txt").write_text("σημειώσεις\n" * 20, encoding="utf-8")
    model = _Model(
        _plan(),
        _call("fs_read", {"path": "notes.txt"}, "read-1"),
        LLMResponse(content=REPLY, tool_calls=[], raw={}),
    )
    session = _session(tmp_path, model)
    try:
        _tiny_offloader(session, tmp_path)
        assert session.run_turn(ASK) == 0
        results = {
            m["tool_call_id"]: m["content"] for m in model.requests[2] if m["role"] == "tool"
        }
        _append_turns(session, count=14, prefix="later")
        compactions = _force_compaction_once(session, monkeypatch)
        assert session.run_turn("Συνέχισε.") == 0
        after = model.requests[3]
        # A second rebuild (a compaction the bridge's /compact runs) still leaves one block.
        plan_after_compaction(session)
        kept = list(session.messages)
        pins = [pin["text"] for pin in session.conversation_compactor.state.pins]
    finally:
        session.close()

    # The plan's result was shown whole; the read beside it was replaced by a preview.
    assert json.loads(results["plan-1"])["ok"] is True
    assert "Truncated" in results["read-1"] or "content_preview" in results["read-1"]
    assert compactions == [True]
    (block,) = _blocks(after)
    assert REQUIREMENT in block and all(step in block for step in STEPS)
    assert "Requirements you recorded from the user's messages:" in block
    assert len(_blocks(kept)) == 1
    assert pins, "the compaction pinned the user's words"
    assert not any(PLAN_BLOCK_TAG in pin or REQUIREMENT in pin for pin in pins)


def test_a_reopened_session_sees_its_plan_once_after_a_compaction(tmp_path):
    first = _session(tmp_path, _Model(_plan()), session_id="kept-plan")
    try:
        assert first.run_turn(ASK) == 0
        _append_turns(first, count=14, prefix="later")
        compactor = first.conversation_compactor
        compactor.compactor_client = _FakeCompactorClient([_summary(decisions=[])])
        first.messages, changed = compactor.compact_now(
            messages=first.messages, tool_list=first.tool_list, main_model="test-model"
        )
        assert changed
        plan_after_compaction(first)
        first.store.append(
            "conversation_summary_updated", {"active_conversation_messages": first.messages}
        )
    finally:
        first.close()

    model = _Model()
    second = _session(tmp_path, model, session_id="kept-plan")
    try:
        reopened = reopen_session(second, transcript=False)
        assert second.run_turn("Συνέχισε.") == 0
        pins = [pin["text"] for pin in second.conversation_compactor.state.pins]
    finally:
        second.close()

    request = model.requests[-1]
    (block,) = _blocks(request)
    assert REQUIREMENT in block and all(step in block for step in STEPS)
    assert reopened.plan is not None and reopened.plan["unfinished"] == 2
    assert not any(PLAN_BLOCK_TAG in pin for pin in pins)


def test_a_mode_switch_keeps_the_plan_tool_and_its_plan(tmp_path):
    from alysis_code.cli_impl.commands.welcome import _rebuild_session_tools_for_mode

    session = _session(tmp_path, _Model(_plan()))
    try:
        assert session.run_turn(ASK) == 0
        _rebuild_session_tools_for_mode(session=session, mode="fullaccess")
        assert PLAN_TOOL_NAME in session.tools
        assert PLAN_TOOL_NAME in json.dumps(session.tool_list)
        result = session.tools[PLAN_TOOL_NAME].run({"mark": [{"id": "1", "status": "completed"}]})
        state = session.plan_wiring.store.state
    finally:
        session.close()

    # The rebuilt tool writes to the same plan: the step the first turn planned is now done.
    assert result["ok"] is True and result["done"] == 1
    assert [item.text for item in state.items] == list(STEPS)


def test_a_reply_written_beside_the_last_plan_update_is_the_answer(tmp_path):
    answer = "Έτοιμο: ο αναλυτής κρατά τη μορφή εξόδου."
    done = {"mark": [{"id": "1", "status": "completed"}, {"id": "2", "status": "completed"}]}
    model = _Model(
        _plan(),
        LLMResponse(
            content=answer,
            tool_calls=[ToolCall(id="plan-2", name=PLAN_TOOL_NAME, arguments=done)],
            raw={},
        ),
        # With nothing more to say, the model ends the next response empty.
        LLMResponse(content="", tool_calls=[], raw={}),
    )
    session = _session(tmp_path, model)
    try:
        assert session.run_turn(ASK) == 0
    finally:
        session.close()

    finals = [
        event["payload"].get("content")
        for event in read_session_events(Path(session.store.path))
        if event["type"] == "final"
    ]
    assert finals == [answer]
    assert len(model.requests) == 3


def test_a_one_shot_turn_that_only_plans_is_not_repo_work(tmp_path):
    from alysis_code.agent.session import create_session

    model = _Model(_plan(), LLMResponse(content="Δεν χρειάζεται αλλαγή.", tool_calls=[], raw={}))
    with patch("alysis_code.agent.session._make_session_llm_client", return_value=model):
        session = create_session(
            cfg=AppConfig(
                model=model.model,
                stream=False,
                routing_mode="code_only",
                skills_enabled=False,
                plan_tool_enabled=True,
            ),
            root=tmp_path,
            mode="fullaccess",
            yes=True,
            max_steps=12,
            no_log=False,
            surface=NoopSurface(),
            runtime_kind=RuntimeKind.ONE_SHOT,
            one_shot_execution=True,
            non_interactive=True,
            verification_enabled=False,
            subagents_enabled=False,
            api_key_override="test-key",
            session_log_dir_override=tmp_path / "sessions",
            session_id_override="plan-one-shot",
        )
    try:
        assert PLAN_TOOL_NAME in session.tools
        exit_code = session.run_turn("Εξήγησε τι κάνει ο αναλυτής ημερομηνιών.")
    finally:
        session.close()

    # Planning is not work on the repository: the turn ends on its answer, with no nudge to
    # act or verify and no extra model round.
    assert exit_code == 0
    assert len(model.requests) == 2
