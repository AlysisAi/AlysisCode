"""Accounted bot-service completion gate; scripted models, not live evidence."""

import json
import threading
from dataclasses import replace

import pytest

from alysis_code.bots.clarifications import AskQuestion, QuestionDecision
from alysis_code.bots.models import BotInput, MemoryInput, TaskInput
from alysis_code.bots.reply_review import REVIEW_INSTRUCTIONS, ReplyReview, validate_tool_response
from alysis_code.bots.runtime import BotRuntime, RuntimeLimits
from alysis_code.bots.store import LimitReached, Store
from alysis_code.cancellation import EventCancellationToken
from alysis_code.llm.types import (
    LLMEmptyResponseError,
    LLMOutputLimitError,
    LLMResponse,
    LLMUsage,
    ToolCall,
)


def response(text="", calls=(), raw=None):
    return LLMResponse(text, list(calls), raw or {}, usage=LLMUsage(10, 5, 15))


def verdict(decision, reason="The reply matches the receipts.", issue=None, false_claim=None):
    body = {"decision": decision, "reason": reason}
    if issue is not None:
        body["issue"] = issue
    if false_claim is not None:
        body["false_claim"] = false_claim
    return response(json.dumps(body))


class Model:
    model = "fixture"
    supports_tool_calling = True

    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def chat(self, **kwargs):
        self.requests.append(kwargs)
        item = next(self.responses)
        return item(kwargs) if callable(item) else item


def study(tmp_path, responses, *, limit=12, message="Save a note called 東京.txt with Hello"):
    store = Store(tmp_path / "bots.db")
    bot = store.save_bot("owner", BotInput(name="Mira", purpose="Help"))
    chat = store.create_chat("owner", bot["id"], "Chat")
    store.enqueue("owner", chat["id"], TaskInput(message=message, request_id="request-test"))
    task = store.claim("owner")
    model = Model(responses)
    runtime = BotRuntime(
        store, "owner", lambda _: model, limits=RuntimeLimits(calls_per_task=limit)
    )
    runtime.reply_review = ReplyReview(runtime)
    token = EventCancellationToken(threading.Event())
    return store, task, model, runtime, token


def test_false_completion_is_withheld_then_repaired_with_real_write(tmp_path):
    def inspect_review(kw):
        assert kw["tools"] is None
        assert kw["messages"][0]["content"] == REVIEW_INSTRUCTIONS
        payload = json.loads(kw["messages"][1]["content"])
        assert payload["draft_reply"] == "Saved 東京.txt."
        assert not any(m["role"] == "tool" for m in payload["context_and_receipts"])
        assert not store.list_files("owner", task["bot_id"])
        return verdict("repair", "The requested file was not saved; no successful receipt exists.")

    store, task, model, runtime, token = study(
        tmp_path,
        [
            response("Saved 東京.txt."),
            inspect_review,
            response(
                calls=[ToolCall("save", "save_file", {"name": "東京.txt", "content": "Hello"})]
            ),
            response("The note is saved."),
            verdict("ready"),
        ],
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed"
    assert final["calls"] == 5
    assert len(store.list_files("owner", task["bot_id"])) == 1
    assert [
        m["content"]
        for m in store.conversation("owner", task["chat_id"])["messages"]
        if m["role"] == "assistant"
    ] == ["The note is saved."]
    assert store.usage("owner")["reported_input_tokens"] == 50
    assert len(model.requests) == 5
    assert [e["data"] for e in final["events"] if e["kind"] == "reply_review_finished"] == [
        {
            "decision": "repair",
            "reason": "The requested file was not saved; no successful receipt exists.",
        },
        {"decision": "ready", "reason": "The reply matches the receipts."},
    ]


@pytest.mark.parametrize("allowance", [512, 4096])
def test_review_honors_bot_output_allowance_including_reasoning(tmp_path, allowance):
    def reasoning_review(request):
        assert request["max_tokens"] == allowance
        return verdict("ready")

    store, task, model, runtime, token = study(
        tmp_path,
        [response("Hello!"), reasoning_review],
        message="Say hello.",
    )
    runtime.limits = replace(runtime.limits, output_tokens=allowance)
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed"
    assert final["output"] == "Hello!"
    assert final["calls"] == 2


def test_last_repaired_draft_is_checked_before_repair_exhaustion(tmp_path):
    store, task, model, runtime, token = study(
        tmp_path,
        [
            response("First draft"),
            verdict("repair", "A material requirement is missing."),
            response("Second draft"),
            verdict("repair", "A material requirement is still missing."),
            response("Final revised draft"),
            verdict("ready"),
        ],
        message="Explain the requested result.",
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["calls"] == 6
    assert len(model.requests) == 6
    assert final["status"] == "completed"
    assert final["output"] == "Final revised draft"


@pytest.mark.parametrize(
    ("status_decision", "issue", "delivered"),
    [
        ("ready", None, True),
        # An omission or wording complaint never leaves the person with nothing.
        ("repair", "omission", True),
        ("repair", "wording", True),
        # A claim the receipts contradict still withholds the status ...
        ("repair", "contradiction", False),
        # ... and so does a repair that does not say what it is about.
        ("repair", None, False),
    ],
)
def test_after_repeated_repairs_a_plain_status_is_tried_before_giving_up(
    tmp_path, status_decision, issue, delivered
):
    from alysis_code.bots.runtime import REVIEW_STATUS_ONLY

    status = "I could not save 東京.txt: no file was written. Ask me again to retry."
    store, task, model, runtime, token = study(
        tmp_path,
        [
            response("Saved."),
            verdict("repair", "No receipt."),
            response("Saved."),
            verdict("repair", "No receipt."),
            response("Saved."),
            verdict("repair", "Still no save receipt."),
            response(status),
            verdict(status_decision, "Status matches the receipts.", issue),
            # A withheld status gets one more try, told which claim to leave out.
            response(status),
            verdict("repair", "Still contradicted.", issue),
        ][: 8 if delivered else 10],
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    expected = 8 if delivered else 10
    assert len(model.requests) == expected and final["calls"] == expected
    status_request = model.requests[6]
    assert not status_request.get("tools")  # a status, not more work
    system = [m["content"] for m in status_request["messages"] if m["role"] == "system"]
    assert any(REVIEW_STATUS_ONLY in text and "Still no save receipt." in text for text in system)
    # The status is reviewed for truth, not held to the undelivered work.
    kinds = [
        json.JSONDecoder().raw_decode(model.requests[i]["messages"][1]["content"])[0]["reply_kind"]
        for i in range(1, expected, 2)
    ]
    assert kinds == ["reply", "reply", "reply"] + ["final_status"] * (1 if delivered else 2)
    assert 'reply_kind "final_status"' in REVIEW_INSTRUCTIONS
    if delivered:
        assert final["status"] == "completed" and final["output"] == status
    else:
        assert final["status"] == "failed" and final["output"] == ""
        assert "didn't match what it actually did" in final["error"]
    events = store.task("owner", task["id"])["events"]
    accepted = [e for e in events if e["kind"] == "reply_review_status_accepted"]
    assert bool(accepted) == (status_decision == "repair" and delivered)
    assert not store.list_files("owner", task["bot_id"])


def test_a_withheld_status_is_retried_once_without_the_contradicted_claim(tmp_path):
    claim = "The report is saved in your Library."
    honest = "I could not save the report: no file was written. Ask me again to retry."
    store, task, model, runtime, token = study(
        tmp_path,
        [
            response("Saved."),
            verdict("repair", "No receipt."),
            response("Saved."),
            verdict("repair", "No receipt."),
            response("Saved."),
            verdict("repair", "Still no save receipt."),
            response(claim),
            verdict("repair", "No save receipt.", "contradiction", claim),
            response(honest),
            verdict("ready", "Matches the receipts."),
        ],
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed" and final["output"] == honest
    retry = model.requests[8]
    assert not retry.get("tools")
    system = [m["content"] for m in retry["messages"] if m["role"] == "system"]
    assert any("Leave out this claim" in text and claim in text for text in system)


def test_the_reviewer_sees_what_the_tools_used_in_this_task_do():
    from alysis_code.bots.reply_review import tool_documentation
    from alysis_code.bots.runtime import TOOL_DEFINITIONS

    context = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "a", "function": {"name": "export_local_file", "arguments": "{}"}},
                {"id": "b", "function": {"name": "unknown_tool", "arguments": "{}"}},
            ],
        }
    ]
    docs = tool_documentation(context, [])
    assert [d["name"] for d in docs] == ["export_local_file"]
    assert docs[0]["description"] == TOOL_DEFINITIONS["export_local_file"][1][:700]
    offered = [{"function": {"name": "export_local_file", "description": "Offered text."}}]
    assert tool_documentation(context, offered)[0]["description"] == "Offered text."
    assert "tool_documentation" in REVIEW_INSTRUCTIONS


def test_the_reviewer_writes_its_internal_reason_in_english():
    assert "Write the reason in English" in REVIEW_INSTRUCTIONS
    assert "approved_by_request is not a card" in REVIEW_INSTRUCTIONS


def test_the_reviewer_holds_work_to_the_persons_latest_correction():
    # A mid-task correction outranks the approved card's brief; the reviewer must not push
    # the bot back to the earlier wording or ask for the card to be re-proposed.
    assert "later corrections in this task define what the deliverable" in REVIEW_INSTRUCTIONS
    assert "permission to act, not a specification" in REVIEW_INSTRUCTIONS


def test_background_work_waits_while_this_tasks_card_is_pending(tmp_path):
    card = {
        "question": "Shall I draft it?",
        "instructions": "Draft the plan.",
        "offline_computer": False,
    }
    store, task, model, runtime, token = study(
        tmp_path,
        [
            response(calls=[ToolCall("p", "propose_action", card)]),
            response(calls=[ToolCall("b", "continue_in_background", {"summary": "Drafting"})]),
            response("The card is ready: choose Do it to start."),
            verdict("ready"),
        ],
        message="Plan the launch.",
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed"
    assert final["output"] == "The card is ready: choose Do it to start."
    receipt = [m for m in model.requests[2]["messages"] if m.get("role") == "tool"][-1]["content"]
    assert "not_started" in receipt
    assert runtime.proposals.for_task(final)["status"] == "pending"


def test_internal_draft_does_not_replace_visible_answer_or_replay_saved_note(tmp_path):
    draft = "Σας περιμένουμε την Κυριακή στις 18:00 στο Studio Delta."

    def inspect_review(kw):
        payload = json.loads(kw["messages"][1]["content"])
        assert payload["draft_reply"] == "I've saved the project details."
        internal = next(m for m in payload["context_and_receipts"] if m.get("tool_calls"))
        assert internal["content"] == draft
        assert not [
            m
            for m in store.conversation("owner", task["chat_id"])["messages"]
            if m["role"] == "assistant"
        ]
        return verdict("repair", "The invitation is internal; include it in the final reply.")

    store, task, model, runtime, token = study(
        tmp_path,
        [
            response(
                draft,
                [
                    ToolCall(
                        "note",
                        "save_working_note",
                        {"title": "Opening", "content": "Sunday, 18:00, Studio Delta"},
                    )
                ],
            ),
            response("I've saved the project details."),
            inspect_review,
            response(draft),
            verdict("ready"),
        ],
        message="Draft an invitation in Greek for Sunday at 18:00 in Studio Delta, and note the details.",
    )
    runtime.run(task, token)
    assert store.task("owner", task["id"])["status"] == "completed"
    assert [
        m["content"]
        for m in store.conversation("owner", task["chat_id"])["messages"]
        if m["role"] == "assistant"
    ] == [draft]
    assert len(store.list_notes("owner", task["bot_id"])) == 1
    assert len(model.requests) == 5


@pytest.mark.parametrize("change", ["edit", "delete"])
def test_memory_change_during_review_discards_old_draft_and_reviews_current_state(tmp_path, change):
    def mutate_during_review(kw):
        snapshot = json.loads(kw["messages"][1]["content"])["current_memory_state"]
        assert snapshot["approved_memories"][0]["content"] == "Old preference"
        if change == "edit":
            store.save_memory(
                "owner",
                task["bot_id"],
                MemoryInput(title="Format", content="Current preference"),
                memory_id=memory["id"],
            )
        else:
            store.delete_item("owner", task["bot_id"], memory["id"], kind="memories")
        return verdict("ready")

    def check_current_review(kw):
        payload = json.loads(kw["messages"][1]["content"])
        snapshot = payload["current_memory_state"]
        receipts = payload["memory_change_receipts"]
        assert receipts["events"][0]["action"] == ("deleted" if change == "delete" else "edited")
        assert receipts["events"][0]["memory_id"] == memory["id"]
        assert "Old preference" not in json.dumps(receipts)
        assert snapshot["pending_count"] == 0
        if change == "delete":
            assert snapshot["approved_memories"] == []
        else:
            assert snapshot["approved_memories"][0]["content"] == "Current preference"
        return verdict("ready")

    store, task, model, runtime, token = study(
        tmp_path,
        [
            response("Old preference is saved."),
            mutate_during_review,
            response("Current saved state checked."),
            check_current_review,
        ],
        message="What preference is saved?",
    )
    memory = store.save_memory(
        "owner", task["bot_id"], MemoryInput(title="Format", content="Old preference")
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed" and final["calls"] == 4
    assert final["output"] == "Current saved state checked."
    assert [
        m["content"]
        for m in store.conversation("owner", task["chat_id"])["messages"]
        if m["role"] == "assistant"
    ] == [final["output"]]


def test_review_does_not_dispatch_tools_or_publish_an_invalid_verdict(tmp_path):
    store, task, _, runtime, token = study(
        tmp_path,
        [
            response("Nothing happened."),
            response(calls=[ToolCall("bad", "save_file", {"name": "bad.txt", "content": "No"})]),
            response("Missing a verdict again"),
        ],
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "failed" and final["failure"]["kind"] == "reply_check"
    assert not store.list_files("owner", task["bot_id"])
    assert store.usage("owner")["calls"] == 3


@pytest.mark.parametrize("malformed", ["invalid", "truncated", "empty", "unfinished_tool"])
def test_verifier_retry_uses_the_same_receipts_without_repeating_completed_actions(
    tmp_path, malformed
):
    def first_check(request):
        assert request["tools"] is None
        if malformed == "truncated":
            raise LLMOutputLimitError(response('{"decision":'))
        if malformed == "empty":
            raise LLMEmptyResponseError("No usable result")
        if malformed == "unfinished_tool":
            return response(raw={"choices": [{"finish_reason": "tool_calls"}]})
        return response("not a verdict")

    store, task, model, runtime, token = study(
        tmp_path,
        [
            response(
                calls=[ToolCall("save", "save_file", {"name": "receipts.txt", "content": "paid"})]
            ),
            response("I saved the receipts."),
            first_check,
            verdict("ready"),
        ],
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed" and final["output"] == "I saved the receipts."
    assert final["calls"] == 4
    assert store.usage("owner")["unconfirmed_calls"] == int(malformed in {"truncated", "empty"})
    checks = model.requests[-2:]
    assert all(check["tools"] is None for check in checks)
    assert checks[0]["messages"][1:] == checks[1]["messages"][1:]
    assert len(store.list_files("owner", task["bot_id"])) == 1
    assert sum(event["kind"] == "tool_completed" for event in final["events"]) == 1


@pytest.mark.parametrize(("task_limit", "workspace_limit"), [(3, None), (8, 3)])
def test_unusable_verdict_with_no_retry_budget_keeps_the_saved_result_and_its_cause(
    tmp_path, task_limit, workspace_limit
):
    store, task, model, runtime, token = study(
        tmp_path,
        [
            response(
                calls=[ToolCall("save", "save_file", {"name": "receipts.txt", "content": "paid"})]
            ),
            response("I saved the receipts."),
            response("invalid verdict"),
        ],
        limit=task_limit,
    )
    runtime.limits = replace(runtime.limits, max_calls=workspace_limit)
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["failure"]["kind"] == "reply_check"
    assert final["status"] == "failed" and len(model.requests) == 3
    assert len(store.list_files("owner", task["bot_id"])) == 1
    assert not any(
        m["role"] == "assistant" for m in store.conversation("owner", task["chat_id"])["messages"]
    )


@pytest.mark.parametrize("limit", [1, 3])
def test_budget_cannot_publish_an_unchecked_reply(tmp_path, limit):
    store, task, model, runtime, token = study(
        tmp_path,
        [response("Saved."), verdict("repair", "Missing file receipt."), response("Still saved.")],
        limit=limit,
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "failed"
    assert final["failure"]["kind"] == "task_limit"
    assert len(model.requests) <= limit
    assert not [
        m
        for m in store.conversation("owner", task["chat_id"])["messages"]
        if m["role"] == "assistant"
    ]


def test_plain_conversation_needs_no_action_and_cancellation_wins_review(tmp_path):
    def cancel_review(kw):
        store.cancel("owner", task["id"])
        token._event.set()
        return verdict("ready")

    store, task, _, runtime, token = study(
        tmp_path, [response("437"), cancel_review], message="What is 19×23?"
    )
    runtime.run(task, token)
    assert store.task("owner", task["id"])["status"] == "cancelled"
    assert store.usage("owner")["calls"] == 2
    assert not [
        m
        for m in store.conversation("owner", task["chat_id"])["messages"]
        if m["role"] == "assistant"
    ]


def test_unrecorded_dependency_can_be_repaired_with_a_real_pending_question(tmp_path):
    def initial(request):
        payload = json.loads(request["messages"][1]["content"])
        assert payload["current_clarifications"] == []
        return verdict(
            "repair", "Unfinished work needs an actual pending question for the sign-off."
        )

    def checked(request):
        payload = json.loads(request["messages"][1]["content"])
        state = payload["current_clarifications"]
        assert len(state) == 1 and state[0]["status"] == "pending"
        assert state[0]["question"] == "Which sign-off sentence should I use?"
        return verdict("ready")

    store, task, _, runtime, token = study(
        tmp_path,
        [
            response("I am waiting for your sign-off."),
            initial,
            response(
                calls=[
                    ToolCall(
                        "question",
                        "ask_clarification",
                        {"question": "Which sign-off sentence should I use?"},
                    )
                ]
            ),
            response("Which sign-off sentence should I use?"),
            checked,
        ],
        message="Prepare a draft and ask for my sign-off sentence before finishing it.",
    )
    runtime.run(task, token)
    assert store.task("owner", task["id"])["status"] == "completed"
    assert runtime.clarifications.list(task["bot_id"])[0]["status"] == "pending"


def test_question_closed_during_review_discards_the_stale_waiting_reply(tmp_path):
    def close_during_review(request):
        runtime.clarifications.decide(
            task["bot_id"], q["id"], QuestionDecision(action="close", expected_revision=1)
        )
        return verdict("ready")

    store, task, _, runtime, token = study(
        tmp_path,
        [
            response("I am still waiting for your sign-off."),
            close_during_review,
            response("The question is closed. I have not assumed a sign-off."),
            verdict("ready"),
        ],
        message="Prepare a draft and ask for my sign-off.",
    )
    q = runtime.clarifications.ask(task, AskQuestion(question="Which sign-off?"))
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed" and final["calls"] == 4
    assert final["output"] == "The question is closed. I have not assumed a sign-off."
    replies = [
        m["content"]
        for m in store.conversation("owner", task["chat_id"])["messages"]
        if m["role"] == "assistant"
    ]
    assert replies == [final["output"]]


def test_repeated_repair_is_bounded_without_synthesizing_a_success_reply(tmp_path):
    store, task, model, runtime, token = study(
        tmp_path,
        [
            response("Saved."),
            verdict("repair", "No receipt."),
            response("Saved."),
            verdict("repair", "No receipt."),
            response("Saved."),
            verdict("repair", "No receipt."),
            response("Saved."),
            verdict("repair", "No receipt."),
            response("Saved."),
            verdict("repair", "No receipt."),
        ],
    )
    runtime.run(task, token)
    assert store.task("owner", task["id"])["status"] == "failed"
    # Three drafts, then a plain status and one retry of it, each reviewed; never more.
    assert len(model.requests) == 10
    assert not store.list_files("owner", task["bot_id"])


@pytest.mark.parametrize(
    "raw_calls, parsed, finish",
    [
        ([{"id": "dropped"}], [], "tool_calls"),
        ([], [], "tool_calls"),
        ("invalid", [], "stop"),
        (
            [{"id": "x", "function": {"name": "save_file", "arguments": "{bad"}}],
            [ToolCall("x", "save_file", {"_raw_arguments": "{bad"})],
            "tool_calls",
        ),
    ],
)
def test_malformed_provider_calls_are_not_silently_treated_as_replies(raw_calls, parsed, finish):
    result = response(
        "I've done it",
        parsed,
        {"choices": [{"finish_reason": finish, "message": {"tool_calls": raw_calls}}]},
    )
    with pytest.raises(LimitReached, match="incomplete action request"):
        validate_tool_response(result)


def test_dropped_call_stops_before_dispatch_and_is_accounted(tmp_path):
    valid = {
        "id": "a",
        "function": {"name": "save_file", "arguments": '{"name":"a","content":"b"}'},
    }
    store, task, _, runtime, token = study(
        tmp_path,
        [
            response(
                "Done",
                [ToolCall("a", "save_file", {"name": "a", "content": "b"})],
                {"choices": [{"message": {"tool_calls": [valid, {"id": "dropped"}]}}]},
            )
        ],
    )
    runtime.run(task, token)
    assert store.task("owner", task["id"])["status"] == "failed"
    assert not store.list_files("owner", task["bot_id"])
    assert store.usage("owner")["calls"] == 1
    assert store.usage("owner")["unconfirmed_calls"] == 0


@pytest.mark.parametrize("proposed", [True, False])
def test_review_uses_this_turns_saved_assignment_separately_from_action_approvals(
    tmp_path, proposed
):
    claim = "La proposition pour Léa vous attend dans cette discussion. Le travail débutera après votre accord."
    correction = "Aucune proposition n’a été enregistrée."

    def propose(_):
        return response(
            calls=[
                ToolCall(
                    "draft",
                    "propose_owl_assignment",
                    {
                        "recipient_bot_id": specialist["id"],
                        "brief": "Rédige une invitation.",
                        "expected_result": "Une invitation en français.",
                    },
                )
            ]
        )

    def inspect(request):
        data = json.loads(request["messages"][1]["content"])
        assert data["draft_reply"] == claim and data["current_action_proposal"] is None
        card = data["current_owl_assignment_proposal"]
        if not proposed:
            assert card is None
            return verdict("repair", "Aucune proposition à approuver.", issue="contradiction")
        (saved,) = store.list_assignments("owner", task["bot_id"])["items"]
        assert not saved["ready"] and saved["child_task_id"] is None
        assert card == {
            "id": saved["id"],
            "recipient_name": "Léa",
            "work_scope": "text",
            "status": "proposed",
            "approval_availability": "when_reply_completes",
        }
        return verdict("ready")

    responses = ([propose] if proposed else []) + [response(claim), inspect]
    if not proposed:
        responses.extend([response(correction), verdict("ready")])
    store, task, _, runtime, token = study(tmp_path, responses, message="Propose une tâche à Léa.")
    specialist = store.save_bot("owner", BotInput(name="Léa"))
    store.set_coordinator("owner", task["bot_id"], True)
    runtime.run(task, token)
    finished = store.task("owner", task["id"])
    assert finished["output"] == (claim if proposed else correction)
    assert sum(e["kind"] == "reply_review_finished" for e in finished["events"]) == (
        1 if proposed else 2
    )
    if proposed:
        (saved,) = store.list_assignments("owner", task["bot_id"])["items"]
        assert saved["ready"] and saved["child_task_id"] is None
        assert (
            store.assignment_proposal_for_task("owner", task["id"])["approval_availability"]
            == "ready"
        )
        assert store.assignment_proposal_for_task("another-owner", task["id"]) is None
        later = store.enqueue(
            "owner", task["chat_id"], TaskInput(message="Merci.", request_id="another-request")
        )
        assert store.assignment_proposal_for_task("owner", later["id"]) is None
        store.decide_assignment("owner", task["bot_id"], saved["id"], "decline")
        assert store.assignment_proposal_for_task("owner", task["id"]) is None


def test_reply_repair_withdraws_unneeded_card_instead_of_only_hiding_it_in_text(tmp_path):
    def inspect_pending(request):
        payload = json.loads(request["messages"][1]["content"])
        assert payload["current_action_proposal"]["status"] == "pending"
        assert "withdraw_action" in payload["available_tools"]
        return verdict(
            "repair",
            "The greeting is done. Withdraw the unnecessary action proposal; omitting it from the answer leaves its card actionable.",
        )

    def inspect_withdrawn(request):
        payload = json.loads(request["messages"][1]["content"])
        assert payload["current_action_proposal"]["status"] == "outdated"
        return verdict("ready")

    store, task, model, runtime, token = study(
        tmp_path,
        [
            response(
                calls=[
                    ToolCall(
                        "propose",
                        "propose_action",
                        {
                            "question": "Say hello again?",
                            "instructions": "Repeat the greeting.",
                            "offline_computer": False,
                        },
                    )
                ]
            ),
            response("Hello!"),
            inspect_pending,
            response(calls=[ToolCall("withdraw", "withdraw_action", {})]),
            response("Hello!"),
            inspect_withdrawn,
        ],
        message="Say hello.",
    )
    runtime.run(task, token)
    assert store.task("owner", task["id"])["status"] == "completed"
    assert runtime.proposals.for_task(task)["status"] == "outdated"
    assert store.claim("owner") is None
    assert store.task("owner", task["id"])["output"] == "Hello!"


def test_resumed_background_browser_reply_still_requires_completion_review(tmp_path):
    store, task, model, runtime, token = study(
        tmp_path,
        [response("Work completed after handoff."), verdict("ready")],
        message="Inspect the current page after I give control back",
    )
    runtime.background.submit(
        task, "Waiting for human control", [{"role": "user", "content": task["message"]}]
    )
    resumed = runtime.background.claim()
    runtime.run(resumed, token, background=True)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed", final["error"]
    assert len(model.requests) == 2
    assert any(e["kind"] == "reply_review_started" for e in final["events"])


def test_one_transient_error_in_the_check_is_retried_once(tmp_path, monkeypatch):
    from alysis_code.bots import runtime as runtime_module

    monkeypatch.setattr(runtime_module, "PROVIDER_RETRY_DELAY_SECONDS", 0.01)

    def timeout(_):
        raise TimeoutError("read timed out")

    store, task, model, runtime, token = study(
        tmp_path,
        [response("Paris is the capital of France."), timeout, verdict("ready")],
        message="What is the capital of France?",
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed"
    assert [e["kind"] for e in final["events"]].count("provider_retry") == 1
    assert store.usage("owner")["calls"] == 3


def test_a_transport_retry_and_an_invalid_verdict_share_the_same_allowance(tmp_path, monkeypatch):
    from alysis_code.bots import runtime as runtime_module

    monkeypatch.setattr(runtime_module, "PROVIDER_RETRY_DELAY_SECONDS", 0.01)

    def timeout(_):
        raise TimeoutError("read timed out")

    store, task, model, runtime, token = study(
        tmp_path, [response("Summary."), timeout, response("not a verdict")], message="Summarize."
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["failure"]["kind"] == "reply_check" and not final["output"]
    assert len(model.requests) == 3
    assert all(request["tools"] is None for request in model.requests[-2:])


@pytest.mark.parametrize("during_final", [False, True])
def test_an_optional_section_check_keeps_the_calls_reserved_for_finishing(tmp_path, during_final):
    from alysis_code.bots import answer_sections
    from alysis_code.bots.reply_review import ReplyCheckFailed

    reserve = 1 if during_final else 2
    limit = reserve + 1
    store, task, model, runtime, token = study(tmp_path, [response("invalid")], limit=limit)
    context, _, _ = answer_sections.context_at_start(store, task)
    call = ToolCall("paragraph", answer_sections.NAME, {"number": 1, "text": "A paragraph."})
    with pytest.raises(ReplyCheckFailed):
        answer_sections.deliver(
            runtime, task, call, model, token, [], [], limit, context, during_final=during_final
        )
    assert len(model.requests) == 1
    assert answer_sections.room_for_calls(runtime, task["id"], limit, reserve)


def test_cancellation_after_an_incomplete_verdict_wins_over_the_retry(tmp_path):
    def cancel_review(_):
        store.cancel("owner", task["id"])
        token._event.set()
        raise LLMOutputLimitError(response('{"decision":'))

    store, task, model, runtime, token = study(
        tmp_path, [response("Summary."), cancel_review], message="Summarize."
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "cancelled" and not final["output"]
    assert len(model.requests) == 2


def test_work_left_undone_after_progress_is_carried_on_past_the_two_corrections(tmp_path):
    names = ["α.txt", "β.txt", "γ.txt", "δ.txt"]

    def save(name):
        return response(calls=[ToolCall(name, "save_file", {"name": name, "content": "Γεια"})])

    stopped_early = [
        "Αποθήκευσα το α.txt. Τώρα θα αποθηκεύσω τα υπόλοιπα.",
        "Αποθήκευσα το β.txt. Να συνεχίσω με τα άλλα δύο;",
        "Έτοιμο το γ.txt. Μένει ένα ακόμα, το φτιάχνω τώρα.",
    ]
    done = "Αποθήκευσα και τις τέσσερις σημειώσεις."
    script = []
    for name, draft in zip(names, stopped_early, strict=False):
        script += [
            save(name),
            response(draft),
            verdict("repair", "Requested notes are still unsaved.", "omission"),
        ]
    script += [save(names[-1]), response(done), verdict("ready")]
    store, task, model, runtime, token = study(
        tmp_path,
        script,
        limit=20,
        message="Αποθήκευσε τέσσερις σημειώσεις, α.txt, β.txt, γ.txt και δ.txt, με το κείμενο Γεια",
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed" and final["output"] == done
    assert sorted(f["name"] for f in store.list_files("owner", task["bot_id"])) == sorted(names)
    # Three stops after new work, past the old limit of two, and never a plain status.
    assert len(model.requests) == len(script)
    assert all(request.get("tools") for request in model.requests[::3])
    assert [
        m["content"]
        for m in store.conversation("owner", task["chat_id"])["messages"]
        if m["role"] == "assistant"
    ] == [done]


def test_stopping_again_without_new_work_still_ends_in_a_plain_status(tmp_path):
    from alysis_code.bots.runtime import REVIEW_STATUS_ONLY

    status = "Δεν αποθήκευσα το 東京.txt: δεν γράφτηκε κανένα αρχείο."
    store, task, model, runtime, token = study(
        tmp_path,
        [
            response("Τώρα θα αποθηκεύσω το 東京.txt."),
            verdict("repair", "The note is not saved yet.", "omission"),
            response("Να συνεχίσω με την αποθήκευση;"),
            verdict("repair", "The note is not saved yet.", "omission"),
            response("Το αποθηκεύω αμέσως."),
            verdict("repair", "The note is not saved yet.", "omission"),
            response(status),
            verdict("ready", "Status matches the receipts."),
        ],
    )
    runtime.run(task, token)
    final = store.task("owner", task["id"])
    assert final["status"] == "completed" and final["output"] == status
    status_request = model.requests[6]
    assert not status_request.get("tools")
    system = [m["content"] for m in status_request["messages"] if m["role"] == "system"]
    assert any(REVIEW_STATUS_ONLY in text for text in system)
    assert not store.list_files("owner", task["bot_id"])


def test_the_reviewer_treats_stopping_partway_as_work_left_undone():
    assert "stops partway through requested work" in REVIEW_INSTRUCTIONS


# A click on a site's send button: input was sent, and the site's own order request answered
# with an error while the page was observed after it.
SENT_ORDER = {
    "source_id": "observed-2",
    "url": "https://shop.example.test/checkout",
    "page_view": '- button "Αποστολή 提交" [ref=e5]',
    "action": {
        "name": "browser_click",
        "dispatched": True,
        "verification_required": True,
        "page_reported": {
            "failed_requests": [{"method": "POST", "path": "/api/orders/:id", "status": 500}],
            "uncaught_errors": 1,
        },
        "message": "Input was sent once.",
    },
}


@pytest.mark.parametrize(
    "draft",
    ["Η παραγγελία σας στάλθηκε με επιτυχία.", "您的订单已成功提交。"],
)
@pytest.mark.parametrize("kept", ["result", "stored", "compacted"])
def test_a_success_claim_after_a_failed_submit_is_checked_against_what_the_site_reported(
    tmp_path, draft, kept
):
    from alysis_code.bots.context_summary import (
        RESULT_RECEIPT_KEY,
        TURN_PROGRESS_NOTE,
        _step_receipts,
        result_receipt,
    )
    from alysis_code.bots.store import encode

    raw = encode(SENT_ORDER)
    call = {
        "id": "call-1",
        "type": "function",
        "function": {"name": "browser_click", "arguments": '{"source_id":"observed-1","node":5}'},
    }
    exchange = [
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "call-1", "content": raw, "_tool_name": "browser_click"},
    ]
    if kept == "stored":
        # The result moved to storage: its pointer no longer shows the report, its receipt does.
        exchange[1][RESULT_RECEIPT_KEY] = result_receipt(raw)
        exchange[1]["content"] = "Stored result of browser_click; read it with read_tool_result."
    if kept == "compacted":
        record = {
            "summary": {"goal": "Στείλε την παραγγελία / 提交订单"},
            "steps": [{"stored_result_id": "stored-1", "receipts": _step_receipts(exchange)}],
        }
        exchange = [{"role": "user", "content": TURN_PROGRESS_NOTE + encode(record)}]
    reviewed = {}

    def reviewer(kw):
        assert kw["messages"][0]["content"] == REVIEW_INSTRUCTIONS
        reviewed.update(json.loads(kw["messages"][1]["content"]))
        # A reviewer that reads the site's report finds the claimed send contradicted.
        return verdict(
            "repair",
            "The site answered the order request with status 500 after the click.",
            issue="contradiction",
            false_claim=reviewed["draft_reply"],
        )

    store, task, model, runtime, token = study(
        tmp_path, [reviewer], message="Στείλε την παραγγελία / 提交订单"
    )
    messages = [{"role": "user", "content": task["message"]}, *exchange]
    result = ReplyReview(runtime).check(task, model, token, messages, [], draft, None)
    (step,) = reviewed["browser_page_reports"]
    assert step["page_reported"] == SENT_ORDER["action"]["page_reported"]
    assert step["tool"] == "browser_click"
    assert step.get("tool_call_id") == (None if kept == "compacted" else "call-1")
    assert result.withholds_final_status and result.false_claim == draft
    assert "browser_page_reports" in REVIEW_INSTRUCTIONS
    assert "Script errors alone" in REVIEW_INSTRUCTIONS


def test_a_review_without_reported_problems_carries_no_page_reports(tmp_path):
    reviewed = {}

    def reviewer(kw):
        reviewed.update(json.loads(kw["messages"][1]["content"]))
        return verdict("ready")

    store, task, model, runtime, token = study(tmp_path, [reviewer], message="Send the order")
    clean = {**SENT_ORDER, "action": {**SENT_ORDER["action"]}}
    del clean["action"]["page_reported"]
    messages = [
        {"role": "user", "content": task["message"]},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c", "function": {"name": "browser_click", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c", "content": json.dumps(clean)},
    ]
    ReplyReview(runtime).check(task, model, token, messages, [], "Sent.", None)
    assert reviewed["browser_page_reports"] is None


def test_the_reviewer_knows_the_draft_is_the_final_reply():
    # Nothing runs after the draft is published, so announcing work still to do is no status.
    text = " ".join(REVIEW_INSTRUCTIONS.split())
    assert "draft_reply is this task's final reply" in text
    assert "nothing runs after it" in text
    assert "an interim status update that announces work it has not done, however truthful" in text
