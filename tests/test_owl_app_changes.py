"""After an allowed change in a connected app, or an allowed step of a tool server the person added,
the owl's answer reaches the person.

Neither gives the Engine a receipt, so the step counted as unverified for good and the answer was
replaced by "I couldn't verify the result or confirm whether anything changed", although the app had
said that it was done. What the app answered is something the owl saw, and no more than that.
"""

import json
from contextlib import closing

import pytest

from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.hub_apps import AnsweredHubStep
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.owls_failures import ErrorCause
from alysis_code.person_request import (
    OWL_HOST_ACTION_SERVERS,
    answered_outside,
    every_turn_grant,
    own_computer_grant,
)
from tests import test_owl_long_commands, test_owl_reads_apps_at_full_access
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_long_commands import _Host
from tests.test_owl_reads_apps_at_full_access import Mailbox, _run
from tests.test_owl_stream_recovery import _open, _terminal
from tests.test_owls_failures import _turn_event_validator

workspace = _workspace_fixture

CHANGES = [{"create": True}, {"readOnly": True, "update": True}, {"destructive": True}, {}]


@pytest.mark.parametrize("answer", ["It's in your calendar.", "Το έβαλα στο ημερολόγιό σου."])
@pytest.mark.parametrize("full_access", [True, False])
@pytest.mark.parametrize("hints", CHANGES)
def test_the_answer_after_an_allowed_change_in_an_app_shows(
    workspace, monkeypatch, hints, full_access, answer
):
    monkeypatch.setattr(test_owl_reads_apps_at_full_access, "ANSWER", answer)
    mailbox = Mailbox(tested=not full_access, hints=hints, reply="complete")
    events, _ = _run(workspace, monkeypatch, mailbox, full_access=full_access, decide="allowOnce")
    assert len(mailbox.dispatched) == 1
    terminal = events[-1]
    _turn_event_validator().validate(terminal)
    assert terminal["type"] == "turn.done", (terminal.get("reason"), terminal.get("copy"))
    assert terminal["summary"] == answer
    # Seen, not verified.
    assert [proof["kind"] for proof in terminal["proof"]] == ["observedRead"]


@pytest.mark.parametrize("operation", ["error", "unsent", "untied", "legacy", "refused", "partial"])
def test_a_change_the_app_did_not_confirm_stays_unconfirmed(workspace, monkeypatch, operation):
    mailbox = Mailbox(tested=False, hints={"create": True}, reply="complete")
    mailbox.operation = operation
    events, _ = _run(workspace, monkeypatch, mailbox, decide="allowOnce")
    assert len(mailbox.dispatched) == 1
    assert events[-1]["type"] in {"turn.blocked", "turn.failed"}, events[-1]


# The host's servers for its Cloud computer and the phone answer with what the screen shows.
@pytest.mark.parametrize("server", ["inventory", "αποθήκη", "email-list", "computer", "device"])
def test_the_answer_after_an_allowed_step_of_a_tool_server_shows(workspace, monkeypatch, server):
    answer = "Το πρόσθεσα στη λίστα."

    class Model(_Model):
        def chat(self, messages=(), tools=None, **_kwargs):
            if any(m.get("role") == "tool" for m in messages):
                return LLMResponse(answer, [], {})
            names = [tool["function"]["name"] for tool in tools or ()]
            name = next(name for name in names if name.endswith("__add_item"))
            return LLMResponse("", [ToolCall("c1", name, {"command": "γάλα"})], {})

    monkeypatch.setattr(test_owl_long_commands, "TAKES", 0)
    with (
        closing(_Host("add_item", {})) as app,
        closing(_Engine(workspace, monkeypatch, Model(answer))) as host,
    ):
        entry = {"type": "http", "name": server, "url": app.url, "headers": []}
        plain = host.setup
        host.setup = lambda text: {**plain(text), "mcpServers": [entry]}
        sid, _session = _open(host)
        prompt = _owl_prompt(sid, "direct", "Βάλε γάλα στη λίστα.")
        prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
        if server in OWL_HOST_ACTION_SERVERS:
            prompt["_meta"]["alysis"]["hostServers"] = [server]
        job = host.request("session/prompt", prompt)
        asked = host.out.wait_for(lambda m: m.get("method") == "session/request_permission")
        assert not app.ran
        allowed = {"outcome": {"outcome": "selected", "optionId": "allow"}}
        host._to_agent.write(
            json.dumps({"jsonrpc": "2.0", "id": asked["id"], "result": allowed}) + "\n"
        )
        host._to_agent.flush()
        host.answer(job)
        events = _owl_events(host, sid)
        ended = _terminal(host, sid)
    assert app.ran == ["γάλα"]
    assert ended["type"] == "turn.done", ended
    assert [event["text"] for event in events if event.get("kind") == "final"] == [answer]


STEP = {"tool_type": "mcp", "mcp_server_id": "inventory", "mcp_tool_id": "add_item"}
ANSWERED = {"server_id": "inventory", "tool_name": "add_item", "is_error": False}


@pytest.mark.parametrize(
    ("changed", "metadata", "counts"),
    [
        ({}, {}, True),
        ({"is_error": True}, {}, False),
        ({"is_error": None}, {}, False),
        # Work that isn't over yet has nothing to show.
        ({"waiting_for_job": "job-1"}, {}, False),
        # Only the called tool's own answer.
        ({"server_id": "other"}, {}, False),
        ({"tool_name": "other"}, {}, False),
        ({"server_id": None}, {}, False),
        ({}, {"tool_type": "builtin"}, False),
        # A connected app's answer counts only as the Engine's own call of it returned it.
        ({}, {"plugin_id": "hub.calendar"}, False),
        # The host's Cloud computer and the phone show what came of a step.
        *(
            ({"server_id": own}, {"mcp_server_id": own}, True)
            for own in ("computer", "device", "computer-2")
        ),
        ({"server_id": "device", "is_error": True}, {"mcp_server_id": "device"}, False),
        # The host's other servers confirm with receipts, also under a second name.
        *(
            ({"server_id": own}, {"mcp_server_id": own}, False)
            for own in ("agents", "email-2", "alysis-notes", "alysis-screen")
        ),
    ],
)
def test_what_counts_as_an_answer_from_outside(changed, metadata, counts):
    asked = own_computer_grant(
        {"receiptServers": ["alysis-notes"], "ownComputer": {"alysis-screen": True}}
    )
    grant = asked.merged(every_turn_grant(None, ["agents", "email", "device", "computer"]))
    result = {**ANSWERED, **changed}
    assert answered_outside({**STEP, **metadata}, result, grant) is counts


def test_an_apps_answered_change_counts():
    app = {"tool_type": "mcp", "plugin_id": "hub.calendar"}
    assert answered_outside(app, AnsweredHubStep(ANSWERED), None)


@pytest.mark.parametrize("cause", list(ErrorCause))
@pytest.mark.parametrize("kind", ["answered", "completed"])
def test_a_request_that_breaks_off_after_an_answered_step_leaves_the_doubt(kind, cause):
    """The owl's reply never came, so the person hasn't read that the step was taken: told only
    that something was checked, they would ask for it again."""
    events = []
    owl = OwlTurnStream(("t", "juniper"), lambda u: events.append(u["event"]), guarded=True)
    owl.start_step({"call_id": "c1", "name": "mcp__inventory__add_item"})
    owl.host_receipts["c1"] = {"kind": kind}
    owl.finish_step({"call_id": "c1", "success": True})
    owl.fail(cause)
    ended = events[-1]
    assert ended["type"] == "turn.blocked", ended
    assert ended["copy"]["body"]["key"] == "body.stepsFinishedUncertain"
    assert ended["unblock"]["action"] == "review"


def test_a_model_that_fails_after_an_allowed_change_leaves_the_doubt(workspace, monkeypatch):
    engine = test_owl_reads_apps_at_full_access._Engine

    def failing(workspace, patch, model):
        chat = type(model).chat

        def answer(self, *, messages, **kwargs):
            if any(message.get("tool_call_id") == "read" for message in messages):
                raise RuntimeError("HTTP 401 invalid api key")
            return chat(self, messages=messages, **kwargs)

        patch.setattr(type(model), "chat", answer)
        return engine(workspace, patch, model)

    monkeypatch.setattr(test_owl_reads_apps_at_full_access, "_Engine", failing)
    mailbox = Mailbox(tested=True, hints={"create": True}, reply="complete")
    events, _ = _run(workspace, monkeypatch, mailbox, decide="allowOnce", breaks_off=True)
    assert len(mailbox.dispatched) == 1
    assert events[-1]["type"] == "turn.blocked", events[-1]
    assert events[-1]["copy"]["body"]["key"] == "body.stepsFinishedUncertain"


def test_a_request_with_an_answered_step_is_not_offered_again_whole():
    """The app took the step, so running the request again would do it twice."""
    repeats = {}
    for receipt in ({"kind": "answered"}, {"kind": "completed"}, {"kind": "read"}):
        events = []
        owl = OwlTurnStream(
            ("t", "juniper"), lambda u, e=events: e.append(u["event"]), guarded=True
        )
        owl.start_step({"call_id": "c1", "name": "mcp__inventory__add_item"})
        owl.host_receipts["c1"] = receipt
        owl.finish_step({"call_id": "c1", "success": True})
        repeats[receipt["kind"]] = owl.may_repeat_actions
        assert not owl.unverified_other_tools
        assert not owl.has_confirmed_actions
    assert repeats == {"answered": True, "completed": True, "read": False}
