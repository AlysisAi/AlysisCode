"""Second reading, drafts against sends: what the send card of a connected app holds to."""

from __future__ import annotations

import threading
import time

from alysis_code.acp.owl_drafts import OwlDrafts
from alysis_code.acp.owl_operations import OwlDelivery

_MAIL = OwlDelivery(
    channel="email", kind="message", reviewable=True, body_field="body", target_fields=("to",)
)


def _review(drafts: OwlDrafts, args: dict, events: list, **options):
    """Run the wait as the tool call does, on its own thread, and hand back how to read its end."""
    result: list = []
    thread = threading.Thread(
        target=lambda: result.append(drafts.wait("send_mail", "Mail app", args, **options)),
        daemon=True,
    )
    thread.start()

    def card() -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            shown = [event for event in events if event.get("stage") == "draft"]
            if shown:
                return shown[-1]
            time.sleep(0.01)
        raise AssertionError("no card")

    def end():
        thread.join(5)
        assert not thread.is_alive()
        return result[0]

    return card, end


def test_a_send_flag_or_hidden_recipient_beside_the_text_never_gets_a_send_button() -> None:
    # A "draft" tool that also takes send=true, or a copy nobody sees on the card: the card shows
    # only who and what, so anything more keeps the call from being sendable at all.
    for extra in ({"send": True}, {"draft": False}, {"bcc": ["x@else.example"]}):
        drafts, events = OwlDrafts(), []
        drafts.begin(events.append)
        args = {"to": ["a@one.example"], "body": "Hello", **extra}
        assert drafts.wait("create_draft", "Mail app", args, delivery=_MAIL) is None
        assert events == []


def test_the_text_the_person_changed_is_the_text_that_goes_out() -> None:
    drafts, events = OwlDrafts(), []
    drafts.begin(events.append)
    card, end = _review(
        drafts, {"to": ["a@one.example"], "body": "The owl's words"}, events, delivery=_MAIL
    )
    first = card()
    assert drafts.command(
        {
            "type": "draft.edit",
            "draftId": first["draftId"],
            "version": first["version"],
            "body": "The person's words",
        }
    )
    second = card()
    # The card the person no longer sees cannot send.
    assert not drafts.command(
        {"type": "draft.send", "draftId": first["draftId"], "version": first["version"]}
    )
    assert drafts.command(
        {"type": "draft.send", "draftId": second["draftId"], "version": second["version"]}
    )
    draft_id, sent = end()
    assert draft_id == second["draftId"]
    assert sent == {"to": ["a@one.example"], "body": "The person's words"}


def test_a_turn_that_ends_after_send_was_pressed_sends_nothing_more() -> None:
    drafts, events = OwlDrafts(), []
    drafts.begin(events.append)
    card, end = _review(drafts, {"to": ["a@one.example"], "body": "Hello"}, events, delivery=_MAIL)
    shown = card()
    assert drafts.command(
        {"type": "draft.send", "draftId": shown["draftId"], "version": shown["version"]}
    )
    draft_id, _ = end()
    drafts.cancel()
    assert drafts.begin_dispatch(draft_id) is False


def test_a_call_that_needs_its_own_yes_cannot_be_sent_from_the_draft_card() -> None:
    drafts, events = OwlDrafts(), []
    drafts.begin(events.append, show_held=True)
    card, end = _review(
        drafts,
        {"to": ["a@one.example"], "body": "Hello"},
        events,
        delivery=_MAIL,
        separate_approval=True,
    )
    shown = card()
    assert shown["sendable"] is False
    assert not drafts.command(
        {"type": "draft.send", "draftId": shown["draftId"], "version": shown["version"]}
    )
    assert drafts.command(
        {"type": "draft.discard", "draftId": shown["draftId"], "version": shown["version"]}
    )
    assert end() is None
