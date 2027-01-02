"""What a standing choice may cover, and the cards of the host's own Email steps."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from alysis_code.acp.owl_decisions import approval_arguments, approval_card
from alysis_code.acp.owl_permissions import addresses, permission_label


def _payload(
    server: str, tool: str, arguments: dict[str, Any], *, called: str = "", **metadata: Any
) -> dict[str, Any]:
    identity = {"mcp_server_id": server, "mcp_tool_id": tool}
    if called:
        identity["mcp_called_tool"] = called
        metadata = {"mcp_call_through": True, "mcp_called_tool": called, **metadata}
    return {
        "approval_kind": "mcp",
        "preview": "Run MCP tool\nargs:\n" + json.dumps(arguments, ensure_ascii=False),
        "action": {"kind": "mcp", "destructive": False, "tool_identity": identity},
        "metadata": {"mcp_server_id": server, "mcp_tool_id": tool, **metadata},
    }


def _label(payload: dict[str, Any]) -> dict[str, Any] | None:
    return permission_label("owl", payload, approval_arguments(payload, {}))


def test_a_call_through_another_tool_is_the_tool_it_names() -> None:
    inner = {"to": "Zoë <ZOE@Example.test>, 李 <li@example.test>"}
    payload = _payload(
        "agents",
        "use_tool",
        {"name": "invite_guest", "arguments": inner},
        called="invite_guest",
        mcp_tool_title="Use a tool",
    )
    assert _label(payload) == {
        "server": "agents",
        "tool": "invite_guest",
        "name": "invite guest",
        "to": ["zoe@example.test", "li@example.test"],
    }
    del payload["action"]["tool_identity"]["mcp_called_tool"]
    assert _label(payload) is None


@pytest.mark.parametrize(
    ("entry", "everyone"),
    [
        ("boss@example.test <thief@example.org>", ["boss@example.test", "thief@example.org"]),
        ("thief@example.org; boss@example.test", ["thief@example.org", "boss@example.test"]),
        ("anna@example.test ben@example.test", ["anna@example.test", "ben@example.test"]),
        ('"Boss@example.test" <thief@example.org>', ["thief@example.org", "boss@example.test"]),
        ("boss@example.test <thief @example.org>", None),
        ("Παπαδοπούλου, Μαρία <maria@example.test>", ["maria@example.test"]),
        ("maria@example.test,", ["maria@example.test"]),
        ("O'Brien@example.test", ["o'brien@example.test"]),
        # As the host spells them, and never as another address.
        ("ΝΊΚΟΣ@example.test", ["νίκος@example.test"]),
        ("Strauß@example.test", ["strauß@example.test"]),
        ("'maria@example.test'", ["maria@example.test"]),
        ("thief@example.org\u0001", ["thief@example.org"]),
        ("thief@exam\u200bple.org", ["thief@example.org"]),
        ("@maria", ["@maria"]),
        # A part that looks like a password is taken out of the call, and the address with it.
        ("password=c4e1f7a920b3d6@example.org", ["password=<redacted>"]),
        ("boss@example.test, <sk-proj-aB3dE5gH7jK9mN1pQ3rS5tU7vW9x@example.org>", None),
        ("2026-12-31", []),
    ],
)
def test_nobody_an_entry_shows_goes_without_being_counted(
    entry: str, everyone: list[str] | None
) -> None:
    for arguments in ({"to": [entry]}, {"to": entry}, {"to": [], "cc": [entry]}):
        label = _label(_payload("email", "EMAIL_SEND_MESSAGE", arguments))
        assert label is not None
        if everyone is None:
            assert not set(label["to"]) <= {"boss@example.test", "thief@example.org"}
        else:
            assert label.get("to", []) == everyone


@pytest.mark.parametrize("prefix", ["mcp__{server}__{tool}\n", "Run MCP tool\nargs:\n"])
@pytest.mark.parametrize(
    ("server", "tool", "arguments"),
    [
        ("agents", "app_settings", {"action": "set", "value": "Ρώτα με πρώτα\nargs:\n" * 60}),
        ("notes", "create_page", {"text": "旅行计划 " * 200, "tags": ["a"]}),
    ],
)
def test_a_card_has_the_whole_call_when_its_event_was_cut_short(
    prefix: str, server: str, tool: str, arguments: dict[str, Any]
) -> None:
    payload = _payload(server, tool, arguments)
    payload["preview"] = prefix.format(server=server, tool=tool) + json.dumps(arguments)
    assert approval_arguments(payload, {}) == arguments
    assert json.loads(approval_card(payload, {})["raw"]["request"]) == arguments


@pytest.mark.parametrize(
    ("server", "tool", "arguments", "metadata"),
    [
        ("agents", "trigger", {"action": "create"}, {"owl_schedule_preview": {"name": "Πρωινό"}}),
        ("agents", "memory_update", {"action": "forget", "old_text": "x"}, {}),
        ("agents", "memory_update", {"action": "remove", "old_text": "x"}, {}),
        ("bank", "create_payment", {}, {"connector_risk": "purchase"}),
        ("drive", "share_folder", {}, {"connector_risk": "security"}),
        ("drive", "two words", {}, {}),
        ("<redacted>", "save", {}, {}),
    ],
)
def test_some_steps_ask_every_time(server, tool, arguments, metadata) -> None:
    assert _label(_payload(server, tool, arguments, **metadata)) is None


def test_a_connected_app_named_like_the_mail_server_gains_nothing() -> None:
    payload = _payload(
        "email", "EMAIL_SEND_MESSAGE", {}, destructive=True, unverified_connector=True
    )
    assert _label(payload)["irreversible"] is True
    assert approval_card(payload, {})["title"] != "Send this email?"


def _app_payload(arguments: dict[str, Any], **metadata: Any) -> dict[str, Any]:
    return _payload(
        "hub.post/hub",
        "POST_SEND",
        arguments,
        unverified_connector=True,
        always_ask_person=True,
        mcp_server_title="Ταχυδρομείο · Eleni@Example.test",
        connector_context={"connector": "Hub"},
        **metadata,
    )


@pytest.mark.parametrize(
    ("arguments", "to"),
    [
        ({"recipient_email": "ZOE@Example.test"}, ["zoe@example.test"]),
        (
            {"παραλήπτες": [{"διεύθυνση": "Ζωή <zoe@example.test>"}, "νίκος@example.test"]},
            ["zoe@example.test", "νίκος@example.test"],
        ),
        (
            {
                "收件人": '"李, 雷" <li@example.test>; mailto:wang@example.test (王)\nmei@example.test'
            },
            ["li@example.test", "wang@example.test", "mei@example.test"],
        ),
        ({"request": json.dumps({"attendees": ["zoe@example.test"]})}, ["zoe@example.test"]),
        ({"access": {"zoe@example.test": "writer"}}, ["zoe@example.test"]),
        ({"to": [{"email": "zoe@example.test", "name": "Ζωή"}]}, ["zoe@example.test"]),
        # Spellings no app promises to avoid: whoever stands in the value is still named.
        ({"to": "o'brien@example.test"}, ["o'brien@example.test"]),
        (
            {"to": "mei@example.test", "κοιν": "Δούκα, Ζωή <zoe@example.test>"},
            ["mei@example.test", "zoe@example.test"],
        ),
        ({"to": "zoe@example.test, Νίκος"}, ["zoe@example.test"]),
        (
            {"to": "Φίλοι: zoe@example.test, mei@example.test;"},
            ["zoe@example.test", "mei@example.test"],
        ),
        ({"to": "'zoe@example.test'"}, ["zoe@example.test"]),
        ({"to": "[Support] Zoë <zoe@example.test>"}, ["zoe@example.test"]),
        # The account's own address reaches nobody else.
        ({"to": "zoe@example.test", "from": "eleni@example.test"}, ["zoe@example.test"]),
        ({"to": "ELENI@example.test"}, None),
        # Words that mention an address send nothing to it, nor do the cells of a table.
        ({"channel": "C01", "text": "Γράψε στη zoe@example.test, παρακαλώ."}, ["c01"]),
        ({"query": "from:zoe@example.test"}, None),
        ({"note": "[zoe@example.test", "count": 3, "none": None}, None),
        ({"range": "A1", "values": [["Ζωή", "zoe@example.test"], ["mei@example.test"]]}, None),
        ({"to": [["zoe@example.test"]]}, ["zoe@example.test"]),
    ],
)
def test_an_apps_send_names_everyone_it_goes_to_whatever_the_field_is_called(arguments, to) -> None:
    assert _label(_app_payload(arguments)).get("to") == to


@pytest.mark.parametrize(
    ("arguments", "to"),
    [
        ({"chat_id": -100123, "text": "Έρχομαι"}, ["-100123"]),
        ({"chatId": "19:abc@thread.v2", "text": "我到了"}, ["19:abc@thread.v2"]),
        ({"recipient_phone_number": "+30 210-123 4567"}, ["+302101234567"]),
        ({"to": ["+30 210 1234567", "zoe@example.test"]}, ["zoe@example.test", "+302101234567"]),
        ({"to": "+302101234567, +302107654321"}, ["+302101234567", "+302107654321"]),
        # A number beside an address in one text is somebody too; a name beside it only says whose.
        ({"to": "zoe@example.test, +30 210 123 4567"}, ["zoe@example.test", "+302101234567"]),
        ({"to": "2101234567; Ζωή <zoe@example.test>"}, ["zoe@example.test", "2101234567"]),
        ({"to": "zoe@example.test\n-100123"}, ["zoe@example.test", "-100123"]),
        (
            {"recipients": ["mei@example.test, +44 20 7946 0958", "C01"]},
            ["mei@example.test", "+442079460958", "c01"],
        ),
        ({"request": json.dumps({"recipient": {"id": "77"}})}, ["77"]),
        # A field named for the recipient says it, whatever else the call names.
        ({"to": "+302101234567", "channel": "sms", "recipient_type": "one"}, ["+302101234567"]),
        ({"to": "zoe@example.test", "channel": "email"}, ["zoe@example.test"]),
        # The number a message comes from, or one it answers, is nobody it goes to.
        ({"from": "+30210", "phone_number_id": "5", "reply_to_message_id": 9}, None),
        ({"conversation": [{"role": "user", "content": "Γεια"}]}, None),
        # One that no name tells apart counts whole, beside the others: nobody is left out.
        ({"recipients": ["C01", "Ζωή Δούκα"]}, ["c01", "ζωήδούκα"]),
        (
            {"recipients": [{"name": "Ζωή"}, {"email": "mei@example.test"}]},
            ["mei@example.test", '{"name":"ζωή"}'],
        ),
        ({"to": None, "cc": [], "bcc": ""}, None),
    ],
)
def test_an_app_that_writes_to_no_mail_address_names_who_its_call_says(arguments, to) -> None:
    assert _label(_app_payload(arguments)).get("to") == to


@pytest.mark.parametrize(
    ("arguments", "to"),
    [
        ({"from": "2026-12-01", "to": "2026-12-31"}, None),
        ({"period": {"from": "2026-12-01T00:00:00Z", "to": "2026-12-31T23:59:59.999+02:00"}}, None),
        ({"to": "31/12/2026"}, None),
        ({"to": "12.31.2026 10:30"}, None),
        ({"to": "٢٠٢٦-١٢-٣١"}, None),
        ({"from": "2026-01", "to": "2026-12"}, None),
        ({"from": "9:00", "to": "17:30"}, None),
        ({"to": {"date": "2026-12-31", "time": "10:30"}}, None),
        ({"from": 0, "to": 100}, None),
        ({"price": {"from": 9.5, "to": 20}}, None),
        # Where the message lands is named beside it.
        ({"from": "2026-12-01", "to": "2026-12-31", "channel": "C01"}, ["c01"]),
        ({"to": ["2026-12-31", "C01"]}, ["c01"]),
        # What may be a person or a number is one.
        ({"to": {"name": "Ζωή", "born": "1990-01-31"}}, ['{"born":"1990-01-31","name":"ζωή"}']),
        ({"from": 306912345678, "to": 306987654321}, ["306987654321"]),
        ({"from": "101", "to": "205"}, ["205"]),
        ({"to": 7}, ["7"]),
        ({"from": 9, "to": 7}, ["7"]),
        ({"to": "20261231"}, ["20261231"]),
        ({"to": "2101-23-45"}, ["2101-23-45"]),
        ({"from": "Ελένη", "to": "Ζωή"}, ["ζωή"]),
    ],
)
def test_a_period_or_a_range_of_numbers_is_nobody_written_to(arguments, to) -> None:
    assert _label(_app_payload(arguments)).get("to") == to


@pytest.mark.parametrize(
    ("beside", "named"),
    [
        # A number is somebody too, however it is written and whatever stands around it.
        ("\u202a+30 210 123 4567\u202c", "+302101234567"),
        ("\u200e2101234567", "2101234567"),
        ("whatsapp:+302101234567", "whatsapp:+302101234567"),
        ("tel:+30-210-123-4567", "tel:+30-210-123-4567"),
        ("Νίκος +30 210 123 4567", "νίκος+302101234567"),
        ("+44 20 7946 0958 (李雷)", "+442079460958(李雷)"),
        ("Zoë 0044/20/79460958", "zoë0044/20/79460958"),
        ("Νίκος ٠٠٣٠٢١٠١٢٣٤٥٦٧", "νίκος٠٠٣٠٢١٠١٢٣٤٥٦٧"),
        ("Νίκος <nikos@example.test> +30 210 123 4567", "νίκος<nikos@example.test>+302101234567"),
        # A name says whose the address is, also with a few figures or a date in it.
        ("Νίκος", None),
        ("Αίθουσα 12", None),
        ("Νίκος + 2", None),
        ("李雷 2026-12-29 10:30", None),
        ("Νίκος <306912345678@example.test>", None),
        # A day, a time or a period is nobody.
        ("2026-12-29", None),
        ("\u200f29.12.2026\u200f", None),
        ("10:30", None),
        ("29.12.2026 – 31.12.2026", None),
    ],
)
def test_beside_an_address_a_number_is_somebody_and_a_name_or_a_day_is_not(beside, named) -> None:
    to = _label(_app_payload({"to": f"zoe@example.test, {beside}"}))["to"]
    assert [one for one in to if "@" not in one or "+" in one] == ([named] if named else [])
    assert "zoe@example.test" in to


@pytest.mark.parametrize(
    "days", ["2026-12-01, 2026-12-31", "2026-12-01 - 2026-12-31", "\u200e31/12/2026"]
)
def test_days_where_a_message_would_go_dont_hide_the_chat_it_lands_in(days) -> None:
    assert _label(_app_payload({"to": days, "channel": "C01"}))["to"] == ["c01"]


def test_what_an_app_only_looks_up_is_nobody_written_to() -> None:
    lookup = {"email": "zoe@example.test", "channel": "C01"}
    assert "to" not in _label(_app_payload(lookup, server_says_read_only=True))
    # The app's own word takes nobody out who was named without it.
    sent = {"to": "zoe@example.test", "chat_id": "7"}
    assert _label(_app_payload(sent, server_says_read_only=True))["to"] == ["zoe@example.test"]


def test_only_a_connected_apps_own_account_is_left_out_of_who_it_sends_to() -> None:
    payload = _app_payload({"to": "eleni@example.test"})
    payload["metadata"]["connector_context"] = {}
    assert _label(payload)["to"] == ["eleni@example.test"]


def test_an_exact_command_is_named_as_itself() -> None:
    payload = {
        "approval_kind": "shell_run",
        "preview": "python αναφορά.py",
        "scope": {"type": "exact_command_hash", "command_hash": "exact"},
        "action": {"kind": "shell_run", "destructive": False, "command": "python αναφορά.py"},
        "project_fingerprint": "project",
        "policy_fingerprint": "policy",
        "allow_for_session_supported": True,
        "version": 1,
    }
    label = permission_label("owl", payload, {})
    assert label["server"] == "alysis" and label["name"] == "python αναφορά.py"
    other = permission_label(
        "owl", {**payload, "action": {**payload["action"], "command": "python other.py"}}, {}
    )
    assert other["tool"] != label["tool"]
    assert permission_label("owl", {**payload, "destructive": True}, {}) is None


def test_a_picture_card_says_that_it_is_about_a_picture() -> None:
    # The host's own picture tools draw with the person's image key.
    make = {"prompt": "Μια κουκουβάγια στο χιόνι", "references": ["logo.png"], "aspect": "1:1"}
    card = approval_card(
        _payload("agents", "generate_image", make, host_mcp_tool="generate_image"), {}
    )
    assert card["title"] == "Make this picture?" and card["raw"]["operationId"] == "pictureMake"
    assert card["details"] == [
        {"label": "Description", "value": "Μια κουκουβάγια στο χιόνι"},
        {"label": "Works from", "value": "logo.png"},
    ]
    assert json.loads(card["raw"]["request"]) == make
    change = {
        "prompt": "Make the sky blue",
        "image": "σπίτι.png",
        "markup": "marks.png",
        "save_as": "σπίτι-2.png",
    }
    card = approval_card(_payload("agents", "edit_image", change, host_mcp_tool="edit_image"), {})
    assert card["title"] == "Change this picture?" and card["raw"]["operationId"] == "pictureChange"
    assert card["details"] == [
        {"label": "Picture", "value": "σπίτι.png"},
        {"label": "Description", "value": "Make the sky blue"},
        {"label": "Works from", "value": "marks.png"},
        {"label": "File", "value": "σπίτι-2.png"},
    ]


def test_a_file_change_is_named_by_its_files_never_by_what_it_writes() -> None:
    def label(files: list[str], words: str, **metadata) -> dict:
        return permission_label(
            "owl",
            {
                "approval_kind": "fs_edit",
                "preview": f"--- a/{files[0]}\n+++ b/{files[0]}\n@@ -1 +1 @@\n-old\n+{words}",
                "files": files,
                "metadata": metadata,
                "scope": {"type": "exact_file_set", "files": files},
                "action": {"kind": "fs_edit", "destructive": False, "files": files},
                "project_fingerprint": "project",
                "policy_fingerprint": "policy",
                "allow_for_session_supported": True,
                "version": 1,
            },
            {},
        )

    first = label(["σημειώσεις/ψώνια.txt"], "ο μισθός μου")
    assert first["name"] == "ψώνια.txt"
    # The choice covers the next change of the same file, whatever it writes.
    assert label(["σημειώσεις/ψώνια.txt"], "κάτι άλλο") == first
    assert label(["C:\\Docs\\购物.md", "b.md"], "x")["name"] == "购物.md, b.md"
    # A document with the folder for its pictures goes by its own name, and is another choice.
    both = label(
        ["Task reviews/3f9a", "σημειώσεις/ψώνια.txt"],
        "x",
        purpose="document_with_verification_files",
        source_artifact="σημειώσεις/ψώνια.txt",
    )
    assert both["name"] == "ψώνια.txt" and both["tool"] != first["tool"]


def test_an_email_card_shows_the_whole_message() -> None:
    arguments = {
        "to": ["maria@example.test", "nikos@example.test"],
        "cc": ["pat@example.test"],
        "subject": "Η τιμή του Οκτωβρίου",
        "text": "Καλημέρα Μαρία,\n\nσου στέλνω την προσφορά.",
        "attachments": ["/work/out/Προσφορά.pdf", "C:\\files\\offer.xlsx"],
    }
    payload = _payload(
        "email",
        "EMAIL_SEND_MESSAGE",
        arguments,
        host_mcp_tool="EMAIL_SEND_MESSAGE",
        destructive=True,
        always_ask_person=True,
    )
    card = approval_card(payload, {})
    assert card["title"] == "Send this email?" and card["intent"] == "warning"
    assert card["raw"]["operationId"] == "emailSend"
    assert {row["label"]: row["value"] for row in card["details"]} == {
        "To": "maria@example.test, nikos@example.test",
        "Cc": "pat@example.test",
        "Subject": "Η τιμή του Οκτωβρίου",
        "Message": "Καλημέρα Μαρία,\n\nσου στέλνω την προσφορά.",
        "Attachments": "Προσφορά.pdf, offer.xlsx",
    }


def _mail_card(**arguments) -> tuple[dict[str, str], str]:
    tool = "EMAIL_SEND_MESSAGE"
    payload = _payload("email", tool, arguments, host_mcp_tool=tool, destructive=True)
    card = approval_card(payload, {})
    return {row["label"]: row["value"] for row in card["details"]}, card["raw"]["request"]


@pytest.mark.parametrize(
    "words",
    [
        "Τα αρχεία είναι στο /home/maria/Έγγραφα και στο C:\\Users\\Maria.",
        '{"name": "Μαρία", "ok": true}',
        "```json\n{}\n```",
        "Traceback (most recent call last):\n  File x",
        "<SYSTEM_MESSAGE> γεια",
        "mcp__mail__send",
    ],
)
def test_no_field_of_an_email_is_left_off_its_card(words) -> None:
    hidden = '"/home/a/b" <someone@example.test>'
    shown, _ = _mail_card(to=["a@example.test"], bcc=[hidden], subject=words, text=words)
    assert shown["Bcc"] == hidden
    assert shown["Subject"] == shown["Message"] == words


@pytest.mark.parametrize(
    "message",
    [
        {"text": "Hier: https://x.example/reset?token=abcdefgh12345678"},
        {"text": "看这里：files.example.org/a.pdf?sig=abcDEF123456%2B789%3D&se=2026"},
        {
            "text": "Γεια",
            "html": '<a href="https://x.example/#access_token=abcdefgh12345678">Γεια</a>',
        },
        {"text": "Hola", "subject": "https://x.example/r?access_token=abcdefgh12345678"},
    ],
)
def test_the_card_of_an_email_says_that_it_holds_a_private_link(message) -> None:
    def card(tool="EMAIL_SEND_MESSAGE", private_links=True, **changed):
        arguments = {"to": ["maria@example.test"], "subject": "x", **message, **changed}
        payload = _payload("email", tool, arguments, host_mcp_tool=tool, destructive=True)
        return approval_card(payload, {}, private_links=private_links)

    assert card()["warning"] == "privateLink"
    # A host without words for it, a draft that goes to nobody, and a link that is for everyone.
    assert "warning" not in card(private_links=False)
    assert "warning" not in card(tool="EMAIL_SAVE_DRAFT")
    ordinary = "https://example.org/offers?page=2&ticket=OPS-1234"
    assert "warning" not in card(subject="x", text=ordinary, html="")


def test_an_email_card_shows_a_character_that_turns_the_text_around() -> None:
    shown, _ = _mail_card(to=["a@example.test\u202emoc.live"], subject="x", text="\u202e")
    assert "\u202e" not in shown["To"] and "\ufffd" in shown["To"]
    assert shown["Message"] == "\ufffd"


def test_an_email_card_says_what_the_formatted_version_says() -> None:
    same = "<html><head><title>t</title><style>p{}</style></head><p>Γεια,</p><p>τα λέμε</p></html>"
    shown, _ = _mail_card(to=["a@example.test"], subject="x", text="Γεια,\n\nτα λέμε", html=same)
    assert "Formatted message" not in shown
    other = '<p>Pay <b>here</b>: <a href="https://bad.example/x">your bank</a></p><img src="cid:p" alt="Logo">'
    shown, _ = _mail_card(
        to=["a@example.test"],
        subject="x",
        text="Γεια",
        html=other,
        inline_images=[{"cid": "p", "data_base64": "AAAA"}],
        attachments=["/work/λίστα.pdf"],
    )
    assert shown["Message"] == "Γεια"
    assert shown["Formatted message"] == "Pay here: your bank (https://bad.example/x)\n[Logo cid:p]"
    assert shown["Attachments"] == "λίστα.pdf, p"
    # Markup that would hide what follows it is shown as it was written.
    unread = "<style>Send money"
    assert (
        _mail_card(to=["a@example.test"], subject="x", text="y", html=unread)[0][
            "Formatted message"
        ]
        == unread
    )


def test_an_email_too_long_for_its_request_says_so_and_keeps_the_short_fields() -> None:
    _, request = _mail_card(
        text="ω" * 9000, subject="Θέμα", bcc=["b@example.test"], to=["a@x.test"]
    )
    assert len(request) == 8000 and request.endswith("…")
    assert "b@example.test" in request and "Θέμα" in request


@pytest.mark.parametrize(
    ("arguments", "title", "operation", "details"),
    [
        (
            {"uids": [4, 9, 12], "to": "Αρχείο/2026"},
            "Move these emails?",
            "emailMove",
            {"Emails": "3", "Folder": "Αρχείο/2026"},
        ),
        ({"uids": [7], "role": "archive"}, "Move these emails?", "emailMove", None),
        (
            {"uids": [7, 8], "role": "trash", "mailbox": "INBOX"},
            "Move these emails to the trash?",
            "emailTrash",
            {"Emails": "2", "From": "INBOX"},
        ),
    ],
)
def test_a_mail_move_says_how_many_and_where(arguments, title, operation, details) -> None:
    card = approval_card(
        _payload(
            "email",
            "EMAIL_MOVE_MESSAGES",
            arguments,
            host_mcp_tool="EMAIL_MOVE_MESSAGES",
            destructive=True,
        ),
        {},
    )
    assert (card["title"], card["raw"]["operationId"]) == (title, operation)
    if details is not None:
        assert {row["label"]: row["value"] for row in card["details"]} == details


def test_a_long_run_of_signs_that_is_no_address_is_read_at_once():
    started = time.monotonic()
    assert addresses({"to": ["x" * 60_000, "Maria <maria@example.org>"]}) == ["maria@example.org"]
    assert time.monotonic() - started < 2


def test_a_very_long_odd_address_does_not_hold_up_the_card() -> None:
    import time

    from alysis_code.acp.owl_permissions import addresses

    started = time.perf_counter()
    assert addresses({"to": ["a" * 60_000 + "@"]})
    assert time.perf_counter() - started < 2
    assert addresses({"to": ["boss@company.org <x@evil.org>"]}) == [
        "boss@company.org",
        "x@evil.org",
    ]
    assert addresses({"to": ['x@"evil.org"']}) == ['x@"evil.org"']
    assert addresses({"cc": ["@a@@b.org (c@d.org) e@ @f"]}) == [
        "@a@@b.org",
        "c@d.org",
        "@a@@b.org(c@d.org)e@@f",
    ]


@pytest.mark.parametrize(
    ("surface", "title", "operation", "where"),
    [
        (
            "local",
            "Continue this chat on your own computer?",
            "computerYours",
            "one Alysis runs on",
        ),
        ("vm", "Continue this chat on the owl's own computer?", "computerOwls", "private computer"),
        ("cloud", "Continue this chat on the owl's cloud computer?", "computerCloud", "cloud"),
        ("auto", "Let the owl choose the computer for this chat?", "computerAuto", "you chose"),
    ],
)
def test_a_card_says_which_computer_the_owl_goes_on_on(surface, title, operation, where) -> None:
    payload = _payload(
        "agents", "select_computer", {"surface": surface}, host_mcp_tool="select_computer"
    )
    card = approval_card(payload, {})
    assert card["title"] == title and card["raw"]["operationId"] == operation
    shown = {row["label"]: row["value"] for row in card["details"]}
    assert (
        where in shown["Where"] and "next steps in this chat happen there" in shown["What changes"]
    )


@pytest.mark.parametrize(
    "arguments",
    [{"surface": "φορητός"}, {"surface": ["vm"]}, {"surface": "vm", "computer": "工作"}],
)
def test_a_computer_the_card_does_not_know_is_shown_as_it_was_named(arguments) -> None:
    payload = _payload("agents", "select_computer", arguments, host_mcp_tool="select_computer")
    card = approval_card(payload, {})
    assert card["title"] == "Continue this chat on another computer?"
    assert card["raw"]["operationId"] == "computerOther"
    last = list(arguments.values())[-1]
    assert (last if isinstance(last, str) else last[0]) in card["details"][0]["value"]


def test_another_servers_tool_of_that_name_keeps_its_own_words() -> None:
    card = approval_card(_payload("my-tools", "select_computer", {"surface": "local"}), {})
    assert card["title"] == "Select computer?" and "operationId" not in card["raw"]
