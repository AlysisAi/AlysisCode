"""Per-profile Owl worker admission shared by separately sandboxed ACP processes."""

from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

CAPACITY = 4
LEASE_SECONDS = 60


class WorkerSlots:
    def __init__(self, path: Path):
        self.path = path
        self.owner = uuid.uuid4().hex
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS worker_slots (
                    sequence INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, owl TEXT NOT NULL,
                    owner TEXT NOT NULL, state TEXT NOT NULL, expires REAL NOT NULL
                )
            """)
            db.execute(
                "CREATE INDEX IF NOT EXISTS worker_slots_owl ON worker_slots(owl,state,sequence)"
            )

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _waiting_ahead(db, owl, worker_id, now):
        return db.execute(
            "SELECT count(*) FROM worker_slots WHERE owl=? AND expires>? AND (state='running' "
            "OR (state='queued' AND sequence<(SELECT sequence FROM worker_slots WHERE id=?)))",
            (owl, now, worker_id),
        ).fetchone()[0]

    def enqueue(self, owl: str, worker_id: str) -> bool:
        now = time.time()
        with self.transaction() as db:
            db.execute(
                "INSERT INTO worker_slots(id,owl,owner,state,expires) VALUES(?,?,?,'queued',?)",
                (worker_id, owl, self.owner, now + LEASE_SECONDS),
            )
            return self._waiting_ahead(db, owl, worker_id, now) >= CAPACITY

    def claim(self, owl: str, worker_id: str) -> bool:
        now = time.time()
        with self.transaction() as db:
            if self._waiting_ahead(db, owl, worker_id, now) >= CAPACITY:
                return False
            return bool(
                db.execute(
                    "UPDATE worker_slots SET state='running',expires=? WHERE id=? AND owner=? AND state='queued' AND expires>?",
                    (now + LEASE_SECONDS, worker_id, self.owner, now),
                ).rowcount
            )

    def heartbeat(self) -> set[str]:
        now = time.time()
        with self.transaction() as db:
            db.execute(
                "UPDATE worker_slots SET expires=? WHERE owner=? AND state IN ('queued','running') AND expires>?",
                (now + LEASE_SECONDS, self.owner, now),
            )
            return {
                row[0]
                for row in db.execute(
                    "SELECT id FROM worker_slots WHERE owner=? AND state IN ('queued','running') AND expires>?",
                    (self.owner, now),
                )
            }

    @contextmanager
    def publishing(self, owl: str, worker_id: str):
        # Serialize the final version check and publication across Engine instances.
        with self.transaction() as db:
            slot = db.execute(
                "SELECT expires FROM worker_slots WHERE id=? AND owner=? AND owl=? AND state='running' AND expires>?",
                (worker_id, self.owner, owl, time.time()),
            ).fetchone()
            if slot is None:
                raise ValueError("This worker no longer owns its slot.")
            yield slot[0]

    def release_owner(self) -> None:
        """End this ACP process's leases on orderly shutdown, including queued jobs."""
        with self.transaction() as db:
            db.execute(
                "UPDATE worker_slots SET state='released' WHERE owner=? AND state IN ('queued','running')",
                (self.owner,),
            )

    def release(self, worker_id: str) -> bool:
        now = time.time()
        with self.transaction() as db:
            return bool(
                db.execute(
                    "UPDATE worker_slots SET state='released' WHERE id=? AND owner=? AND state IN ('queued','running') AND expires>?",
                    (worker_id, self.owner, now),
                ).rowcount
            )
