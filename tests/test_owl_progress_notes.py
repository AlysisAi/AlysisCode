"""An owl decides for itself how long its work takes: a long run of steps on its own computer, or
the same look taken again, brings no note into its context asking it to reassess or stop."""

from __future__ import annotations

from typing import Any

from alysis_code.agent.tool_repetition import (
    EXTERNAL_TOOL_PROGRESS_CHECKPOINT,
    EXTERNAL_TOOL_REASSESSMENT,
)
from alysis_code.agent_loop import ToolDef
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from tests.test_agent_loop_provider_behaviors import _ScriptedClient, _session

NAME = "mcp__computer__browser_observe"
OWN_COMPUTER = {"tool_type": "mcp", "mcp_server_id": "computer", "owl_own_computer": True}
NOTES = (EXTERNAL_TOOL_PROGRESS_CHECKPOINT, EXTERNAL_TOOL_REASSESSMENT)


def _run(tmp_path, *, owl: bool) -> tuple[list[dict[str, Any]], _ScriptedClient]:
    cfg = AppConfig(model="test-model")
    session = _session(tmp_path, cfg=cfg.for_owl() if owl else cfg, mode="auto")
    session.owl_turn_updates = owl
    ran: list[dict[str, Any]] = []

    def run(arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append(arguments)
        return {
            "server_id": "computer",
            "tool_name": "browser_observe",
            "is_error": False,
            "content": [{"type": "text", "text": f"Τμήμα {len(ran)} της σελίδας"}],
        }

    session.tools[NAME] = ToolDef(
        name=NAME,
        description="Read the current page of your own browser.",
        parameters={"type": "object", "properties": {"find": {"type": "string"}}},
        metadata=OWN_COMPUTER,
        run=run,
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    # Ten looks at different parts of a page, then the same look three times (a page that is
    # still changing), then the answer.
    looks = [{"find": f"ενότητα {i}"} for i in range(10)] + [{"find": "αποτέλεσμα"}] * 3
    client = _ScriptedClient(
        [
            LLMResponse(
                content="", tool_calls=[ToolCall(id=f"c{i}", name=NAME, arguments=look)], raw={}
            )
            for i, look in enumerate(looks)
        ]
        + [LLMResponse(content="Βρήκα το αποτέλεσμα.", tool_calls=[], raw={})]
    )
    session.client = client
    session.max_steps = len(looks) + 2
    try:
        session.run_turn("Διάβασε όλη τη σελίδα και πες μου το αποτέλεσμα.")
    finally:
        session.close()
    return ran, client


def _notes_seen(client: _ScriptedClient) -> set[str]:
    return {
        message["content"]
        for record in client.call_records
        for message in record["messages"]
        if message.get("content") in NOTES
    }


def test_an_owls_long_run_of_looks_brings_no_reassessment_note(tmp_path):
    ran, client = _run(tmp_path, owl=True)
    assert len(ran) == 13
    assert _notes_seen(client) == set()


def test_other_sessions_keep_their_reassessment_notes(tmp_path):
    ran, client = _run(tmp_path, owl=False)
    assert len(ran) == 13
    assert _notes_seen(client) == set(NOTES)
