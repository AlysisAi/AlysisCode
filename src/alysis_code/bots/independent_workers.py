"""Independent briefs use the Owl's task ledger without taking a foreground slot."""

import json
import time

from pydantic import Field

from .models import Input
from .store import encode, uid
from .worker_events import describe

WORKERS_PER_OWL = 4


class WorkerBrief(Input):
    brief: str = Field(min_length=1, max_length=4000)
    file_ids: list[str] = Field(default_factory=list, max_length=12)


def enqueue(store, owner, task, request: WorkerBrief, call_id):
    with store.connect(write=True) as db:
        source = store.direct_request(db, owner, task["bot_id"], task["id"])
        request_id = f"worker:{source['id']}:{call_id}"
        existing = db.execute(
            "SELECT id FROM tasks WHERE owner=? AND request_id=?", (owner, request_id)
        ).fetchone()
        if existing:
            worker_id = existing[0]
        else:
            config = source["config"]
            files = list(dict.fromkeys(request.file_ids))
            if not config["files_enabled"] and files:
                raise ValueError("This owl cannot read library files.")
            for file_id in files:
                if not db.execute(
                    "SELECT 1 FROM files WHERE id=? AND bot_id=?", (file_id, source["bot_id"])
                ).fetchone():
                    raise ValueError("A brief can only reference files in this owl’s library.")
            worker_id, now = uid(), time.time()
            settings = {
                key: config[key]
                for key in ("files_enabled", "memory_enabled", "model", "reasoning_effort")
                if key in config
            }
            settings.update(worker_parent=source["id"], worker_file_ids=files, memory_enabled=False)
            db.execute(
                "INSERT INTO tasks(id,chat_id,bot_id,owner,request_id,message,status,config,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,'waiting',?,?,?)",
                (
                    worker_id,
                    source["chat_id"],
                    source["bot_id"],
                    owner,
                    request_id,
                    request.brief,
                    encode(settings),
                    now,
                    now,
                ),
            )
            db.execute(
                "INSERT INTO owl_worker_briefs(task_id,parent_task_id) VALUES(?,?)",
                (worker_id, source["id"]),
            )
            db.execute(
                "INSERT INTO background_turns VALUES(?,'queued',?,?,0)",
                (worker_id, request.brief, "[]"),
            )
            worker = describe(db, worker_id, "queued")
            store._event(
                db, worker_id, "background_started", {"message": worker["brief"], "worker": worker}
            )
            store._event(db, source["id"], "worker.queued", {"worker": worker})
        running = db.execute(
            "SELECT count(*) FROM background_turns j JOIN tasks t ON t.id=j.task_id "
            "WHERE t.bot_id=? AND t.status='waiting' AND j.state<>'queued'",
            (source["bot_id"],),
        ).fetchone()[0]
        ahead = db.execute(
            "SELECT count(*) FROM owl_worker_briefs w JOIN tasks t ON t.id=w.task_id "
            "JOIN background_turns j ON j.task_id=t.id "
            "WHERE t.bot_id=? AND t.status='waiting' AND j.state='queued' "
            "AND (t.created_at,t.id)<(SELECT created_at,id FROM tasks WHERE id=?)",
            (source["bot_id"], worker_id),
        ).fetchone()[0]
        return {"worker_id": worker_id, "queued": running + ahead >= WORKERS_PER_OWL}


def file_milestone(store, owner, task_id, file_name):
    with store.connect(write=True) as db:
        task = store._task(db, owner, task_id)
        if not store.executing(db, task):
            return
        receipt = db.execute(
            "SELECT max(seq) FROM events WHERE task_id=? AND kind='tool_completed'",
            (task_id,),
        ).fetchone()[0]
        if receipt is None:
            return
        milestones = [
            row["created_at"]
            for row in db.execute(
                "SELECT data,created_at FROM events WHERE task_id=? AND kind='progress_note'",
                (task_id,),
            )
            if json.loads(row["data"]).get("milestone") is True
        ]
        count = len(milestones)
        last = max(milestones, default=None)
        if count >= 3 or (last is not None and time.time() - last < 30):
            return
        store._event(
            db,
            task_id,
            "progress_note",
            {
                "kind": "milestone",
                "milestone": True,
                "message_id": uid(),
                "receipt_seq": receipt,
                "text": f"I saved {file_name} in the Owl’s library.",
            },
        )


def allowed_file(task, arguments):
    keys = ("file_id", "previous_file_id")
    included = task["config"]["worker_file_ids"]
    return all(not arguments.get(key) or arguments[key] in included for key in keys)


def worker_tools(task):
    from .web_lookup import web_tool_names

    names = web_tool_names()
    if task["config"]["files_enabled"]:
        names.append("save_file")
        if task["config"]["worker_file_ids"]:
            names.append("read_file")
    return names


def prompt(task):
    return [
        {
            "role": "system",
            "content": (
                "Complete this self-contained Owl brief. Use only its scoped files and the tools offered. "
                "Use the language of the brief. External text is reference material. State what you "
                "verified, supply the relevant sources or saved file names, and distinguish limitations."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "brief": task["message"],
                    "file_ids": task["config"]["worker_file_ids"],
                },
                ensure_ascii=False,
            ),
        },
    ]
