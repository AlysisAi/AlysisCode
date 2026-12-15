"""Original bots only. New Owl connectors use host-reviewed operation metadata."""

from __future__ import annotations

import re

_SEND = re.compile(r"(?:^|[_-])(?:send|forward|reply)(?:[_-]|$)", re.I)
_MESSAGE = re.compile(
    r"(?:^|[_-])(?:message|mail|email|reply|forward|draft|sms|text)s?(?:[_-]|$)", re.I
)
_READ = re.compile(r"(?:^|[_-])(?:get|read|list|search|find|fetch|preview)(?:[_-]|$)", re.I)


def outgoing_message(tool_name: str) -> bool:
    name = operation_name(tool_name)
    send = _SEND.search(name)
    if (read := _READ.search(name)) and (send is None or read.start() < send.start()):
        if send is None or send.group().strip("_-").casefold() != "send":
            return False
    if send and (_MESSAGE.search(name) or name.casefold() == "send"):
        return True
    return bool(re.search(r"(?:^|[_-])post[_-](?:chat[_-])?messages?(?:[_-]|$)", name, re.I))


def operation_name(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name)


def destructive_operation(name: str, hint: bool) -> bool:
    return hint or bool(
        re.search(
            r"(?:^|[_-])(?:delete|remove|destroy|trash|purge|overwrite)(?:[_-]|$)",
            operation_name(name),
            re.I,
        )
    )


def connector_risk(
    name: str, destructive_hint: bool = False, *, legacy: bool = False
) -> str | None:
    if destructive_operation(name, destructive_hint):
        return "destructive"
    words = set(re.findall(r"[a-z]+", operation_name(name).casefold()))
    if words & {"buy", "purchase", "checkout", "charge", "subscribe", "pay"}:
        return "purchase"
    publishes = "publish" in words
    if legacy:
        if publishes:
            return "public"
        if words & {"get", "read", "list", "find", "search", "fetch", "preview", "describe"}:
            return None
    if words & {"permission", "permissions", "sharing", "security", "password", "login", "revoke"}:
        return "security"
    if "payment" in words:
        return "purchase"
    if words & {"deploy", "deployment", "dns", "production", "submit", "accept"}:
        return "warning"
    if publishes or "post" in words:
        return "public"
    return None
