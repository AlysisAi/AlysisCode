"""Reopen a saved session where its log left off: the same id, the same conversation.

A session created again under the id of a session that has closed (the engine was restarted, or
its host let it go while idle) writes on in the same log and keeps the same artifact folder. This
brings back what the model saw before:

- the conversation as the log rebuilds it: the snapshot taken at the latest summary and what came
  after it (``_load_chat_resume_messages``, as ``alysis chat --resume`` reads it);
- the committed summary and pins, with the compactor's files as a fallback for older sessions;
- the tool results it moved to files, which stay in the artifact folder;
- the last context reading the provider reported, and the workspace evidence of earlier turns;
- the plan the log ends with, shown once at the end of the conversation (``agent.plan_wiring``).

What a host sets up for the process that reopens it (instructions, servers, the model) belongs to
the new session: only the conversation and what the engine kept of it come back. Provider-specific
state attached to old messages (reasoning items, signatures) comes back as the live session held
it, bound to the route that produced it: every client sends only the state its own exact route
stamped (``gate_messages_for_provider_route``), so state from another model, account or session
never reaches a provider, while a session reopened on its own route sends the same earlier
messages as before and the provider's prompt cache still holds them. State without a route stamp
(older logs) is dropped.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cli_impl.commands.chat_resume_helpers import (
    _load_chat_resume_messages,
    _resolve_chat_resume_session_path,
)
from .session_store import read_session_events

# The compaction event replaces the model's view with its snapshot; a transcript of the
# conversation as it was shown keeps everything before it.
_SUMMARY_SNAPSHOT_EVENT = "conversation_summary_updated"


@dataclass(frozen=True)
class ReopenedSession:
    # How many messages came back into the model's view.
    model_messages: int
    # The conversation as it was shown, from its start (or its latest /clear): what a host may
    # replay to the person. Older parts the model now sees only as a summary are in it too.
    # Empty when it was not asked for.
    transcript: list[dict[str, Any]]
    # The plan the log ended with (``plan_updated`` payload), for a host to show; None without one.
    plan: Mapping[str, Any] | None = None
    # Reconciliation only. Never put assignment identifiers in the model's messages.
    worker_report_ids: frozenset[str] = frozenset()


def saved_session_log(sessions_dir: Path, session_id: str) -> Path | None:
    """The log of a saved session in ``sessions_dir``, or None when there is none by that id."""
    return _resolve_chat_resume_session_path(sessions_dir=sessions_dir, session_id=session_id)


def matches_acp_scope(path: Path, session_id: str, expected: dict[str, str]) -> bool:
    """Check the original binding before session.create appends another session_start.

    Startup warnings can precede the first start. Later starts, compactions and
    conversation clears never establish ownership. Treat old unbound ACP cursors
    as missing even if the caller omits its Owl profile to request plain replay.
    """
    from .session_store import local_session_owner

    start = next((e for e in read_session_events(path) if e.get("type") == "session_start"), None)
    if start is None or start.get("session_id") != session_id:
        return False
    payload = start.get("payload")
    metadata = payload.get("session_source_metadata") if isinstance(payload, dict) else None
    if isinstance(metadata, dict) and "acp_scope" in metadata:
        if metadata["acp_scope"] != expected:
            return False
    elif session_id.startswith("acp-") or "owl_id" in expected:
        return False
    if "owl_id" not in expected:
        return True
    owner = start.get("owner")
    current = local_session_owner()
    return bool(current and isinstance(owner, str) and owner.casefold() == current.casefold())


def reopen_session(session: Any, *, transcript: bool = True) -> ReopenedSession:
    """Bring ``session``, just created under a saved session's id, back to where that left off.

    ``transcript`` False skips rebuilding the conversation as it was shown, which a host that
    keeps its own copy has no use for.
    """
    from .agent.ended_programs import tell_ended_programs
    from .agent.plan_wiring import plan_resume
    from .agent.task_evidence import restore_conversation_evidence
    from .agent.tool_discovery import restore_found_tools
    from .message_redaction import redact_message
    from .provider_usage import restore_provider_usage

    store = session.store
    path = Path(store.path)
    events = list(read_session_events(path))
    synthesized: list[str] = []
    profile = getattr(session, "owl_profile", None)
    worker_report_ids: set[str] = set()
    live, display = _owl_history(
        events,
        session_id=store.session_id,
        owl_id=getattr(profile, "owl_id", None),
        profile=profile,
        worker_report_ids=worker_report_ids,
    )
    head: list[int] = []
    retention: dict[str, Any] = {}
    history = _load_chat_resume_messages(
        None,
        synthesized_tool_results=synthesized,
        event_records=live,
        memory_head=head,
        owl_retention=retention,
        turn_context=True,
    )
    shown = (
        _load_chat_resume_messages(None, event_records=list(_shown(display))) if transcript else []
    )
    if profile is not None:
        # A summary committed by an older version could contain raw image blocks.
        from .agent.prompt_context import archived_owl_messages

        history = archived_owl_messages(history)
    history = _route_bound_provider_state(history)
    # Apply the same load-time redaction as the desktop bridge. The policy may have
    # changed since the conversation was recorded.
    history = redact_message(history)
    shown = redact_message(shown)
    session.messages.extend(history)
    restore_provider_usage(session, path, live)
    restore_conversation_evidence(session, live, source_session_id=store.session_id)
    restore_found_tools(session, live)
    compactor = getattr(session, "conversation_compactor", None)
    if compactor is not None:
        compactor.owl_retention = retention or None
        if (
            profile is not None
            and not retention
            and compactor.state.history_chunk_index > 0
            and not any(e.get("type") == _SUMMARY_SNAPSHOT_EVENT for e in live)
            and any(e.get("type") == "owl_turn_started" for e in live)
        ):
            # A modern Owl wrote a chunk but never committed a first fold
            # in the admitted log. An interrupted or stopped turn can leave
            # its working files ahead of the conversation. Preserve the chunk
            # number and the full log replay. Legacy file-only resumes and
            # sessions with any committed snapshot use the normal path below.
            compactor.state.summary = {}
            compactor.state.pins = []
        # Only the committed snapshot can supply the memory head. A marker typed
        # later by the person must never replace it.
        session.messages[:] = compactor.reinject_context_messages(
            session.messages, committed_head=history[: head[0]], redact=redact_message
        )
    plan = plan_resume(session, live)
    tell_ended_programs(session, live)
    store.append(
        "system_note",
        {
            "message": "session_reopened",
            "loaded_messages": len(history),
            "synthesized_tool_results": len(synthesized),
            "synthesized_tool_result_ids": list(synthesized),
        },
    )
    return ReopenedSession(
        model_messages=len(history),
        transcript=shown,
        plan=plan,
        worker_report_ids=frozenset(worker_report_ids),
    )


def _route_bound_provider_state(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The messages with only provider state that names the route it belongs to.

    The client of each request keeps what matches its own route and drops the rest; state with no
    route stamp cannot be matched to any route, so it does not come back at all.
    """
    import copy

    from .llm.metadata import (
        PROVIDER_METADATA_KEY,
        ROUTE_IDENTITY_PROVIDER_METADATA_KEY,
        strip_provider_metadata_from_message,
    )

    kept: list[dict[str, Any]] = []
    for message in history:
        if not isinstance(message, dict):
            continue
        metadata = message.get(PROVIDER_METADATA_KEY)
        copied = strip_provider_metadata_from_message(
            copy.deepcopy(message), preserve_internal_artifact=True
        )
        if isinstance(metadata, dict) and isinstance(
            metadata.get(ROUTE_IDENTITY_PROVIDER_METADATA_KEY), dict
        ):
            copied[PROVIDER_METADATA_KEY] = copy.deepcopy(metadata)
        kept.append(copied)
    return kept


def _owl_history(events, *, session_id=None, owl_id=None, profile=None, worker_report_ids=None):
    """Keep stopped requests as reference only, with partial replies confined to display."""
    live, shown = [], []
    reports = []
    seen = worker_report_ids if worker_report_ids is not None else set()
    start = None
    for event in events:
        kind = event.get("type")
        payload = event.get("payload") or {}
        if kind == "owl_worker_event" and session_id and owl_id and isinstance(payload, dict):
            from .agent.owl_source_content import host_gives_report, worker_report_text

            if report := worker_report_text(payload, session_id, owl_id):
                worker_id = payload["message_id"]
                if worker_id not in seen:
                    seen.add(worker_id)
                    # Do not recreate a second, persistent copy of host-managed worker notes.
                    if not host_gives_report(profile, payload.get("kind")):
                        reports.append(
                            {
                                "type": "user_message",
                                "payload": {"content": report, "_owl_source": {"history": []}},
                            }
                        )
        elif kind in {"conversation_cleared", "subagent_history_rollover_armed"}:
            # Keep the IDs so an old notification cannot reintroduce a cleared report.
            reports.clear()
        if kind == "owl_history":
            # A host-rebuilt prefix is already fenced reference data. Only the model sees
            # it. The host still has the original rows in the conversation.
            reference = dict(payload)
            reference.setdefault("_owl_source", {"history": []})
            live.append({**event, "type": "user_message", "payload": reference})
            continue
        if kind == "owl_turn_started":
            # Match the live parent: reports join before the next request, never
            # inside a pending tool exchange or the rollback of a stopped turn.
            live.extend(reports)
            reports.clear()
            start = payload.get("turn"), len(live), len(shown)
        elif kind == "owl_turn_looped" and start and start[0] == payload.get("turn"):
            # Its steps leave the model's history and its request stays, as live
            # (acp/agent.py); the person still sees what happened.
            from .agent.owl_source_content import owl_loop_note

            request = [
                item
                for item in live[start[1] :]
                if item.get("type") == "user_message"
                and isinstance(source := (item.get("payload") or {}).get("_owl_source"), dict)
                and source.get("turn") == start[0]
            ]
            del live[start[1] :]
            live.extend(request[:1])
            note = owl_loop_note()
            live.append(
                {"type": "user_message", "payload": {k: v for k, v in note.items() if k != "role"}}
            )
            start = None
            continue
        elif kind == "owl_turn_answered_alone" and start and start[0] == payload.get("turn"):
            # Its answer stood on its own words after steps that all failed before doing
            # anything: the steps leave the model's history, as live (acp/agent.py), unless the
            # history was folded during the turn; the person still sees what happened. What the
            # provider counted of a request with the steps in it leaves with them.
            turn_events = live[start[1] :]
            if not any(item.get("type") == _SUMMARY_SNAPSHOT_EVENT for item in turn_events):
                live[start[1] :] = [
                    item
                    for item in turn_events
                    if not _step_event(item) and item.get("type") != "llm_usage"
                ]
            start = None
            continue
        elif kind == "owl_turn_failed" and start and start[0] == payload.get("turn"):
            # A note follows a failed turn in the model's history, as live (acp/agent.py).
            from .agent.owl_source_content import owl_failed_note

            note = owl_failed_note()
            live.append(
                {"type": "user_message", "payload": {k: v for k, v in note.items() if k != "role"}}
            )
            start = None
            continue
        elif kind == "owl_turn_stopped" and start and start[0] == payload.get("turn"):
            del live[start[1] :]
            request = [item for item in shown[start[2] :] if item.get("type") == "user_message"]
            reference = payload.get("reference")
            source_id = payload.get("source_id")
            if isinstance(reference, str) and reference:
                ids = [source_id] if isinstance(source_id, str) and source_id else []
                live.append(
                    {
                        "type": "user_message",
                        "payload": {"content": reference, "_owl_source": {"history": ids}},
                    }
                )
            elif "reference" not in payload and request:
                # Older logs identify the original request by its owned turn.
                from .agent.owl_source_content import stopped_request

                original = request[0].get("payload") or {}
                source = original.get("_owl_source")
                text = original.get("content")
                if (
                    isinstance(source, dict)
                    and source.get("turn") == start[0]
                    and isinstance(text, str)
                    and text
                ):
                    note = stopped_request(text, source.get("id"))
                    live.append(
                        {
                            "type": "user_message",
                            "payload": {k: v for k, v in note.items() if k != "role"},
                        }
                    )
            del shown[start[2] :]
            shown.extend(request)
            text = payload.get("text") or ""
            shown.append(
                {
                    "type": "assistant_message",
                    "payload": {
                        "content": (text + "\n\nStopped").strip(),
                        "stopped": True,
                    },
                }
            )
            start = None
            continue
        live.append(event)
        shown.append(event)
    return [*live, *reports], shown


def _step_event(event: Mapping[str, Any]) -> bool:
    """A logged step: the model's call of a tool, or what the tool returned."""
    kind = event.get("type")
    payload = event.get("payload")
    if kind == "tool_result":
        return True
    if kind != "assistant_message" or not isinstance(payload, Mapping):
        return False
    message = payload.get("message")
    return bool(payload.get("tool_calls")) or (
        isinstance(message, Mapping) and bool(message.get("tool_calls"))
    )


def _shown(events: Iterable[Any]) -> Iterable[Any]:
    for event in events:
        if isinstance(event, Mapping) and event.get("type") == _SUMMARY_SNAPSHOT_EVENT:
            continue
        yield event
