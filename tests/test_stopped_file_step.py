"""A file step that a stop ends is a stopped step, not a tool that failed."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from test_finish_facts import _Client, _Surface

from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.process_reaping import CommandCancelledError
from alysis_code.session_store import read_session_events

STATE = "Nothing was saved: σημειώσεις/τιμές.txt is as it was."


def _step(tmp_path, tool: str, arguments: dict[str, Any], failure: Exception):
    """What the log and the model get when ``tool`` ends with ``failure``."""
    root = tmp_path / "project"
    root.mkdir()
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only", web_search_mode="off"),
        root=root,
        mode="auto",
        yes=True,
        max_steps=4,
        no_log=False,
        api_key_override="fixture-key",
        surface=_Surface(),
        enable_compaction=False,
        verification_enabled=False,
        session_log_dir_override=tmp_path / "sessions",
    )

    def stopped(_arguments: dict[str, Any]) -> dict[str, Any]:
        raise failure

    session.tools[tool] = replace(session.tools[tool], run=stopped)
    session.client = _Client((tool, arguments), "OK")
    try:
        session.run_turn("Γράψε τις τιμές")
        [logged] = [
            event["payload"]
            for event in read_session_events(session.store.path)
            if event["type"] == "tool_result"
        ]
        [told] = [m["content"] for m in session.messages if m.get("role") == "tool"]
    finally:
        session.close()
    return logged["result"], told


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("fs_write", {"path": "σημειώσεις/τιμές.txt", "content": "900"}),
        ("fs_read", {"path": "价格.txt"}),
        ("search_rg", {"query": "τιμή"}),
    ],
)
def test_a_stopped_step_is_told_as_stopped_with_what_became_of_the_file(
    tmp_path, tool, arguments
) -> None:
    failure = CommandCancelledError("contained file worker")
    if tool == "fs_write":
        failure.add_note(STATE)
    result, told = _step(tmp_path, tool, arguments, failure)
    assert result["cancelled"] is True
    assert "Tool failed" not in told and "contained file worker" not in told
    if tool == "fs_write":
        assert STATE in result["error"] and STATE in told


def test_a_step_that_really_fails_still_says_so(tmp_path) -> None:
    result, _ = _step(tmp_path, "fs_read", {"path": "a.txt"}, OSError("δίσκος γεμάτος"))
    assert result["error"] == "Tool failed: δίσκος γεμάτος" and "cancelled" not in result
