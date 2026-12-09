"""Reopen a saved session where its log left off: the same id, the same conversation.

A session created again under the id of a session that has closed (the engine was restarted, or
its host let it go while idle) writes on in the same log and keeps the same artifact folder. This
brings back what the model saw before:

- the conversation as the log rebuilds it: the snapshot taken at the latest summary and what came
  after it (``_load_chat_resume_messages``, as ``alysis chat --resume`` reads it);
- the summary and pins the compactor kept, which it reads from the artifact folder when it starts
  and which become part of the conversation again here;
- the tool results it moved to files, which stay in the artifact folder;
- the last context reading the provider reported, and the workspace evidence of earlier turns.

What a host sets up for the process that reopens it (instructions, servers, the model) belongs to
the new session: only the conversation and what the engine kept of it come back. Provider-specific
state attached to old messages (reasoning items, response ids) is dropped, because it is only
valid on the exact route that produced it and the model may be chosen again afterwards.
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


def saved_session_log(sessions_dir: Path, session_id: str) -> Path | None:
    """The log of a saved session in ``sessions_dir``, or None when there is none by that id."""
    return _resolve_chat_resume_session_path(sessions_dir=sessions_dir, session_id=session_id)


def reopen_session(session: Any, *, transcript: bool = True) -> ReopenedSession:
    """Bring ``session``, just created under a saved session's id, back to where that left off.

    ``transcript`` False skips rebuilding the conversation as it was shown, which a host that
    keeps its own copy has no use for.
    """
    from .agent.task_evidence import restore_conversation_evidence
    from .llm.metadata import strip_provider_metadata_from_messages
    from .provider_usage import restore_provider_usage

    store = session.store
    path = Path(store.path)
    events = list(read_session_events(path))
    synthesized: list[str] = []
    history = _load_chat_resume_messages(
        None, synthesized_tool_results=synthesized, event_records=events
    )
    shown = (
        _load_chat_resume_messages(None, event_records=list(_shown(events))) if transcript else []
    )
    history = strip_provider_metadata_from_messages(history, preserve_internal_artifacts=True)
    session.messages.extend(history)
    restore_provider_usage(session, path)
    restore_conversation_evidence(session, events, source_session_id=store.session_id)
    compactor = getattr(session, "conversation_compactor", None)
    if compactor is not None:
        # The summary and pins the compactor restored become part of the conversation again.
        session.messages[:] = compactor.reinject_context_messages(session.messages)
    store.append(
        "system_note",
        {
            "message": "session_reopened",
            "loaded_messages": len(history),
            "synthesized_tool_results": len(synthesized),
            "synthesized_tool_result_ids": list(synthesized),
        },
    )
    return ReopenedSession(model_messages=len(history), transcript=shown)


def _shown(events: Iterable[Any]) -> Iterable[Any]:
    for event in events:
        if isinstance(event, Mapping) and event.get("type") == _SUMMARY_SNAPSHOT_EVENT:
            continue
        yield event
