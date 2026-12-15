"""Public, scoped lifecycle data for the Owl's existing background checkpoint."""

import json

_END = {
    "completed": ("worker.done", "done"),
    "failed": ("worker.failed", "failed"),
    "interrupted": ("worker.failed", "failed"),
    "cancelled": ("worker.cancelled", "cancelled"),
}
KINDS = (
    "worker.started",
    "worker.presence",
    "worker.milestone",
    "worker.done",
    "worker.failed",
    "worker.cancelled",
)


def describe(db, task_id, state, *, started_at=None, ended_at=None, steps=0):
    row = db.execute(
        "SELECT t.chat_id,t.bot_id,t.output,b.summary FROM background_turns b "
        "JOIN tasks t ON t.id=b.task_id WHERE b.task_id=?",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": task_id,
        "owl_id": row["bot_id"],
        "conversation_id": row["chat_id"],
        "brief": row["summary"],
        "state": state,
        "started_at": started_at,
        "ended_at": ended_at,
        "result_summary": (row["output"] or "")[:300] if state == "done" else None,
        "steps": steps,
    }


def progress(db, task_id, kind, data, now, presence):
    if (
        kind not in _END
        and presence is None
        and not (kind == "progress_note" and data.get("milestone") is True)
    ):
        return None
    row = db.execute(
        "SELECT data FROM events WHERE task_id=? AND kind IN ('worker.started','background_started') "
        "ORDER BY (kind='worker.started') DESC,seq DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    observed = json.loads(row[0]).get("worker")
    if not observed:
        return None
    started_at = observed["started_at"]
    steps = (
        db.execute(
            "SELECT count(*) FROM events WHERE task_id=? AND kind='tool_started' AND created_at>=?",
            (task_id, started_at),
        ).fetchone()[0]
        if started_at is not None
        else 0
    )
    if kind in _END:
        event, state = _END[kind]
        worker = describe(db, task_id, state, started_at=started_at, ended_at=now, steps=steps)
        details = {}
        if event == "worker.failed":
            # Other interruptions include a changed instruction while a local
            # action was pending. Only explicit restart evidence earns this notice.
            cause = data.get("failure") or {}
            restarted = kind == "interrupted" and (cause.get("restart") or cause.get("not_rerun"))
            details = {"message_id": task_id, "code": "worker_failed"}
            if restarted:
                details.update(code="worker_interrupted", reason="interrupted")
    elif started_at is not None and presence and presence["state"] in {"working", "waiting"}:
        event = "worker.presence"
        worker = describe(db, task_id, "running", started_at=started_at, steps=steps)
        code = "working"
        if kind in {"action_approval_requested", "local_computer_waiting"}:
            code = "waiting_approval"
        elif kind == "tool_started":
            from ..ide.activity_events import tool_activity

            name = data.get("name")
            if isinstance(name, str):
                observed = tool_activity(call_id=task_id, name=name, arguments={})
                code = {"command": "execute", "network": "fetch"}.get(observed.kind, observed.kind)
                if name == "web_search":
                    code = "web_search"
                elif code not in {"read", "search", "fetch", "edit", "execute"}:
                    code = "working"
        details = {"presence": {**{k: v for k, v in presence.items() if k != "text"}, "code": code}}
    elif started_at is not None and kind == "progress_note":
        event = "worker.milestone"
        worker = describe(db, task_id, "running", started_at=started_at, steps=steps)
        details = {"message_id": data["message_id"], "text": data["text"]}
    else:
        return None
    return (event, {"worker": worker, **details}) if worker else None
