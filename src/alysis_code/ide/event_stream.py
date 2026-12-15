from __future__ import annotations

import json
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..agent.plan_state import PLAN_UPDATED_EVENT
from ..surface.events import (
    ApprovalReviewed,
    ConfigFormRequest,
    ErrorRaised,
    Event,
    InfoEmitted,
    MessageDelta,
    MessageEnd,
    ModeChanged,
    PersonaChanged,
    PromptForInput,
    ReasoningDelta,
    ReasoningEnded,
    ReasoningStarted,
    StatusUpdate,
    SubagentStateChanged,
    ToolCallCompleted,
    ToolCallProgress,
    ToolCallStarted,
    VerifyGateResult,
    WarningEmitted,
)
from ..surface.noop_surface import NoopSurface
from ..surface.types import (
    ApprovalDecision,
    ApprovalRequest,
    PatchEvent,
    StandingApproval,
    StatusEvent,
    SubagentEndEvent,
    SubagentStartEvent,
    ToolEndEvent,
    ToolOutputEvent,
    ToolStartEvent,
)
from .activity_events import (
    ACTIVITY_EVENT_TYPE,
    ActivityEvent,
    patch_activity,
    sanitize_activity_metadata,
    semantic_tool_name,
    tool_activity,
)
from .protocol import PROTOCOL_VERSION, redact_secrets

ApprovalEmitter = Callable[[Any], None]
ApprovalHandler = Callable[[ApprovalRequest, ApprovalEmitter], ApprovalDecision]
StandingApprovalHandler = Callable[[ApprovalRequest], StandingApproval | None]

#: A tool from an MCP server, as the engine names it: mcp__<server>__<tool>.
_MCP_TOOL_NAME = re.compile(r"mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_.-]+")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _arguments_from_preview(arguments_preview: str) -> dict[str, Any]:
    """Recover structured tool arguments from the canonical JSON preview, best effort.

    The canonical emit path only carries the serialized preview. It is the same JSON the
    core produced from the tool arguments, so it round-trips unless it was truncated, in
    which case the activity simply has no target to show.
    """
    try:
        parsed = json.loads(arguments_preview)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _bounded_lifecycle_text(value: object, *, maximum: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= maximum else f"{text[: maximum - 3].rstrip()}..."


@dataclass(frozen=True, slots=True)
class EventContext:
    session_id: str
    run_id: str | None = None
    job_id: str | None = None


class EventSequencer:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sequence = 0

    def envelope(
        self,
        event: Event,
        *,
        context: EventContext,
        redact_payload: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        data = event.to_dict()
        event_type = str(data.pop("type"))
        return {
            "protocol_version": PROTOCOL_VERSION,
            "session_id": context.session_id,
            "run_id": context.run_id,
            "job_id": context.job_id,
            "sequence": sequence,
            "timestamp": _now_iso(),
            "type": event_type,
            "payload": redact_secrets(data) if redact_payload else data,
        }


REPLY_CHECK_EVENT_TYPE = "reply_check"


@dataclass(frozen=True, slots=True)
class ProtocolPayloadEvent:
    event_type: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.event_type, **self.payload}


class ProtocolEventSurface(NoopSurface):
    host_managed_approvals = True
    canonical_message_tool_events = True
    supports_activity_metadata = True

    def __init__(
        self,
        *,
        context: EventContext,
        emit: Callable[[dict[str, Any]], None],
        sequencer: EventSequencer | None = None,
        approval_handler: ApprovalHandler | None = None,
        standing_approval_handler: StandingApprovalHandler | None = None,
        semantic_activity_events: bool = False,
        stream_reset: bool = False,
        reasoning_trace_events: bool = False,
        emit_transient: Callable[[dict[str, Any]], None] | None = None,
        computer_use_evidence_version: int | None = None,
        emit_provider_request_phase: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._base_context = context
        self._emit_message = emit
        self._emit_transient = emit_transient
        self._emit_provider_request_phase = emit_provider_request_phase
        self.computer_use_evidence_version = (
            1
            if type(computer_use_evidence_version) is int and computer_use_evidence_version == 1
            else None
        )
        self._sequencer = sequencer or EventSequencer()
        self._approval_handler = approval_handler
        self._standing_approval_handler = standing_approval_handler
        self._semantic_activity_events = semantic_activity_events
        self._stream_reset = stream_reset
        self._thread_context = threading.local()
        self._trace_level = "compact"
        # Tool names by call id for calls whose start we announced as a semantic activity, so the
        # canonical completion (which carries no tool name) can close the same activity row.
        self._activity_tool_names: dict[str, tuple[str, ActivityEvent]] = {}
        self._activity_tool_names_lock = threading.Lock()
        # Provider reasoning reaches the wire only for hosts that asked for it at
        # session.create; other IDE clients keep today's behaviour and request no summaries.
        self._reasoning_trace_events = bool(reasoning_trace_events)
        self._reasoning_block_id: str | None = None
        self._reasoning_lock = threading.Lock()

    @property
    def context(self) -> EventContext:
        job_id = getattr(self._thread_context, "job_id", None)
        run_id = getattr(self._thread_context, "run_id", None)
        return EventContext(
            session_id=self._base_context.session_id,
            run_id=run_id if run_id is not None else self._base_context.run_id,
            job_id=job_id if job_id is not None else self._base_context.job_id,
        )

    def with_job(self, job_id: str | None) -> ProtocolEventSurface:
        self._thread_context.job_id = job_id
        return self

    def current_tool_call_id(self) -> str | None:
        value = getattr(self._thread_context, "tool_call_id", None)
        return str(value) if value else None

    @property
    def trace_level(self) -> str:
        return self._trace_level

    def set_trace_level(self, level: str) -> str:
        normalized = str(level or "").strip().lower()
        if normalized not in {"off", "compact", "full"}:
            normalized = "compact"
        self._trace_level = normalized
        return self._trace_level

    @property
    def reasoning_trace_events(self) -> bool:
        """Whether this session's host opted in to reasoning events at session.create."""

        return self._reasoning_trace_events

    @property
    def reasoning_trace_enabled(self) -> bool:
        """Whether the agent core should attach its reasoning sink right now.

        The trace level gates it as the terminal's ``/trace`` does: at ``off`` the core attaches
        no sink, so routes that need a request flag (Responses, Anthropic) are not asked for
        reasoning summaries at all.
        """

        return self._reasoning_trace_events and self._trace_level != "off"

    def on_reasoning_start(self, block_id: str) -> None:
        """Open one provider-call-scoped reasoning block."""

        if not self.reasoning_trace_enabled:
            return
        normalized = str(block_id or "").strip() or f"reasoning-{uuid.uuid4().hex[:12]}"
        with self._reasoning_lock:
            previous = self._reasoning_block_id
            if previous == normalized:
                return
            self._reasoning_block_id = normalized
        if previous is not None:
            self._emit_event(ReasoningEnded(block_id=previous))
        self._emit_event(ReasoningStarted(block_id=normalized))

    def on_reasoning_token(self, delta: str) -> None:
        """Stream provider reasoning display text; encrypted state never reaches this hook."""

        if not delta or not self.reasoning_trace_enabled:
            return
        with self._reasoning_lock:
            block_id = self._reasoning_block_id
            opened = block_id is None
            if block_id is None:
                block_id = f"reasoning-{uuid.uuid4().hex[:12]}"
                self._reasoning_block_id = block_id
        if opened:
            self._emit_event(ReasoningStarted(block_id=block_id))
        self._emit_event(ReasoningDelta(block_id=block_id, text=delta))

    def on_reasoning_end(self, block_id: str) -> None:
        """Close the open block; a stale or unknown id is ignored. Not gated by the level."""

        normalized = str(block_id or "").strip()
        with self._reasoning_lock:
            current = self._reasoning_block_id
            if current is None or (normalized and normalized != current):
                return
            self._reasoning_block_id = None
        self._emit_event(ReasoningEnded(block_id=current))

    def _emit_event(self, event: Event) -> None:
        self._emit_message(self._sequencer.envelope(event, context=self.context))

    def transient_envelope(
        self, event: Event, *, context: EventContext | None = None
    ) -> dict[str, Any]:
        """Build a sequenced event without sending it through the replay sink.

        Computer Use requests can contain typed text or target labels. They must travel to the
        trusted host but must never enter session.getEvents, trace artifacts, or normal event
        listeners. The owning bridge writes this envelope directly to its authenticated pipe.
        """

        return self._sequencer.envelope(
            event,
            context=context if context is not None else self.context,
            redact_payload=False,
        )

    def bind_main_provider_request_phases(self) -> Callable[[str], None] | None:
        sink = self._emit_provider_request_phase
        context = self.context
        if sink is None or not context.job_id:
            return None
        # The provider may execute a streaming callback in another thread.
        # Bind once on the owning thread, and serialize a request's transitions.
        request_id = uuid.uuid4().hex
        lock = threading.Lock()
        last_phase = ""

        def publish(phase: str) -> None:
            nonlocal last_phase
            with lock:
                if phase not in {
                    "": ("started",),
                    "started": ("output_started", "settled"),
                    "output_started": ("settled",),
                }.get(last_phase, ()):
                    return
                last_phase = phase
                sink(
                    self.transient_envelope(
                        ProtocolPayloadEvent(
                            "provider_request_phase",
                            {"version": 1, "request_id": request_id, "phase": phase},
                        ),
                        context=context,
                    )
                )

        return publish

    def bind_computer_use_evidence_emitter(self) -> Callable[[dict[str, object]], None]:
        # Capture on the owning thread. Provider transport runs in a joined worker;
        # looking up self.context there would lose the thread-local job/run binding.
        context = self.context
        if self.computer_use_evidence_version != 1 or self._emit_transient is None:
            return lambda payload: None

        def emit(payload: dict[str, object]) -> None:
            try:
                from ..computer_use_call_diagnostics import sanitize_computer_use_evidence

                safe = sanitize_computer_use_evidence(payload)
                if safe is not None and self._emit_transient is not None:
                    self._emit_transient(
                        self.transient_envelope(
                            ProtocolPayloadEvent("computer_use_evidence", safe),
                            context=context,
                        )
                    )
            except Exception:
                # Optional diagnostics must never change execution or log raw data.
                pass

        return emit

    def emit_computer_use_evidence(self, payload: Mapping[str, object]) -> None:
        try:
            self.bind_computer_use_evidence_emitter()(dict(payload))
        except Exception:
            pass

    def emit(self, event: Event) -> None:
        self._emit_event(event)

    def emit_message_delta(
        self,
        text: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self._emit_event(MessageDelta(text=text, worker_id=worker_id, role=role))

    def reset_streamed_assistant(self) -> None:
        """Discard the unfinished display text when the provider restarts this response."""
        if self._stream_reset:
            self._emit_event(MessageDelta(text="", reset=True))

    def emit_message_end(
        self,
        text: str = "",
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self._emit_event(MessageEnd(text=text, worker_id=worker_id, role=role))

    def emit_tool_call_started(
        self,
        call_id: str,
        name: str,
        arguments_preview: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        activity_metadata: Mapping[str, Any] | None = None,
    ) -> None:
        self._thread_context.tool_call_id = call_id
        self._emit_event(
            ToolCallStarted(
                call_id=call_id,
                name=semantic_tool_name(name),
                arguments_preview=arguments_preview,
                worker_id=worker_id,
                role=role,
                mcp_tool=name if _MCP_TOOL_NAME.fullmatch(str(name or "")) else None,
            )
        )
        # The agent core talks to this surface through the canonical emit_* path only
        # (`canonical_message_tool_events`), so the semantic activity has to be produced here —
        # not in on_tool_start, which the core never calls for this surface. Without this the IDE
        # advertised semantic activity while emitting it for patches and prompts alone, and every
        # verify_run/shell_run silently disappeared from the transcript.
        if self._semantic_activity_events:
            activity = tool_activity(
                call_id=call_id,
                name=name,
                arguments=(
                    arguments
                    if arguments is not None
                    else _arguments_from_preview(arguments_preview)
                ),
                status="running",
                metadata={**dict(activity_metadata or {}), "worker_id": worker_id},
            )
            with self._activity_tool_names_lock:
                self._activity_tool_names[call_id] = (name, activity)
            self.emit_activity(activity)

    def emit_computer_use_call_diagnostic(self, payload: dict[str, Any]) -> None:
        from ..computer_use_call_diagnostics import sanitize_call_diagnostic

        safe = sanitize_call_diagnostic(payload)
        # Bind to the current local call. The ID travels only for the app's in-memory
        # correlation; its stage ledger must never retain it.
        call_id = self.current_tool_call_id()
        if safe is not None and safe["callPhase"] == "turn_failure":
            call_id = getattr(self._thread_context, "last_computer_use_diagnostic_call", None)
        if safe is not None and call_id and payload.get("call_id") == call_id:
            self._thread_context.last_computer_use_diagnostic_call = call_id
            self._emit_event(
                ProtocolPayloadEvent("computer_use_call_diagnostic", {**safe, "call_id": call_id})
            )

    def observe_committed_edits(self, root: Path) -> AbstractContextManager[None]:
        from ..committed_edits import observe

        context = self.context

        def emit(receipt: dict[str, Any]) -> None:
            paths = [str(root), receipt["path"]]
            if not context.job_id or redact_secrets(paths) != paths:
                return
            event = ProtocolPayloadEvent(
                "file_edit_committed", {**receipt, "workspace": str(root), "id": uuid.uuid4().hex}
            )
            self._emit_message(self._sequencer.envelope(event, context=context))

        return observe(root, emit)

    def emit_activity(self, event: ActivityEvent) -> None:
        self._emit_event(ProtocolPayloadEvent(ACTIVITY_EVENT_TYPE, event.to_payload()))

    def emit_tool_call_progress(
        self,
        call_id: str,
        text: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self._emit_event(
            ToolCallProgress(call_id=call_id, text=text, worker_id=worker_id, role=role)
        )

    def emit_tool_call_completed(
        self,
        call_id: str,
        success: bool,
        result_preview: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
        status: str | None = None,
        duration_ms: int | None = None,
        activity_metadata: Mapping[str, Any] | None = None,
    ) -> None:
        try:
            self._emit_event(
                ToolCallCompleted(
                    call_id=call_id,
                    success=success,
                    result_preview=result_preview,
                    worker_id=worker_id,
                    role=role,
                )
            )
            if self._semantic_activity_events:
                with self._activity_tool_names_lock:
                    started = self._activity_tool_names.pop(call_id, None)
                if started is None:
                    # No activity row was opened for this call (start predates this surface, or the
                    # start was never announced); do not invent a terminal row without a kind.
                    return
                name, activity = started
                terminal = tool_activity(
                    call_id=call_id,
                    name=name,
                    status=status or ("done" if success else "failed"),
                    duration_ms=duration_ms,
                    metadata={**dict(activity_metadata or {}), "worker_id": worker_id},
                )
                # Keep the exact declared action and safe target from the start.
                # Completion has no arguments and must not turn a create into a
                # generic operation. Raw tool arguments are never retained here.
                # A command's exit code and outcome travel as typed metadata; hosts word them.
                self.emit_activity(
                    replace(
                        activity,
                        status=terminal.status,
                        duration_ms=terminal.duration_ms,
                        metadata=terminal.metadata,
                    )
                )
        finally:
            if self.current_tool_call_id() == call_id:
                self._thread_context.tool_call_id = None

    def emit_status_update(
        self,
        *,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        cached_tokens: int | None = None,
        cost_usd: float | None = None,
        mode: str | None = None,
        model: str | None = None,
        step: int | None = None,
        step_budget: int | None = None,
    ) -> None:
        self._emit_event(
            StatusUpdate(
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cached_tokens=cached_tokens,
                cost_usd=cost_usd,
                mode=mode,
                model=model,
                step=step,
                step_budget=step_budget,
            )
        )

    def emit_mode_changed(self, mode: str) -> None:
        self._emit_event(ModeChanged(mode=mode))

    def emit_persona_changed(self, persona: str, effective_mode: str, source: str = "user") -> None:
        self._emit_event(
            PersonaChanged(persona=persona, effective_mode=effective_mode, source=source)
        )

    def on_subagent_start(self, event: SubagentStartEvent) -> None:
        run_id = str(event.subagent_run_id or "").strip() or uuid.uuid4().hex
        self._thread_context.subagent_run_id = run_id
        self._emit_event(
            SubagentStateChanged(
                subagent_run_id=run_id,
                name=event.name,
                mode=event.mode,
                state="running",
                label=event.label,
                subagent_session_id=event.subagent_session_id,
                description=_bounded_lifecycle_text(event.description, maximum=240),
            )
        )

    def on_subagent_end(self, event: SubagentEndEvent) -> None:
        run_id = (
            str(event.subagent_run_id or "").strip()
            or str(getattr(self._thread_context, "subagent_run_id", "") or "").strip()
            or uuid.uuid4().hex
        )
        self._emit_event(
            SubagentStateChanged(
                subagent_run_id=run_id,
                name=event.name,
                mode=event.mode,
                state=event.status,
                label=event.label,
                subagent_session_id=event.subagent_session_id,
                elapsed_ms=event.elapsed_ms,
                steps_completed=event.steps_completed,
                error=(
                    _bounded_lifecycle_text(event.error, maximum=600)
                    if event.error is not None
                    else None
                ),
            )
        )
        self._thread_context.subagent_run_id = None

    def emit_verify_gate_result(
        self,
        command: str,
        success: bool,
        summary: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self._emit_event(
            VerifyGateResult(
                command=command,
                success=success,
                summary=summary,
                worker_id=worker_id,
                role=role,
            )
        )

    def emit_reply_check(self, state: str, outcome: str = "") -> None:
        """A turn's answer is being checked against what the turn did (``started``), or the
        check ended (``finished``) with what the turn does next: ``final``, ``revise``,
        ``status`` or ``unavailable``. A draft that isn't final is cleared with a stream reset."""
        payload: dict[str, Any] = {"state": state}
        if outcome:
            payload["outcome"] = outcome
        self._emit_event(ProtocolPayloadEvent(REPLY_CHECK_EVENT_TYPE, payload))

    def emit_owl_progress_note(self, kind: str, text: str) -> None:
        self._emit_event(ProtocolPayloadEvent("owl_progress_note", {"kind": kind, "text": text}))

    def emit_owl_model_retry(self) -> None:
        self._emit_event(ProtocolPayloadEvent("owl_model_retry", {}))

    def emit_owl_file_receipt(self, name: str, receipt: dict[str, Any]) -> None:
        self._emit_event(ProtocolPayloadEvent("owl_file_receipt", {"name": name, **receipt}))

    def emit_owl_tool_receipt(
        self,
        call_id: str,
        operation: str,
        cause: str | None,
        uncertain: bool,
        host_receipt: dict[str, Any] | None = None,
    ) -> None:
        self._emit_event(
            ProtocolPayloadEvent(
                "owl_tool_receipt",
                {
                    "call_id": call_id,
                    "operation": operation,
                    "cause": cause,
                    "uncertain": uncertain,
                    **({"host_receipt": host_receipt} if host_receipt is not None else {}),
                },
            )
        )

    def emit_plan_updated(self, payload: Mapping[str, Any]) -> None:
        """The session's plan changed, was restored or was cleared (``agent.plan_state``)."""
        self._emit_event(ProtocolPayloadEvent(PLAN_UPDATED_EVENT, dict(payload)))

    def emit_approval_reviewed(
        self,
        outcome: str,
        subject: str,
        reason: str = "",
        *,
        risk: str = "",
        approval_kind: str = "",
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self._emit_event(
            ApprovalReviewed(
                outcome=outcome,
                subject=subject,
                reason=reason,
                risk=risk,
                approval_kind=approval_kind,
                worker_id=worker_id,
                role=role,
            )
        )

    def emit_error(
        self,
        code: str,
        message: str,
        recoverable: bool,
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self._emit_event(
            ErrorRaised(
                code=code,
                message=message,
                recoverable=recoverable,
                worker_id=worker_id,
                role=role,
            )
        )

    def emit_warning(
        self,
        message: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self._emit_event(WarningEmitted(message=message, worker_id=worker_id, role=role))

    def emit_info(
        self,
        message: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self._emit_event(InfoEmitted(message=message, worker_id=worker_id, role=role))

    def emit_prompt_for_input(self, prompt_id: str, prompt_text: str, kind: str) -> None:
        self._emit_event(PromptForInput(prompt_id=prompt_id, prompt_text=prompt_text, kind=kind))

    def emit_config_form_request(self, form_id: str, schema: dict[str, Any]) -> None:
        self._emit_event(ConfigFormRequest(form_id=form_id, schema=schema))

    def on_status_update(self, status: StatusEvent) -> None:
        self.emit_status_update(mode=status.mode, model=status.model)

    def on_progress_update(self, message: str) -> None:
        self.emit_info(message)

    def on_assistant_token(self, delta: str) -> None:
        self.emit_message_delta(delta)

    def on_assistant_message_done(self, text: str) -> None:
        self.emit_message_end(text)

    def on_tool_start(self, event: ToolStartEvent) -> None:
        # Legacy delivery path (surfaces without canonical_message_tool_events). The semantic
        # activity is emitted by emit_tool_call_started itself, with the structured arguments.
        self.emit_tool_call_started(
            event.tool_call_id,
            event.name,
            json.dumps(event.args, ensure_ascii=True, sort_keys=True),
            worker_id=event.subagent_name,
            role=event.subagent_mode,
            arguments=event.args,
            activity_metadata={"step": event.step},
        )

    def on_tool_output(self, event: ToolOutputEvent) -> None:
        self.emit_tool_call_progress(
            event.tool_call_id,
            event.chunk,
            worker_id=event.subagent_name,
            role=event.subagent_mode,
        )

    def on_tool_end(self, event: ToolEndEvent) -> None:
        # Legacy delivery path; the terminal semantic activity is emitted by emit_tool_call_completed.
        # A tool whose start this surface never saw still gets its activity row: register the name
        # so the completion can close it.
        if self._semantic_activity_events:
            with self._activity_tool_names_lock:
                self._activity_tool_names.setdefault(
                    event.tool_call_id,
                    (event.name, tool_activity(call_id=event.tool_call_id, name=event.name)),
                )
        self.emit_tool_call_completed(
            event.tool_call_id,
            str(event.status).strip().lower() in {"completed", "done", "success"},
            json.dumps(
                {
                    "status": event.status,
                    "elapsed_ms": event.elapsed_ms,
                    "meta": sanitize_activity_metadata(event.meta),
                },
                ensure_ascii=True,
                sort_keys=True,
            ),
            worker_id=event.subagent_name,
            role=event.subagent_mode,
            status=event.status,
            duration_ms=event.elapsed_ms,
            activity_metadata=dict(event.meta),
        )

    def on_patch_generated(self, event: PatchEvent) -> None:
        self.emit_activity(patch_activity(event))

    def on_warning(self, warning: str) -> None:
        self.emit_warning(warning)

    def on_error(self, err: str) -> None:
        self.emit_error("runtime_error", err, True)

    def standing_approval(self, request: ApprovalRequest) -> StandingApproval | None:
        """The host's permission rules and session grants, without showing a prompt."""

        if self._standing_approval_handler is None:
            return None
        return self._standing_approval_handler(request)

    def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        if self._approval_handler is not None:
            return self._approval_handler(request, self._emit_event)
        approval_id = str(request.metadata.get("approval_id") or uuid.uuid4().hex)
        approval_kind = str(request.kind or "generic")
        prompt_text = request.preview or request.reason or f"Approval required: {approval_kind}"
        warning = "Host-managed approval handling is unavailable; request denied fail-closed."
        self._emit_event(
            ProtocolPayloadEvent(
                "prompt_for_input",
                {
                    "prompt_id": approval_id,
                    "prompt_text": prompt_text,
                    "kind": "approval",
                    "approval_id": approval_id,
                    "approval_kind": approval_kind,
                    "reason": request.reason,
                    "preview": request.preview,
                    "files": list(request.files),
                    "command": request.command,
                    "metadata": dict(request.metadata),
                    "scope": None,
                    "allow_for_session_supported": False,
                    "allow_for_session_scope": None,
                    "allow_for_session_warning": warning,
                },
            )
        )
        self._emit_event(
            ProtocolPayloadEvent(
                "prompt_for_input",
                {
                    "kind": "approval_result",
                    "approval_id": approval_id,
                    "status": "denied",
                    "allow": False,
                    "allow_for_session": False,
                    "allow_for_session_supported": False,
                    "metadata": {
                        "status": "denied",
                        "allow": False,
                        "allow_for_session": False,
                        "allow_for_session_supported": False,
                    },
                },
            )
        )
        return ApprovalDecision(allow=False)
