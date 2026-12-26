"""An owl's mail step on the host's own Email server: the host's receipt confirms it happened."""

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
from alysis_code.mcp.manager import _sanitize_alias_part
from alysis_code.owls_failures import ErrorCause
from alysis_code.person_request import every_turn_grant, own_computer_grant

PROFILE = OwlProfile("main", "Alysis Owl", general_assistant=True)
GRANT = own_computer_grant({"owlHostActions": ["agents", "data", "email"]})
# A turn the host starts itself: a routine, or work another owl handed on.
HOST_STARTED = every_turn_grant({"computer": True}, ["agents", "data", "email"])
STEPS = [
    ("EMAIL_SEND_MESSAGE", "messageSent", {"to": ["eleni@example.org"], "subject": "Σύνοψη"}),
    ("EMAIL_SAVE_DRAFT", "draftSaved", {"subject": "Entwurf", "text": "Hallo zusammen"}),
    ("EMAIL_MOVE_MESSAGES", "messagesMoved", {"uids": [41, 42], "role": "junk"}),
    ("EMAIL_CHANGE_ADDRESS", "addressChanged", {"name": "basil"}),
]
ANSWER = "Έστειλα τη σύνοψη. Στα εισερχόμενα έχεις δύο νέα μηνύματα."


def _mail_tool(tool, structured, *, host=True, server="email", up_front=True):
    def run(_arguments):
        result = {"server_id": server, "tool_name": tool, "is_error": False}
        if structured is not None:
            result["structured_content"] = structured
        return result

    return ToolDef(
        f"mcp__{server}__{_sanitize_alias_part(tool, fallback='tool')}",
        "An Email tool.",
        {"type": "object", "properties": {}},
        run,
        {
            "tool_type": "mcp",
            "mcp_server_id": server,
            "mcp_tool_id": tool,
            "schema_up_front": host and up_front,
            **({"host_mcp_tool": tool} if host else {}),
        },
    )


def _receipts(tmp_path, tool, arguments, *, grant=GRANT):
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
    calls = iter([ToolCall(id="mail", name=tool.name, arguments=arguments)])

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
        session.tools[tool.name] = tool
        assert session.run_turn("Στείλε τη σύνοψη και πες μου τι νέο έχει το inbox.") == 0
    finally:
        session.close()
    return [
        (event["payload"].get("host_receipt") or {}).get("kind")
        for event in events
        if event["type"] == "owl_tool_receipt"
    ]


@pytest.mark.parametrize(("tool", "kind", "arguments"), STEPS)
def test_the_hosts_receipt_confirms_its_mail_step(tmp_path, tool, kind, arguments):
    receipt = {"owlHostAction": {"kind": kind}}
    assert _receipts(tmp_path, _mail_tool(tool, receipt), arguments) == [kind]
    # An owl with many tools finds it through tool search: still the host's own tool.
    found = _mail_tool(tool, receipt, up_front=False)
    assert _receipts(tmp_path, found, arguments) == [kind]
    # It counts as much when nobody asked in the turn.
    mail = _mail_tool(tool, receipt)
    assert _receipts(tmp_path, mail, arguments, grant=HOST_STARTED) == [kind]
    unconfirmed = _mail_tool(tool, None)
    assert _receipts(tmp_path, unconfirmed, arguments, grant=HOST_STARTED) == [None]


@pytest.mark.parametrize(("tool", "kind", "arguments"), STEPS)
@pytest.mark.parametrize(
    "case",
    [
        "no receipt",
        "another step's receipt",
        "not the host's binding",
        "a displaced server",
        "not vouched for",
        "not the person's request",
    ],
)
def test_nothing_else_confirms_it(tmp_path, tool, kind, arguments, case):
    receipt = {"owlHostAction": {"kind": kind}}
    other = "messagesMoved" if kind != "messagesMoved" else "messageSent"
    mail, grant = {
        "no receipt": (_mail_tool(tool, None), GRANT),
        "another step's receipt": (_mail_tool(tool, {"owlHostAction": {"kind": other}}), GRANT),
        "not the host's binding": (_mail_tool(tool, receipt, host=False), GRANT),
        "a displaced server": (_mail_tool(tool, receipt, server="email-2"), GRANT),
        "not vouched for": (
            _mail_tool(tool, receipt),
            own_computer_grant({"owlHostActions": ["agents", "data"]}),
        ),
        "not the person's request": (_mail_tool(tool, receipt), None),
    }[case]
    assert _receipts(tmp_path, mail, arguments, grant=grant) == [None]


def _turn_end(tool, receipt):
    frames = []
    name = f"mcp__email__{tool}"
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    turn.start_step({"call_id": "mail", "name": name, "mcp_tool": name})
    if receipt is not None:
        turn.host_receipts["mail"] = receipt
    turn.finish_step({"call_id": "mail", "success": True})
    turn.answer_chunk(ANSWER)
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    return frames[-1]["event"]


@pytest.mark.parametrize(("tool", "kind", "_arguments"), STEPS)
def test_a_confirmed_mail_step_keeps_the_owls_reply(tool, kind, _arguments):
    end = _turn_end(tool, {"kind": kind})
    assert end["type"] == "turn.done"
    assert end["summary"] == ANSWER


@pytest.mark.parametrize(
    ("tool", "kind", "done"),
    [
        ("EMAIL_SEND_MESSAGE", "messageSent", "Sent the email"),
        ("EMAIL_SAVE_DRAFT", "draftSaved", "Saved the email draft"),
        ("EMAIL_MOVE_MESSAGES", "messagesMoved", "Moved the email"),
        ("EMAIL_CHANGE_ADDRESS", "addressChanged", "Changed the email address"),
    ],
)
def test_a_turn_that_ends_early_names_what_the_app_confirmed(tool, kind, done):
    # The model got too busy to go on after the step: the person still learns that the mail went
    # out. A step nobody confirmed keeps its general name.
    for receipt, said in (({"kind": kind}, done), (None, "Checked the next part")):
        frames = []
        name = f"mcp__email__{tool}"
        turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
        turn.start_step({"call_id": "mail", "name": name, "mcp_tool": name})
        if receipt is not None:
            turn.host_receipts["mail"] = receipt
        turn.finish_step({"call_id": "mail", "success": True})
        turn.fail(ErrorCause.PROVIDER_RATE_LIMITED)
        end = frames[-1]["event"]
        read = f"{end['reason']} {end.get('unchanged', '')}".strip()
        assert read.endswith(f"{said} before this ended.")
        # Trying again would send it twice, so it's offered only when nothing went out.
        assert end.get("retryable", False) is (receipt is None)


@pytest.mark.parametrize(("tool", "_kind", "_arguments"), STEPS)
def test_an_unconfirmed_mail_step_is_still_unverified(tool, _kind, _arguments):
    assert _turn_end(tool, None)["type"] != "turn.done"
