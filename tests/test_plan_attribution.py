"""The plan and the requirements the model recorded are never taken for the user's own words.

The model writes the plan, including its list of requirements. The pins the compactor keeps word
for word and the instructions the approval reviewer weighs must hold only what the user typed.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from test_conversation_compaction import _append_turns, _FakeCompactorClient, _summary
from test_session_reopen import _Client, _session

from alysis_code.agent.approval_context import ApprovalContext
from alysis_code.agent.plan_context import plan_block, plan_message
from alysis_code.agent.plan_tool import PLAN_TOOL_NAME, PlanStore
from alysis_code.compaction.spans import is_user_message, user_side_text
from alysis_code.session_store import SessionStore

USER_WORDS = "Διόρθωσε τον αναλυτή ημερομηνιών και κράτα τη μορφή εξόδου."
# The model's own wording of what it heard, and a step it planned.
RECORDED = "Η μορφή εξόδου μένει ίδια"
STEP = "Πρόσθεσε δοκιμές για UTC"
PLAN_ARGS = {"items": [{"text": STEP}], "constraints": [RECORDED]}


def _recorded_plan(record) -> PlanStore:
    store = PlanStore(record=record)
    assert store.update(PLAN_ARGS)["ok"] is True
    return store


def test_the_plan_block_is_host_context_not_user_text():
    message = plan_message(plan_block(_recorded_plan(lambda *_: None).state))

    assert not is_user_message(message)
    assert user_side_text(message) == ""


def test_a_compaction_pins_the_users_words_and_never_the_plan_block(tmp_path):
    client = _Client("test-model", "ok")
    session = _session(tmp_path, "plan-pins", client)
    try:
        session.messages.append({"role": "user", "content": USER_WORDS})
        session.messages.append({"role": "assistant", "content": "Εντάξει."})
        store = _recorded_plan(session.store.append)
        session.messages.append(plan_message(plan_block(store.state)))
        _append_turns(session, count=14, prefix="later")
        compactor = session.conversation_compactor
        compactor.compactor_client = _FakeCompactorClient([_summary(decisions=[])])

        _, changed = compactor.compact_now(
            messages=session.messages, tool_list=session.tool_list, main_model=client.model
        )
    finally:
        session.close()

    assert changed
    pins = [pin["text"] for pin in compactor.state.pins]
    assert any(USER_WORDS in text for text in pins), "the user's own message is pinned"
    for text in pins:
        assert "task_plan" not in text
        assert RECORDED not in text
        assert STEP not in text


def test_the_approval_reviewer_never_takes_the_plan_for_the_users_instructions(tmp_path):
    log = SessionStore(
        enabled=True,
        sessions_dir=tmp_path / "sessions",
        session_id="plan-approval",
        cwd=str(tmp_path),
        repo_root=None,
    )
    log.append("user_message", {"content": USER_WORDS})
    log.append(
        "tool_call", {"name": PLAN_TOOL_NAME, "arguments": PLAN_ARGS, "tool_call_id": "call-1"}
    )
    store = _recorded_plan(log.append)
    log.append(
        "tool_result",
        {"name": PLAN_TOOL_NAME, "result": {"ok": True}, "tool_call_id": "call-1"},
    )
    context = ApprovalContext()

    context.refresh(SimpleNamespace(store=log))
    payload = context.payload()

    assert [entry["text"] for entry in payload["user_instructions"]] == [USER_WORDS]
    instructions = json.dumps(payload["user_instructions"], ensure_ascii=False)
    assert RECORDED not in instructions
    assert STEP not in instructions
    assert plan_block(store.state) not in instructions
    # What the model wrote reaches the reviewer only as untrusted evidence.
    assert any(RECORDED in entry["text"] for entry in payload["untrusted_evidence"])
