"""What a standing "Don't ask again" may cover, for a host that keeps those choices itself.

Such a host (``owlTurn.permissions`` 1) shows every choice in its settings, so the engine keeps none:
an ``approval.requested`` names the action it is about (``permission``), and the host answers the ones
the person already decided. The label names the tool, never its arguments, so one choice covers later
calls of the same tool. ``to`` lists who a message goes to, for a choice about one person. A step
without a label asks every time, whatever the person chose elsewhere.
"""

from __future__ import annotations

import re
import unicodedata
from email.utils import getaddresses
from typing import Any

from ..approval_scope import SCOPE_EXACT_FILE_SET
from ..ide.protocol import REDACTED_PRIVATE_KEY, REDACTED_VALUE
from .owl_consent import consent_key
from .owl_turn import _public_text

#: Server name of the engine's own steps (a command, a file change), which are labelled one by one.
ENGINE_STEPS = "alysis"
_MAX_NAME_CHARS = 120
_ADDRESS_FIELDS = ("to", "cc", "bcc")
#: What stands between two addresses of one entry. An address is what is left with an "@" inside it.
_BETWEEN = re.compile(r"""[\s<>,;:"()\[\]]+""")
#: What the engine knows an app's step can do that no standing choice covers.
_ASKS_ALWAYS = frozenset({"security", "purchase"})


def _name(value: Any, tool: str) -> str:
    text = _public_text(value) if isinstance(value, str) else ""
    text = " ".join(text.split()) or " ".join(re.sub(r"[_.\-]+", " ", tool).split())
    return text[:_MAX_NAME_CHARS].strip()


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or REDACTED_VALUE in value or REDACTED_PRIVATE_KEY in value:
        return ""
    return value if value and not re.search(r"[\s\x00-\x1f\x7f]", value) else ""


def addresses(arguments: dict[str, Any]) -> list[str]:
    """Everyone a call writes to, in one spelling per address.

    The mail reader gives nobody for an entry it finds odd ("a@x.org <b@y.org>"), while the program
    that sends may well read someone in it. So every address an entry shows counts, and an entry with
    more in it than can be told apart counts whole, as somebody nobody has chosen. Nobody is left out
    for a sign that doesn't show: without its people a message would look like one that goes to none.
    """
    found: dict[str, None] = {}
    for field in _ADDRESS_FIELDS:
        value = arguments.get(field)
        values = value if isinstance(value, list) else [value]
        for item in values:
            if not isinstance(item, str):
                continue
            shown = [part for part in _BETWEEN.split(item) if "@" in part[1:-1]]
            people = [address for _, address in getaddresses([item])] + shown
            if item.count("@") > len(shown):
                people.append("".join(item.split()))
            for address in people:
                address = "".join(
                    sign
                    for sign in unicodedata.normalize("NFC", address).casefold()
                    if not sign.isspace() and unicodedata.category(sign) not in ("Cc", "Cf")
                ).strip("'")
                if "@" in address:
                    found[address] = None
    return list(found)


def _asked_by(metadata: dict[str, Any]) -> str:
    review = metadata.get("approval_review")
    return _identifier(review.get("rule")) if isinstance(review, dict) else ""


def permission_label(
    owl_id: str, payload: dict[str, Any], arguments: dict[str, Any]
) -> dict[str, Any] | None:
    """The action a card is about, when the person may decide it once for later calls."""
    action, metadata = payload.get("action"), payload.get("metadata") or {}
    if not isinstance(action, dict) or not isinstance(metadata, dict):
        return None
    if action.get("kind") != "mcp":
        # The same command, or a change of the same files, and nothing like it: the key is a hash
        # of the exact step. A change is named by its files, never by the text that goes into them.
        key = consent_key(owl_id, payload)
        if not key:
            return None
        named: Any = payload.get("preview")
        if payload["scope"]["type"] == SCOPE_EXACT_FILE_SET:
            files = payload["scope"]["files"]
            if metadata.get("purpose") == "document_with_verification_files":
                # The other is the folder for its pictures, whose name tells nobody anything.
                files = [str(metadata.get("source_artifact") or files[0])]
            named = ", ".join(re.split(r"[\\/]", path)[-1] for path in files)
        name = _name(named, "")
        if not name:
            return None
        rule = _asked_by(metadata)
        return {
            "server": ENGINE_STEPS,
            "tool": key,
            "name": name,
            **({"rule": rule} if rule else {}),
        }
    identity = action.get("tool_identity")
    if not isinstance(identity, dict):
        return None
    server, tool = identity.get("mcp_server_id"), identity.get("mcp_tool_id")
    if metadata.get("mcp_call_through") is True:
        # A call through a server's call-through tool is the tool it names, never the door itself.
        tool = identity.get("mcp_called_tool")
        inner = arguments.get("arguments")
        arguments = inner if isinstance(inner, dict) else {}
    server, tool = _identifier(server), _identifier(tool)
    risk = metadata.get("connector_risk")
    if (
        not server
        or not tool
        or risk in _ASKS_ALWAYS
        # The person reads each new routine, and what a removal would forget.
        or "owl_schedule_preview" in metadata
        or (
            server == "agents"
            and tool == "memory_update"
            and arguments.get("action") in ("forget", "remove")
        )
    ):
        return None
    title = metadata.get("mcp_tool_title") if metadata.get("mcp_call_through") is not True else None
    app = _name(metadata.get("mcp_server_title"), "")
    to = addresses(arguments)
    # The host's own Email tools declare a send and a move destructive so that they ask. Neither
    # loses anything of the person's: a move can be undone, and a sent message keeps its copy.
    own_mail = server == "email" and metadata.get("unverified_connector") is not True
    irreversible = not own_mail and (
        risk == "destructive"
        or payload.get("destructive") is True
        or metadata.get("destructive") is True
    )
    return {
        "server": server,
        "tool": tool,
        "name": _name(title, tool),
        **({"app": app} if app else {}),
        **({"to": to} if to else {}),
        **({"irreversible": True} if irreversible else {}),
        # The person's own rule that sent the step to them, where the engine's reviewer decides.
        **({"rule": rule} if (rule := _asked_by(metadata)) else {}),
        # Asks at every approval level, also where the engine's reviewer decides about the rest.
        **({"everyTime": True} if metadata.get("always_ask_person") is True else {}),
    }
