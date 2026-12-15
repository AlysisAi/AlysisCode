from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator

from alysis_code.agent.plan_state import (
    MAX_CONSTRAINT_CHARS,
    MAX_CONSTRAINTS,
    MAX_ITEM_CHARS,
    MAX_PLAN_ITEMS,
    PLAN_UPDATED_EVENT,
    PlanState,
    PlanStatus,
    apply_update,
)
from alysis_code.agent.plan_tool import (
    PLAN_TOOL_ENV,
    PLAN_TOOL_NAME,
    PLAN_TOOL_PARAMETERS,
    PLAN_TOOL_RESULT_MAX_CHARS,
    PlanStore,
    plan_tool_def,
    plan_tool_defs,
    plan_tool_enabled,
    plan_tool_offered,
)
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.cli_impl.tui.surface import TuiSurface
from alysis_code.cli_impl.tui.transcript import TuiTranscript
from alysis_code.config import AppConfig
from alysis_code.llm.anthropic_messages import _anthropic_tool_from_chat_tool
from alysis_code.llm.gemini_generate_content import _gemini_function_declaration_from_chat_tool
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_store import SessionStore, SessionStoreWriteError, read_session_events

GREEK_PLAN = {
    "items": [
        {"text": "Διάβασε τον αναλυτή ημερομηνιών", "status": "completed"},
        {"text": "Διόρθωσε το σφάλμα ζώνης ώρας", "status": "in_progress"},
        {"text": "Πρόσθεσε δοκιμές"},
    ],
    "constraints": ["Μην αλλάξεις το δημόσιο API"],
}


class _Log:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def __call__(self, event_type: str, payload: dict) -> str:
        self.events.append({"type": event_type, "payload": json.loads(json.dumps(payload))})
        return f"s:{len(self.events)}"


def _session_store(tmp_path, *, enabled: bool) -> SessionStore:
    return SessionStore(
        enabled=enabled,
        sessions_dir=tmp_path / "sessions",
        session_id="plan",
        cwd=str(tmp_path),
        repo_root=None,
    )


# The setting ---------------------------------------------------------------------------------


def test_the_setting_is_off_by_default_and_then_no_tool_is_offered(tmp_path):
    enabled = plan_tool_enabled(AppConfig(), environ={})

    assert enabled is False
    assert plan_tool_defs(enabled=enabled, store=PlanStore(record=_Log())) == []

    surface = TuiSurface(TuiTranscript())
    tools = build_tools(
        root=tmp_path,
        console=None,
        surface=surface,
        store=_session_store(tmp_path, enabled=False),
        mode="auto",
        yes=True,
        non_interactive=True,
        runtime_kind="interactive_chat",
    )
    assert tools, "the session still has its ordinary tools"
    assert PLAN_TOOL_NAME not in tools


@pytest.mark.parametrize(
    ("environ", "configured", "expected"),
    [
        ({PLAN_TOOL_ENV: "on"}, False, True),
        ({PLAN_TOOL_ENV: " TRUE "}, False, True),
        ({PLAN_TOOL_ENV: "off"}, True, False),
        ({PLAN_TOOL_ENV: "maybe"}, True, True),
        ({PLAN_TOOL_ENV: "maybe"}, False, False),
        ({}, True, True),
    ],
)
def test_the_environment_override_wins_over_the_config(environ, configured, expected):
    class Config:
        plan_tool_enabled = configured

    assert plan_tool_enabled(Config(), environ=environ) is expected


def test_only_top_level_conversations_and_runs_get_the_tool():
    offered = dict(enabled=True, subagent_depth=0, sensitive_media=False)

    assert plan_tool_offered(**offered, runtime_kind=RuntimeKind.INTERACTIVE_CHAT)
    assert plan_tool_offered(**offered, runtime_kind="one_shot")
    assert not plan_tool_offered(**offered, runtime_kind=RuntimeKind.SUBAGENT)
    assert not plan_tool_offered(**offered, runtime_kind="not a kind")
    assert not plan_tool_offered(**{**offered, "subagent_depth": 1}, runtime_kind="one_shot")
    assert not plan_tool_offered(**{**offered, "sensitive_media": True}, runtime_kind="one_shot")
    assert not plan_tool_offered(**{**offered, "enabled": False}, runtime_kind="one_shot")


# The schema ----------------------------------------------------------------------------------


def _closed_objects(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            yield schema
        for value in schema.values():
            yield from _closed_objects(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _closed_objects(value)


def test_the_schema_is_plain_closed_and_matches_the_statuses():
    Draft202012Validator.check_schema(PLAN_TOOL_PARAMETERS)
    # One provider refuses a top-level union, which once broke every call.
    assert not {"anyOf", "oneOf", "allOf", "not"} & set(PLAN_TOOL_PARAMETERS)
    assert "required" not in PLAN_TOOL_PARAMETERS
    assert all(
        obj.get("additionalProperties") is False for obj in _closed_objects(PLAN_TOOL_PARAMETERS)
    )
    properties = PLAN_TOOL_PARAMETERS["properties"]
    statuses = [status.value for status in PlanStatus]
    assert properties["items"]["items"]["properties"]["status"]["enum"] == statuses
    assert properties["mark"]["items"]["properties"]["status"]["enum"] == statuses
    assert properties["items"]["maxItems"] == MAX_PLAN_ITEMS
    assert properties["items"]["items"]["properties"]["text"]["maxLength"] == MAX_ITEM_CHARS
    assert properties["constraints"]["maxItems"] == MAX_CONSTRAINTS
    assert properties["constraints"]["items"]["maxLength"] == MAX_CONSTRAINT_CHARS
    Draft202012Validator(PLAN_TOOL_PARAMETERS).validate(GREEK_PLAN)


def test_the_tool_converts_for_three_provider_families():
    openai_tool = plan_tool_def(PlanStore(record=_Log())).as_openai_tool()
    json.dumps(openai_tool)

    assert openai_tool["function"]["name"] == PLAN_TOOL_NAME
    assert openai_tool["function"]["parameters"]["properties"]["mark"]["items"]["required"] == [
        "id",
        "status",
    ]
    anthropic_tool = _anthropic_tool_from_chat_tool(openai_tool)
    assert anthropic_tool["name"] == PLAN_TOOL_NAME
    assert anthropic_tool["input_schema"]["type"] == "object"
    gemini_tool = _gemini_function_declaration_from_chat_tool(openai_tool)
    assert gemini_tool["name"] == PLAN_TOOL_NAME
    json.dumps([anthropic_tool, gemini_tool])


def test_the_result_is_exempt_from_offload_through_the_existing_metadata():
    metadata = plan_tool_def(PlanStore(record=_Log())).metadata

    assert metadata["host_owned"] is True
    assert metadata["offload_exempt"] is True
    assert metadata["bounded_output_max_chars"] == PLAN_TOOL_RESULT_MAX_CHARS
    assert metadata["eager_schema"] is True


# The store -----------------------------------------------------------------------------------


def test_a_change_is_logged_before_it_takes_effect_and_the_result_names_ids_only():
    log = _Log()
    seen_by_log: list[int] = []
    store = PlanStore(
        record=lambda kind, payload: seen_by_log.append(store.state.revision) or log(kind, payload)
    )

    result = store.update(GREEK_PLAN)

    assert result == {
        "ok": True,
        "revision": 1,
        "status": {"1": "completed", "2": "in_progress", "3": "pending"},
        "done": 1,
        "total": 3,
        "constraint_ids": ["c1"],
        "added_constraint_ids": ["c1"],
    }
    assert seen_by_log == [0], "the log is written while the old plan is still current"
    assert [event["type"] for event in log.events] == [PLAN_UPDATED_EVENT]
    assert PlanState.from_payload(log.events[0]["payload"]) == store.state
    assert "Διάβασε" not in json.dumps(result, ensure_ascii=False)


def test_the_result_names_the_requirement_ids_so_one_can_be_removed_later():
    store = PlanStore(record=_Log())
    store.update(GREEK_PLAN)

    added = store.update(
        {"constraints": ["Πρόσθεσε δοκιμές για UTC", "Μην αλλάξεις το δημόσιο API"]}
    )
    assert added["constraint_ids"] == ["c1", "c2"]
    assert added["added_constraint_ids"] == ["c2"], "an exact repeat gets no new id"

    marked = store.update({"mark": [{"id": "3", "status": "in_progress"}]})
    assert marked["constraint_ids"] == ["c1", "c2"]
    assert "added_constraint_ids" not in marked

    removed = store.update({"remove_constraints": ["c1"]})
    assert removed["constraint_ids"] == ["c2"]


def test_a_full_requirements_list_is_refused_to_the_model_and_nothing_is_logged():
    log = _Log()
    store = PlanStore(record=log)
    store.update({"constraints": [f"Απαίτηση {n}" for n in range(MAX_CONSTRAINTS)]})

    result = store.update({"constraints": ["Μία ακόμη"]})

    assert result["error_code"] == "invalid_plan"
    assert "Merge or remove one first" in result["error"]
    assert len(log.events) == 1
    assert len(store.state.constraints) == MAX_CONSTRAINTS


def test_a_change_the_log_refuses_leaves_the_plan_as_it_was():
    def refuse(event_type, payload):
        raise SessionStoreWriteError("disk full")

    store = PlanStore(record=refuse)

    result = store.update(GREEK_PLAN)

    assert result["error_code"] == "plan_not_saved"
    assert store.state == PlanState()


def test_an_invalid_call_is_answered_with_its_reason_and_nothing_is_logged():
    log = _Log()
    store = PlanStore(record=log)
    store.update(GREEK_PLAN)

    result = store.update({"mark": [{"id": "9", "status": "completed"}]})

    assert result["error_code"] == "invalid_plan"
    assert "No step has id '9'" in result["error"]
    assert len(log.events) == 1
    assert store.state.revision == 1


def test_the_result_stays_small_for_the_largest_plan():
    store = PlanStore(record=_Log())
    largest = {
        "items": [{"text": "ω" * MAX_ITEM_CHARS, "status": "in_progress"}] * MAX_PLAN_ITEMS,
        "constraints": [
            f"{index} " + "ψ" * (MAX_CONSTRAINT_CHARS - 3) for index in range(MAX_CONSTRAINTS)
        ],
        "note": "ξ" * 200,
    }

    result = store.update(largest)

    assert result["ok"] is True
    assert (
        len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        < PLAN_TOOL_RESULT_MAX_CHARS
    )


def test_a_host_is_told_after_the_change_and_a_display_failure_does_not_undo_it():
    shown: list[tuple[int, str]] = []
    store = PlanStore(
        record=_Log(), notify=lambda state, source: shown.append((state.revision, source))
    )
    store.update(GREEK_PLAN)
    assert shown == [(1, "model")]

    def broken(state, source):
        raise RuntimeError("pipe closed")

    store = PlanStore(record=_Log(), notify=broken)
    result = store.update(GREEK_PLAN)
    assert result["ok"] is True
    assert result["shown"] is False
    assert store.state.revision == 1


def test_a_plan_survives_a_restart_through_the_session_log_on_disk(tmp_path):
    session_store = _session_store(tmp_path, enabled=True)
    store = PlanStore(record=session_store.append)
    store.update(GREEK_PLAN)
    store.update(
        {"mark": [{"id": "2", "status": "completed"}, {"id": "3", "status": "in_progress"}]}
    )

    log = _Log()
    shown: list[tuple[int, str]] = []
    reopened = PlanStore(
        record=log, notify=lambda state, source: shown.append((state.revision, source))
    )
    restored = reopened.restore(read_session_events(session_store.path))

    assert restored == store.state
    assert reopened.state == store.state
    assert [item.text for item in reopened.state.items][0] == "Διάβασε τον αναλυτή ημερομηνιών"
    # The same log: nothing is written again, and the host hears of it once the resume shows it.
    assert log.events == []
    assert shown == []
    assert reopened.show("resumed") == {}
    assert shown == [(2, "resumed")]


def test_a_plan_taken_from_another_session_is_recorded_in_the_new_log_first():
    source_plan = apply_update(PlanState(), GREEK_PLAN)
    log = _Log()
    store = PlanStore(record=log)

    store.adopt(source_plan)

    assert store.state == source_plan
    assert log.events[0]["payload"]["source"] == "resumed"
    assert PlanState.from_payload(log.events[0]["payload"]) == source_plan


def test_a_plan_the_new_log_refuses_is_not_taken():
    def refuse(event_type, payload):
        raise SessionStoreWriteError("disk full")

    store = PlanStore(record=refuse)

    with pytest.raises(SessionStoreWriteError):
        store.adopt(apply_update(PlanState(), GREEK_PLAN))
    assert store.state == PlanState()


def test_showing_the_plan_reports_a_display_failure_to_the_caller():
    def broken(state, source):
        raise RuntimeError("pipe closed")

    store = PlanStore(record=_Log(), notify=broken, initial=apply_update(PlanState(), GREEK_PLAN))

    assert store.show("resumed") == {"shown": False, "display_error": "RuntimeError"}
    assert PlanStore(record=_Log()).show("resumed") == {}


def test_clearing_the_conversation_forgets_the_plan():
    store = PlanStore(record=_Log())
    store.update(GREEK_PLAN)

    store.reset()

    assert store.state == PlanState()
