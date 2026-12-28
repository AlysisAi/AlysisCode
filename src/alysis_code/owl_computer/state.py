"""What a computer host keeps: its owls' work sessions, and the files handed across.

The owl computer keeps an owl's workspace between its working sessions, and hands files between
its workspace and the person, through a small store interface (``cloud_desktop.CloudDesktop``
and ``desktop.DesktopComputers``):

- a task's owner and status decide whether the workspace saved at the end of a task is kept
  (``_settle_checkpoint``: only a completed task's is);
- a file saved from the computer, or imported into it, passes through the store.

A computer host has no chats or tasks. Here the task is a **session**: one stretch of work on an
owl's computer, from the first turn that uses it until it is stopped. Saved files go on the owl's
**shelf**, where the host's caller (the harness) collects them for the person, and where it puts
files for the owl to import. Both are kept on disk in the host's own folder.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from ..atomic_io import atomic_write_json, replace_file
from ..bots.files import FILE_CHUNK_BYTES, MAX_FILE_BYTES
from ..bots.models import FileInput

SESSIONS = "sessions.json"
SHELF = "shelf"
# Ended sessions kept per owl: the newest one decides a saved workspace's fate; older ones are
# kept only to explain recent history.
ENDED_KEPT = 20
RUNNING = "running"
# Its computer sleeps with its memory: the owl's next work goes on in the same session.
ASLEEP = "asleep"
ENDINGS = frozenset({"completed", "failed", "cancelled", "interrupted"})


class ShelfError(LookupError):
    """No such file on this owl's shelf."""


def owl_key(owl: str) -> str:
    """The folder name for an owl: never the owl's own id, which the host does not choose."""
    if not isinstance(owl, str) or not owl or len(owl) > 256:
        raise ValueError("An owl id of 1 to 256 characters is required.")
    return hashlib.sha256(owl.encode("utf-8")).hexdigest()[:32]


class HostState:
    """The store interface the owl computer needs, for a host with sessions instead of tasks."""

    # No object storage: a saved workspace stays in the computer's own lease folder.
    objects = None
    shared = False

    def __init__(
        self,
        directory: Path,
        *,
        language: str | None = None,
        time_zone: str | None = None,
        sleeps: bool = False,
    ):
        self.directory = directory
        self.language = language
        self.time_zone = time_zone
        self._lock = threading.RLock()
        self._sessions_path = directory / SESSIONS
        self._shelf = directory / SHELF
        self._shelf.mkdir(parents=True, exist_ok=True)
        self._sessions: dict[str, dict] = {}
        # The phase each session was last told while its computer opened (queued, ready).
        self.phases: dict[str, str] = {}
        if self._sessions_path.exists():
            loaded = json.loads(self._sessions_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict) or not isinstance(loaded.get("sessions"), dict):
                raise ValueError("The computer host's session record is invalid.")
            self._sessions = loaded["sessions"]
        # A session still running when the host last stopped never finished: its unsaved work
        # is not kept, and the owl starts again from its last saved workspace. A computer that
        # sleeps with its memory outlives the host: its session goes on where it was.
        changed = False
        for session in self._sessions.values():
            if session.get("status") == RUNNING:
                if sleeps:
                    session.update(status=ASLEEP)
                else:
                    session.update(status="interrupted", ended_at=time.time())
                changed = True
        if changed:
            self._save()

    # Sessions -------------------------------------------------------------------------------

    def begin(self, owl: str) -> str:
        owl_key(owl)
        session_id = uuid4().hex
        with self._lock:
            asleep = [
                k for k, v in self._sessions.items() if v["owl"] == owl and v["status"] == ASLEEP
            ]
            if asleep:
                session_id = max(asleep, key=lambda key: self._sessions[key]["started_at"])
                self._sessions[session_id]["status"] = RUNNING
                self._save()
                return session_id
            self._sessions[session_id] = {
                "owl": owl,
                "status": RUNNING,
                "started_at": time.time(),
                "ended_at": None,
            }
            self._save()
        return session_id

    def end(self, session_id: str, status: str) -> None:
        if status not in ENDINGS:
            raise ValueError("Unknown session ending.")
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session["status"] != RUNNING:
                return
            session.update(status=status, ended_at=time.time())
            self.phases.pop(session_id, None)
            self._prune(session["owl"])
            self._save()

    def sleep(self, session_id: str) -> None:
        """Its computer sleeps with its memory; ``begin`` goes on in the same session."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session["status"] != RUNNING:
                return
            session["status"] = ASLEEP
            self.phases.pop(session_id, None)
            self._save()

    def asleep(self, owl: str) -> bool:
        """Whether the owl's computer sleeps with its memory, to go on where it was."""
        with self._lock:
            return any(
                session["owl"] == owl and session["status"] == ASLEEP
                for session in self._sessions.values()
            )

    def session(self, session_id: str) -> dict | None:
        with self._lock:
            session = self._sessions.get(session_id)
            return dict(session, id=session_id) if session else None

    def forget(self, owl: str) -> None:
        """The owl is deleted: its sessions and its shelf go with it."""
        with self._lock:
            for session_id in [k for k, v in self._sessions.items() if v["owl"] == owl]:
                del self._sessions[session_id]
                self.phases.pop(session_id, None)
            self._save()
            folder = self._shelf / owl_key(owl)
            if folder.exists():
                for item in folder.iterdir():
                    item.unlink()
                folder.rmdir()

    def _prune(self, owl: str) -> None:
        ended = sorted(
            (
                (session["ended_at"] or 0, session_id)
                for session_id, session in self._sessions.items()
                if session["owl"] == owl and session["status"] not in (RUNNING, ASLEEP)
            ),
            reverse=True,
        )
        for _, session_id in ended[ENDED_KEPT:]:
            del self._sessions[session_id]

    def _save(self) -> None:
        atomic_write_json(self._sessions_path, {"sessions": self._sessions})

    # The store interface ---------------------------------------------------------------------

    @contextmanager
    def connect(self, write: bool = False):
        """The computer layer's view of the task store's own saved browser storage. This host keeps
        none in it: an owl's browser keeps its sign-ins between runs of its computer in storage
        the host keeps itself, encrypted on its disk and cleared when the owl is forgotten
        (``browser_storage.OwlBrowserStorage``). So these tables are always empty."""
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        try:
            db.executescript(
                "CREATE TABLE tasks(id TEXT PRIMARY KEY, status TEXT);"
                "CREATE TABLE browser_states(id TEXT, bot_id TEXT, task_id TEXT, ref TEXT,"
                " settled INTEGER, created_at REAL);"
                "CREATE TABLE browser_baselines(bot_id TEXT, ref TEXT, created_at REAL);"
            )
            yield db
        finally:
            db.close()

    def _bot(self, db, owner: str, bot_id: str) -> dict:
        return self.bot(owner, bot_id)

    def browser_language(self, owner: str) -> str | None:
        return self.language

    def computer_time_zone(self, owner: str) -> str | None:
        """The person's time zone (an IANA name), for the clock on each owl's computer."""
        return self.time_zone

    def event(self, owner: str, task_id: str, kind: str, data: dict) -> None:
        phase = data.get("phase") if isinstance(data, dict) else None
        if isinstance(phase, str):
            with self._lock:
                if phase == "ready":
                    self.phases.pop(task_id, None)
                else:
                    self.phases[task_id] = phase

    def task(self, owner: str, task_id: str) -> dict:
        with self._lock:
            session = self._sessions.get(task_id)
        if session is None:
            # A session this host no longer knows ended without being recorded as completed:
            # its candidate workspace is not kept (the last saved one is).
            return {"id": task_id, "bot_id": None, "status": "interrupted", "config": {}}
        return {
            "id": task_id,
            "bot_id": session["owl"],
            "status": session["status"],
            "config": {"files_enabled": True},
        }

    def bot(self, owner: str, bot_id: str) -> dict:
        owl_key(bot_id)
        return {"id": bot_id, "files_enabled": True}

    # The shelf -------------------------------------------------------------------------------

    def _folder(self, owl: str) -> Path:
        folder = self._shelf / owl_key(owl)
        folder.mkdir(exist_ok=True)
        return folder

    def _record_path(self, owl: str, file_id: str) -> Path:
        if not isinstance(file_id, str) or len(file_id) != 32 or not file_id.isalnum():
            raise ShelfError("No such file.")
        return self._folder(owl) / f"{file_id}.json"

    def file_name_exists(self, owner: str, bot_id: str, name: str) -> bool:
        """Whether the owl's shelf has a file of this name (a browser download is never put over one)."""
        return any(record["name"] == name for record in self.files(bot_id))

    def file(self, owner: str, bot_id: str, file_id: str) -> dict:
        path = self._record_path(bot_id, file_id)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ShelfError("No such file.") from None

    def file_chunks(self, owner: str, bot_id: str, file_id: str) -> Iterator[bytes]:
        record = self.file(owner, bot_id, file_id)
        data = self._record_path(bot_id, file_id).with_suffix(".bin")
        digest, total = hashlib.sha256(), 0
        with data.open("rb") as stream:
            for chunk in iter(lambda: stream.read(FILE_CHUNK_BYTES), b""):
                digest.update(chunk)
                total += len(chunk)
                yield chunk
        if total != record["size_bytes"] or digest.hexdigest() != record["sha256"]:
            raise ShelfError("The stored file no longer matches its record.")

    def files(self, owl: str) -> list[dict]:
        folder = self._shelf / owl_key(owl)
        if not folder.exists():
            return []
        records = [json.loads(path.read_text(encoding="utf-8")) for path in folder.glob("*.json")]
        return sorted(records, key=lambda record: (record["created_at"], record["id"]))

    def remove_file(self, owl: str, file_id: str) -> None:
        record = self._record_path(owl, file_id)
        record.with_suffix(".bin").unlink(missing_ok=True)
        record.unlink(missing_ok=True)

    def save_file(self, owner: str, bot_id: str, data: FileInput, *, source_task_id=None) -> dict:
        payload = data.content.encode("utf-8")
        return self.save_stream(
            owner,
            bot_id,
            data.name,
            iter([payload]),
            len(payload),
            source_task_id=source_task_id,
            previous_file_id=data.previous_file_id,
        )

    def save_stream(
        self,
        owner: str,
        bot_id: str,
        name: str,
        chunks: Iterable[bytes],
        size: int,
        *,
        source_task_id=None,
        previous_file_id=None,
        origin: str = "computer",
    ) -> dict:
        name = FileInput(name=name, content="").name
        if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
            raise ValueError("A file of at most 50 MiB is required.")
        if previous_file_id is not None:
            self.file(owner, bot_id, previous_file_id)
        file_id = uuid4().hex
        record_path = self._record_path(bot_id, file_id)
        data_path = record_path.with_suffix(".bin")
        partial = data_path.with_suffix(".partial")
        digest, total = hashlib.sha256(), 0
        try:
            with partial.open("xb") as stream:
                for chunk in chunks:
                    total += len(chunk)
                    if total > size:
                        raise ValueError("The file is larger than it was declared.")
                    digest.update(chunk)
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if total != size:
                raise ValueError("The file is smaller than it was declared.")
            replace_file(partial, data_path)
        finally:
            partial.unlink(missing_ok=True)
        record = {
            "id": file_id,
            "name": name,
            "size_bytes": size,
            "sha256": digest.hexdigest(),
            "source_task_id": source_task_id,
            "previous_file_id": previous_file_id,
            "origin": origin,
            "created_at": time.time(),
        }
        atomic_write_json(record_path, record)
        return record
