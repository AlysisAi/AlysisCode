"""An owl showing its own screen on the person's call: the host's receipt confirms the step."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent_loop import create_session
from alysis_code.bots.owl_system import OwlProfile, owl_system_prompt
from alysis_code.config import AppConfig
from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.llm.openai_compat import LLMResponse
from alysis_code.llm.types import ToolCall
from alysis_code.person_request import own_computer_grant

SHOW = "mcp__agents__show_screen"
PROFILE = OwlProfile("main", "Alysis Owl", general_assistant=True)
SHOWN = {"owlHostAction": {"kind": "callScreen", "showing": True}}
ANSWER = "Τώρα βλέπεις την οθόνη μου."


def _show_screen(structured, *, host=True, server="agents", up_front=True):
    def run(_arguments):
        result = {"server_id": server, "tool_name": "show_screen", "is_error": False}
        if structured is not None:
            result["structured_content"] = structured
        return result

    return ToolDef(
        SHOW,
        "Show your own computer's screen on the person's call.",
        {"type": "object", "properties": {"show": {"type": "boolean"}}},
        run,
        {
            "tool_type": "mcp",
            "mcp_server_id": server,
            "schema_up_front": host and up_front,
            **({"host_mcp_tool": "show_screen"} if host else {}),
        },
    )


def _receipts(tmp_path, tool, *, show=True, grant=None):
    events = []
    surface = ProtocolEventSurface(
        context=EventContext(session_id="test", job_id="job"), emit=events.append, stream_reset=True
    )
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only", stream=False).for_owl(),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=4,
        no_log=True,
        api_key_override="fixture",
        verification_enabled=False,
        trusted_system_prompt_override=owl_system_prompt(PROFILE),
        surface=surface,
    )
    calls = iter([ToolCall(id="show", name=SHOW, arguments={"show": show})])

    def chat(**_kwargs):
        call = next(calls, None)
        return LLMResponse(
            content="" if call else ANSWER, tool_calls=[call] if call else [], raw={}
        )

    try:
        session.client = SimpleNamespace(model="test-model", temperature=0.1, chat=chat)
        session.owl_profile = PROFILE
        session.own_computer_grant = grant
        session.reply_check_enabled = False
        session.owl_turn_updates = True
        session.tools[SHOW] = tool
        assert session.run_turn("Δείξε μου την οθόνη σου.") == 0
    finally:
        session.close()
    return [
        (event["payload"].get("host_receipt") or {}).get("kind")
        for event in events
        if event["type"] == "owl_tool_receipt"
    ]


@pytest.mark.parametrize("grant", [None, own_computer_grant({"owlHostActions": ["agents"]})])
def test_the_hosts_receipt_confirms_showing_the_screen_in_a_room_or_the_persons_chat(
    tmp_path, grant
):
    assert _receipts(tmp_path, _show_screen(SHOWN), grant=grant) == ["callScreen"]
    # An owl with many tools finds it through tool search: still the host's own tool.
    assert _receipts(tmp_path, _show_screen(SHOWN, up_front=False), grant=grant) == ["callScreen"]
    stopped = {"owlHostAction": {"kind": "callScreen", "showing": False}}
    assert _receipts(tmp_path, _show_screen(stopped), show=False, grant=grant) == ["callScreen"]


@pytest.mark.parametrize(
    ("tool", "show"),
    [
        (_show_screen(None), True),
        (_show_screen({"owlHostAction": {"kind": "callScreen", "showing": False}}), True),
        (_show_screen({"owlHostAction": {"kind": "callScreen", "showing": "yes"}}), True),
        (_show_screen({"owlHostAction": {"kind": "memory"}}), True),
        (_show_screen(SHOWN, host=False), True),
        (_show_screen(SHOWN, server="agents-2"), True),
        (_show_screen(SHOWN), "yes"),
    ],
)
def test_nothing_else_confirms_it(tmp_path, tool, show):
    assert _receipts(tmp_path, tool, show=show) == [None]


def _turn_end(receipt):
    frames = []
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    turn.start_step({"call_id": "show", "name": SHOW, "mcp_tool": SHOW})
    if receipt is not None:
        turn.host_receipts["show"] = receipt
    turn.finish_step({"call_id": "show", "success": True})
    turn.answer_chunk(ANSWER)
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    return frames[-1]["event"]


def test_a_confirmed_screen_keeps_the_owls_reply():
    end = _turn_end({"kind": "callScreen"})
    assert end["type"] == "turn.done"
    assert end["summary"] == ANSWER


def test_an_unconfirmed_screen_is_still_unverified():
    assert _turn_end(None)["type"] != "turn.done"
