"""At Full access an owl reads its connected apps without a card; a change still asks every time.

The person chose this for owls (29 Dec 2026): reading their mail at Full access asked a card for
every look, and once allowed the owl's answer was hidden behind "I couldn't verify the result",
because the mailbox's long reply came back cut short.
"""

import io
import json
from contextlib import closing
from urllib.parse import urlsplit

import pytest

from alysis_code import hub_apps
from alysis_code.agent.owl_messages import SEND
from alysis_code.agent.owl_outcome_check import OUTCOME_CHECK_INSTRUCTIONS
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.mcp.plugin_hub import hub_tool_name
from tests.test_acp_agent import _owl_events, _wait_owl_event
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_app_followups import Directory, _prompt
from tests.test_owls_failures import _turn_event_validator

workspace = _workspace_fixture

READ = hub_tool_name("hub.gmail", "GMAIL_READ")
ANSWER = "Your latest email is from Ada, about Friday's lunch."


class Mailbox(Directory):
    """The account's Gmail, connected: one tool, with the hints and the reply each case gives."""

    def __init__(self, *, tested: bool, hints: dict, reply: str):
        super().__init__("gmail", "active")
        # The broker marks an app tested only for these operations (test_owl_app_followups.py).
        self.operation = "accepted" if tested else "standard"
        self.hints, self.reply = hints, reply

    def open(self, request, timeout):
        response = super().open(request, timeout)
        path = urlsplit(request.full_url).path
        if path.endswith("/tools"):
            value = json.loads(response.read())
            value["tools"][0]["hints"] = self.hints
            return io.BytesIO(json.dumps(value).encode())
        if request.method == "POST":
            value = json.loads(response.read())
            if self.reply == "partial":
                # A long mailbox reply: only its beginning and end fit.
                value["partial"] = True
                value["text"] = json.dumps(
                    {
                        "partial_result": True,
                        "start_excerpt": "From: Ada. Subject: Friday's lunch. " * 400,
                        "end_excerpt": "fin",
                    }
                )
            elif self.reply == "media":
                # A picture in the mail, left out of the reply.
                value["omitted_media"] = True
            return io.BytesIO(json.dumps(value).encode())
        return response


def _run(workspace, monkeypatch, mailbox, *, full_access=True, decide=None, breaks_off=False):
    monkeypatch.setattr(hub_apps, "_tools_cache", {})
    monkeypatch.setattr(
        hub_apps.HubAppsClient,
        "from_saved_account",
        lambda **kw: hub_apps.HubAppsClient(
            "fixture", url="https://relay.example.invalid/account/apps", opener=mailbox.open, **kw
        ),
    )
    calls = [
        ToolCall("opening", SEND, {"kind": "ack", "text": "I'll look at your mail."}),
        ToolCall("read", READ, {}),
        ToolCall("answer", SEND, {"kind": "final", "text": ANSWER}),
    ]

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            if messages[0]["content"] == OUTCOME_CHECK_INSTRUCTIONS:
                steps = json.loads(messages[1]["content"])["steps"]
                verdict = [
                    {"id": step["id"], "claims_done": True, "sentence": ANSWER} for step in steps
                ]
                return LLMResponse(json.dumps({"steps": verdict}), [], {})
            self.requests.append(json.loads(json.dumps(messages)))
            if calls:
                return LLMResponse("", [calls.pop(0)], {})
            return LLMResponse(ANSWER, [], {})

    with closing(_Engine(workspace, monkeypatch, Model(ANSWER))) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            apps=True, owlTurnEvents=True, owlProfile={"owlId": "juniper", "name": "Juniper"}
        )
        sid = host.call("session/new", setup)["sessionId"]
        params = _prompt(sid, "mail", "What's my latest email?")
        # As the Owls host sends it: the person's standing choices are kept there.
        params["_meta"]["alysis"]["owlTurn"]["permissions"] = 1
        if full_access:
            params["_meta"]["alysis"]["owlTurn"]["fullAccess"] = 1
            params["_meta"]["alysis"]["approvalLevel"] = "full"
        job = host.request("session/prompt", params)
        card = None
        if decide is not None:
            card = _wait_owl_event(host, "approval.requested")
            assert not mailbox.dispatched
            command = {
                "type": "approval.decide",
                "approvalId": card["approvalId"],
                "decision": decide,
            }
            assert host.call(
                "_alysis/owls/command", {"sessionId": sid, "turnId": "mail", "command": command}
            ) == {"accepted": True}
        assert ("error" in host.answer(job)) is breaks_off
        events = _owl_events(host, sid)
    return events, card


@pytest.mark.parametrize("tested", [True, False])
@pytest.mark.parametrize("reply", ["complete", "partial", "media"])
def test_at_full_access_a_read_runs_without_a_card_and_its_answer_shows(
    workspace, monkeypatch, tested, reply
):
    mailbox = Mailbox(tested=tested, hints={"readOnly": True}, reply=reply)
    events, _ = _run(workspace, monkeypatch, mailbox)
    assert mailbox.dispatched == [("gmail", "GMAIL_READ", {})]
    assert not [e for e in events if e["type"] == "approval.requested"]
    terminal = events[-1]
    _turn_event_validator().validate(terminal)
    assert terminal["type"] == "turn.done", (terminal.get("reason"), terminal.get("copy"))
    assert terminal["summary"] == ANSWER
    assert [p["kind"] for p in terminal["proof"]] == ["observedRead"]


@pytest.mark.parametrize(
    "hints", [{"create": True}, {"readOnly": True, "update": True}, {"destructive": True}, {}]
)
def test_at_full_access_a_change_still_asks_every_time(workspace, monkeypatch, hints):
    mailbox = Mailbox(tested=True, hints=hints, reply="complete")
    events, card = _run(workspace, monkeypatch, mailbox, decide="deny")
    assert card["permission"]["everyTime"] is True
    assert not mailbox.dispatched
    assert events[-1]["type"] in {"turn.blocked", "turn.failed"}


@pytest.mark.parametrize("tested", [True, False])
def test_at_ask_a_read_asks_and_can_be_allowed_from_now_on(workspace, monkeypatch, tested):
    mailbox = Mailbox(tested=tested, hints={"readOnly": True}, reply="complete")
    events, card = _run(workspace, monkeypatch, mailbox, full_access=False, decide="allowOnce")
    assert "everyTime" not in card["permission"]
    assert card["canAlwaysAllow"] is True
    assert mailbox.dispatched == [("gmail", "GMAIL_READ", {})]
    terminal = events[-1]
    assert terminal["type"] == "turn.done", (terminal.get("reason"), terminal.get("copy"))
    assert terminal["summary"] == ANSWER
