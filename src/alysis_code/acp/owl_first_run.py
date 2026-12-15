"""Owls onboarding state follows the owl across ACP sessions and engine restarts."""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..config import _data_dir


@dataclass(frozen=True)
class OwlFirstRun:
    owl_id: str
    name: str
    path: Path

    @classmethod
    def for_owl(cls, owl_id: str, name: str) -> OwlFirstRun:
        return cls(owl_id, name, _data_dir() / "owl-first-run.sqlite3")

    @contextmanager
    def connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS first_run ("
                "owl TEXT PRIMARY KEY NOT NULL, questions INTEGER NOT NULL, "
                "finished INTEGER NOT NULL)"
            )
            yield db

    def begin(self, *, existing: bool) -> bool:
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO first_run VALUES (?, 0, ?)", (self.owl_id, existing))
            return not db.execute(
                "SELECT finished FROM first_run WHERE owl = ?", (self.owl_id,)
            ).fetchone()[0]

    def question(self, *, has_greeting: bool) -> int | None:
        with self.connection() as db:
            result = db.execute(
                "UPDATE first_run SET questions = questions + 1 "
                "WHERE owl = ? AND finished = 0 AND questions < 3 AND (questions > 0 OR ?) "
                "RETURNING questions",
                (self.owl_id, has_greeting),
            ).fetchone()
            return result[0] if result else None

    def needs_greeting(self) -> bool:
        with self.connection() as db:
            return (
                db.execute(
                    "SELECT 1 FROM first_run WHERE owl = ? AND questions = 0 AND finished = 0",
                    (self.owl_id,),
                ).fetchone()
                is not None
            )

    def finish(self) -> None:
        with self.connection() as db:
            db.execute("UPDATE first_run SET finished = 1 WHERE owl = ?", (self.owl_id,))
