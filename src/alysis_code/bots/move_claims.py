"""A move claim: one of today's owls held in place while the desktop app moves it to New Owls.

An owl from before is copied to its new home in steps (the desktop app's owlsArrival.ts): its pages
and files are staged there, hidden; the original rests; the copy is shown. Between "the original
rests" and "the copy shows", nothing here may bring the original back, or the owl would be live in
two places. Archiving alone isn't enough for that: a message, an answer or Run now from any of the
person's apps brings an archived owl back (Store._bring_back).

A claim is that hold, kept in the database itself (one row in owl_move_claims), so it holds on the
hosted PostgreSQL store exactly as on a SQLite file, for every worker and every API route:

* ``claim`` archives the owl and records the claim id. While it stands, nothing brings the owl back:
  ``Store._bring_back`` refuses (every path that starts work for an archived owl goes through it,
  and routines and file events never reach an archived owl), and the owl can't be deleted.
* Only one claim at a time. Another computer of the same person that tries to move the same owl gets
  the current claim back and waits. It may take the claim over (``replaces``) only after the
  destination has confirmed that the earlier claim's copy can never be shown (the new home keeps a
  final cancellation for it), so two copies can't both show.
* ``release`` ends a claim whose copy was cancelled at the destination: the owl goes on where it
  was (archived again only if the person had archived it before the move).
* ``moved`` records that the copy shows in the new home. The claim then stays for good: the
  original stays archived and can never come back here, and lists mark it as moved.

The claim id is the destination's request id for the move, so the claim names the only copy that
may ever show. Nothing about the owl's content is read or kept here.
"""

from __future__ import annotations

import time

from pydantic import Field

from .models import Input
from .store import Conflict, Store

CLAIM_PATTERN = r"^[a-f0-9]{32}$"


class MoveClaimInput(Input):
    claim: str = Field(pattern=CLAIM_PATTERN)
    # The claim this one takes over: only when it is the current one.
    replaces: str | None = Field(default=None, pattern=CLAIM_PATTERN)


class MoveClaimRef(Input):
    claim: str = Field(pattern=CLAIM_PATTERN)


def current(db, bot_id: str) -> dict | None:
    """The owl's claim as the app sees it, or None."""
    row = db.execute(
        "SELECT claim,claimed_at,moved_at,was_archived FROM owl_move_claims WHERE bot_id=?",
        (bot_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "claim": row["claim"],
        "claimed_at": row["claimed_at"],
        "moved_at": row["moved_at"],
        # The person had archived it before the move: its copy stays archived too.
        "archived_before": bool(row["was_archived"]),
    }


def refuse_if_claimed(db, bot_id: str) -> None:
    """Raises while a move holds the owl: it is moving, or it has moved, to New Owls."""
    row = db.execute("SELECT moved_at FROM owl_move_claims WHERE bot_id=?", (bot_id,)).fetchone()
    if row is None:
        return
    if row["moved_at"] is not None:
        raise Conflict("This owl has moved to New Owls. Open it there.")
    raise Conflict("This owl is moving to New Owls. Open it there in a moment.")


def _lock(db, bot_id: str) -> None:
    # Takes the owl's row lock first (PostgreSQL; a SQLite write transaction is already exclusive),
    # in the same order as Store._bring_back, so a claim and a bring-back never interleave.
    db.execute("UPDATE bots SET archived_at=archived_at WHERE id=?", (bot_id,))


def _answer(granted: bool, row: dict | None) -> dict:
    return {"granted": granted, "current": row}


def claim(
    store: Store, owner: str, bot_id: str, data: MoveClaimInput, *, now: float | None = None
) -> dict:
    """Holds the owl for one move. Answers whether this claim holds it, and the current claim."""
    now = time.time() if now is None else now
    with store.connect(write=True) as db:
        bot = store._bot(db, owner, bot_id)
        _lock(db, bot_id)
        existing = current(db, bot_id)
        if existing is not None:
            if existing["claim"] == data.claim:
                return _answer(True, existing)
            if existing["moved_at"] is not None or data.replaces != existing["claim"]:
                return _answer(False, existing)
            db.execute(
                "UPDATE owl_move_claims SET claim=?,claimed_at=? WHERE bot_id=? AND claim=?",
                (data.claim, now, bot_id, existing["claim"]),
            )
            return _answer(True, current(db, bot_id))
        if db.execute(
            "SELECT 1 FROM tasks WHERE bot_id=? AND status IN "
            "('queued','running','waiting','cancelling') LIMIT 1",
            (bot_id,),
        ).fetchone():
            raise Conflict("Stop this owl's work before it moves.")
        db.execute(
            "INSERT INTO owl_move_claims(bot_id,owner,claim,claimed_at,was_archived,moved_at) "
            "VALUES(?,?,?,?,?,NULL) ON CONFLICT(bot_id) DO NOTHING",
            (bot_id, owner, data.claim, now, 1 if bot["archived_at"] is not None else 0),
        )
        if bot["archived_at"] is None:
            # As archiving does (Store.organize_bot): file events waiting to start are dropped.
            db.execute(
                "UPDATE trigger_deliveries SET state='skipped',reason=? WHERE state='pending' "
                "AND trigger_id IN (SELECT id FROM bot_triggers WHERE bot_id=?)",
                ("The owl is moving to New Owls; files added before will not start it.", bot_id),
            )
            db.execute("UPDATE bots SET archived_at=? WHERE id=?", (now, bot_id))
        row = current(db, bot_id)
        return _answer(row is not None and row["claim"] == data.claim, row)


def release(
    store: Store, owner: str, bot_id: str, data: MoveClaimRef, *, now: float | None = None
) -> dict:
    """Ends a claim whose copy can't show: the owl goes on where it was."""
    now = time.time() if now is None else now
    with store.connect(write=True) as db:
        store._bot(db, owner, bot_id)
        _lock(db, bot_id)
        row = db.execute(
            "SELECT claim,moved_at,was_archived FROM owl_move_claims WHERE bot_id=?", (bot_id,)
        ).fetchone()
        if row is None:
            return {"released": True, "current": None}
        if row["claim"] != data.claim or row["moved_at"] is not None:
            return {"released": False, "current": current(db, bot_id)}
        db.execute("DELETE FROM owl_move_claims WHERE bot_id=? AND claim=?", (bot_id, data.claim))
        if not row["was_archived"]:
            store._bring_back(db, bot_id, now)
        return {"released": True, "current": None}


def moved(
    store: Store, owner: str, bot_id: str, data: MoveClaimRef, *, now: float | None = None
) -> dict:
    """The claim's copy shows in New Owls: the original stays archived here for good."""
    now = time.time() if now is None else now
    with store.connect(write=True) as db:
        store._bot(db, owner, bot_id)
        _lock(db, bot_id)
        db.execute(
            "UPDATE owl_move_claims SET moved_at=? WHERE bot_id=? AND claim=? AND moved_at IS NULL",
            (now, bot_id, data.claim),
        )
        row = current(db, bot_id)
        return {"moved": row is not None and row["claim"] == data.claim, "current": row}


def states(db, owner: str) -> dict[str, str]:
    """For lists: "moving" or "moved", by owl id, for the owner's owls that a move holds."""
    return {
        row["bot_id"]: "moved" if row["moved_at"] is not None else "moving"
        for row in db.execute(
            "SELECT bot_id,moved_at FROM owl_move_claims WHERE owner=?", (owner,)
        ).fetchall()
    }
