"""Prepare outgoing messages on the running job and bind Send to one version."""

from __future__ import annotations

import threading
import time
import unicodedata
from collections.abc import Callable
from copy import deepcopy
from html.parser import HTMLParser
from types import EllipsisType
from typing import Any
from uuid import uuid4

import regex

from ..ide.protocol import redact_secrets
from ..private_text import holds_private_link, holds_private_text, without_ways_in
from .owl_operations import OwlDelivery

_BODY_KEYS = ("body", "message_body", "message", "text", "content")
_TO_KEYS = ("to", "recipient_email", "recipient", "recipients", "channel", "channel_id")


def _recipients(value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value]
    return [item.strip() for item in values if isinstance(item, str) and item.strip()]


class _DraftMarkup(HTMLParser):
    """The review card only represents plain text, including after an edit."""

    found = False

    def _markup(self, *_: object) -> None:
        self.found = True

    handle_starttag = handle_endtag = handle_comment = _markup
    handle_decl = handle_pi = unknown_decl = _markup


_JOIN_CONTROL = regex.compile(r"\p{Join_Control}")
# Destinations double as dispatch IDs. Accept joins only after a virama,
# in a cursive joining context, or inside a pictographic ZWJ sequence.
_DESTINATION_JOIN = regex.compile(
    r"(?<=\p{ccc=Virama})\p{Join_Control}"
    r"|(?<=[\p{jt=L}\p{jt=D}]\p{jt=T}*)\p{Join_Control}(?=\p{jt=T}*[\p{jt=R}\p{jt=D}])"
    r"|(?<=\p{Extended_Pictographic}\p{gcb=Extend}*)\p{gcb=ZWJ}(?=\p{Extended_Pictographic})"
)


# What a program sends, whatever stands in it. Nobody writes that to somebody.
_HEADER = regex.compile(r"\bauthorization\s*[:=]\s*(?:bearer|basic)\s+[a-z0-9._~+/=-]{8}", regex.I)

# What the app's contract refuses in any text (keys in contracts/owls-turn-events/contract.mjs). It
# drops a card that holds one, and the owl would wait for an answer nobody can give. A word there
# begins after anything but a Latin letter, so also inside a Chinese sentence.
_NO_CARD = (
    regex.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"),
    regex.compile(
        r"\b(?:sk-[\w-]{16,}|(?:gh[pousr]_|github_pat_)\w{16,}|xox[baprs]-[\w-]{12,})\b",
        regex.A,
    ),
    regex.compile(r"(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/-]{12,}", regex.I),
    regex.compile(
        r"(?<![A-Za-z0-9_])(?:api[_ -]?key|password)\s*[:=]\s*[\"']?[A-Za-z0-9._~+/-]{12,}",
        regex.I,
    ),
    regex.compile(r"://[^/\s:@]+:(?!(?:[•*]+|<redacted>)@)[^/\s@]+@"),
)
# What it takes inside a link of a message, from a host whose cards warn of one (waysIn there).
_WAYS_IN = (
    regex.compile(r"\bAKIA[A-Z0-9]{16}\b", regex.A),
    regex.compile(
        r"(?<![A-Za-z0-9_])access[_ -]?token\s*[:=]\s*[\"']?[A-Za-z0-9._~+/-]{12,}", regex.I
    ),
)


def _private(value: Any, *, body: bool = False, links: bool = False) -> bool:
    """Whether it can't go out. A message is written text and may hold a link or speak of a
    password. Everything beside it is judged as what a program is given. With ``links`` the host
    warns of a link that lets its reader in, so the person decides about it."""
    if body:
        rest = without_ways_in(value) if links else value
        return (
            holds_private_text(value)
            or _HEADER.search(value) is not None
            or any(shape.search(value) for shape in _NO_CARD)
            or any(shape.search(rest) for shape in _WAYS_IN)
        )
    return redact_secrets(value) != value


def _held(args: dict[str, Any], body_key: str, *, links: bool = False) -> bool:
    body = args.get(body_key)
    written = isinstance(body, str)
    return (written and _private(body, body=True, links=links)) or _private(
        {key: value for key, value in args.items() if not (written and key == body_key)}
    )


def _display_value(
    value: object, *, body: bool = False, sender: bool = False, links: bool = False
) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= (24_000 if body else 1024):
        return False
    # Inspect a separate copy for concealed secrets or markup. Keep the exact original
    # for the card, the reviewed snapshot and the connector.
    joins = _JOIN_CONTROL if body or sender else _DESTINATION_JOIN
    visible = joins.sub("", value)
    if not visible.strip() or (not body and visible != visible.strip()):
        return False
    if visible != value and _private(visible, body=body, links=links):
        return False
    if body and "<" in visible:
        markup = _DraftMarkup()
        try:
            markup.feed(visible)
            markup.close()
        except (ValueError, AssertionError):
            return False
        if markup.found:
            return False
    return all(
        (body and c in "\n\t") or unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        for c in visible
    )


def _reviewed_fields(
    delivery: OwlDelivery, args: dict[str, Any], *, links: bool = False
) -> tuple[list[str], str] | None:
    """Only plain content and explicit, complete destinations fit this card."""
    key = delivery.body_field
    targets = delivery.target_fields
    if (
        delivery.reviewable is not True
        or not key
        or not targets
        or args.keys() != {key, *targets}
        or not _display_value(args[key], body=True, links=links)
    ):
        return None
    to = [args[field] for field in targets]
    # One address field can contain a list. A composite destination has one value per field.
    if len(to) == 1 and isinstance(to[0], list):
        to = list(to[0])
    if not 1 <= len(to) <= 100 or not all(_display_value(item) for item in to):
        return None
    return to, args[key]


DRAFT_TIMEOUT_S = 30 * 60


class OwlDrafts:
    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._publish: Callable[[dict[str, Any]], None] | None = None
        self._show_held = False
        self._links = False
        self._draft: dict[str, Any] | None = None
        self._decision: str | None = None
        self._typed_args: dict[str, Any] | None = None
        self._delivery: tuple[dict[str, Any], str] | None = None
        self._in_flight = False
        self._last_receipt: tuple[str, str] | None = None
        # The last draft ended because nobody answered it, not because someone said no.
        self.unanswered = False
        # The last draft got no card because of what is written in it, so nobody was asked at all.
        self.unshown = False

    def begin(
        self,
        publish: Callable[[dict[str, Any]], None] | None,
        *,
        show_held: bool = False,
        private_links: bool = False,
    ) -> None:
        """``private_links``: the host's card warns of a link that lets its reader in."""
        with self._changed:
            self._publish = publish
            self._show_held = show_held
            self._links = private_links
            self._draft = None
            self._decision = None
            self._delivery = None
            self._typed_args = None
            self._in_flight = False
            self._last_receipt = None
            self.unanswered = False
            self._changed.notify_all()

    def cancel(self) -> tuple[str, str] | None:
        with self._changed:
            self._decision = "canceled"
            self._typed_args = None
            self._changed.notify_all()
            if self._delivery is not None and self._in_flight:
                return self._delivery[0]["draftId"], "uncertain"
            return self._last_receipt

    def _with_warning(self, draft: dict[str, Any]) -> dict[str, Any]:
        """``draft`` with what its card warns of, which an edit can add or take away."""
        draft.pop("warning", None)
        if self._links and holds_private_link(draft["body"]):
            draft["warning"] = "privateLink"
        return draft

    def command(self, command: dict[str, Any]) -> bool:
        with self._changed:
            draft = self._draft
            publish = self._publish
            if not publish or not draft or self._decision is not None:
                return False
            if (
                command.get("draftId") != draft["draftId"]
                or type(command.get("version")) is not int
                or command.get("version") != draft["version"]
            ):
                return False
            action = command.get("type")
            if action in {"draft.edit", "draft.send"} and draft.get("sendable") is False:
                return False
            if action == "draft.edit":
                if set(command) != {"type", "draftId", "version", "body"}:
                    return False
                body = command.get("body")
                if (
                    not isinstance(body, str)
                    or not body.strip()
                    or len(body) > 24_000
                    or (
                        self._typed_args is not None
                        and not _display_value(body, body=True, links=self._links)
                    )
                    or body == draft["body"]
                    or _private(body, body=True, links=self._links)
                ):
                    return False
                publish({"stage": "resolution", "id": draft["draftId"], "status": "replaced"})
                self._draft = self._with_warning(
                    {
                        **draft,
                        "version": draft["version"] + 1,
                        "draftId": uuid4().hex,
                        "body": body,
                        "replaces": draft["draftId"],
                    }
                )
                publish({"stage": "draft", **self._draft})
            elif action in {"draft.send", "draft.discard"}:
                if set(command) != {"type", "draftId", "version"}:
                    return False
                self._decision = "send" if action == "draft.send" else "discarded"
                self._changed.notify_all()
            else:
                return False
            return True

    def wait(
        self,
        name: str,
        app: str,
        args: dict[str, Any],
        *,
        separate_approval: bool = False,
        delivery: OwlDelivery | None | EllipsisType = ...,
    ) -> tuple[str, dict[str, Any]] | None:
        """Only verified delivery metadata can produce a sendable draft."""
        # What is refused below shows no card, so nobody left it unanswered.
        self.unanswered = self.unshown = False
        if not isinstance(args, dict):
            return None
        if delivery is not ...:
            if not isinstance(delivery, OwlDelivery) or not _display_value(app, sender=True):
                return None
            args = deepcopy(args)
            if _private(app):
                return None
            if _held(args, delivery.body_field or "", links=self._links):
                self.unshown = self._publish is not None
                return None
            fields = _reviewed_fields(delivery, args, links=self._links)
            to, body = fields or ([], "")
            return self._review(
                args,
                delivery.body_field or "",
                {
                    "channel": delivery.channel,
                    "kind": delivery.kind,
                    "from": app,
                    "to": to,
                    "body": body,
                },
                sendable=fields is not None and not separate_approval,
                typed=True,
            )

        bodies = [key for key in _BODY_KEYS if key in args]
        targets = [key for key in _TO_KEYS if key in args]
        body_key = bodies[0] if len(bodies) == 1 else ""
        if _held(args, body_key, links=self._links):
            return None
        body = args.get(body_key)
        to = _recipients(args[targets[0]]) if len(targets) == 1 else []
        # Old callers may preview a draft without a descriptor. No spelling
        # of a tool or its fields authorizes sending or editing such a draft.
        draft = {
            "channel": "message",
            "kind": "message",
            "from": next(iter(_recipients(args.get("from") or args.get("sender"))), app),
            "to": to + _recipients(args.get("extra_recipients")),
            "body": body[:24_000]
            if isinstance(body, str) and args.get("is_html") is not True
            else "",
        }
        if subject := args.get("subject"):
            if isinstance(subject, str):
                draft["subject"] = subject
        for key in ("cc", "bcc"):
            if recipients := _recipients(args.get(key)):
                draft[key] = recipients
        return self._review(args, body_key, draft, sendable=False)

    def _review(
        self,
        args: dict[str, Any],
        body_key: str,
        draft: dict[str, Any],
        *,
        sendable: bool,
        typed: bool = False,
    ) -> tuple[str, dict[str, Any]] | None:
        with self._changed:
            publish = self._publish
            if (
                not publish
                or not (sendable or self._show_held)
                or self._draft is not None
                or self._delivery is not None
                or self._decision is not None
            ):
                return None
            self._last_receipt = None
            self._typed_args = args if typed and sendable else None
            self._draft = self._with_warning(
                {
                    "draftId": uuid4().hex,
                    "version": 1,
                    **draft,
                    **({} if sendable else {"sendable": False}),
                }
            )
            publish({"stage": "draft", **self._draft})
            return self._wait_for_send(args, body_key, publish)

    def _wait_for_send(
        self, args: dict[str, Any], body_key: str, publish: Callable[[dict[str, Any]], None]
    ) -> tuple[str, dict[str, Any]] | None:
        self.unanswered = False
        deadline = time.monotonic() + DRAFT_TIMEOUT_S
        while self._decision is None and (left := deadline - time.monotonic()) > 0:
            self._changed.wait(left)
            # Each ACP turn binds its own publisher. A retired waiter cannot take the next Send.
            if self._publish is not publish:
                return None
        decision = self._decision or "canceled"
        self.unanswered = self._decision is None
        draft, self._draft = self._draft, None
        if self._decision == "canceled" or not draft:
            return None
        self._decision = None
        if decision != "send":
            self._typed_args = None
            publish({"stage": "resolution", "id": draft["draftId"], "status": decision})
            return None
        self._delivery = draft, body_key
        self._in_flight = False
        if self._typed_args is not None:
            self._typed_args[body_key] = draft["body"]
            return draft["draftId"], deepcopy(self._typed_args)
        return draft["draftId"], {**args, body_key: draft["body"]}

    def retry(self, draft_id: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
        """A connector confirmed no dispatch. Keep the same version available to the person."""
        with self._changed:
            publish = self._publish
            if not publish or self._decision == "canceled" or self._delivery is None:
                return None
            draft, body_key = self._delivery
            if draft["draftId"] != draft_id or (
                self._typed_args is not None and self._typed_args != args
            ):
                return None
            self._delivery = None
            self._draft = draft
            publish({"stage": "resolution", "id": draft_id, "status": "failed", "retrying": True})
            return self._wait_for_send(args, body_key, publish)

    def begin_dispatch(self, draft_id: str) -> bool:
        with self._changed:
            if (
                self._decision == "canceled"
                or self._delivery is None
                or self._delivery[0]["draftId"] != draft_id
                or self._in_flight
            ):
                return False
            self._in_flight = True
            return True

    def report(self, draft_id: str, status: str) -> None:
        with self._changed:
            if self._delivery is None or self._delivery[0]["draftId"] != draft_id:
                return
            if self._publish and self._decision != "canceled":
                self._last_receipt = (draft_id, status)
                self._publish({"stage": "resolution", "id": draft_id, "status": status})
            self._typed_args = None
            self._delivery = None
            self._in_flight = False
