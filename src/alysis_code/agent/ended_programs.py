"""What a reopened conversation started that no longer runs.

A command started in the background ends with the engine that started it, and a preview may have
ended since (the computer was restarted, for one). The conversation comes back from its log and
still reads as if they ran, so a model asked to go on vouches for a server that is gone and hands
out its address. After a resume it is told which ones ended, in one note at the end of the
conversation. As with the plan's block, each resume writes its own note in place of the last one.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..taken_out_files import without_files_taken_out
from .plan_context import HOST_CONTEXT_KEY
from .plan_state import HISTORY_BOUNDARY_EVENTS

_OPENING = "<ended_programs>"
_CLOSING = "</ended_programs>"
# The latest ones matter; a long chat may have started dozens.
_NAMED_MAX = 5
_COMMAND_MAX_CHARS = 160
_RUNNING = "running"


@dataclass
class _Started:
    """A program the conversation started, as its last result about it left it."""

    name: str
    address: str = ""
    preview: bool = False
    running: bool = True


def _results(payload: Any) -> Iterable[Mapping[str, Any]]:
    """The result itself, and each program a list of them holds."""
    result = payload.get("result")
    if not isinstance(result, Mapping):
        return ()
    listed = result.get("processes")
    return (
        result,
        *(
            item
            for item in (listed if isinstance(listed, list) else ())
            if isinstance(item, Mapping)
        ),
    )


def _started_programs(events: Iterable[Any]) -> dict[str, _Started]:
    """By id, what the conversation started, in that order."""
    started: dict[str, _Started] = {}
    calls: dict[str, Mapping[str, Any]] = {}
    for event in without_files_taken_out(events):
        if not isinstance(event, Mapping):
            continue
        kind, payload = event.get("type"), event.get("payload")
        if kind in HISTORY_BOUNDARY_EVENTS:
            started.clear()
            calls.clear()
        if not isinstance(payload, Mapping):
            continue
        if kind == "tool_call":
            arguments = payload.get("arguments")
            calls[str(payload.get("tool_call_id"))] = (
                arguments if isinstance(arguments, Mapping) else {}
            )
        elif kind == "tool_result":
            arguments = calls.pop(str(payload.get("tool_call_id")), {})
            tool = payload.get("executed_tool_name") or payload.get("name")
            for result in _results(payload):
                preview = "service_id" in result
                program_id = str(result.get("service_id" if preview else "process_id") or "")
                if not program_id:
                    continue
                if tool == "shell_background":
                    started[program_id] = _Started(name=str(arguments.get("cmd") or ""))
                elif tool == "workspace_preview_start":
                    started[program_id] = _Started(
                        name=str(arguments.get("cwd") or "") or ".",
                        address=str(result.get("preview_url") or ""),
                        preview=True,
                    )
                # One the model already knows has ended is no news.
                if program_id in started and "status" in result:
                    started[program_id].running = result["status"] == _RUNNING
    return started


def _one_line(text: str) -> str:
    line = " ".join(text.split())
    if len(line) <= _COMMAND_MAX_CHARS:
        return line
    return line[: _COMMAND_MAX_CHARS - 1].rstrip() + "…"


def ended_programs_note(
    events: Iterable[Any],
    *,
    preview_running: Callable[[str], bool],
    known_commands: Iterable[str] = (),
) -> str | None:
    """The note on what ended without the conversation saying so, or None when nothing did.

    ``known_commands`` are the background commands this engine itself runs.
    """
    from ..ide.protocol import redact_secrets

    own = set(known_commands)
    ended: list[_Started] = []
    addresses_in_use: set[str] = set()
    for program_id, program in _started_programs(events).items():
        if preview_running(program_id) if program.preview else program_id in own:
            addresses_in_use.add(program.address)
        elif program.running:
            ended.append(program)
    if not ended:
        return None
    lines = [
        _OPENING,
        "Written by Alysis, not by the user. The conversation was reopened, and these no longer "
        "run, whatever the results above say:",
    ]
    for program in ended[-_NAMED_MAX:]:
        name = _one_line(str(redact_secrets({"cmd": program.name})["cmd"]))
        if program.preview:
            address = program.address if program.address not in addresses_in_use else ""
            lines.append(f"- preview of the folder {name}" + (f" at {address}" if address else ""))
        else:
            lines.append(f"- background command: {name}")
    if len(ended) > _NAMED_MAX:
        lines.append(f"- and {len(ended) - _NAMED_MAX} started before these")
    lines.append(
        "Their addresses no longer lead to them. Start again what the task still needs, and check it, before "
        "you say that it runs or give its address."
    )
    lines.append(_CLOSING)
    return "\n".join(lines)


def is_ended_programs_note(message: Any) -> bool:
    return (
        isinstance(message, Mapping)
        and message.get(HOST_CONTEXT_KEY) is True
        and str(message.get("content") or "").startswith(_OPENING)
    )


def tell_ended_programs(session: Any, events: Iterable[Any]) -> None:
    """Put the note at the end of a conversation just restored from ``events``."""
    previews = getattr(session, "durable_service_manager", None)
    commands = getattr(session, "terminal_manager", None)
    note = ended_programs_note(
        events,
        preview_running=lambda service_id: previews is not None and previews.is_running(service_id),
        known_commands=()
        if commands is None
        else [summary.process_id for summary in commands.list()],
    )
    messages = [message for message in session.messages if not is_ended_programs_note(message)]
    if note is not None:
        messages.append({"role": "user", "content": note, HOST_CONTEXT_KEY: True})
    session.messages[:] = messages
