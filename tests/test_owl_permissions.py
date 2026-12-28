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
        ("'maria@example.test'", ["maria@example.test"]),
        ("thief@example.org\u0001", ["thief@example.org"]),
        ("thief@exam\u200bple.org", ["thief@example.org"]),
        ("@maria", ["@maria"]),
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
