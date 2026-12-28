"""The plan an agent keeps for multi-step work, and the requirements the user stated.

The plan is typed state, never prompt text alone: steps with an id, their text and a status from
a fixed set, plus the requirements the model recorded from the user's messages and a one-line note
on the latest change. What the model reads and what a host shows are rendered from this state.

Requirements are only ever added, or removed by id on purpose: a call that names one new
requirement never drops the earlier ones. Steps and requirements get engine-assigned ids that are
never reused (``1``, ``2``, ... and ``c1``, ``c2``, ...).

Text is written by the model in the user's language and is never interpreted here: no keywords,
no language detection, no case-folding for identity. Validation is about display safety and size
only (Unicode NFC, whitespace collapsed, no control or direction-override characters, limits in
characters), so every language and script is treated the same. A step is identified by the id the
engine gave it, never by its wording.

A change is all-or-nothing: an invalid update raises :class:`PlanUpdateError` and leaves the plan
as it was. Each accepted change is recorded in the session log as one ``plan_updated`` event that
holds the whole plan, so the latest event after the latest history boundary is the plan, however
long the conversation and whichever of its messages a resume replays.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from ..taken_out_files import without_files_taken_out


class PlanStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


PLAN_STATUSES: tuple[str, ...] = tuple(status.value for status in PlanStatus)
UNFINISHED_STATUSES = frozenset({PlanStatus.PENDING, PlanStatus.IN_PROGRESS})

# Limits are in characters, so the same amount of text fits in every script. Text over a limit is
# refused, never cut: a shortened requirement could say something else.
MAX_PLAN_ITEMS = 25
MAX_ITEM_CHARS = 200
MAX_CONSTRAINTS = 10
MAX_CONSTRAINT_CHARS = 300
MAX_NOTE_CHARS = 200

PLAN_UPDATED_EVENT = "plan_updated"
PLAN_PAYLOAD_VERSION = 1
# The log events after which the model starts a new conversation (``/clear``, a subagent history
# rollover). A plan from before one never comes back. Kept in step with
# ``cli_impl.commands.chat_resume_helpers._CHAT_MODEL_HISTORY_BOUNDARY_EVENTS``.
HISTORY_BOUNDARY_EVENTS = frozenset({"conversation_cleared", "subagent_history_rollover_armed"})

UPDATE_FIELDS = ("items", "mark", "constraints", "remove_constraints", "note")
CONSTRAINT_ID_PREFIX = "c"

# Characters that could make text display as something else (bidirectional overrides and
# isolates). Joiners and non-joiners stay allowed: several scripts need them to spell words.
_DISPLAY_CONTROLS = frozenset(
    chr(code) for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A))
)


class PlanUpdateError(ValueError):
    """An update the plan refuses, with the reason written for the model that sent it."""


@dataclass(frozen=True)
class PlanItem:
    id: str
    text: str
    status: PlanStatus


@dataclass(frozen=True)
class PlanConstraint:
    """A requirement the model recorded from the user's messages (not the user's own words)."""

    id: str
    text: str


@dataclass(frozen=True)
class PlanState:
    revision: int = 0
    items: tuple[PlanItem, ...] = ()
    constraints: tuple[PlanConstraint, ...] = ()
    note: str = ""
    # The next ids to give a new step and a new requirement. Ids are never reused, so an id in an
    # older tool result never names a different step or requirement.
    next_id: int = 1
    next_constraint_id: int = 1

    @property
    def is_empty(self) -> bool:
        return not self.items and not self.constraints

    @property
    def done(self) -> int:
        return sum(item.status is PlanStatus.COMPLETED for item in self.items)

    @property
    def total(self) -> int:
        """Steps still part of the plan: every step but the cancelled ones."""
        return sum(item.status is not PlanStatus.CANCELLED for item in self.items)

    @property
    def unfinished(self) -> tuple[PlanItem, ...]:
        return tuple(item for item in self.items if item.status in UNFINISHED_STATUSES)

    def host_payload(self, *, source: str) -> dict[str, Any]:
        """The plan as a host is sent it (``plan_updated`` bridge event)."""
        return {
            "version": PLAN_PAYLOAD_VERSION,
            "revision": self.revision,
            "items": [
                {"id": item.id, "text": item.text, "status": item.status.value}
                for item in self.items
            ],
            "constraints": [{"id": item.id, "text": item.text} for item in self.constraints],
            "note": self.note,
            # Steps still pending or in progress, so a host can tell when a reply says the work is
            # done while the checklist does not. Derived; ignored when a payload is read back.
            "unfinished": len(self.unfinished),
            "source": source,
        }

    def log_payload(self, *, source: str) -> dict[str, Any]:
        """The plan as the session log records it: the host payload and the next ids."""
        return {
            **self.host_payload(source=source),
            "next_id": self.next_id,
            "next_constraint_id": self.next_constraint_id,
        }

    @classmethod
    def from_payload(cls, payload: Any) -> PlanState | None:
        """A plan read back from a log or host payload, or None when the record is not a valid plan.

        The text is checked again with the same rules as an update, so a damaged or hand-edited
        record can never bring control characters or oversized text into the conversation.
        """
        if not isinstance(payload, Mapping):
            return None
        if payload.get("version", PLAN_PAYLOAD_VERSION) != PLAN_PAYLOAD_VERSION:
            return None
        revision = payload.get("revision")
        raw_items = payload.get("items", [])
        raw_constraints = payload.get("constraints", [])
        if not _is_count(revision) or not isinstance(raw_items, list):
            return None
        if not isinstance(raw_constraints, list):
            return None
        try:
            if len(raw_items) > MAX_PLAN_ITEMS:
                return None
            items: list[PlanItem] = []
            seen: set[str] = set()
            for raw in raw_items:
                if not isinstance(raw, Mapping):
                    return None
                item_id = _item_id(raw.get("id"))
                if item_id in seen:
                    return None
                seen.add(item_id)
                items.append(
                    PlanItem(
                        id=item_id,
                        text=_text(raw.get("text"), what="A step", limit=MAX_ITEM_CHARS),
                        status=_status(raw.get("status")),
                    )
                )
            constraints = _restored_constraints(raw_constraints)
            raw_note = payload.get("note") or ""
            note = _text(raw_note, what="The note", limit=MAX_NOTE_CHARS) if raw_note else ""
        except PlanUpdateError:
            return None
        return cls(
            revision=revision,
            items=tuple(items),
            constraints=constraints,
            note=note,
            next_id=_next_id(payload.get("next_id"), (int(item.id) for item in items)),
            next_constraint_id=_next_id(
                payload.get("next_constraint_id"),
                (_constraint_number(item.id) for item in constraints),
            ),
        )


def apply_update(state: PlanState, args: Any) -> PlanState:
    """The plan after one ``update_plan`` call, or :class:`PlanUpdateError` and no change.

    ``items`` replaces the steps (a step that keeps its ``id`` stays the same step; an explicit
    empty list clears them), ``mark`` changes only the steps it names. ``constraints`` adds
    requirements and ``remove_constraints`` removes them by id; removals apply first, so one call
    can replace a requirement. A requirement is never dropped any other way. ``note`` belongs to
    this change only.
    """
    if not isinstance(args, Mapping):
        raise PlanUpdateError(f"Arguments must be an object with {_FIELDS_HINT}.")
    unknown = sorted(str(key) for key in args if key not in UPDATE_FIELDS)
    if unknown:
        raise PlanUpdateError(f"Unknown field {unknown[0]!r}. Use {_FIELDS_HINT} and note.")
    given = {key for key in UPDATE_FIELDS if args.get(key) is not None}
    if "items" in given and "mark" in given:
        raise PlanUpdateError(
            "Give items (the whole list) or mark (changes to some steps), not both."
        )
    changes_requirements = bool(args.get("constraints")) or bool(args.get("remove_constraints"))
    if not (given & {"items", "mark"} or changes_requirements):
        raise PlanUpdateError(f"Give {_FIELDS_HINT}.")

    items, next_id = state.items, state.next_id
    if "items" in given:
        items, next_id = _replaced_items(state, args["items"])
    elif "mark" in given:
        items = _marked_items(state, args["mark"])
    constraints, next_constraint_id = _changed_constraints(
        state, add=args.get("constraints"), remove=args.get("remove_constraints")
    )
    note = _text(args["note"], what="The note", limit=MAX_NOTE_CHARS) if "note" in given else ""
    return replace(
        state,
        revision=state.revision + 1,
        items=items,
        constraints=constraints,
        note=note,
        next_id=next_id,
        next_constraint_id=next_constraint_id,
    )


_FIELDS_HINT = "items, mark, constraints or remove_constraints"


def restore_plan_from_events(events: Iterable[Any]) -> PlanState | None:
    """The plan a session log ends with, or None when it has none.

    The last valid ``plan_updated`` wins; a history boundary after it means the conversation the
    plan belonged to was cleared. Damaged records are skipped and the plan before them stands.
    The walk is linear in the log and does not depend on which messages a resume replays.
    """
    plan: PlanState | None = None
    for event in without_files_taken_out(events):
        if not isinstance(event, Mapping):
            continue
        event_type = event.get("type")
        if event_type in HISTORY_BOUNDARY_EVENTS:
            plan = None
        elif event_type == PLAN_UPDATED_EVENT:
            restored = PlanState.from_payload(event.get("payload"))
            if restored is not None:
                plan = restored
    return plan


def _replaced_items(state: PlanState, raw: Any) -> tuple[tuple[PlanItem, ...], int]:
    if not isinstance(raw, list):
        raise PlanUpdateError("items must be a list of steps.")
    if len(raw) > MAX_PLAN_ITEMS:
        raise PlanUpdateError(f"A plan holds at most {MAX_PLAN_ITEMS} steps; merge some.")
    known = {item.id for item in state.items}
    next_id = state.next_id
    items: list[PlanItem] = []
    seen: set[str] = set()
    for position, entry in enumerate(raw, start=1):
        if not isinstance(entry, Mapping):
            raise PlanUpdateError(f"Step {position} must be an object with text.")
        _refuse_unknown(entry, allowed=("id", "text", "status"), where=f"step {position}")
        if entry.get("id") is None:
            item_id = str(next_id)
            next_id += 1
        else:
            item_id = _item_id(entry["id"])
            if item_id not in known:
                raise PlanUpdateError(
                    f"Step {position} has id {item_id!r}, which is not in the plan. "
                    "Leave id out for a new step."
                )
        if item_id in seen:
            raise PlanUpdateError(f"Id {item_id!r} appears twice.")
        seen.add(item_id)
        status = entry.get("status")
        items.append(
            PlanItem(
                id=item_id,
                text=_text(entry.get("text"), what=f"Step {position}", limit=MAX_ITEM_CHARS),
                status=PlanStatus.PENDING if status is None else _status(status),
            )
        )
    return tuple(items), next_id


def _marked_items(state: PlanState, raw: Any) -> tuple[PlanItem, ...]:
    if not isinstance(raw, list) or not raw:
        raise PlanUpdateError("mark must be a non-empty list of {id, status}.")
    by_id = {item.id: item for item in state.items}
    changes: dict[str, PlanItem] = {}
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise PlanUpdateError("Each mark entry must be an object with id and status.")
        _refuse_unknown(entry, allowed=("id", "status", "text"), where="a mark entry")
        item_id = _item_id(entry.get("id"))
        current = by_id.get(item_id)
        if current is None:
            known = ", ".join(by_id) or "none"
            raise PlanUpdateError(f"No step has id {item_id!r}. Ids in the plan: {known}.")
        if item_id in changes:
            raise PlanUpdateError(f"Id {item_id!r} appears twice.")
        if entry.get("status") is None:
            raise PlanUpdateError(f"Give a status for step {item_id!r}.")
        text = entry.get("text")
        changes[item_id] = replace(
            current,
            status=_status(entry["status"]),
            text=current.text
            if text is None
            else _text(text, what=f"Step {item_id}", limit=MAX_ITEM_CHARS),
        )
    return tuple(changes.get(item.id, item) for item in state.items)


def _changed_constraints(
    state: PlanState, *, add: Any, remove: Any
) -> tuple[tuple[PlanConstraint, ...], int]:
    kept = list(state.constraints)
    if remove is not None:
        if not isinstance(remove, list):
            raise PlanUpdateError("remove_constraints must be a list of requirement ids, like c1.")
        known = {item.id for item in kept}
        removed: set[str] = set()
        for raw in remove:
            constraint_id = _constraint_id(raw)
            if constraint_id not in known:
                listed = ", ".join(item.id for item in kept) or "none"
                raise PlanUpdateError(
                    f"No requirement has id {constraint_id!r}. Ids in the plan: {listed}."
                )
            if constraint_id in removed:
                raise PlanUpdateError(f"Id {constraint_id!r} appears twice.")
            removed.add(constraint_id)
        kept = [item for item in kept if item.id not in removed]
    next_constraint_id = state.next_constraint_id
    if add is None:
        return tuple(kept), next_constraint_id
    if not isinstance(add, list):
        raise PlanUpdateError("constraints must be a list of short texts.")
    texts = {item.text for item in kept}
    added: list[str] = []
    for position, entry in enumerate(add, start=1):
        text = _text(entry, what=f"Requirement {position}", limit=MAX_CONSTRAINT_CHARS)
        if text not in texts:  # an exact repeat is ignored, never given a second id
            texts.add(text)
            added.append(text)
    if len(kept) + len(added) > MAX_CONSTRAINTS:
        raise PlanUpdateError(
            f"The requirements list is full ({MAX_CONSTRAINTS}). Merge or remove one first: "
            "remove_constraints takes ids such as c1."
        )
    for text in added:
        kept.append(PlanConstraint(id=f"{CONSTRAINT_ID_PREFIX}{next_constraint_id}", text=text))
        next_constraint_id += 1
    return tuple(kept), next_constraint_id


def _restored_constraints(raw: list[Any]) -> tuple[PlanConstraint, ...]:
    if len(raw) > MAX_CONSTRAINTS:
        raise PlanUpdateError("too many requirements")
    kept: list[PlanConstraint] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise PlanUpdateError("a requirement must be an object")
        constraint_id = _constraint_id(entry.get("id"))
        if constraint_id in seen:
            raise PlanUpdateError("a requirement id appears twice")
        seen.add(constraint_id)
        text = _text(entry.get("text"), what="A requirement", limit=MAX_CONSTRAINT_CHARS)
        kept.append(PlanConstraint(id=constraint_id, text=text))
    return tuple(kept)


def _constraint_id(value: Any) -> str:
    if isinstance(value, str):
        text = value.strip()
        digits = text[len(CONSTRAINT_ID_PREFIX) :]
        if (
            text[: len(CONSTRAINT_ID_PREFIX)].lower() == CONSTRAINT_ID_PREFIX
            and digits.isascii()
            and digits.isdigit()
            and int(digits) > 0
        ):
            return f"{CONSTRAINT_ID_PREFIX}{int(digits)}"
    raise PlanUpdateError(f"{value!r} is not a requirement id. Ids look like c1.")


def _constraint_number(constraint_id: str) -> int:
    return int(constraint_id[len(CONSTRAINT_ID_PREFIX) :])


def _next_id(recorded: Any, used: Iterable[int]) -> int:
    highest = max(used, default=0)
    if not _is_count(recorded) or recorded <= highest:
        return highest + 1
    return recorded


def _text(value: Any, *, what: str, limit: int) -> str:
    if not isinstance(value, str):
        raise PlanUpdateError(f"{what} must be text.")
    text = " ".join(unicodedata.normalize("NFC", value).split())
    if not text:
        raise PlanUpdateError(f"{what} is empty.")
    for char in text:
        if char in _DISPLAY_CONTROLS or unicodedata.category(char) in {"Cc", "Cs"}:
            raise PlanUpdateError(f"{what} contains control characters.")
    if len(text) > limit:
        raise PlanUpdateError(f"{what} is longer than {limit} characters; shorten it.")
    return text


def _status(value: Any) -> PlanStatus:
    if isinstance(value, str):
        try:
            return PlanStatus(value.strip())
        except ValueError:
            pass
    raise PlanUpdateError(f"Status must be one of: {', '.join(PLAN_STATUSES)}.")


def _item_id(value: Any) -> str:
    # Some models send 3 for "3". A bool is an int in Python and never an id.
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        number = int(value.strip())
        if number > 0:
            return str(number)
    raise PlanUpdateError(f"{value!r} is not a step id. Ids are the numbers the plan gave.")


def _refuse_unknown(entry: Mapping[Any, Any], *, allowed: tuple[str, ...], where: str) -> None:
    unknown = sorted(str(key) for key in entry if key not in allowed)
    if unknown:
        raise PlanUpdateError(f"Unknown field {unknown[0]!r} in {where}. Use {', '.join(allowed)}.")


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0
