"""The person's rules for what an owl asks about, for a host that keeps them (its settings page).

The host answers the cards its list covers by itself (``owl_permissions.py``). Two things it can't do
alone, and an engine that says ``owlPermissionRules`` 1 in ``initialize`` does them:

- ``session/prompt`` takes ``_meta.alysis.permissionRules``: the actions and the own-word rules the
  person wants to be asked about, for this owl. Where the engine's reviewer decides instead of a card
  ("Approve for me"), a listed action goes to the person, and the reviewer reads the rules together
  with the step it reviews anyway. The owl is told the own-word rules too, both kinds, because a step
  in its own computer shows no card: it has to ask in the chat by itself.
- ``_alysis/permissions/check`` says which own-word rules cover the step of an open request, so that
  the host can answer it or show it.

    {"askActions": [{"server": "email", "tool": "EMAIL_SEND_MESSAGE", "to": ["a@example.com"]}],
     "rules": [{"id": "r1", "effect": "ask" | "allow", "text": "Anything that costs money"}]}
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .owl_decisions import approval_arguments
from .owl_permissions import ENGINE_STEPS, addresses

MAX_ACTIONS = 1_000
MAX_RULES = 100
MAX_RULE_CHARS = 1_000
_MAX_NAME_CHARS = 512
_MAX_CONTEXT_CHARS = 4_000
_STEP_NAMES = ("app", "server", "tool", "name")


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("Expected a text of the permission rules.")
    return value.strip()


@dataclass(frozen=True)
class PermissionRules:
    ask_actions: tuple[tuple[str, str, frozenset[str]], ...] = ()
    rules: tuple[tuple[str, str, str], ...] = ()

    @property
    def ask_rules(self) -> list[dict[str, str]]:
        """What the reviewer gets with every step it decides, in its own shape."""
        return [
            {"id": identifier, "effect": effect, "description": text}
            for identifier, effect, text in self.rules
            if effect == "ask"
        ]

    def asks_first(self, request: Any) -> bool:
        """Whether the person wants to be asked about this action, whatever the approval level."""
        if request.kind == "image_generate" and self.ask_rules:
            # An owl's picture shows no card by itself, and only an open request lets the host
            # check whether one of these rules covers it.
            return True
        metadata = request.metadata if isinstance(request.metadata, dict) else {}
        server = metadata.get("mcp_server_id")
        tool = metadata.get(
            "mcp_called_tool" if metadata.get("mcp_call_through") is True else "mcp_tool_id"
        )
        for asked_server, asked_tool, people in self.ask_actions:
            if (asked_server, asked_tool) not in ((server, tool), (server, "*")):
                continue
            if not people:
                return True
            arguments = approval_arguments({"preview": request.preview, "metadata": metadata}, {})
            if metadata.get("mcp_call_through") is True:
                inner = arguments.get("arguments")
                arguments = inner if isinstance(inner, dict) else {}
            written_to = addresses(arguments)
            if not written_to or not people.isdisjoint(written_to):
                return True
        return False

    def note(self) -> str:
        """What the owl reads about them, or nothing when none is in the person's own words."""
        if not self.rules:
            return ""
        asked = [text for _, effect, text in self.rules if effect == "ask"]
        free = [text for _, effect, text in self.rules if effect == "allow"]
        lines = ["The person's own rules about when you ask them."]
        for heading, texts in (("Ask first:", asked), ("No need to ask:", free)):
            if texts:
                lines += [heading, *(f"- {' '.join(text.split())}" for text in texts)]
        lines.append(
            "A step that needs approval shows its own card, so take it without asking in words "
            "too."
            + (
                " When a step shows no card, for example on a website in your own computer, and "
                "a rule under Ask first covers it, ask in the chat and wait for the answer."
                if asked
                else ""
            )
        )
        return "\n".join(lines)


def read_rules(value: Any) -> PermissionRules:
    """The host's ``permissionRules``. Raises ValueError for anything but the shape above."""
    if not isinstance(value, Mapping):
        raise ValueError("Expected the permission rules as an object.")
    actions, rules = value.get("askActions", []), value.get("rules", [])
    if (
        not isinstance(actions, list)
        or not isinstance(rules, list)
        or len(actions) > MAX_ACTIONS
        or len(rules) > MAX_RULES
        or not all(isinstance(item, Mapping) for item in (*actions, *rules))
    ):
        raise ValueError("Expected lists of actions and rules.")
    listed = []
    for item in actions:
        people = item.get("to", [])
        if not isinstance(people, list):
            raise ValueError("Expected a list of addresses.")
        listed.append(
            (
                _text(item.get("server"), _MAX_NAME_CHARS),
                _text(item.get("tool"), _MAX_NAME_CHARS),
                frozenset(
                    unicodedata.normalize("NFC", _text(one, _MAX_NAME_CHARS)).casefold()
                    for one in people
                ),
            )
        )
    return PermissionRules(tuple(listed), tuple(_rule(item) for item in rules))


def _rule(item: Mapping[str, Any]) -> tuple[str, str, str]:
    effect = item.get("effect")
    if effect not in ("ask", "allow"):
        raise ValueError("Expected a rule that asks or allows.")
    return _text(item.get("id"), _MAX_NAME_CHARS), effect, _text(item.get("text"), MAX_RULE_CHARS)


def check_request(params: Mapping[str, Any]) -> tuple[list[dict[str, str]], dict[str, str]]:
    """The rules and the context of a ``_alysis/permissions/check`` call."""
    rules, context = params.get("rules"), params.get("context") or {}
    if (
        not isinstance(rules, list)
        or not 1 <= len(rules) <= MAX_RULES
        or not all(isinstance(item, Mapping) for item in rules)
        or not isinstance(context, Mapping)
    ):
        raise ValueError("Expected the rules to check.")
    return (
        [
            {
                "id": _text(item.get("id"), _MAX_NAME_CHARS),
                "text": _text(item.get("text"), MAX_RULE_CHARS),
            }
            for item in rules
        ],
        {
            key: value[:_MAX_CONTEXT_CHARS]
            for key in ("now", "request")
            if isinstance(value := context.get(key), str) and value.strip()
        },
    )


def step_of(
    payload: Mapping[str, Any],
    permission: Mapping[str, Any] | None,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """An open request as a rule is held against it: the action, its app and its exact inputs."""
    step: dict[str, Any] = {"kind": payload.get("approval_kind")}
    if permission:
        named = ("app", "name") if permission["server"] == ENGINE_STEPS else _STEP_NAMES
        step.update({key: permission[key] for key in named if permission.get(key)})
    if not arguments:
        return {**step, "details": str(payload.get("preview") or "")}
    inner = arguments.get("arguments")
    through = (payload.get("metadata") or {}).get("mcp_call_through") is True
    return {**step, "inputs": inner if through and isinstance(inner, dict) else dict(arguments)}
