"""Live connection state for account apps named by the person."""

from __future__ import annotations

import re
import threading
import time
import unicodedata
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from .. import hub_apps
from ..agent.owl_messages import SEND
from ..agent.tool_definition import ToolDef
from ..llm.types import ToolCall
from ..mcp.plugin_hub import is_hub_plugin
from .owl_text import chat_note
from .owl_turn import _public_text

CONNECT_TOOL = "connect_owl_app"
_CATALOG_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")


def _key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _valid_request(args: dict[str, Any]) -> bool:
    app, benefit = args.get("app"), args.get("benefit")
    return (
        type(args.get("check_only", False)) is bool
        and isinstance(app, str)
        and 1 <= len(app.strip()) <= 100
        and isinstance(benefit, str)
        and 1 <= len(benefit.strip()) <= 240
        and len(benefit.splitlines()) == 1
        and _public_text(benefit) == benefit
    )


def connection_batch(
    calls: Sequence[ToolCall], *, opening: bool, discovery: ToolDef | None = None
) -> bool:
    """Allow one leading chat acknowledgement and at most one interactive choice.

    Check the whole response before dispatch. Multiple app checks must all be
    explicitly read-only, even if some of those apps are already connected.
    """
    if not calls or any(not isinstance(call.arguments, dict) for call in calls):
        return False
    if len({call.id for call in calls}) != len(calls):
        return False
    if calls[0].name == SEND:
        note = calls[0].arguments
        if not (
            opening
            and set(note) == {"kind", "text"}
            and note["kind"] == "ack"
            and isinstance(note["text"], str)
            and chat_note(note["text"])
        ):
            return False
        calls = calls[1:]
    searches = [c for c in calls if c.name == "tool_search"]
    if searches:
        # Schema discovery is local and cannot dispatch an app action. Only
        # allow the actual built-in alongside explicit status-only lookups.
        from ..agent.tool_discovery import search_arguments

        if (
            len(searches) != 1
            or discovery is None
            or discovery.name != "tool_search"
            or discovery.metadata.get("tool_type") != "builtin"
            or not isinstance(discovery.metadata.get("discovery_state"), dict)
            or searches[0].arguments.keys() - {"names", "query", "limit", "offset"}
        ):
            return False
        try:
            search_arguments(searches[0].arguments)
        except ValueError:
            return False
        calls = [c for c in calls if c.name != "tool_search"]
    return bool(calls) and all(
        call.name == CONNECT_TOOL
        and call.arguments.keys() <= {"app", "benefit", "check_only"}
        and _valid_request(call.arguments)
        and ((not searches and len(calls) == 1) or call.arguments.get("check_only") is True)
        for call in calls
    )


def _matches(client: hub_apps.HubAppsClient, app: str) -> list[dict[str, Any]]:
    rows = client.catalog(app).get("apps")
    if not isinstance(rows, list):
        raise hub_apps.HubAppsError("unavailable")
    query = _key(app)
    matches = []
    for row in rows:
        # A malformed list is not an authoritative absence or a unique match.
        if not (
            isinstance(row, dict)
            and is_hub_plugin(row.get("id"))
            and isinstance(row.get("name"), str)
            and row["name"].strip()
            and isinstance(row.get("catalog_id"), str)
            and _CATALOG_ID.fullmatch(row["catalog_id"])
        ):
            raise hub_apps.HubAppsError("unavailable")
        if query in {_key(row["name"]), row["catalog_id"]}:
            matches.append(row)
    return matches


class _ChooseAccount(Exception):
    """The broker lists an active account but cannot bind a single identity."""


class OwlConnections:
    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._card: dict[str, Any] | None = None
        self._publish: Callable[[dict[str, Any]], None] | None = None
        self._on_lookup: Callable[[bool], None] | None = None
        self._cancelled = False
        self._wake = False
        self._starting = False
        self._turn = 0
        self._dismissed: set[str] = set()
        self.refresh: Callable[[str, str], bool] = lambda _app, _account: False
        self.exclude: frozenset[str] = frozenset()

    def begin(
        self,
        publish: Callable[[dict[str, Any]], None] | None,
        *,
        on_lookup: Callable[[bool], None] | None = None,
    ) -> None:
        with self._changed:
            # Wake the prior turn even if a new message follows Stop immediately.
            self._turn += 1
            self._dismissed.clear()
            self._card = None
            self._publish = publish
            self._on_lookup = on_lookup
            self._changed.notify_all()
            self._cancelled = False
            self._wake = False
            self._starting = False

    def cancel(self) -> None:
        with self._changed:
            self._cancelled = True
            self._changed.notify_all()

    @staticmethod
    def _account(client: hub_apps.HubAppsClient, app_id: str) -> dict[str, Any] | None:
        listed = client.connections()
        rows = listed.get("connections")
        if not isinstance(rows, list) or any(
            not isinstance(row, dict)
            or not isinstance(row.get("app"), str)
            or not isinstance(row.get("status"), str)
            for row in rows
        ):
            raise hub_apps.HubAppsError("unavailable")
        active = [
            row
            for row in rows
            if hub_apps.hub_app_id(row["app"]) == app_id and row.get("status") == "active"
        ]
        if not active:
            return None
        selected = hub_apps.selected_hub_account(app_id, active)
        if not selected:
            raise _ChooseAccount
        if selected["id"] != f"added-{app_id}" and listed.get("account_selection") != 1:
            raise hub_apps.HubAppsError("unavailable")
        return selected

    def command(self, command: dict[str, Any]) -> dict[str, Any]:
        action, identifier = command.get("type"), command.get("requestId")
        with self._changed:
            card = self._card
            if not card or self._cancelled or identifier != card["requestId"]:
                return {"accepted": False}
            app_id = card["app"]["icon"]
            if app_id in self._dismissed:
                return {"accepted": False}
            if action == "connect.dismiss":
                self._dismissed.add(app_id)
                self._changed.notify_all()
                return {"accepted": True}
            if action == "connect.completed":
                if command.get("app") != card["app"]:
                    return {"accepted": False}
                self._wake = True
                self._changed.notify_all()
                return {"accepted": True}
            if action != "connect.start" or self._starting:
                return {"accepted": False}
            self._starting = True
        try:
            value = hub_apps.HubAppsClient.from_saved_account(timeout_s=6).connect(app_id)
            url = value.get("url") or value.get("authorization_url") or value.get("redirect_url")
            added = value.get("added") is True
            parsed = urlsplit(url) if isinstance(url, str) and not added else None
            if not added and (
                not parsed
                or parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                return {"accepted": False}
        except (ValueError, hub_apps.HubAppsError):
            return {"accepted": False}
        finally:
            with self._changed:
                if self._card is card:
                    self._starting = False
        with self._changed:
            if self._card is not card or self._cancelled or app_id in self._dismissed:
                return {"accepted": False}
            if self._publish:
                self._publish({"stage": "resolution", "id": identifier, "status": "signingIn"})
            if added:
                return {"accepted": True}
            return {"accepted": True, "openUrl": url}

    def check(self, args: dict[str, Any]) -> dict[str, Any]:
        app, benefit = args.get("app"), args.get("benefit")
        check_only = args.get("check_only", False)
        with self._changed:
            turn, publish = self._turn, self._publish
            if self._cancelled:
                return {"status": "canceled"}
        if publish is None or not _valid_request(args):
            return {"error": "Use the app's name and one short reason it is needed."}

        def result(status: str, *, observed: bool, **details: Any) -> dict[str, Any]:
            # Only the host knows whether a lookup succeeded. A model's answer, a
            # sign-in callback or a card dismissal alone cannot establish that.
            with self._changed:
                if turn != self._turn or self._cancelled:
                    return {"status": "canceled"}
                if self._on_lookup:
                    self._on_lookup(observed)
            return {"status": status, **details}

        try:
            client = hub_apps.HubAppsClient.from_saved_account(timeout_s=8)
            matches = _matches(client, app)
            if len(matches) != 1:
                choices = sorted({row["catalog_id"] for row in matches})
                if len(choices) > 1:
                    return result(
                        "unavailable",
                        observed=True,
                        choices=choices[:5],
                        guidance="Ask which app they mean using these IDs. Do not choose for them.",
                    )
                return result(
                    "unavailable",
                    observed=True,
                    guidance="The catalog did not identify one matching app. Ask for its exact name.",
                )
            app_id = hub_apps.hub_app_id(matches[0]["catalog_id"])
            if app_id in self.exclude:
                return result(
                    "unavailable", observed=True, guidance="The app is disabled for this owl."
                )
            with self._changed:
                if turn != self._turn or self._cancelled:
                    return {"status": "canceled"}
                if app_id in self._dismissed:
                    return {"status": "dismissed"}
            account = self._account(client, app_id)
            with self._changed:
                if turn != self._turn or self._cancelled:
                    return {"status": "canceled"}
                if app_id in self._dismissed:
                    return {"status": "dismissed"}
            if check_only:
                return result("connected" if account else "notConnected", observed=True)
            if account:
                if self.refresh(app_id, account["id"]):
                    return result(
                        "connected", observed=True, guidance="This account was already connected."
                    )
                return result(
                    "unavailable",
                    observed=False,
                    guidance="App tools could not be loaded. Try again.",
                )
        except _ChooseAccount:
            return result(
                "unavailable", observed=True, guidance="Choose one account in Connect apps."
            )
        except hub_apps.HubAppsError:
            return result(
                "unavailable",
                observed=False,
                guidance="Live connection status could not be checked.",
            )
        card = {
            "requestId": uuid4().hex,
            "app": {"name": _public_text(matches[0]["name"]).strip() or app_id, "icon": app_id},
            "benefit": benefit.strip(),
            "reason": "notConnected",
        }
        with self._changed:
            if turn != self._turn or self._cancelled:
                return {"status": "canceled"}
            if app_id in self._dismissed or self._card is not None:
                return {"status": "dismissed"}
            self._starting = False
            self._card = card
            publish({"stage": "card", **card})
        deadline = time.monotonic() + 1800
        status = "canceled"
        account = None
        try:
            while time.monotonic() < deadline:
                with self._changed:
                    self._changed.wait_for(
                        lambda: (
                            self._card is not card
                            or self._wake
                            or self._cancelled
                            or app_id in self._dismissed
                        ),
                        timeout=max(0.0, deadline - time.monotonic()),
                    )
                    if self._card is not card or self._cancelled:
                        break
                    if app_id in self._dismissed:
                        status = "dismissed"
                        break
                    if not self._wake:
                        break
                    self._wake = False
                try:
                    account = self._account(client, app_id)
                except (_ChooseAccount, hub_apps.HubAppsError):
                    status = "failed"
                    break
                if account:
                    with self._changed:
                        if self._card is not card or self._cancelled:
                            break
                        if app_id in self._dismissed:
                            status = "dismissed"
                            break
                        self._card = None
                    status = "connected" if self.refresh(app_id, account["id"]) else "failed"
                    break
        finally:
            with self._changed:
                if self._card is card:
                    self._card = None
            label = account.get("label") if status == "connected" and account else None
            safe_label = _public_text(label).strip() if isinstance(label, str) else ""
            publish(
                {
                    "stage": "resolution",
                    "id": card["requestId"],
                    "status": status,
                    **({"answer": safe_label} if safe_label else {}),
                }
            )
        if status == "failed":
            return result(
                "unavailable",
                observed=False,
                guidance="Check the account in Connect apps and try again.",
            )
        if status == "canceled":
            return {"status": status}
        return result(status, observed=True)

    def tool(self) -> ToolDef:
        return ToolDef(
            CONNECT_TOOL,
            "For a proposal or example, explain what would be needed without using this tool. "
            "A short app name answering your question continues the person's request. "
            "Use the app they named now. For current status set check_only=true for each app. "
            "These checks can run together and never establish a new connection. "
            "For a request to connect, show a connection option or use an app now when access "
            "is missing, set check_only=false for one app. The person controls sign-in. "
            "An opening ack can go first. Only status checks may run alongside tool_search. "
            "Wait for the result before answering. Report only the status observed and "
            "capabilities actually available here. Never infer permissions from an app's name. "
            "Continue the requested work only when connected and authorized.",
            {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "Exact app name or catalog ID."},
                    "benefit": {
                        "type": "string",
                        "description": "One short reason in the person's language.",
                    },
                    "check_only": {
                        "type": "boolean",
                        "description": "True for status only. False to offer sign-in if needed.",
                    },
                },
                "required": ["app", "benefit"],
                "additionalProperties": False,
            },
            self.check,
            {"eager_schema": True, "read_only_context": True},
        )
