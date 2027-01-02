"""Reviewed operation metadata and the draft boundary, without any connector dispatch."""

import json
import shutil
import subprocess
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from alysis_code.acp.owl_drafts import OwlDrafts
from alysis_code.acp.owl_operations import parse_owl_operation
from alysis_code.ide.protocol import redact_secrets
from alysis_code.surface import ApprovalRequest
from tests.test_acp_agent import _decision_prompt, _owl_events, _wait_owl_event
from tests.test_acp_agent import host_for as _host_fixture
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_owls_failures import _turn_event_validator

host_for = _host_fixture

REVISION = "ab" * 32
BASE = {"v": 1, "revision": REVISION}
CHAT = {
    "channel": "message",
    "kind": "message",
    "bodyField": "body",
    "targetFields": ["chatId"],
    "reviewable": True,
}


def _delivery(**fields):
    operation = parse_owl_operation({**BASE, "delivery": {**CHAT, **fields}})
    assert operation and operation.delivery
    return operation.delivery


def _command(draft, action, **args):
    return {"type": action, "draftId": draft["draftId"], "version": draft["version"], **args}


def test_descriptor_is_an_immutable_snapshot():
    fields = ["teamId", "channelId"]
    op = parse_owl_operation(
        {**BASE, "risk": "public", "delivery": {**CHAT, "targetFields": fields}}
    )
    fields.clear()
    assert op.revision == REVISION and op.risk == "public"
    assert op.delivery.body_field == "body" and op.delivery.target_fields == ("teamId", "channelId")
    with pytest.raises(FrozenInstanceError):
        op.delivery.reviewable = False
    with pytest.raises(FrozenInstanceError):
        op.revision = "cc" * 32
    assert parse_owl_operation(BASE).delivery is None
    for risk in ("destructive", "security", "public", "purchase", "warning"):
        assert parse_owl_operation({**BASE, "risk": risk}).risk == risk


@pytest.mark.parametrize(
    "changes",
    [
        {"v": True},
        {"v": 1.0},
        {"v": 2},
        {"revision": REVISION.upper()},
        {"revision": REVISION[:-1]},
        {"revision": REVISION + "\n"},
        {"approval": "person"},
        {"risk": None},
        {"risk": "read"},
        {"risk": []},
        {"delivery": None},
        {"delivery": True},
        {"delivery": {}},
    ],
)
def test_bad_operation_is_unusable(changes):
    assert parse_owl_operation({**BASE, **changes}) is None
    assert parse_owl_operation({"v": 1}) is None
    assert parse_owl_operation([]) is None


@pytest.mark.parametrize(
    "fields",
    [
        {"reviewable": 1},
        {"channel": "sms"},
        {"kind": "forward"},
        {"kind": "email"},
        {"bodyField": "body\n"},
        {"bodyField": "a.b"},
        {"bodyField": "x" * 129},
        {"bodyField": False},
        {"targetFields": "to"},
        {"targetFields": []},
        {"targetFields": [""]},
        {"targetFields": [{}]},
        {"targetFields": ["a\u200bb"]},
        {"targetFields": ["body"]},
        {"targetFields": ["__proto__"]},
        {"targetFields": ["USER", "user"]},
        {"targetFields": ["ｂｏｄｙ"]},
        {"targetFields": ["a", "a"]},
        {"targetFields": [f"x{i}" for i in range(50)]},
        {"sendable": True},
    ],
)
def test_malformed_ambiguous_or_extended_delivery_is_unusable(fields):
    assert parse_owl_operation({**BASE, "delivery": {**CHAT, **fields}}) is None


@pytest.mark.parametrize(
    ("name", "fields", "targets", "expected"),
    [
        ("send_chat_message", {}, {"chatId": "19:123@thread.v2"}, ["19:123@thread.v2"]),
        (
            "send_channel_message",
            {"targetFields": ["teamId", "channelId"]},
            {"channelId": "频道", "teamId": "Ομάδα"},
            ["Ομάδα", "频道"],
        ),
        (
            "forward_email",
            {"targetFields": ["接收人", "频道"], "bodyField": "κείμενο"},
            {"接收人": "山田", "频道": "二"},
            ["山田", "二"],
        ),
        (
            "send_message",
            {"channel": "email", "kind": "email", "targetFields": ["to"]},
            {"to": "a@example.test"},
            ["a@example.test"],
        ),
        (
            "x17",
            {
                "targetFields": ["παραλήπτες"],
                "bodyField": "正文",
                "channel": "email",
                "kind": "reply",
            },
            {"παραλήπτες": ["a@example.test", "b@example.test"]},
            ["a@example.test", "b@example.test"],
        ),
    ],
)
def test_review_and_edit_exact_declared_fields(host_for, name, fields, targets, expected):
    delivery = _delivery(**fields)
    original = "Πρώτη γραμμή.\n文。 2 < 3 & 4 > 1 می\u200cروم क्\u200dष 👨‍👩‍👧‍👦"
    edited = "Αλλαγή。\n次の行 یاد\u200cگیری क्\u200cष 👩🏿‍🔬"
    args = {**targets, delivery.body_field: original}
    dispatched = []

    def turn(session, message, token):
        drafts = session.surface.owl_drafts
        identity, result = drafts.wait(name, "Mail label", args, delivery=delivery)
        assert drafts.begin_dispatch(identity)
        assert not drafts.begin_dispatch(identity)
        dispatched.append(result)
        drafts.report(identity, "sent")
        return 0

    host = host_for(turn)
    sid, prompt = _decision_prompt(host, "draft")

    def command(draft, action, **kwargs):
        return host.call(
            "_alysis/owls/command",
            {"sessionId": sid, "turnId": "draft", "command": _command(draft, action, **kwargs)},
        )["accepted"]

    first = _wait_owl_event(host, "draft.created")
    assert first["body"] == original and first.get("sendable", True)
    assert not command(first, "draft.send", version=True)
    assert not command(first, "draft.edit", body="bad\u202e")
    assert not command(first, "draft.edit", body="<b>edited</b>")
    assert not command(first, "draft.edit", body="authorization: Bearer " + "x" * 24)
    assert not command(first, "draft.edit", body=edited, to="other")
    assert command(first, "draft.edit", body=edited)
    assert not command(first, "draft.send")
    new = host.out.wait_for(
        lambda m: (
            m.get("params", {}).get("update", {}).get("event", {}).get("replaces")
            == first["draftId"]
        )
    )["params"]["update"]["event"]
    for event in (first, new):
        _turn_event_validator().validate(event)
        assert event["channel"] == delivery.channel and event["kind"] == delivery.kind
        assert event["to"] == expected and event["from"] == "Mail label"
    assert new["body"] == edited and new["version"] == 2 and not dispatched
    assert command(new, "draft.send")
    assert not command(new, "draft.send")
    host.out.wait_for(lambda m: m.get("id") == prompt)
    assert dispatched == [{**targets, delivery.body_field: edited}]
    assert args[delivery.body_field] == original
    assert _owl_events(host, sid)[-1]["proof"] == [
        {"kind": "messageDelivery", "ref": new["draftId"]}
    ]


@pytest.mark.parametrize(
    "args",
    [
        {"subject": "x"},
        {"is_html": False},
        {"html": "<p>x</p>"},
        {"attachments": []},
        {"bcc": "other"},
        {"other": None},
        {"chatId": "x\ny"},
        {"chatId": " x"},
        {"chatId": ["x", None]},
        {"chatId": []},
        {"chatId": {"id": "a"}},
        {"chatId": ""},
        {"chatId": "x" * 1025},
        {"chatId": ["x"] * 101},
        {"body": None},
        {"body": " "},
        {"body": "\u202eabc"},
        {"body": "x" * 24001},
        {"body": "<p>Text</p>"},
        {"body": "<\u200dp>Text"},
        {"body": "Hello<!--hidden-->"},
        {"body": "<![bogus]>"},
        {"body": "a\x00b"},
        {"body": ["a"]},
    ],
)
def test_typed_review_rejects_opaque_inputs_even_if_legacy_would_allow(args):
    drafts = OwlDrafts()
    held = []

    def publish(event):
        if event["stage"] == "draft":
            held.append(event)
            assert event["sendable"] is False
            assert event["body"] == "" and event["to"] == []
            assert not drafts.command(_command(event, "draft.send"))
            assert not drafts.command(_command(event, "draft.edit", body="Updated"))
            assert drafts.command(_command(event, "draft.discard"))

    drafts.begin(publish, show_held=True)
    assert (
        drafts.wait(
            "send_message", "Chat", {"chatId": "42", "body": "Hi", **args}, delivery=_delivery()
        )
        is None
    )

    assert len(held) == 1


@pytest.mark.parametrize(
    "change", ["forward", "approval", "missing", "partial", "redacted", "unparsed"]
)
def test_typed_wait_has_no_word_or_raw_metadata_fallback(change):
    drafts = OwlDrafts()
    args = {"to": "Alice", "body": "hello"}
    delivery = _delivery(targetFields=["to"], reviewable=change != "forward")
    if change == "missing":
        delivery = _delivery(targetFields=["actual"])
    if change == "partial":
        delivery = _delivery(targetFields=["to", "other"])
    if change == "redacted":
        args["body"] = "authorization: Bearer " + "x" * 24
    if change == "unparsed":
        delivery = {**CHAT, "targetFields": ["to"]}
    held = []

    def publish(event):
        if event["stage"] == "draft":
            held.append(event)
            assert event.get("sendable") is False
            assert drafts.command(_command(event, "draft.discard"))

    drafts.begin(publish, show_held=True)
    assert (
        drafts.wait(
            "send_email", "mail", args, delivery=delivery, separate_approval=change == "approval"
        )
        is None
    )
    assert len(held) == (0 if change in {"redacted", "unparsed"} else 1)


@pytest.mark.parametrize(
    "text",
    [
        "Hallo Maria, dein Kalender: https://calendar.example.com/ics?token=abcdefgh12345&view=week",
        "Γεια! Password: at least 12 characters. Token: ρώτα με.",
    ],
)
def test_a_message_can_hold_a_link_or_speak_of_a_password_and_never_a_real_one(text):
    drafts = OwlDrafts()
    shown = []

    def publish(event):
        if event["stage"] != "draft":
            return
        shown.append(event["body"])
        if event["version"] == 1:
            assert not drafts.command(
                _command(event, "draft.edit", body=text + "\npassword: Kalokairi2026!")
            )
            assert drafts.command(_command(event, "draft.edit", body=text + "\nBis bald"))
        else:
            assert drafts.command(_command(event, "draft.send"))

    drafts.begin(publish)
    args = {"chatId": "42", "body": text}
    result = drafts.wait("x", "Chat", args, delivery=_delivery())
    assert result is not None and result[1] == {**args, "body": text + "\nBis bald"}
    assert shown == [text, text + "\nBis bald"]

    drafts.begin(shown.append)
    args["body"] = text + "\npassword: Kalokairi2026!"
    assert drafts.wait("x", "Chat", args, delivery=_delivery()) is None
    assert len(shown) == 2


SIGNED = f"X-Amz-Credential={'AKIA'}ABCDEFGHIJKLMNOP%2F20261229&X-Amz-Signature={'0f' * 32}"


@pytest.mark.parametrize(
    "link",
    [
        "https://files.example.org/Rechnung.pdf?" + SIGNED,
        "https://x.example/r?access_token=abcdefgh12345678&u=1",
        "https://store.example/a.zip?sv=2026-01-01&sig=abcDEF123456%2B789%3D&se=2026-12-31",
        "calendar.example.com/ics?token=abcdefgh12345",
    ],
)
def test_the_card_of_a_message_says_that_it_holds_a_private_link(link):
    """The person decides about it. An edit takes the warning away with the link, or brings it."""
    drafts = OwlDrafts()
    shown = []
    without = "Γεια σου Μαρία, https://example.org/reports?page=2&view=week"

    def publish(event):
        if event["stage"] != "draft":
            return
        shown.append(event.get("warning"))
        bodies = {1: without, 2: "Hier ist es: " + link}
        if body := bodies.get(event["version"]):
            assert drafts.command(_command(event, "draft.edit", body=body))
        else:
            assert drafts.command(_command(event, "draft.send"))

    drafts.begin(publish, private_links=True)
    args = {"chatId": "42", "body": "这是文件：" + link}
    result = drafts.wait("x", "Chat", args, delivery=_delivery())
    assert result is not None and result[1] == {**args, "body": "Hier ist es: " + link}
    assert shown == ["privateLink", None, "privateLink"]


@pytest.mark.parametrize("private_links", [1, None, 2, True])
def test_only_a_turn_whose_host_can_warn_of_private_links_gets_the_warning(host_for, private_links):
    link = "https://x.example/r?access_token=abcdefgh12345678"
    sent = []

    def turn(session, message, token):
        drafts = session.surface.owl_drafts
        ready = drafts.wait(
            "x", "Chat", {"chatId": "42", "body": "Voilà : " + link}, delivery=_delivery()
        )
        if ready is not None:
            assert drafts.begin_dispatch(ready[0])
            sent.append(ready[1]["body"])
            drafts.report(ready[0], "sent")
        # As the tools ask: with what is secret in the values hidden before.
        arguments = json.dumps(redact_secrets({"to": ["maria@example.test"], "text": link}))
        session.surface.request_approval(
            ApprovalRequest(
                kind="mcp",
                reason="This tool can reach other people.",
                preview=f"mcp__email__EMAIL_SEND_MESSAGE\n{arguments}",
                metadata={"mcp_server_id": "email", "host_mcp_tool": "EMAIL_SEND_MESSAGE"},
            )
        )
        return 0

    host = host_for(turn)
    initialized = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert initialized["agentCapabilities"]["_meta"]["alysis"]["owlPrivateLinks"] == 1
    warns = type(private_links) is int and private_links == 1
    session, prompt = _decision_prompt(host, "links", owl_turn={"privateLinks": private_links})
    if warns:
        draft = _wait_owl_event(host, "draft.created")
        _turn_event_validator().validate(draft)
        assert draft["warning"] == "privateLink" and draft["body"].endswith(link)
        command = {
            "sessionId": session,
            "turnId": "links",
            "command": _command(draft, "draft.send"),
        }
        assert host.call("_alysis/owls/command", command)["accepted"]
    card = _wait_owl_event(host, "approval.requested")
    _turn_event_validator().validate(card)
    assert card["title"] == "Send this email?"
    assert card.get("warning") == ("privateLink" if warns else None)
    assert sent == (["Voilà : " + link] if warns else [])
    host.send({"method": "session/cancel", "params": {"sessionId": session}})
    host.out.wait_for(lambda m: m.get("id") == prompt)


def test_a_card_outside_the_owls_own_chat_says_that_an_email_holds_a_private_link(host_for):
    """A room asks with the plain request, which carries what the card would say."""

    def turn(session, message, token):
        link = "https://x.example/cita?reset_token=abcdefgh12345678"
        arguments = json.dumps(redact_secrets({"to": ["maria@example.test"], "text": link}))
        session.surface.request_approval(
            ApprovalRequest(
                kind="mcp",
                reason="This tool can reach other people.",
                preview=f"mcp__email__EMAIL_SEND_MESSAGE\n{arguments}",
                metadata={"mcp_server_id": "email", "host_mcp_tool": "EMAIL_SEND_MESSAGE"},
            )
        )
        return 0

    host = host_for(turn)
    owl_turn = {"decisionCards": 0, "permissions": 1}
    session, prompt = _decision_prompt(host, "room", owl_turn=owl_turn)
    asked = host.out.wait_for(lambda m: m.get("method") == "session/request_permission")
    card = asked["params"]["toolCall"]["_meta"]["alysis"]["card"]
    assert card["title"] == "Send this email?" and card["warning"] == "privateLink"
    host.send({"method": "session/cancel", "params": {"sessionId": session}})
    host.out.wait_for(lambda m: m.get("id") == prompt)


def test_a_host_whose_cards_know_no_such_warning_is_asked_as_before():
    drafts = OwlDrafts()
    shown = []

    def publish(event):
        if event["stage"] == "draft":
            shown.append(event)
            assert drafts.command(_command(event, "draft.discard"))

    for link in ("?" + SIGNED, "?access_token=abcdefgh12345678", "?token=abcdefgh12345678"):
        drafts.begin(publish)
        args = {"chatId": "42", "body": "Schau: https://files.example.org/a.pdf" + link}
        assert drafts.wait("x", "Chat", args, delivery=_delivery()) is None
    assert [event["body"][-23:] for event in shown] == ["?token=abcdefgh12345678"]
    assert "warning" not in shown[0]


CONTRACT = Path(__file__).resolve().parents[1] / "contracts/owls-turn-events/contract.mjs"


@pytest.mark.parametrize(
    "text",
    [
        "The service uses Bearer authentication for all calls.",
        "Hier zurücksetzen: https://x.example/r?access_token=abcdefgh12345678&u=1",
        f"Η φωτογραφία: https://files.example.org/a.jpg?X-Amz-Credential={'AKIA'}ABCDEFGHIJKLMNOP",
        "Password: Administratorrechte brauchst du dafür nicht.",
        "请使用Bearer authentication来调用接口。",
        "新的password: Administratorrechte不需要了。",
        "Pozri https://obchod.example/sk-letne-dovolenky-pri-mori",
        "Μένει: postgres://app:••••••@db/app, Bearer tokens και Password: at least 12.",
        "Enlace para entrar: https://x.example/#access_token=abcdefgh12345678",
        "这是链接：x.example/r?access_token=abcdefgh12345678，今天有效",
        "https://x.example/r?access_token=abcdefgh12345678 et access_token: abcdefgh12345678",
        f"Το κλειδί είναι {'AKIA'}ABCDEFGHIJKLMNOP",
        "Mein Zugang: https://x.example/r?access_token=abcdefgh12345678&api_key=abcdefgh12345678",
        "https://maria:abcdefgh12345678@x.example/r?access_token=abcdefgh12345678",
    ],
)
def test_a_message_the_app_would_drop_is_refused_at_once_and_every_other_shows(text):
    """The contract drops the card of such a message, and the owl would wait for its answer."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs Node.js")
    event = {"type": "draft.created", "v": 1, "turnId": "t", "owlId": "o", "seq": 1}
    event |= {"at": "2026-12-10T12:00:00Z", "draftId": "d", "version": 1, "channel": "email"}
    event |= {"kind": "message", "from": "Mail", "to": ["a@example.org"], "body": text}
    script = (
        f"import {{ parseTurnEvent }} from {json.dumps(CONTRACT.as_uri())};"
        f"try {{ parseTurnEvent({json.dumps(event)}); console.log('shown') }}"
        "catch (error) { console.log(error.code) }"
    )
    run = subprocess.run(
        [node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60
    )
    published = []
    drafts = OwlDrafts()

    def publish(event):
        published.append(event)
        if event["stage"] == "draft":
            assert drafts.command(_command(event, "draft.discard"))

    drafts.begin(publish, private_links=True)
    drafts.wait("x", "Chat", {"chatId": "42", "body": text}, delivery=_delivery())
    assert run.stdout.strip() == ("shown" if published else "unsafe_text"), run.stderr


@pytest.mark.parametrize("role", ["body", "edit", "sender", "recipient"])
@pytest.mark.parametrize("text", ["می\u200cروم", "क्\u200dष", "क्\u200cष", "👨‍👩‍👧‍👦", "👩🏿‍🔬"])
def test_joined_text_survives_review_and_dispatch_exactly(role, text):
    drafts = OwlDrafts()
    app = text if role == "sender" else "Chat"
    target = text if role == "recipient" else "19:abc@thread.v2"
    original = text if role == "body" else "Original"
    edited = text if role == "edit" else "Edited"
    args = {"chatId": target, "body": original}

    def publish(event):
        if event["stage"] != "draft":
            return
        assert event["from"] == app and event["to"] == [target]
        if event["version"] == 1:
            assert event["body"] == original
            assert drafts.command(_command(event, "draft.edit", body=edited))
        else:
            assert event["body"] == edited
            assert drafts.command(_command(event, "draft.send"))

    drafts.begin(publish)
    result = drafts.wait("x", app, args, delivery=_delivery())
    assert result is not None
    assert result[1] == {"chatId": target, "body": edited}


@pytest.mark.parametrize(
    "value",
    [
        "\u200d",
        "\u200c ",
        "a\u200bb",
        "a\u202eb",
        "a\u2066b",
        "a\ufeffb",
        "a\u2060b",
        "a\u00adb",
        "a\u200fb",
        "authoriza\u200dtion: Be\u200carer " + "x" * 24,
    ],
)
def test_hidden_controls_still_block_bodies_edits_and_labels(value):
    drafts = OwlDrafts()

    def publish(event):
        assert event["stage"] == "draft" and event["body"] == "Original"
        assert not drafts.command(_command(event, "draft.edit", body=value))
        assert drafts.command(_command(event, "draft.send"))

    drafts.begin(publish)
    args = {"chatId": "42", "body": "Original"}
    assert drafts.wait("x", "Chat", {**args, "body": value}, delivery=_delivery()) is None
    assert drafts.wait("x", value, args, delivery=_delivery()) is None
    assert drafts.wait("x", "Chat", {**args, "chatId": value}, delivery=_delivery()) is None
    assert drafts.wait("x", "Chat", args, delivery=_delivery())[1] == args


@pytest.mark.parametrize(
    "target",
    ["19:abc\u200d123@thread.v2", "19:a\u200cb", "abc\u200d", "\u200cabc", "a\u200db@example.test"],
)
def test_invisible_changes_to_opaque_destination_are_held(target):
    drafts = OwlDrafts()
    drafts.begin(lambda event: pytest.fail("unreviewable target"))
    assert drafts.wait("x", "Chat", {"chatId": target, "body": "hi"}, delivery=_delivery()) is None


def test_typed_review_does_not_dispatch_mutated_targets_or_retry_a_different_payload(monkeypatch):
    drafts = OwlDrafts()
    args = {"to": ["Α", "Β"], "body": "hello"}

    def publish(event):
        if event["stage"] == "draft":
            args["to"].append("other")
            args["hidden"] = "extra"
            assert drafts.command(_command(event, "draft.send"))

    drafts.begin(publish)
    identity, result = drafts.wait("x", "Chat", args, delivery=_delivery(targetFields=["to"]))
    assert result == {"to": ["Α", "Β"], "body": "hello"}
    assert drafts.begin_dispatch(identity)
    monkeypatch.setattr(drafts._changed, "wait", lambda *_: pytest.fail("unexpected retry"))
    result["to"].append("other")
    assert drafts.retry(identity, result) is None
    assert drafts.cancel() == (identity, "uncertain")
    assert drafts.retry(identity, {"to": ["Α", "Β"], "body": "hello"}) is None


def test_typed_stop_before_dispatch_invalidates_send():
    drafts = OwlDrafts()
    drafts.begin(lambda event: drafts.command(_command(event, "draft.send")))
    identity, _ = drafts.wait("x", "Chat", {"chatId": "42", "body": "hi"}, delivery=_delivery())
    assert drafts.cancel() is None
    assert not drafts.begin_dispatch(identity)


def test_held_only_descriptor_never_guesses_payload_fields():
    held = {"channel": "message", "kind": "reply", "reviewable": False}
    op = parse_owl_operation({**BASE, "delivery": held})
    assert op.delivery.body_field is None and op.delivery.target_fields == ()
    for change in (
        {"reviewable": True},
        {"targetFields": ["to"]},
        {"bodyField": "body"},
        {"unknown": 1},
    ):
        assert parse_owl_operation({**BASE, "delivery": {**held, **change}}) is None
    drafts = OwlDrafts()
    events = []

    def publish(event):
        if event["stage"] == "draft":
            events.append(event)
            assert event["kind"] == "reply" and event["sendable"] is False
            assert event["body"] == "" and event["to"] == []
            assert not drafts.command(_command(event, "draft.send"))
            assert drafts.command(_command(event, "draft.discard"))

    args = {"to": "Alice", "body": "not for display"}
    drafts.begin(publish, show_held=True)
    assert drafts.wait("reply", "Miro", args, delivery=op.delivery) is None
    assert len(events) == 1
    assert drafts.wait("reply", "Miro", args, delivery=None) is None
    assert len(events) == 1


def test_a_draft_nobody_answered_is_told_apart_from_one_they_discarded(monkeypatch):
    from alysis_code.acp import owl_drafts

    monkeypatch.setattr(owl_drafts, "DRAFT_TIMEOUT_S", 0.05)
    drafts = OwlDrafts()
    args = {"chatId": "42", "body": "Τα λέμε την Πέμπτη."}
    events = []
    drafts.begin(events.append)
    assert drafts.wait("send_message", "Chat", args, delivery=_delivery()) is None
    assert drafts.unanswered
    assert events[-1]["status"] == "canceled"

    def discard(event):
        if event["stage"] == "draft":
            assert drafts.command(_command(event, "draft.discard"))

    drafts.begin(discard)
    assert drafts.wait("send_message", "Chat", args, delivery=_delivery()) is None
    assert not drafts.unanswered


def test_stale_report_cannot_clear_typed_review_or_enable_unsafe_edits():
    drafts = OwlDrafts()
    events = []

    def publish(event):
        events.append(event)
        if event["stage"] == "draft":
            drafts.report("previous-draft", "sent")
            assert not drafts.command(_command(event, "draft.edit", body="<b>new</b>"))
            assert drafts.command(_command(event, "draft.send"))

    drafts.begin(publish)
    identity, _ = drafts.wait("x", "Chat", {"chatId": "42", "body": "hi"}, delivery=_delivery())
    assert len(events) == 1
    assert drafts.begin_dispatch(identity)
    drafts.report("previous-draft", "sent")
    assert drafts.cancel() == (identity, "uncertain")


def test_confirmed_non_dispatch_requires_fresh_send_for_same_destination():
    drafts = OwlDrafts()
    cards = []

    def publish(event):
        if event["stage"] == "draft":
            cards.append(event)
            assert drafts.command(_command(event, "draft.send"))
        elif event.get("retrying"):
            assert not drafts.begin_dispatch(event["id"])
            assert drafts.command(_command(cards[0], "draft.edit", body="Αλλαγή"))

    drafts.begin(publish)
    identity, args = drafts.wait("x", "Chat", {"chatId": "42", "body": "hi"}, delivery=_delivery())
    assert drafts.begin_dispatch(identity)
    retry, edited = drafts.retry(identity, args)
    assert retry != identity and edited == {"chatId": "42", "body": "Αλλαγή"}
    assert not drafts.begin_dispatch(identity)
    assert drafts.begin_dispatch(retry)


def test_old_waiter_returns_after_stop_and_new_turn(monkeypatch):
    drafts = OwlDrafts()

    def new_turn(*_):
        assert drafts.cancel() is None
        drafts.begin(lambda event: None)
        monkeypatch.setattr(drafts._changed, "wait", lambda *_: pytest.fail("stale waiter"))

    drafts.begin(lambda event: None)
    monkeypatch.setattr(drafts._changed, "wait", new_turn)
    assert drafts.wait("x", "Chat", {"chatId": "42", "body": "hi"}, delivery=_delivery()) is None


@pytest.mark.parametrize(
    ("name", "app", "extra"),
    [
        ("send_message", "Email", {}),
        ("send_message", "Correo", {}),
        ("send_email", "电子邮件", {}),
        ("replyToMessage", "Correo", {}),
        ("forward_email", "Correo", {}),
        ("sendEmail", "电子邮件", {"attachments": ["a.pdf"]}),
    ],
)
def test_unverified_draft_labels_preserve_review_fields(host_for, name, app, extra):
    fields = {
        "from": "Ανθή",
        "to": ["山田"],
        "cc": ["Ζωή"],
        "bcc": ["نور"],
        "subject": "Agenda",
        "body": "一緒に確認しましょう。",
    }
    args = {**fields, "extra_recipients": ["Éva"], **extra}
    results = []

    def turn(session, message, token):
        results.append(session.surface.owl_drafts.wait(name, app, args))
        return 0

    host = host_for(turn)
    sid, prompt = _decision_prompt(host, "draft")
    card = _wait_owl_event(host, "draft.created")

    def command(action, **changes):
        return host.call(
            "_alysis/owls/command",
            {"sessionId": sid, "turnId": "draft", "command": _command(card, action, **changes)},
        )["accepted"]

    assert not command("draft.send")
    assert not command("draft.edit", body="Edit")
    assert command("draft.discard")
    host.out.wait_for(lambda m: m.get("id") == prompt)
    assert results == [None]
    _turn_event_validator().validate(card)
    assert card["channel"] == card["kind"] == "message"
    assert card["sendable"] is False
    assert {key: card[key] for key in fields} == {**fields, "to": ["山田", "Éva"]}
