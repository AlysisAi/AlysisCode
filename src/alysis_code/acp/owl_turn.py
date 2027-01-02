"""Owls V1 turn events on the ACP session/update transport."""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..agent.owl_team import ASSIGN, CREATE, LIST, TEAM_WRITES, owl_target
from ..bots.owl_system import quiet_reply
from ..bots.reply_style import MAX_PROGRESS_NOTE_CHARACTERS, grounded_reply, without_routing
from ..ide.activity_events import ActivityEvent, tool_activity
from ..ide.protocol import redact_secrets
from ..owl_unseen_steps import UnseenSteps
from ..owls_artifacts import OutputError, safe_name
from ..owls_failures import (
    COPY,
    ErrorCause,
    card_copy,
    copy_ref,
    diagnostic_record,
    display_name,
    failure_fields,
    model_cause,
)
from ..person_request import (
    AGENTS_STEP_RECEIPTS,
    FILE_CHANGE_RECEIPT,
    FILE_STEP_TOOLS,
    FILE_UNCHANGED_RECEIPT,
    HOST_STEP_RECEIPTS,
    OWN_COMPUTER_COMMAND,
)
from ..private_text import without_private_text
from ..run_outcome import TaskOutcome
from ..surface.events import started_arguments
from .owl_activity import activity_code
from .owl_files import CREATE_TOOL, GROUP_TOOL, OPEN_TOOL, READ_TOOL
from .owl_text import (
    chat_answer,
    chat_note,
    fetch_host,
    held_back,
    screened_body,
    screened_prose,
)
from .updates import internal_owl_tool

OWL_TURN_UPDATE = "alysis_owl_turn_event"
STALL_SECONDS = 120
# What a model request that ran out of time gets to end and be sent again.
REQUEST_END_SECONDS = 30
_IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}")
# Reserved references in tool-supplied labels. Authored answers use their actual private IDs.
_INTERNAL = re.compile(r"(?<!\w)(?:mcp__[\w-]+|tool_call_[\w-]+)(?!\w)", re.I)
_PRIVATE_ENVELOPE = re.compile(r"<SYSTEM_(?:MESSAGE|NOTIFICATION)\b", re.I)
_PRIVATE_KEY_OPEN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.I)
_PRIVATE_KEY_CLOSE = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----", re.I)

# Labels describe operation classes from the registry. Arguments and result previews stay private.
_OPERATIONS = {
    "search_web": ("Searching the web", "Searched the web"),
    "fetch_web_page": ("Reading a page", "Read a page"),
    "read_file": ("Reading a file", "Read a file"),
    "list_directory": ("Looking through files", "Looked through files"),
    "search_workspace": ("Searching files", "Searched files"),
    "create_document": ("Making a document", "Made a document"),
    "document_operation": ("Working on a document", "Worked on a document"),
    "verify_changes": ("Running checks", "Ran checks"),
    "check_artifact": ("Checking a file", "Checked a file"),
    CREATE_TOOL: ("Writing the file", "Wrote the file"),
    READ_TOOL: ("Reading the list", "Read the list"),
    OPEN_TOOL: ("Reading a file", "Read a file"),
    GROUP_TOOL: ("Adding up the list", "Added up the list"),
    "generate_image": ("Making an image", "Made an image"),
}
_KINDS = {
    "browser": ("Checking the web", "Checked the web"),
    "network": ("Looking up information", "Looked up information"),
    "read": ("Reading information", "Read information"),
    "search": ("Looking for matches", "Looked for matches"),
    "edit": ("Updating files", "Updated files"),
    "test": ("Checking the result", "Checked the result"),
    "command": ("Running a command", "Ran a command"),
    "git": ("Checking file history", "Checked file history"),
    "plan": ("Checking what’s needed", "Checked what’s needed"),
    "subagent": ("Checking another part of the request", "Checked another part of the request"),
}
# What a step did, once the app that took it confirms it. A turn that ends early names it, so nothing
# that went out or changed is lost behind a step's general name.
_CONFIRMED_STEPS = {
    "messageSent": "Sent the email",
    "draftSaved": "Saved the email draft",
    "messagesMoved": "Moved the email",
    "addressChanged": "Changed the email address",
    "routineStep": "Changed the routine",
}

# MCP identities select labels only where the mounted app provides a recognized capability.
_APP_OPERATIONS = {
    "browser": ("Browser", "Checking the web", "Checked the web"),
    "computer": ("Computer", "Working on the owl’s computer", "Worked on the owl’s computer"),
}
_TEAM_OPERATIONS = {
    LIST: ("Checking your owls", "Checked your owls"),
    CREATE: ("Setting up an owl", "Checked the owl setup"),
    ASSIGN: ("Sharing the task", "Checked the handoff"),
}


def owl_turn_identity(meta: Any) -> tuple[str, str] | None:
    if not isinstance(meta, dict) or not isinstance(settings := meta.get("alysis"), dict):
        return None
    turn = settings.get("owlTurn")
    if not isinstance(turn, dict) or turn.get("v") != 1:
        return None
    turn_id, owl_id = turn.get("turnId"), turn.get("owlId")
    if not all(
        isinstance(value, str) and _IDENTITY.fullmatch(value) for value in (turn_id, owl_id)
    ):
        return None
    return turn_id, owl_id


def owl_source_ids(meta: dict[str, Any], turn: str) -> tuple[dict[str, str] | None, list[str]]:
    source = meta["alysis"].get("owlSource")
    if not isinstance(source, dict):
        return None, []
    request = source.get("id")
    history = source.get("history", [])
    if not isinstance(request, str) or not _IDENTITY.fullmatch(request):
        return None, []
    if not isinstance(history, list) or not all(
        isinstance(value, str) and _IDENTITY.fullmatch(value) for value in history
    ):
        return None, []
    return {"id": request, "turn": turn}, history


def worker_file_source(info, source) -> str | None:
    if info.get("owlWorkers", True) is not True:
        return None
    offer = info.get("owlWorkerFiles")
    request = offer.get("sourceId") if isinstance(offer, dict) else None
    if not isinstance(request, str) or not _IDENTITY.fullmatch(request):
        return None
    if "owlSource" in info and (not source or source["id"] != request):
        return None
    return request


def _public_text(value: str) -> str:
    """Short display metadata from tools and cards, never an assistant answer."""
    value = redact_secrets(without_routing(value))
    if _PRIVATE_ENVELOPE.search(value) or diagnostic_record(value):
        return ""
    stripped = value.lstrip()
    if stripped.startswith(("```json", "~~~json")):
        return ""
    if stripped.startswith(("{", "[")):
        try:
            decoded = json.loads(value)
        except ValueError:
            pass
        else:
            if isinstance(decoded, (dict, list)):
                return ""
    return _INTERNAL.sub("internal detail", value)


def _file_label(value: object) -> str:
    """Keep actual filenames recognizable without exposing reserved tool identifiers."""
    try:
        name = safe_name(value)
    except OutputError:
        return ""

    return _INTERNAL.sub("File", name)


# Causes that mean a step never got through to its app.
_UNREACHED = frozenset({ErrorCause.APP_UNAVAILABLE, ErrorCause.OFFLINE, ErrorCause.TIMEOUT})


@dataclass(frozen=True)
class _Step:
    ongoing: str
    finished: str
    app: str | None
    app_icon: str
    activity: ActivityEvent
    name: str
    host: str | None = None


@dataclass(frozen=True)
class _FailedStep:
    cause: ErrorCause
    step: _Step
    uncertain: bool
    # The step's own receipt says it changed nothing (it was refused before it ran, or it only
    # looks): known, not assumed from a missing receipt.
    nothing_done: bool = False
    # A command or program on the owl's own computer: its answer told the owl what went wrong.
    own_command: bool = False


@dataclass
class OwlTurnStream:
    identity: tuple[str, str]
    send: Callable[[dict[str, Any]], None]
    received_at: float = field(default_factory=time.monotonic)
    seq: int = 0
    last_progress: float = field(init=False)
    first_event: float | None = None
    first_text: float | None = None
    terminal: bool = False
    terminal_event: str = ""
    stopped: bool = False
    stalled: bool = False
    approval_id: str | None = None
    approval_denied: bool = False
    decisions: bool = False
    # The host shows Full access on approval cards and may answer one with it (owlTurn.fullAccess 1).
    full_access_choice: bool = False
    # What the person asked, when the prompt holds more than their words (owlTurn.asked).
    asked: str | None = None
    # This turn runs at Full access (_meta.alysis.approvalLevel), or the person chose it on a card.
    full_access: bool = False
    # The person's own request in the owl's chat, as the host vouches for it (personRequest): not a
    # routine's run, a run an outside event started, work another owl handed over, or a review.
    persons_own: bool = False
    # The host keeps the person's standing choices and answers their cards (owlTurn.permissions 1).
    permissions: bool = False
    guarded: bool = False
    requires_opening: bool = False
    foreground_status: bool = False
    chat_messages: bool = False
    page_failure: bool = False
    approval_copy: bool = False
    private_links: bool = False
    milestone: str = ""
    opening_note: str = ""
    link_notice: threading.Event | None = None
    routine: bool = False
    routine_quiet: bool = field(default=False, init=False)
    # The host says that the run's own request holds the event that started it.
    routine_event: bool = False
    # The owl ended this run as quiet before any step and was asked whether that is right.
    quiet_asked: bool = field(default=False, init=False)
    legacy_answer: Callable[[str], None] | None = None
    scheduling: bool = False
    scheduled: bool = False
    private_values: set[str] = field(default_factory=set)
    questions: list[str] = field(default_factory=list)
    onboarding: bool = False
    question_id: str | None = None
    draft_id: str | None = None
    connection_id: str | None = None
    app_lookup_failed: bool = False
    withheld: bool = False
    approved_calls: dict[str, str] = field(default_factory=dict)
    provider: str = ""
    model_route: str = ""
    # Whether a higher plan raises the account's limit of requests "minute" or "at_once".
    higher_plan: Callable[[str], bool] | None = None
    model_profile: str = ""
    steps: dict[str, _Step] = field(default_factory=dict)
    completed: list[str] = field(default_factory=list)
    observed_reads: list[str] = field(default_factory=list)
    partial_hub_reads: dict[str, tuple[str, int]] = field(default_factory=dict)
    failed_steps: dict[str, _FailedStep] = field(default_factory=dict)
    pending_receipts: dict[str, tuple[str, ErrorCause | None, bool]] = field(default_factory=dict)
    host_receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    host_proof: list[dict[str, str]] = field(default_factory=list)
    # The confirmed steps that only keep the owl's own notes (its memory, its log, when it looks
    # again): a routine that found nothing new may do them and still stay quiet.
    handoff_receipt: str = ""
    named_handoffs: set[str] = field(default_factory=set)
    owl_names: dict[str, str] = field(default_factory=dict)
    waiting_for_owl: bool = False
    artifacts: list[str] = field(default_factory=list)
    sent_drafts: list[str] = field(default_factory=list)
    file_failures: dict[str, str] = field(default_factory=dict)
    #: The Engine read the answer against the files that weren't made: it claims none of them.
    file_failures_told: bool = False
    lists_settled: bool = False
    making_file: bool = False
    file_answer: str = ""
    started_work: bool = False
    # Steps that went through. With none, every step tried failed: an answer has no step to
    # rest on, only its own words.
    steps_succeeded: int = 0
    # The turn ended with an answer in its own words after steps that all failed before doing
    # anything: those steps leave the history, so the next turn has no trail of them to copy.
    answered_alone: bool = False
    work_needs_verification: bool = False
    unverified_other_tools: dict[str, str] = field(default_factory=dict)
    # Work the host said was still running, by its id: the steps that wait for its end, and
    # whether each only looked at it.
    running_jobs: dict[str, dict[str, bool]] = field(default_factory=dict)
    unseen: UnseenSteps = field(default_factory=UnseenSteps)
    # Steps that may have changed something though they failed (their outcome unknown), even
    # once a look showed what they did: a retry of the whole request could do them again.
    uncertain_actions: int = 0
    # Inputs on the owl's own computer that went through this turn, seen or not.
    own_computer_acted: int = 0
    # Steps that may have changed something and that only their own answer speaks for: a connected
    # app's, a tool server's, or a command's on the person's computer. The person reads of it in
    # the owl's reply alone.
    answered_steps: int = 0
    reply_checked: bool = False
    last_answer: str = ""
    pending: str = ""
    streamed: str = ""
    messages: int = 0
    acked: bool = False
    live_status: Callable[..., None] | None = None
    step_count: int = 0
    model_heard: bool = False
    last_status: tuple[str, str | None, str | None, int | None, dict[str, Any] | None] | None = None

    def __post_init__(self) -> None:
        self.last_progress = self.received_at

    def emit(self, event_type: str, **fields: Any) -> None:
        if self.terminal or (
            self.stopped
            and fields.get("messageId") != "outcome"
            and event_type in {"message.delta", "message.done", "turn.ack"}
        ):
            return
        if event_type == "turn.done" and fields["outcome"] == "done" and not fields.get("proof"):
            self.fail()
            return
        if (
            self.chat_messages
            and not self.routine
            and not self.messages
            and event_type in {"turn.done", "turn.failed", "turn.blocked", "turn.stopped"}
        ):
            # A terminal receipt is separate from the model's answer and never proves success.
            result = {
                "turn.done": fields.get("summary"),
                "turn.failed": fields.get("reason"),
                "turn.blocked": fields.get("reason"),
                "turn.stopped": "Stopped.",
            }[event_type]
            text = self.checked_text(result) if isinstance(result, str) else ""
            self.emit(
                "message.delta",
                kind="final",
                messageId="outcome",
                text=text or "I couldn’t confirm a result.",
            )
            self.emit("message.done", messageId="outcome")
            self.messages += 1
        if event_type == "turn.done" and self.link_notice is not None and self.link_notice.is_set():
            fields["linkNotice"] = "unverified"
        # The desktop binds a stream only on its opening state. Quick answers,
        # handoffs and refusals can all arrive before the thinking timer fires.
        if (
            self.seq == 0
            and self.requires_opening
            and not (event_type == "owl.state" and fields.get("state") == "thinking")
        ):
            self.emit("owl.state", state="thinking")
        turn_id, owl_id = self.identity
        at = time.monotonic()
        if self.first_event is None:
            self.first_event = at
        if self.first_text is None and event_type in {"turn.ack", "message.delta"}:
            self.first_text = at
        self.send(
            {
                "sessionUpdate": OWL_TURN_UPDATE,
                "event": {
                    "v": 1,
                    "turnId": turn_id,
                    "owlId": owl_id,
                    "seq": self.seq,
                    "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
                    "type": event_type,
                    **fields,
                },
            }
        )
        self.seq += 1
        if event_type in {"turn.done", "turn.blocked", "turn.failed", "turn.stopped"}:
            self.terminal = True
            self.terminal_event = event_type

    def state(
        self,
        state: str,
        status: str | None = None,
        *,
        seconds: int | None = None,
        limit: dict[str, Any] | None = None,
    ) -> None:
        if self.terminal:
            return
        if state == "thinking" and self.last_status and self.last_status[0] == "waiting":
            state = "working"
        host = None
        if state == "working" and not status and self.steps:
            step = next(reversed(self.steps.values()))
            status = activity_code(step.name, step.activity.kind)
            host = step.host
        if (state, status, host, seconds, limit) == self.last_status or (
            state == "thinking" and (self.first_text is not None or self.last_status is not None)
        ):
            return
        self.last_status = state, status, host, seconds, limit
        # The v1 event schema reserves web_search for internal tool identities.
        wire = "web" if status == "web_search" else status
        # Older clients display this optional field as literal text. Presence
        # remains a separate structured event, including for those clients.
        self.emit(
            "owl.state",
            state=state,
            **({"status": wire} if self.foreground_status and wire else {}),
        )
        if self.live_status and (state == "idle" or (state == "working" and status)):
            named = {"limit": limit, "seconds": seconds, "host": host}
            details = {name: value for name, value in named.items() if value}
            self.live_status(state, status or state, self.step_count, **details)

    def resolve(self, identifier: str, status: str, text: str, **fields: Any) -> None:
        self.emit(
            "timeline.event",
            kind="decision",
            text=text,
            decision={"id": identifier, "status": status, **fields},
        )

    def start_step(self, payload: Mapping[str, Any]) -> None:
        if self.stopped or self.terminal:
            return
        raw_id, name = payload.get("call_id"), payload.get("name")
        if (
            not isinstance(raw_id, str)
            or not isinstance(name, str)
            or raw_id in self.steps
            or internal_owl_tool(payload)
        ):
            return
        # A stable opaque reference also covers provider call IDs containing separators.
        step_id = f"step-{self.seq}"
        external = payload.get("mcp_tool")
        if self.guarded:
            self.private_values.update((raw_id, name))
            if isinstance(external, str):
                self.private_values.add(external)
        server = (
            external.split("__", 2)[1]
            if isinstance(external, str) and external.startswith("mcp__")
            else ""
        )
        arguments = started_arguments(payload)
        activity = tool_activity(call_id=step_id, name=name, arguments=arguments)
        if activity.kind == "plan":
            return
        app, running, done = _APP_OPERATIONS.get(
            server,
            (
                "",
                *_OPERATIONS.get(
                    activity.operation,
                    _KINDS.get(activity.kind, ("Checking the next part", "Checked the next part")),
                ),
            ),
        )
        # A query can be a private name in any script. Only a fetch has a public host.
        host = fetch_host(arguments) if name == "web_fetch" and not self.chat_messages else None
        if host:
            running = f"Reading {host}…"
        operation = external if isinstance(external, str) else name
        if operation in _TEAM_OPERATIONS:
            running, done = _TEAM_OPERATIONS[operation]
            if operation in TEAM_WRITES:
                self.named_handoffs.add(step_id)
            server = ""
        elif operation == "mcp__agents__trigger":
            self.scheduling = True
            running, done = "Checking the routine", "Checked the routine"
        elif name == "start_owl_worker":
            running, done = "Queuing background work", "Background task accepted"
        # A connector identifier is not evidence that a read or a draft took place.
        # Unknown operations keep the generic step and their separate app identity.
        if name in {CREATE_TOOL, READ_TOOL, GROUP_TOOL, OPEN_TOOL}:
            running, done = _OPERATIONS[name]
            if name == CREATE_TOOL and str(arguments.get("name")).lower().endswith(
                (".xlsx", ".csv")
            ):
                running, done = "Writing the spreadsheet", "Wrote the spreadsheet"
        if name == CREATE_TOOL:
            self.making_file = True
        if self.making_file:
            self.file_answer = ""
        if name in {READ_TOOL, GROUP_TOOL, OPEN_TOOL}:
            activity = tool_activity(call_id=step_id, name="fs_read")
        if server and not app and not self.chat_messages:
            app = display_name(
                server.replace("-", " ").replace("_", " ").title(), "", structured=True
            )
        self.steps[raw_id] = _Step(running, done, app or None, server, activity, name, host)
        self.started_work = True
        self.last_answer = ""
        self.reply_checked = False
        if activity.kind not in {"read", "search"} and activity.operation not in {
            "search_web",
            "fetch_web_page",
        }:
            self.work_needs_verification = True
            if name != CREATE_TOOL:
                self.unverified_other_tools[step_id] = name
        self.step_count += 1
        self.state("working")
        self.emit("step.started", stepId=step_id, label=running)
        if app and not self.chat_messages:
            self.emit(
                "tool.activity",
                activityId=step_id,
                stepId=step_id,
                state="running",
                labelRunning=running,
                labelDone=done,
                app={"name": app, "icon": server},
            )
        self.last_progress = time.monotonic()

    def finish_step(self, payload: Mapping[str, Any]) -> None:
        if self.stopped or self.terminal:
            return
        raw_id = payload.get("call_id")
        step = self.steps.pop(raw_id, None) if isinstance(raw_id, str) else None
        if step is None:
            return
        step_id = step.activity.activity_id
        tool_receipt = self.pending_receipts.pop(raw_id, None)
        operation, cause, uncertain = tool_receipt or (step.name, None, False)
        ok = payload.get("success") is True and cause is None
        receipt = self.host_receipts.pop(raw_id, None)
        finished = _CONFIRMED_STEPS.get((receipt or {}).get("kind"), step.finished)
        decision = self.approved_calls.pop(raw_id, None)
        # A look at files that found nothing did go through: the owl's answer says what it found.
        looked = step.activity.operation in {"read_file", "list_directory", "search_workspace"}
        if decision and not ok and cause is not None and not uncertain and not looked:
            self.resolve(decision, "failed", "Didn't go through")
        if ok:
            self.steps_succeeded += 1
            self.failed_steps.pop(operation, None)
        else:
            nothing_done = tool_receipt is not None and not uncertain
            own_command = receipt is not None and receipt.get("kind") == OWN_COMPUTER_COMMAND
            self.failed_steps[operation] = _FailedStep(
                cause or ErrorCause.TOOL_FAILED,
                step,
                uncertain,
                nothing_done,
                own_command,
            )
            if uncertain:
                self.uncertain_actions += 1
            if nothing_done:
                # A step that changed nothing leaves nothing to verify.
                self.named_handoffs.discard(step_id)
                self.unverified_other_tools.pop(step_id, None)
                self.work_needs_verification = bool(self.unverified_other_tools) or self.making_file
                if receipt is not None and receipt.get("kind") in {
                    FILE_UNCHANGED_RECEIPT,
                    "ended",
                }:
                    self.confirm_host_step(step, receipt)
            elif own_command:
                self.confirm_host_step(step, receipt)
            elif uncertain and receipt is not None and receipt.get("kind") == "ownComputerInput":
                # An input on its own computer whose outcome is unknown: the owl's next look at
                # its screen shows whether it happened, as it does for an input that succeeded.
                self.unseen.follow(step_id, receipt)
        # "Couldn't reach" only when the step never got through to its app: an app that answered
        # and refused or failed the step was reached.
        failed = (
            f"Couldn’t reach {step.app}"
            if step.app and cause in _UNREACHED
            else f"Couldn’t finish {step.ongoing.lower()}"
        )
        self.emit("step.finished", stepId=step_id, label=finished if ok else failed, ok=ok)
        if step.app and not self.chat_messages:
            self.emit(
                "tool.activity",
                activityId=step_id,
                stepId=step_id,
                state="done" if ok else "failed",
                labelRunning=step.ongoing,
                labelDone=finished if ok else failed,
                app={"name": step.app, "icon": step.app_icon},
            )
        if ok:
            self.completed.append(finished)
            if step.name in ("start_owl_worker", "cancel_owl_worker"):
                # The Engine started or stopped the background work itself.
                if step.name == "start_owl_worker":
                    self.handoff_receipt = step.finished
                self.unverified_other_tools.pop(step_id, None)
                self.work_needs_verification = bool(self.unverified_other_tools) or self.making_file
                self.host_proof.append({"kind": "verification", "ref": step_id})
            if (receipt or {}).get("kind") == "running":
                pass  # It showed that the work isn't over, and nothing of what that did.
            elif step.activity.kind in {"read", "search"} or step.activity.operation in {
                "search_web",
                "fetch_web_page",
            }:
                self.observed_reads.append(step_id)
            if receipt is not None:
                self.confirm_host_step(step, receipt)
        self.last_progress = time.monotonic()
        if self.approval_id is None:
            if self.steps:
                self.state("working")
            else:
                self.state("thinking")

    def confirm_host_step(self, step: _Step, receipt: dict[str, Any]) -> None:
        step_id = step.activity.activity_id
        kind = receipt.get("kind")
        if kind == "schedule":
            reference = receipt.get("id")
            fields = [
                _public_text(value).strip() if isinstance(value, str) else ""
                for value in (receipt.get("name"), receipt.get("nextRun"), receipt.get("timeZone"))
            ]
            if not isinstance(reference, str) or not _IDENTITY.fullmatch(reference):
                return
            if not all(
                value and len(value) <= 180 and len(value.splitlines()) == 1 for value in fields
            ):
                return
            name, next_run, _zone = fields
            self.scheduling = True
            proof = {"kind": "schedule", "ref": reference}
            repeated = proof in self.host_proof
            if not repeated:
                self.host_proof.append(proof)
            at = receipt.get("nextRunAt")
            when = {}
            if isinstance(at, int) and 0 < at < 8_640_000_000_000_000:
                when["link"] = f"/routines/{reference}?next={at}"
            if not repeated:
                self.emit("timeline.event", kind="routine", text=f"{name} · {next_run}", **when)
        elif kind == FILE_UNCHANGED_RECEIPT:
            # Its result says why the files it names stayed as they were (no such file, no such
            # text): something the owl saw, whether or not the step counts as failed.
            self.observed_reads.append(step_id)
        elif kind in (
            "memoryRemoval",
            "callScreen",
            FILE_CHANGE_RECEIPT,
            *HOST_STEP_RECEIPTS,
            *AGENTS_STEP_RECEIPTS,
        ):
            self.host_proof.append({"kind": "verification", "ref": step_id})
        elif kind == "memory":
            # A durable receipt must survive removal without retaining the saved preference.
            self.host_proof.append({"kind": "preferenceSaved", "ref": step_id})
        elif kind == "owlList":
            self.know_owls(receipt.get("owls", ()))
            self.observed_reads.append(step_id)
        elif kind in ("owlCreated", "owlCreationPending", "owlAssigned"):
            if kind == "owlCreated":
                self._remember_owl(receipt)
            elif kind == "owlCreationPending":
                self.private_values.add(receipt["id"])
                self.waiting_for_owl = True
            else:
                requested = {
                    owl_target(item, self.owl_names) or item for item in receipt["requested"]
                }
                if not set(receipt["ids"]) <= requested:
                    return
                self.private_values.update(receipt["ids"])
                self.waiting_for_owl |= receipt.get("waiting") is True
            self.host_proof.append({"kind": "verification", "ref": step_id})
        elif kind == "partialRead":
            # A cut-off result supplies no proof, even if a status check or an
            # artifact preview succeeded. Leave its verification outstanding.
            self.partial_hub_reads[step_id] = (receipt["readScope"], receipt["round"])
            return
        elif kind == "read":
            if "readScope" in receipt:
                # Only a later model round can act on the earlier truncation.
                # Count the complete read alone. Never clear a write or another mount.
                for earlier, (scope, sequence) in list(self.partial_hub_reads.items()):
                    if scope == receipt["readScope"] and sequence < receipt["round"]:
                        self.partial_hub_reads.pop(earlier)
                        self.unverified_other_tools.pop(earlier, None)
            if step_id not in self.observed_reads:
                self.observed_reads.append(step_id)
            self._seen_on_own_computer(self.unseen.follow(step_id, receipt))
        elif kind == "running":
            self.running_jobs.setdefault(receipt["job"], {})[step_id] = receipt["look"]
            return
        elif kind == "ended":
            # Work that failed or was stopped: the owl saw its end, so the looks that waited for
            # it, and a stop, leave nothing open. What the step that started it may have changed
            # stays unconfirmed, as it does when the work fails at once.
            waited = self.running_jobs.pop(receipt["job"], None)
            for earlier, looked in (waited or {}).items():
                if looked:
                    self.unverified_other_tools.pop(earlier, None)
            if waited is None and not receipt["look"]:
                return
            self.observed_reads.append(step_id)
        elif kind == "completed":
            # The steps that started this work, or waited for it, end with it.
            for earlier in self.running_jobs.pop(receipt.get("job"), ()):
                self.unverified_other_tools.pop(earlier, None)
            # A server the host vouches for saw the step through to its end (a command that
            # exited 0). What it printed is what the owl saw, as a read is; it confirms no
            # outcome beyond that, so it is an observation, not a verification.
            self.answered_steps += 1
            if step_id not in self.observed_reads:
                self.observed_reads.append(step_id)
        elif kind == "answered":
            # An app or tool server the person connected took the step and answered. That is what
            # the owl saw, and its answer may say so. Asked again, the step would happen twice.
            self.answered_steps += 1
            if step_id not in self.observed_reads:
                self.observed_reads.append(step_id)
        elif kind == OWN_COMPUTER_COMMAND:
            # What it printed, or what went wrong, is something the owl saw, as a read is. The
            # screen doesn't show it, so it waits for no look there.
            self.own_computer_acted += 1
            self._seen_on_own_computer(self.unseen.follow(step_id, receipt))
            if step_id in self.unseen.ids:
                # It runs: what it did is seen once the owl reads it, or looks there.
                return
            if step_id not in self.observed_reads:
                self.observed_reads.append(step_id)
        elif kind == "ownComputerInput":
            self.own_computer_acted += 1
            self._seen_on_own_computer(self.unseen.follow(step_id, receipt))
            if step_id in self.unseen.ids:
                # Its result is seen only once the owl looks at its computer again.
                return
            # Its own result is a look at the screen or page it left, which shows what it and the
            # owl's earlier input there did. That is something the owl saw, as a read is.
            if step_id not in self.observed_reads:
                self.observed_reads.append(step_id)
        else:
            return
        self.unverified_other_tools.pop(step_id, None)
        self.work_needs_verification = bool(self.unverified_other_tools) or self.making_file

    def _seen_on_own_computer(self, settled: tuple[str, ...]) -> None:
        """What the owl's earlier steps there did shows, whether they succeeded or their outcome
        was unknown: it leaves nothing of them to verify."""
        for earlier in settled:
            self.unverified_other_tools.pop(earlier, None)
        for operation, failure in list(self.failed_steps.items()):
            if failure.uncertain and failure.step.activity.activity_id in settled:
                del self.failed_steps[operation]

    def know_owls(self, rows: Iterable[Any]) -> None:
        self.owl_names.clear()
        for row in rows:
            if isinstance(row, dict):
                self._remember_owl(row)

    def _remember_owl(self, row: dict[str, Any]) -> None:
        reference, name = row.get("id"), row.get("name")
        if not isinstance(reference, str) or not _IDENTITY.fullmatch(reference):
            return
        self.private_values.add(reference)
        if (
            isinstance(name, str)
            and name.strip()
            and len(name) <= 80
            and len(name.splitlines()) == 1
            and _public_text(name) == name
        ):
            self.owl_names[reference] = name.strip()

    def file_card(self, artifact: Mapping[str, Any]) -> None:
        # A tool receipt supplies a display label, never an authored answer.
        summary = _public_text(str(artifact["summary"])).strip()
        if self.guarded:
            summary = self.checked_text(summary)
        # Stack traces are never allowed in an event, even as literal
        # examples. Keep the verified file and omit the preview text.
        preview = artifact.get("preview")
        if isinstance(preview, dict) and diagnostic_record(str(preview.get("text", ""))):
            artifact = {
                **artifact,
                "preview": {k: v for k, v in preview.items() if k != "text"},
            }
        self.emit(
            "artifact.created",
            **{
                **artifact,
                "name": _file_label(artifact["name"]) or "File",
                "summary": summary or "Verified file",
            },
        )

    def file_receipt(self, payload: Mapping[str, Any]) -> None:
        artifact = payload.get("artifact")
        if isinstance(artifact, dict) and artifact.get("verified") is True:
            self.artifacts.append(str(artifact["artifactId"]))
            self.making_file = True
            if artifact.get("kind") == "image":
                # The picture itself is there to see, whichever step handed it over.
                self.unverified_other_tools = {
                    step_id: name
                    for step_id, name in self.unverified_other_tools.items()
                    if name != "image_generate"
                }
            self.file_failures.pop(str(payload.get("name") or ""), None)
            self.file_card(artifact)
        elif isinstance(failure := payload.get("failure"), dict):
            # Match a correction by its requested filename. Display labels
            # can differ from it or coincide for two different files.
            name = str(failure.get("name") or "")
            self.file_failures[name] = str(failure.get("reason") or "")

    def acknowledge(self, text: str) -> None:
        if self.routine or self.scheduling or self.acked or self.messages or self.streamed:
            return
        text = grounded_reply(text)
        if not text.strip():
            return
        # Authored progress is its own message, never an answer or a receipt. Keep the
        # answer counter and the legacy answer-only stream independent of this note.
        self.acked = True
        self.opening_note = text
        self.emit("message.delta", kind="ack", messageId="ack", text=text)
        self.emit("message.done", messageId="ack")

    def progress_note(self, payload: Mapping[str, Any]) -> None:
        if self.routine:
            return
        kind = payload.get("kind")
        if kind == "update" and self.chat_messages:
            if not self.completed or self.milestone or self.failed_steps:
                return
        elif kind != "ack" or self.acked:
            return
        if self.stopped or self.terminal or self.messages or self.streamed:
            return
        note = payload.get("text")
        if (
            not isinstance(note, str)
            or len(note) > MAX_PROGRESS_NOTE_CHARACTERS
            or _INTERNAL.search(note)
            or not (text := _public_text(note).strip())
        ):
            return
        if self.guarded and not (
            text := screened_prose(
                text, private_values=self.private_values, questions=self.questions
            )
        ):
            return
        if self.chat_messages:
            text = chat_note(text)
            if not text or text == self.opening_note:
                return
            if kind == "update":
                self.milestone = text
                self.emit("message.delta", kind="update", messageId="update", text=text)
                self.emit("message.done", messageId="update")
                return
            if self.started_work:
                # The first step already has an opening. A late note is still not an answer.
                self.opening_note = self.opening_note or text
                return
        self.acknowledge(text)

    def answer_chunk(self, text: str, *, end: bool = False) -> None:
        if self.stopped or self.terminal:
            return
        if text:
            self.last_progress = time.monotonic()
            self.pending += text
        if self.guarded or self.scheduling:
            return
        # Keep paragraph separators in the emitted text. Hold structured or sensitive blocks
        # until the message ends so a fragment can never bypass the display filter.
        boundary = len(self.pending) if end else self.pending.rfind("\n\n") + 2
        if (
            self.making_file
            or not end
            and (
                boundary < 2
                or self.pending.lstrip().startswith(("{", "[", "```", "~~~"))
                or _PRIVATE_KEY_OPEN.search(self.pending)
                or _PRIVATE_ENVELOPE.search(self.pending)
                or diagnostic_record(self.pending)
            )
        ):
            return
        if boundary <= 0:
            return
        complete, self.pending = self.pending[:boundary], self.pending[boundary:]
        if _PRIVATE_KEY_OPEN.search(complete) and not _PRIVATE_KEY_CLOSE.search(complete):
            return
        safe = screened_body(without_private_text(complete), self.private_values)
        if not safe.strip():
            return
        self.streamed += safe
        if self.legacy_answer is not None:
            self.legacy_answer(safe)
        self.emit(
            "message.delta",
            kind="final" if self.acked else "reply",
            messageId=f"answer-{self.messages}",
            text=safe,
        )

    def end_answer(self) -> None:
        if self.guarded or self.scheduling:
            if self.pending.strip():
                self.last_answer = without_private_text(self.pending.strip())
            self.pending = ""
            return
        if self.making_file:
            if self.pending.strip():
                self.file_answer = screened_body(
                    without_private_text(self.pending), self.private_values
                ).strip()
            self.pending = ""
            return
        self.answer_chunk("", end=True)
        if self.streamed:
            self.emit("message.done", messageId=f"answer-{self.messages}")
            self.last_answer = self.streamed.strip()
            self.streamed = ""
            self.messages += 1

    def discard_answer(self) -> None:
        self.pending = self.last_answer = ""
        self.reply_checked = False

    def hold(self, *, denied: bool) -> None:
        """An approval ended without a yes. Text written before it may assume the action ran, so
        only what the owl writes after it can say what it did."""
        self.withheld = True
        self.approval_denied |= denied
        self.discard_answer()

    def _opening_echo(self, text: str) -> bool:
        return (
            self.chat_messages
            and bool(self.opening_note)
            and " ".join(text.split()) == self.opening_note
        )

    def freeze_reply(self, draft: str) -> str:
        """Close the pre-stop text once. Never expose a reset draft or a late result."""
        partial = screened_prose(
            grounded_reply(without_private_text(draft or self.streamed + self.pending)),
            private_values=self.private_values,
            questions=self.questions,
        )
        if self.chat_messages:
            partial = "" if self._opening_echo(partial) else chat_answer(partial)
        if partial and not self.routine:
            if self.guarded:
                self.show_answer(partial)
            else:
                self.answer_chunk("", end=True)
                self.end_answer()
        self.stopped = True
        return partial

    def show_answer(self, text: str, *, kind: str | None = None, mirror: bool = True) -> None:
        if not text or self.terminal or self.stopped or self.stalled:
            return
        message_id = f"answer-{self.messages}"
        self.emit(
            "message.delta",
            kind=kind or ("final" if self.chat_messages or self.acked else "reply"),
            messageId=message_id,
            text=text,
        )
        self.emit("message.done", messageId=message_id)
        self.messages += 1
        if mirror and self.legacy_answer is not None:
            self.legacy_answer(text)

    def checked_text(self, text: str) -> str:
        text = grounded_reply(text)
        if self.chat_messages:
            text = chat_answer(text)
        if not self.guarded:
            return text
        return screened_prose(
            text, private_values=self.private_values.copy(), questions=self.questions
        )

    def answer_held_back(self, text: str) -> str | None:
        """Why ``checked_text`` would leave nothing of this answer, for the owl to write it anew."""
        if quiet_reply(text):
            return None
        return held_back(grounded_reply(text), self.private_values.copy(), chat=self.chat_messages)

    def quiet_unlooked(self, text: str) -> bool:
        """Whether this answer ends a routine's run as quiet with nothing looked at in it, so that
        the owl is asked once. What it says after that stands."""
        if (
            not self.routine
            or self.routine_event
            or self.quiet_asked
            or self.started_work
            or not quiet_reply(text)
        ):
            return False
        self.quiet_asked = True
        return True

    @property
    def has_confirmed_actions(self) -> bool:
        # Observations are tracked separately and are safe to repeat.
        return bool(self.host_proof or self.sent_drafts or self.artifacts)

    @property
    def may_repeat_actions(self) -> bool:
        """Whether running the whole request again could repeat something this turn did: a
        confirmed action, an input on the owl's own computer (seen or not), a step that only its
        own answer speaks for, or one whose outcome is unknown. Reads, lists and looks are safe
        to repeat."""
        return self.has_confirmed_actions or bool(
            self.own_computer_acted or self.answered_steps or self.uncertain_actions
        )

    def fail(
        self,
        cause: ErrorCause = ErrorCause.UNKNOWN,
        *,
        app: str = "",
        app_id: str = "",
        facts: Mapping[str, Any] | None = None,
        uncertain: bool = False,
        operation: str = "",
        edit_request: bool = False,
        page_unavailable: bool = False,
    ) -> None:
        facts = facts or {}
        self.end_answer()
        details = failure_fields(
            cause,
            provider=self.provider,
            structured=True,
            too_large=facts.get("status") == 413 or bool(facts.get("tooLarge")),
            app=app,
            reset_at=facts.get("resetAt"),
            weekly=facts.get("weekly") is True,
            request_limit=facts.get("requestLimit", ""),
            code=facts.get("code"),
            higher_plan=self.higher_plan,
            completed=tuple(self.completed[-5:]),
            # Without the owl's reply nobody tells the person what those steps answered.
            effects_uncertain=uncertain
            or self.answered_steps > 0
            or any(failure.uncertain for failure in self.failed_steps.values()),
            operation=operation,
        )
        if page_unavailable:
            details["reason"] = "I couldn't open the page."
            if self.page_failure:
                details["copy"]["title"] = copy_ref("title.pageUnavailable")
        if details["retryable"] and self.may_repeat_actions:
            # Retrying the whole prompt could repeat a delivered action. Keep the
            # provider diagnosis and any step summary without suggesting a replay.
            words = details["copy"]
            if words["body"]["key"] != "body.stepsFinished":
                words.pop("body")
                details["unchanged"] = ""
            details["retryable"] = False
            details["next"] = {"label": COPY["review"], "action": "review"}
            words["action"] = copy_ref("action.reviewRun")
        elif details["retryable"] and edit_request:
            details["retryable"] = False
            details["next"] = {"label": "Edit message", "action": "editMessage"}
            details["copy"]["action"] = copy_ref("action.editMessage")
        if details["next"]["action"] == "review":
            self.state("blocked")
            self.emit(
                "turn.blocked",
                reason=f"{details['reason']} {details['unchanged']}".rstrip(),
                unblock=details["next"],
                copy=details["copy"],
            )
            return
        if details["next"]["action"] in {"reconnectApp", "reconnectProvider", "updateKey"}:
            name = app if cause == ErrorCause.APP_SIGN_IN else self.provider
            target = app_id if cause == ErrorCause.APP_SIGN_IN else self.model_profile
            if display_name(name, "", structured=True):
                self.emit(
                    "connect.requested",
                    app={"name": name, **({"icon": target} if _IDENTITY.fullmatch(target) else {})},
                    benefit=details["reason"],
                    reason="needsSignIn",
                )
        self.emit("turn.failed", **details)

    def answer_follows(self) -> bool:
        """Whether an answer written after the owl's last step stands as its result: the reply
        checker accepted it, or, in an owl's own turn (which no second model reviews: its reads and
        receipts are the evidence), the owl wrote it once every step had ended."""
        return self.reply_checked or (
            self.guarded and not self.steps and bool(self.last_answer.strip())
        )

    def outstanding_failures(self) -> list[_FailedStep]:
        """The failed steps the person must still hear about.

        A step that failed with nothing done is behind the owl once an answer follows it
        (``answer_follows``): that answer says what the owl found, and the step changed nothing.
        That holds for an action refused before it was done as much as for a look: its result
        told the owl that no input was sent, and an answer that says it happened never reaches
        here (the Engine sends it back, agent/owl_outcome_check.py). So is a command on the owl's
        own computer that failed: it told the owl what went wrong, and only the owl's own things
        are there. Another step that may have changed something, or that failed for a reason the
        person can act on (a sign-in, a safety check, an app that didn't answer, a timeout),
        always is.
        """
        answered = self.answer_follows()
        return [
            failure
            for failure in self.failed_steps.values()
            if not (
                answered
                and (
                    failure.own_command
                    and failure.cause in {ErrorCause.TOOL_FAILED, ErrorCause.TIMEOUT}
                    or (
                        failure.nothing_done
                        and (
                            failure.cause == ErrorCause.TOOL_FAILED
                            or failure.cause == ErrorCause.FILE_FAILED
                            and (
                                failure.step.name in FILE_STEP_TOOLS
                                or failure.step.name == CREATE_TOOL
                                and self.file_failures_told
                            )
                        )
                        # Seeing the headings is not evidence that grouping succeeded. The
                        # Engine says when a later step worked the list out, or when it read the
                        # answer as claiming no such result.
                        and (failure.step.name not in {READ_TOOL, GROUP_TOOL} or self.lists_settled)
                        # A prior connection check cannot stand in for a refused
                        # broker operation. A successful retry clears its failure.
                        and not failure.step.app_icon.startswith("hub_")
                    )
                    or (failure.step.name in {"web_fetch", "web_search"} and not failure.uncertain)
                )
            )
        ]

    def fail_step(self, failures: list[_FailedStep] | None = None) -> None:
        failure = (failures or list(self.failed_steps.values()))[-1]
        self.fail(
            failure.cause,
            app=failure.step.app or "",
            app_id=failure.step.app_icon,
            uncertain=failure.uncertain,
            operation=failure.step.ongoing,
            page_unavailable=(
                failure.step.name == "web_fetch" and failure.cause == ErrorCause.TOOL_FAILED
            ),
            edit_request=(
                failure.step.name in {READ_TOOL, GROUP_TOOL}
                and failure.cause == ErrorCause.TOOL_FAILED
            ),
        )

    def source_unavailable(self, reason: str | None) -> None:
        if reason == "modelDiscoveryIncomplete":
            self.fail(ErrorCause.PROVIDER_OUTAGE)
            return
        self.fail(
            {
                "plan": ErrorCause.PROVIDER_SIGNED_OUT,
                "account": ErrorCause.PROVIDER_SIGNED_OUT,
                "key": ErrorCause.KEY_INVALID,
            }.get(self.model_route, ErrorCause.PROVIDER_NOT_CONNECTED)
            if reason == "notConnected"
            else ErrorCause.PROVIDER_NOT_CONNECTED
        )

    def model_retry(self, limit: dict[str, Any] | None = None, seconds: float = 0) -> None:
        """The model's provider asked for a pause of ``seconds`` before the request goes out again."""
        # Keep a transient delay in status. An acknowledgement would require proof of work.
        self.state("working", "waiting_model", limit=limit)
        # The pause is the provider's, not a model that says nothing: the time a model may stay
        # quiet starts when the request goes out again.
        self.last_progress = time.monotonic() + seconds

    def finish(
        self, status: Any, outcome: Mapping[str, Any], facts: Mapping[str, Any] | None = None
    ) -> None:
        if self.question_id:
            self.resolve(self.question_id, "skipped", "Skipped")
        if self.decisions and self.approval_id:
            self.resolve(self.approval_id, "expired", "Expired")
        if self.draft_id:
            self.resolve(self.draft_id, "canceled", "Canceled")
        if self.connection_id:
            self.resolve(self.connection_id, "canceled", "Canceled")
        self.lists_settled = outcome.get("lists_settled") is True
        if self.withheld:
            self.end_answer()
            answer = self.checked_text(self.last_answer)
            if self.guarded and answer and not self._opening_echo(answer):
                if self.routine and status == "completed":
                    # The person isn't there to see a routine's turn: the run's reply is all they
                    # get, and it says what was done and what wasn't.
                    self.show_answer(answer)
                    self.state("done")
                    self.emit(
                        "turn.done",
                        outcome="done",
                        summary=answer,
                        proof=[{"kind": "replyDelivered", "ref": f"answer-{self.messages - 1}"}],
                    )
                    return
                self.show_answer(answer, mirror=False)
            self.state("blocked")
            self.emit(
                "turn.blocked",
                reason=(
                    "The action wasn't approved, so it wasn't taken."
                    if self.approval_denied
                    else "The action was held."
                ),
                unblock={"label": "Send a new message", "action": "editMessage"},
                copy=card_copy(
                    copy_ref(
                        "title.actionNotApproved" if self.approval_denied else "title.actionHeld"
                    ),
                    action=copy_ref("action.sendNewMessage"),
                ),
            )
            return
        if status == "cancelled":
            if self.stalled and not self.stopped:
                step = next(reversed(self.steps.values()), None)
                self.fail(
                    ErrorCause.TIMEOUT,
                    uncertain=self.work_needs_verification,
                    operation=step.ongoing if step else "",
                )
                return
            self.state("done")
            receipt = (
                f"{self.completed[-1]} before I stopped."
                if self.completed
                else "I didn’t confirm any completed steps."
            )
            self.emit("turn.stopped", finishedBeforeStop=receipt)
            return
        if self.stopped or self.stalled:
            reason = (
                "The work ended before I could stop it."
                if status == "completed"
                else "I couldn’t confirm the work stopped."
            )
            self.emit(
                "turn.failed",
                reason=reason,
                unchanged=COPY["uncertain"],
                retryable=False,
                cause=ErrorCause.UNKNOWN.value,
                copy=card_copy(
                    copy_ref(
                        "title.stopEnded" if status == "completed" else "title.stopUnconfirmed"
                    ),
                    copy_ref("body.uncertain"),
                ),
            )
            return
        result = outcome.get("outcome")
        if outcome.get("unseen_steps_unclaimed") is True:
            # Its answer says nothing of what its last steps on its own computer led to
            # (agent/owl_outcome_check.py), and tells the person of each whose own result doesn't
            # say that it went out.
            unseen = self.unseen.seen()
            self.observed_reads.extend(item for item in unseen if item not in self.observed_reads)
            self._seen_on_own_computer(unseen)
            self.work_needs_verification = bool(self.unverified_other_tools) or self.making_file
        denied = self.approval_denied or outcome.get("reason") in {
            "approval_declined",
            "prompt_blocked",
        }
        # A verified file, task or temporary assignment cannot attest that a
        # particular owl was created or contacted. Each such step needs its own
        # receipt, even when the foreground answer has no separate review.
        if self.named_handoffs and status == "completed" and not denied:
            confirmed = {item["ref"] for item in self.host_proof if item["kind"] == "verification"}
            if not self.named_handoffs <= confirmed:
                if failures := self.outstanding_failures():
                    self.fail_step(failures)
                else:
                    self.state("blocked")
                    self.emit(
                        "turn.blocked",
                        reason="I couldn’t confirm what happened with the requested owl.",
                        unblock={"label": "Review the result", "action": "review"},
                        copy=card_copy(
                            copy_ref("title.unverified"), action=copy_ref("action.reviewResult")
                        ),
                    )
                return
        schedules = [item for item in self.host_proof if item["kind"] == "schedule"]
        if (
            schedules
            and not denied
            and not self.routine
            and not self.work_needs_verification
            and not self.steps
            and not self.sent_drafts
            and all(f.nothing_done and not f.uncertain for f in self.failed_steps.values())
        ):
            self.scheduled = True
            self.end_answer()
            # A receipt proves scheduling. Only a completed post-action reply is authored copy.
            answer = ""
            if (
                status == "completed"
                and result in (None, TaskOutcome.VERIFIED_SUCCESS, TaskOutcome.COMPLETED_UNVERIFIED)
                and self.answer_follows()
            ):
                answer = screened_prose(
                    chat_answer(self.last_answer) if self.chat_messages else self.last_answer,
                    private_values=self.private_values,
                    questions=self.questions,
                )
            self.last_answer = answer or (
                "Your routine is set." if len(schedules) == 1 else "Your routines are set."
            )
            if self.guarded or not self.messages:
                self.show_answer(self.last_answer)
            self.state("done")
            self.emit("turn.done", outcome="scheduled", summary=self.last_answer, proof=schedules)
            return
        if self.making_file and not denied:
            self.end_answer()
        if (
            self.making_file
            and self.file_failures
            and not denied
            and status == "completed"
            and outcome.get("undone_steps_told") is True
            and self.answer_follows()
        ):
            # A file that couldn't be made was not saved at all, and the owl's answer after it
            # doesn't say that it was. The answer stands, with the files that were made, as it
            # does after any other step that changed nothing: it says what is missing and why.
            self.file_failures_told = True
            self.file_failures.clear()
            if not self.artifacts:
                self.making_file = False
                self.work_needs_verification = bool(self.unverified_other_tools)
        if self.making_file and not denied:
            if self.file_failures:
                if not self.artifacts and self.has_confirmed_actions:
                    self.fail(ErrorCause.FILE_FAILED, uncertain=bool(self.unverified_other_tools))
                    return
                details = failure_fields(ErrorCause.FILE_FAILED)
                words = details["copy"]
                if self.artifacts:
                    details["unchanged"] = "The verified files are attached."
                    words["body"] = copy_ref("body.filesAttached")
                    names = [label for name in self.file_failures if (label := _file_label(name))]
                    if names:
                        details["reason"] = f"{names[0]} couldn’t be saved."
                        words["title"] = copy_ref("title.fileNotSaved", name=names[0])
                if self.unverified_other_tools or self.may_repeat_actions:
                    details["retryable"] = False
                    details["next"] = {"label": "Edit message", "action": "editMessage"}
                    words["action"] = copy_ref("action.editMessage")
                self.emit("turn.failed", **details)
                return
            if (
                self.artifacts
                and status == "completed"
                and result
                not in {
                    "blocked",
                    "cancelled",
                    "deadline_exceeded",
                    "incomplete",
                    "provider_failure",
                }
                and (
                    outcome.get("verified_success") is True
                    or (
                        not self.unverified_other_tools
                        and not any(
                            failure.step.name != CREATE_TOOL
                            for failure in self.outstanding_failures()
                        )
                    )
                )
            ):
                proof = [{"kind": "file", "ref": ref} for ref in self.artifacts]
                if outcome.get("verified_success") is True and outcome.get("task_id"):
                    proof.append({"kind": "verification", "ref": str(outcome["task_id"])})
                text = (
                    self.checked_text(self.last_answer if self.guarded else self.file_answer)
                    if self.answer_follows()
                    else ""
                )
                summary = text or (
                    "Your file is ready." if len(self.artifacts) == 1 else "Your files are ready."
                )
                if self.guarded:
                    self.show_answer(summary)
                self.emit(
                    "turn.done",
                    outcome="done",
                    summary=summary,
                    proof=proof,
                )
                return
        if status == "failed" or result == "provider_failure":
            if facts:
                cause = model_cause(facts, self.model_route)
                if (
                    cause == ErrorCause.UNKNOWN
                    and not facts.get("tooLarge")
                    and facts.get("status") != 413
                    and (failed := self.outstanding_failures())
                    and failed[-1].step.name == "web_fetch"
                ):
                    self.fail_step(failed)
                    return
                self.fail(cause, facts=facts, uncertain=self.work_needs_verification)
            elif self.failed_steps:
                self.fail_step()
            else:
                self.fail(uncertain=self.work_needs_verification)
            return
        self.end_answer()
        if denied:
            policy_blocked = outcome.get("reason") == "prompt_blocked"
            if (
                self.approval_denied
                and self.guarded
                and status == "completed"
                and outcome.get("reason") == "completed"
                and not outcome.get("answer_claims_result")
                and not self.uncertain_actions
            ):
                # What the owl had before the declined step. The Engine read the answer against
                # that step, so it doesn't say the step happened.
                self.show_answer(self.checked_text(self.last_answer))
            withheld = "The action wasn't approved, so it wasn't taken."
            words = card_copy(copy_ref("title.actionNotApproved"))
            if policy_blocked:
                reason, unchanged, _, _ = COPY["safetyBlocked"]
                withheld = f"{reason} {unchanged}" if not self.completed else reason
                words = card_copy(
                    copy_ref("title.safetyBlocked"),
                    None if self.completed else copy_ref("body.tryDifferentRequest"),
                )
            self.emit(
                "turn.blocked",
                reason=withheld,
                unblock={"label": "Try a different message", "action": "editMessage"},
                copy={**words, "action": copy_ref("action.tryDifferentMessage")},
            )
            return
        if (
            status == "completed"
            and self.sent_drafts
            and not self.outstanding_failures()
            and not self.artifacts
        ):
            summary = self.checked_text(self.last_answer) or "Sent."
            if self.guarded:
                self.show_answer(summary)
            self.state("done")
            self.emit(
                "turn.done",
                outcome="sent",
                summary=summary,
                proof=[
                    {"kind": "messageDelivery", "ref": identifier}
                    for identifier in self.sent_drafts
                ],
            )
            return
        outstanding = self.outstanding_failures()
        if outstanding and outcome.get("verified_success") is not True:
            self.fail_step(outstanding)
            return
        if result == "deadline_exceeded":
            self.fail(ErrorCause.TIMEOUT, uncertain=self.work_needs_verification)
            return
        proof = []
        # A reply verified in everything but whether it opened each of its links holds as well:
        # one unopened link never hides a checked answer (the reply says what it couldn't open).
        if (
            outcome.get("verified_success") is True or outcome.get("verified_except_links") is True
        ) and outcome.get("task_id"):
            proof.append({"kind": "verification", "ref": str(outcome["task_id"])})
        elif (
            (self.guarded or self.reply_checked)
            and not self.work_needs_verification
            and not self.steps
        ):
            proof.extend({"kind": "observedRead", "ref": ref} for ref in self.observed_reads)
            proof.extend(self.host_proof)
        answer = self.checked_text(self.last_answer)
        if self._opening_echo(answer):
            answer = ""
        blocked = result in {TaskOutcome.BLOCKED, TaskOutcome.CANCELLED, TaskOutcome.INCOMPLETE}
        settled = (
            status == "completed"
            and not self.work_needs_verification
            and not self.steps
            and not outstanding
        )
        if (
            not blocked
            and not answer
            and self.guarded
            and self.handoff_receipt
            and not self.named_handoffs
            and settled
            and not self.routine
        ):
            answer = self.handoff_receipt
        quiet = self.routine and quiet_reply(self.last_answer)
        if quiet:
            answer = ""
            if not proof and self.routine_event:
                # What started this run came with it, such as the new mail itself: the owl had
                # read it before any step, so a run without steps still knows there's nothing to say.
                proof = [{"kind": "observedRead", "ref": "routine-event"}]
            elif not proof and self.quiet_asked and not self.started_work:
                # Asked whether this run needed a look, the owl says that what came with it, such
                # as its date, settles that there's nothing to say.
                proof = [{"kind": "observedRead", "ref": "routine-run"}]
        # A step its app confirmed (a note of the last price seen, a mail put in Junk) is known to
        # have worked, so it leaves a quiet run quiet.
        if quiet and proof and settled and not blocked:
            self.state("done")
            self.routine_quiet = True
            self.emit("turn.done", outcome="done", summary="Nothing new.", proof=proof)
            return
        if blocked or not answer:
            # A reported blocker exits cleanly. The host can also end a turn as blocked
            # with a failure exit or a separate refusal reason. Keep those diagnostics
            # out of chat. Unguarded streams already delivered their text.
            if (
                self.guarded
                and answer
                and settled
                and result == TaskOutcome.BLOCKED
                and outcome.get("reason") in {None, "blocked", "completed"}
                and outcome.get("exit_code", 0) == 0
                and not facts
                and not self.approval_id
                and not self.approved_calls
                and not self.draft_id
                and not self.pending_receipts
                and (not self.started_work or proof)
            ):
                self.show_answer(answer, mirror=False)
            self.state("blocked")
            self.emit(
                "turn.blocked",
                # Nobody wrote a message that started a routine's run.
                reason="I couldn’t establish a result."
                + ("" if self.routine else " Your message is saved."),
                unblock={"label": "Edit message", "action": "editMessage"},
                copy=card_copy(
                    copy_ref("title.noResult"),
                    None if self.routine else copy_ref("body.messageSaved"),
                    copy_ref("action.editMessage"),
                ),
            )
            return
        read_only_answer = (
            self.reply_checked
            and not self.work_needs_verification
            and not self.steps
            and any(f.step.name in {"web_fetch", "web_search"} for f in self.failed_steps.values())
        )
        # An opening note with no step after it, or steps that all failed before doing anything
        # (none of them is outstanding here): the answer stands on its own words, as one with no
        # note or step does, when the Engine read them as claiming no result from this turn (an
        # honest "I can't do that", a question, an explanation, or what the reply itself gives:
        # a draft, a translation). One that claims a result keeps the card or reports the failed
        # step.
        own_words = (
            (self.acked or self.started_work)
            and not self.steps_succeeded
            and outcome.get("answer_claims_result") is False
            and settled
        )
        # Delivering prose is evidence of a reply only. No phrasing can verify an action, and an
        # answer the Engine read as claiming a result no step produced needs the same proof.
        if (
            (self.started_work or self.acked or outcome.get("answer_claims_result") is True)
            and not proof
            and not read_only_answer
            and not own_words
        ):
            if not self.work_needs_verification and not self.steps and self.failed_steps:
                # With no usable observation, report the actual failed lookup.
                self.fail_step()
                return
            if self.app_lookup_failed and not self.work_needs_verification and not self.steps:
                self.fail(ErrorCause.APP_UNAVAILABLE)
                return
            self.state("blocked")
            self.emit(
                "turn.blocked",
                reason="I couldn’t verify the result or confirm whether anything changed."
                if self.work_needs_verification
                else "I couldn’t verify the result.",
                unblock={"label": "Review the result", "action": "review"},
                copy=card_copy(
                    copy_ref(
                        "title.unverifiedChange"
                        if self.work_needs_verification
                        else "title.unverified"
                    ),
                    action=copy_ref("action.reviewResult"),
                ),
            )
            return
        if self.guarded or self.scheduling:
            self.show_answer(answer)
        self.answered_alone = own_words and bool(self.failed_steps) and not proof
        self.state("done")
        self.emit(
            "turn.done",
            outcome="waiting"
            if self.waiting_for_owl
            else "scheduled"
            if any(item["kind"] == "schedule" for item in proof)
            else "done",
            summary=answer,
            proof=proof or [{"kind": "replyDelivered", "ref": f"answer-{self.messages - 1}"}],
        )
