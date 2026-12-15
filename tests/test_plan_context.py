from __future__ import annotations

from alysis_code.agent.llm_calls import TOOL_CONTEXT_MESSAGE_KEY, without_host_message_keys
from alysis_code.agent.plan_context import (
    HOST_CONTEXT_KEY,
    PLAN_REMINDER_MIN_ROUNDS,
    PLAN_REMINDER_ROUNDS,
    PLAN_REMINDER_TOKENS,
    PlanReminderPolicy,
    is_plan_message,
    plan_block,
    plan_message,
    plan_reminder,
    plan_turn_line,
)
from alysis_code.agent.plan_state import PlanState, apply_update
from alysis_code.compaction.spans import is_user_message

GREEK = apply_update(
    PlanState(),
    {
        "items": [
            {"text": "Διάβασε τον αναλυτή ημερομηνιών", "status": "completed"},
            {"text": "Διόρθωσε το σφάλμα ζώνης ώρας", "status": "in_progress"},
            {"text": "Πρόσθεσε δοκιμές"},
            {"text": "Μετονόμασε το module", "status": "cancelled"},
        ],
        "constraints": ["Μην αλλάξεις το δημόσιο API"],
    },
)


def test_the_full_block_puts_the_requirements_first_and_keeps_text_as_written():
    assert plan_block(GREEK) == "\n".join(
        [
            '<task_plan revision="1">',
            "Requirements you recorded from the user's messages:",
            "c1 Μην αλλάξεις το δημόσιο API",
            "Steps:",
            "1 [completed] Διάβασε τον αναλυτή ημερομηνιών",
            "2 [in_progress] Διόρθωσε το σφάλμα ζώνης ώρας",
            "3 [pending] Πρόσθεσε δοκιμές",
            "4 [cancelled] Μετονόμασε το module",
            "</task_plan>",
        ]
    )
    assert plan_block(PlanState()) is None


def test_a_plan_of_requirements_only_still_has_a_block():
    state = apply_update(PlanState(), {"constraints": ["Keep the public API"]})

    assert plan_block(state) == (
        '<task_plan revision="1">\n'
        "Requirements you recorded from the user's messages:\n"
        "c1 Keep the public API\n"
        "</task_plan>"
    )
    assert plan_reminder(state) is None
    assert plan_turn_line(state) is None


def test_the_reminder_lists_only_unfinished_steps():
    reminder = plan_reminder(GREEK)

    assert reminder == "\n".join(
        [
            '<task_plan revision="1" part="unfinished">',
            "2 [in_progress] Διόρθωσε το σφάλμα ζώνης ώρας",
            "3 [pending] Πρόσθεσε δοκιμές",
            "</task_plan>",
            "1 of 3 steps done. If the plan no longer matches the work, update it.",
        ]
    )
    done = apply_update(
        GREEK, {"mark": [{"id": "2", "status": "completed"}, {"id": "3", "status": "completed"}]}
    )
    assert plan_reminder(done) is None


def test_the_turn_line_names_the_step_in_progress():
    assert plan_turn_line(GREEK) == (
        "Plan revision 1: 1 of 3 steps done. In progress: 2 Διόρθωσε το σφάλμα ζώνης ώρας. "
        "If this message changes the task, update the plan."
    )
    waiting = apply_update(GREEK, {"mark": [{"id": "2", "status": "completed"}]})
    assert plan_turn_line(waiting) == (
        "Plan revision 2: 2 of 3 steps done. If this message changes the task, update the plan."
    )


def test_a_plan_message_is_the_hosts_own_and_never_reaches_a_provider_marked():
    message = plan_message(plan_block(GREEK))

    assert HOST_CONTEXT_KEY == TOOL_CONTEXT_MESSAGE_KEY
    # The compactor keeps the user's own words as pins; this message is not one of them.
    assert is_user_message(message) is False
    assert without_host_message_keys([message]) == [{"role": "user", "content": message["content"]}]
    assert is_plan_message(message)
    assert is_plan_message(plan_message(plan_reminder(GREEK)))
    assert not is_plan_message({"role": "user", "content": "<task_plan> typed by the user"})
    assert not is_plan_message({"role": "assistant", "content": plan_block(GREEK)})
    assert not is_plan_message("not a message")


def _due_rounds(policy: PlanReminderPolicy, tokens_per_round: list[int]) -> list[int]:
    return [
        index
        for index, tokens in enumerate(tokens_per_round, start=1)
        if policy.after_tool_round(GREEK, plan_tool_called=False, appended_tokens=tokens)
    ]


def test_the_reminder_rule_uses_three_named_constants():
    assert (PLAN_REMINDER_ROUNDS, PLAN_REMINDER_TOKENS, PLAN_REMINDER_MIN_ROUNDS) == (8, 20_000, 4)


def test_small_rounds_get_a_reminder_after_the_round_count_and_not_again_until_the_next():
    policy = PlanReminderPolicy()
    due = [
        policy.after_tool_round(GREEK, plan_tool_called=False, appended_tokens=300)
        for _ in range(PLAN_REMINDER_ROUNDS * 2)
    ]

    assert [index for index, text in enumerate(due, start=1) if text] == [
        PLAN_REMINDER_ROUNDS,
        PLAN_REMINDER_ROUNDS * 2,
    ]
    assert due[PLAN_REMINDER_ROUNDS - 1] == plan_reminder(GREEK)


def test_fat_rounds_get_a_reminder_once_enough_text_piled_up_but_never_before_the_minimum():
    # One round of 30,000 tokens is already past the token limit, but four rounds must pass.
    assert _due_rounds(PlanReminderPolicy(), [30_000] * 8) == [PLAN_REMINDER_MIN_ROUNDS, 8]
    # 6,000 tokens a round reaches 20,000 in the fourth round.
    assert _due_rounds(PlanReminderPolicy(), [6_000] * 6) == [4]
    # 4,000 tokens a round reaches 20,000 in the fifth.
    assert _due_rounds(PlanReminderPolicy(), [4_000] * 6) == [5]


def test_calling_the_tool_or_seeing_a_block_restarts_the_count():
    policy = PlanReminderPolicy(rounds=3, min_rounds=1)
    assert policy.after_tool_round(GREEK, plan_tool_called=False) is None
    assert policy.after_tool_round(GREEK, plan_tool_called=False) is None
    assert policy.after_tool_round(GREEK, plan_tool_called=True) is None
    assert policy.after_tool_round(GREEK, plan_tool_called=False) is None
    policy.seen()
    assert policy.after_tool_round(GREEK, plan_tool_called=False) is None
    assert policy.after_tool_round(GREEK, plan_tool_called=False) is None
    assert policy.after_tool_round(GREEK, plan_tool_called=False) == plan_reminder(GREEK)


def test_no_reminder_without_unfinished_steps():
    policy = PlanReminderPolicy(rounds=1, min_rounds=1)

    assert policy.after_tool_round(PlanState(), plan_tool_called=False) is None
    done = apply_update(PlanState(), {"items": [{"text": "Fix it", "status": "completed"}]})
    assert policy.after_tool_round(done, plan_tool_called=False) is None
