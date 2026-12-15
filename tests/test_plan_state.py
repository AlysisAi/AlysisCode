from __future__ import annotations

import unicodedata

import pytest

from alysis_code.agent.plan_state import (
    HISTORY_BOUNDARY_EVENTS,
    MAX_CONSTRAINTS,
    MAX_ITEM_CHARS,
    MAX_PLAN_ITEMS,
    PLAN_UPDATED_EVENT,
    PlanState,
    PlanStatus,
    PlanUpdateError,
    apply_update,
    restore_plan_from_events,
)
from alysis_code.cli_impl.commands.chat_resume_helpers import (
    _CHAT_MODEL_HISTORY_BOUNDARY_EVENTS,
)
from alysis_code.session_store import SessionStore, read_session_events

GREEK_STEPS = [
    "Διάβασε τον αναλυτή ημερομηνιών",
    "Διόρθωσε το σφάλμα ζώνης ώρας",
    "Πρόσθεσε δοκιμές και για τις δύο μορφές",
]
GREEK_REQUIREMENT = "Μην αλλάξεις το δημόσιο API"


def _plan(*texts: str, constraints: list[str] | None = None) -> PlanState:
    args: dict = {"items": [{"text": text} for text in texts]}
    if constraints is not None:
        args["constraints"] = constraints
    return apply_update(PlanState(), args)


def test_a_new_plan_numbers_its_steps_and_starts_them_pending():
    state = _plan("Read the parser", "Fix the bug", "Add tests")

    assert state.revision == 1
    assert [(item.id, item.status) for item in state.items] == [
        ("1", PlanStatus.PENDING),
        ("2", PlanStatus.PENDING),
        ("3", PlanStatus.PENDING),
    ]
    assert state.next_id == 4
    assert (state.done, state.total, len(state.unfinished)) == (0, 3, 3)


def test_a_rewrite_keeps_the_ids_it_names_and_never_reuses_a_removed_one():
    state = _plan("Read the parser", "Fix the bug", "Add tests")
    state = apply_update(
        state,
        {
            "items": [
                {"id": "2", "text": "Fix the bug in both formats", "status": "in_progress"},
                {"text": "Update the changelog"},
                {"id": 3, "text": "Add tests"},
            ]
        },
    )

    assert [(item.id, item.text, item.status.value) for item in state.items] == [
        ("2", "Fix the bug in both formats", "in_progress"),
        ("4", "Update the changelog", "pending"),
        ("3", "Add tests", "pending"),
    ]
    # Step 1 left the plan; its id is not given to a new step.
    state = apply_update(state, {"items": [*_as_args(state), {"text": "Release"}]})
    assert [item.id for item in state.items] == ["2", "4", "3", "5"]


def _as_args(state: PlanState) -> list[dict]:
    return [{"id": item.id, "text": item.text, "status": item.status.value} for item in state.items]


def test_mark_changes_only_the_steps_it_names():
    state = _plan("Read the parser", "Fix the bug", "Add tests")
    state = apply_update(
        state,
        {
            "mark": [
                {"id": "1", "status": "completed"},
                {"id": "2", "status": "in_progress", "text": "Fix the timezone bug"},
            ]
        },
    )

    assert [(item.text, item.status.value) for item in state.items] == [
        ("Read the parser", "completed"),
        ("Fix the timezone bug", "in_progress"),
        ("Add tests", "pending"),
    ]
    assert state.revision == 2
    assert state.done == 1


def test_cancelled_steps_stay_visible_but_leave_the_count():
    state = _plan("Read the parser", "Rename the module")
    state = apply_update(state, {"mark": [{"id": "2", "status": "cancelled"}]})

    assert state.items[1].status is PlanStatus.CANCELLED
    assert (state.done, state.total) == (0, 1)
    assert [item.id for item in state.unfinished] == ["1"]


def _requirements(state: PlanState) -> list[tuple[str, str]]:
    return [(item.id, item.text) for item in state.constraints]


def test_a_new_requirement_is_added_and_never_drops_the_earlier_ones():
    state = _plan("Fix the bug", constraints=["Keep the public API", "Keep the public API"])
    assert _requirements(state) == [("c1", "Keep the public API")]

    state = apply_update(state, {"mark": [{"id": "1", "status": "in_progress"}]})
    assert _requirements(state) == [("c1", "Keep the public API")], "a field left out is kept"

    # The model heard one new requirement mid-task and sends only that one.
    state = apply_update(state, {"constraints": ["No new dependencies"]})
    assert _requirements(state) == [("c1", "Keep the public API"), ("c2", "No new dependencies")]
    assert [item.text for item in state.items] == ["Fix the bug"]

    # An exact repeat of a recorded requirement is ignored and gets no id.
    state = apply_update(state, {"constraints": ["Keep the public API"], "items": []})
    assert _requirements(state) == [("c1", "Keep the public API"), ("c2", "No new dependencies")]
    assert state.next_constraint_id == 3


def test_a_requirement_is_removed_only_by_its_id_and_ids_are_never_reused():
    state = _plan("Fix the bug", constraints=["Keep the public API", "Use tabs"])

    state = apply_update(state, {"remove_constraints": ["c1"]})
    assert _requirements(state) == [("c2", "Use tabs")]

    state = apply_update(state, {"constraints": ["Keep the public API"]})
    assert _requirements(state) == [("c2", "Use tabs"), ("c3", "Keep the public API")]

    # Removals apply first, so one call can replace a requirement the user changed.
    state = apply_update(state, {"remove_constraints": ["C2"], "constraints": ["Use spaces"]})
    assert _requirements(state) == [("c3", "Keep the public API"), ("c4", "Use spaces")]


def test_a_full_requirements_list_refuses_the_call_and_says_to_merge_or_remove():
    full = _plan("Fix the bug", constraints=[f"Requirement {n}" for n in range(MAX_CONSTRAINTS)])
    assert len(full.constraints) == MAX_CONSTRAINTS

    with pytest.raises(PlanUpdateError, match=r"full \(10\)\. Merge or remove one first"):
        apply_update(full, {"constraints": ["One more"]})
    with pytest.raises(PlanUpdateError, match="full"):
        apply_update(
            full, {"constraints": ["One more"], "mark": [{"id": "1", "status": "completed"}]}
        )

    replaced = apply_update(full, {"remove_constraints": ["c1"], "constraints": ["One more"]})
    assert replaced.constraints[-1].id == f"c{MAX_CONSTRAINTS + 1}"
    assert len(replaced.constraints) == MAX_CONSTRAINTS


def test_empty_steps_and_removing_every_requirement_clear_the_plan():
    state = _plan("Fix the bug", constraints=["Keep the public API"])
    state = apply_update(state, {"items": [], "remove_constraints": ["c1"]})

    assert state.is_empty
    assert state.revision == 2
    assert (state.next_id, state.next_constraint_id) == (2, 2)


def test_the_note_belongs_to_one_change():
    state = apply_update(
        _plan("Fix the bug"), {"constraints": ["Keep the API"], "note": "User asked"}
    )
    assert state.note == "User asked"
    state = apply_update(state, {"mark": [{"id": "1", "status": "completed"}]})
    assert state.note == ""


def test_text_in_any_script_is_kept_as_written_after_display_normalisation():
    decomposed = unicodedata.normalize("NFD", GREEK_STEPS[0])
    steps = [
        f"  {decomposed}\n",
        "把结果另存为表格",
        "أضف اختبارات للتنسيقين",
        "می‌خواهم نمودار را ببینم",  # a non-joiner is part of the spelling
    ]
    state = _plan(*steps, constraints=[GREEK_REQUIREMENT])

    assert [item.text for item in state.items] == [
        GREEK_STEPS[0],
        "把结果另存为表格",
        "أضف اختبارات للتنسيقين",
        "می‌خواهم نمودار را ببینم",
    ]
    assert _requirements(state) == [("c1", GREEK_REQUIREMENT)]


def test_limits_count_characters_the_same_in_every_script():
    at_limit = "α" * MAX_ITEM_CHARS
    assert _plan(at_limit).items[0].text == at_limit
    with pytest.raises(PlanUpdateError, match="longer than"):
        _plan("α" * (MAX_ITEM_CHARS + 1))


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        ("not an object", "must be an object"),
        ({"plan": [{"step": "x", "status": "pending"}]}, "Unknown field 'plan'"),
        ({"items": [{"text": "a"}], "mark": [{"id": "1", "status": "completed"}]}, "not both"),
        ({}, "Give items, mark, constraints or remove_constraints"),
        ({"note": "only a note"}, "Give items, mark, constraints or remove_constraints"),
        ({"constraints": []}, "Give items, mark, constraints or remove_constraints"),
        ({"items": [{"id": "9", "text": "a"}]}, "not in the plan"),
        ({"items": [{"id": "1", "text": "a"}, {"id": "1", "text": "b"}]}, "appears twice"),
        ({"items": [{"text": "a", "status": "done"}]}, "Status must be one of"),
        ({"items": [{"text": "a", "priority": "high"}]}, "Unknown field 'priority'"),
        ({"items": [{"content": "a"}]}, "Unknown field 'content'"),
        ({"items": [{"text": "   "}]}, "is empty"),
        ({"items": [{"text": 5}]}, "must be text"),
        ({"items": [{"text": "a‮b"}]}, "control characters"),
        ({"items": [{"text": "a\ud800b"}]}, "control characters"),
        ({"items": [{"text": "a"}] * (MAX_PLAN_ITEMS + 1)}, f"at most {MAX_PLAN_ITEMS}"),
        ({"items": "a, b"}, "must be a list"),
        ({"mark": []}, "non-empty list"),
        ({"mark": [{"id": "7", "status": "completed"}]}, "No step has id '7'"),
        ({"mark": [{"id": True, "status": "completed"}]}, "not a step id"),
        ({"mark": [{"id": "٣", "status": "completed"}]}, "not a step id"),
        ({"mark": [{"id": "1"}]}, "Give a status"),
        ({"mark": [{"id": "1", "status": "completed"}, {"id": 1, "status": "pending"}]}, "twice"),
        ({"constraints": "keep the API"}, "must be a list"),
        ({"constraints": [f"r{n}" for n in range(MAX_CONSTRAINTS)]}, f"full \\({MAX_CONSTRAINTS}"),
        ({"remove_constraints": "c1"}, "list of requirement ids"),
        ({"remove_constraints": ["c9"]}, "No requirement has id 'c9'. Ids in the plan: c1"),
        ({"remove_constraints": ["1"]}, "not a requirement id"),
        ({"remove_constraints": ["c١"]}, "not a requirement id"),
        ({"remove_constraints": ["c0"]}, "not a requirement id"),
        ({"remove_constraints": ["c1", "c1"]}, "appears twice"),
        ({"constraints": ["ok"], "note": "x" * 201}, "longer than 200"),
    ],
)
def test_an_invalid_update_is_refused_with_its_reason_and_changes_nothing(args, reason):
    before = _plan("Read the parser", constraints=["Keep the API"])

    with pytest.raises(PlanUpdateError, match=reason):
        apply_update(before, args)


def test_a_payload_round_trips_and_is_checked_again_when_read():
    state = apply_update(
        _plan(*GREEK_STEPS, constraints=[GREEK_REQUIREMENT]),
        {"mark": [{"id": "1", "status": "completed"}], "note": "Ο χρήστης το ζήτησε"},
    )
    payload = state.log_payload(source="model")

    assert PlanState.from_payload(payload) == state
    assert PlanState.from_payload(state.host_payload(source="model")) == state
    assert PlanState.from_payload({**payload, "version": 2}) is None
    assert PlanState.from_payload({**payload, "items": [{"id": "1", "text": "a‮b"}]}) is None
    assert PlanState.from_payload({**payload, "revision": True}) is None
    assert PlanState.from_payload("not a payload") is None
    # A next id that would reuse an id is raised past every id in the plan.
    assert PlanState.from_payload({**payload, "next_id": 2}).next_id == 4
    assert PlanState.from_payload({**payload, "next_constraint_id": 1}).next_constraint_id == 2
    for damaged in ([{"id": "1", "text": "a"}], [{"id": "c1"}], ["a plain string"]):
        assert PlanState.from_payload({**payload, "constraints": damaged}) is None
    twice = [{"id": "c1", "text": "a"}, {"id": "c1", "text": "b"}]
    assert PlanState.from_payload({**payload, "constraints": twice}) is None


def test_the_last_plan_in_a_log_wins_and_a_cleared_conversation_has_none():
    first = _plan("Read the parser")
    second = apply_update(first, {"mark": [{"id": "1", "status": "completed"}]})
    event = lambda state: {"type": PLAN_UPDATED_EVENT, "payload": state.log_payload(source="model")}  # noqa: E731

    assert restore_plan_from_events([]) is None
    assert restore_plan_from_events([event(first), event(second)]) == second
    assert (
        restore_plan_from_events([event(first), {"type": "conversation_cleared", "payload": {}}])
        is None
    )
    assert (
        restore_plan_from_events(
            [event(first), {"type": "conversation_cleared", "payload": {}}, event(second)]
        )
        == second
    )
    damaged = {"type": PLAN_UPDATED_EVENT, "payload": {"revision": "three"}}
    assert restore_plan_from_events([event(first), damaged, "not an event"]) == first


def test_the_boundary_events_match_the_ones_resume_uses():
    assert HISTORY_BOUNDARY_EVENTS == _CHAT_MODEL_HISTORY_BOUNDARY_EVENTS


def test_a_greek_plan_comes_back_from_a_long_session_log_on_disk(tmp_path):
    store = SessionStore(
        enabled=True,
        sessions_dir=tmp_path / "sessions",
        session_id="plan-resume",
        cwd=str(tmp_path),
        repo_root=None,
    )
    store.append("user_message", {"content": GREEK_REQUIREMENT})
    state = _plan(*GREEK_STEPS, constraints=[GREEK_REQUIREMENT, "不要添加新的依赖"])
    store.append(PLAN_UPDATED_EVENT, state.log_payload(source="model"))
    # Far more than a resume replays: the plan is still read from the log, not from messages.
    for index in range(600):
        role = "user_message" if index % 2 == 0 else "assistant_message"
        store.append(role, {"content": f"μήνυμα {index}"})

    restored = restore_plan_from_events(read_session_events(store.path))

    assert restored == state
    assert [item.text for item in restored.items] == GREEK_STEPS
    assert _requirements(restored) == [("c1", GREEK_REQUIREMENT), ("c2", "不要添加新的依赖")]
