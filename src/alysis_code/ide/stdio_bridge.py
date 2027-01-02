from __future__ import annotations

import copy
import hashlib
import inspect
import io
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stdout, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib import import_module
from pathlib import Path
from typing import Any, TextIO, TypeVar, cast
from urllib.parse import urlparse, urlsplit, urlunsplit

from .. import __version__, feedback_delivery, hub_apps
from ..agent.action_approval import decide_action_approval
from ..agent.ended_programs import tell_ended_programs
from ..agent.plan_wiring import (
    HOST_RENDERS_PLAN,
    PLAN_HOST_OPT_IN,
    plan_after_compaction,
    plan_resume,
)
from ..agent.prompt_context import (
    MAX_IMAGE_BYTES,
    PRODUCT_OPENINGS,
    resolve_session_active_workdir_path,
    resolve_session_active_workdir_relpath,
    set_session_active_workdir,
)
from ..agent.steering import MAX_PENDING_STEER_MESSAGES, steer_inbox_for
from ..agent.stricter_permissions import choose_stricter_permissions, stop_looser_helpers
from ..agent.task_relation import new_task_instruction
from ..approval_scope import (
    SCOPE_EXACT_COMMAND_HASH,
    SCOPE_EXACT_FILE_SET,
    SCOPE_EXACT_VERIFY_COMMAND_SET,
    approval_request_is_destructive,
    command_folder,
    exact_command_scope,
    exact_file_set_scope,
    exact_verify_command_set_scope,
)
from ..bots.owl_setup import parse_owl_setup
from ..branding import env_get
from ..budget_policy import BUDGET_STOP_EXIT_CODE
from ..cancellation import CooperativeCancellationError, EventCancellationToken
from ..code_review import (
    ChatReviewerClient,
    CodeReviewEngine,
    CodeReviewResult,
    InvalidReviewRequest,
    ReviewRequest,
)
from ..command_text import command_text
from ..config import (
    ConfigError,
    _apply_legacy_temperature_override,
    clone_cfg,
    config_snapshot,
    load_config,
    save_config,
    save_config_changes,
)
from ..context.tool_schema_budgeter import DEFAULT_TOOL_SCHEMA_BUDGET_TOKENS
from ..execution_deadline import DeadlineExhausted
from ..feedback_report import FeedbackReportError
from ..git_safe import build_git_cmd, build_git_process_env
from ..host_actions import (
    HOST_ACTION_MAX_ARGUMENT_BYTES,
    HOST_ACTION_MAX_RESULT_BYTES,
    HOST_ACTION_PROTOCOL_VERSION,
    HOST_ACTION_SET,
    HOST_ACTIONS,
    REMOTE_CONNECTOR_WRITE_ACTIONS,
    HostActionError,
    OperationScopedHostActionHandler,
    json_size_bytes,
    normalize_host_action_arguments,
    normalize_host_action_result,
    normalize_host_error,
)
from ..llm.protocols import OPENAI_COMPAT_PROTOCOL
from ..llm.provider_limits import owl_provider_retry_scope
from ..mcp import github_repository_policy as github_policy
from ..mcp.connector_host import (
    CONNECTOR_MCP_ACTION,
    assert_connector_current,
    bind_active_connector_catalogs,
    bind_connector_catalogs,
    check_connector_call,
    connector_argument_limit,
    connector_session_payload,
    is_verified_connector,
    normalize_connector_catalogs,
)
from ..mcp.errors import McpError
from ..mcp.github_discovery import ACTIONS as GITHUB_DISCOVERY_ACTIONS
from ..mcp.github_discovery import GitHubDiscoveryState
from ..mcp.github_host import (
    GITHUB_MCP_ACTION,
    GITHUB_PLUGIN_ID,
    assert_host_mcp_current,
    bind_host_mcp_catalog,
    host_mcp_session_payload,
    normalize_host_mcp_catalog,
)
from ..mcp.github_policy_json import argument_scope as github_argument_scope
from ..mcp.google_host import (
    GOOGLE_MCP_ACTION,
    assert_google_current,
    bind_active_google_catalogs,
    bind_google_catalogs,
    google_session_payload,
    normalize_google_catalogs,
)
from ..mcp.manager import McpManager
from ..message_redaction import redact_message
from ..owls_failures import exception_facts
from ..patient_wait import PatientLimit, ProgressWatch, WorkDone, reporting_progress_to
from ..permission_policy import (
    PermissionEvaluation,
    PermissionPolicyError,
    PermissionPolicyStore,
    PermissionRequest,
    PolicyEffect,
    default_permission_policy_path,
)
from ..person_request import (
    OwnComputerGrant,
    PersonRequestError,
    every_turn_grant,
    own_computer_grant,
)
from ..personas import (
    BUILTIN_PERSONAS,
    DEFAULT_PERSONA,
    PERSONA_NAMES,
    all_personas,
    get_persona,
    is_persona_name,
    load_custom_personas,
    normalize_persona,
    persona_modes_enabled,
)
from ..profiles import (
    ProfileSpec,
    add_profile,
    set_active_profile,
    validate_base_url,
)
from ..provider_auth.base import ProviderAuthError
from ..request_estimation import estimate_request_token_breakdown, estimate_request_tokens
from ..run_outcome import task_outcome_fields
from ..runtime_kind import RuntimeKind
from ..sandbox_bookkeeping import signature_size_and_time
from ..sandbox_settings import apply_sandbox_mode_to_config, resolve_shell_sandbox_settings
from ..session_store import make_session_id, read_session_events, resolve_sessions_dir
from ..surface.console import make_console
from ..surface.events import InfoEmitted
from ..surface.types import ApprovalDecision, ApprovalRequest, StandingApproval
from ..tools.fs import _git_check_ignored, classify_sensitive_path
from ..tools.history import HistorySearchError, history_search
from ..tools.registry import built_in_subagent_tool_names
from ..workspace_binding import WorkspaceAction, WorkspaceBindingError
from ..workspace_binding_ui import resolve_startup_workspace_binding
from . import plugin_skill_admission as plugin_admission
from . import plugin_skill_projection as plugin_projection
from .activity_events import ActivityEvent
from .approval_binding import (
    ApprovalBinding,
    approval_file_paths,
    approval_policy_fingerprint,
    build_approval_binding,
    normalize_connector_approval_context,
    runtime_instance_fingerprint,
)
from .artifacts import ArtifactRoot, ArtifactStore
from .cdp_websocket_transport import WebSocketCdpTransportFactory
from .change_ledger import (
    ChangeLedger,
    ChangeLedgerError,
    Checkpoint,
    LeftOut,
    StaleWorkspaceError,
    TurnFiles,
    checkpoint_storage_exists,
)
from .context_blocks import ContextValidationError, sanitize_context_blocks
from .context_inspection import context_categories
from .event_stream import EventContext, EventSequencer, ProtocolEventSurface, ProtocolPayloadEvent
from .health import (
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    DEFAULT_QUESTION_TIMEOUT_SECONDS,
    SUPPORTED_MODES,
    UNATTENDED_APPROVAL_TIMEOUT_SECONDS,
    UNATTENDED_QUESTION_TIMEOUT_SECONDS,
    capabilities_payload,
    health_payload,
)
from .host_context import (
    MAX_HOST_CONTEXT_PARTS,
    HostContextError,
    drop_outdated_context,
    host_context_message,
    host_context_param,
    kept_context_digests,
    kept_turn_context,
)
from .managed_browser import (
    BrowserArtifact,
    BrowserError,
    BrowserSessionStatus,
    ManagedBrowserConfig,
    ManagedBrowserService,
)
from .management_protocol import (
    MANAGEMENT_METHODS,
    handle_management_method,
    prepare_mcp_oauth_login_request,
    retained_session_usage,
)
from .mcp_oauth_coordinator import (
    McpOAuthCoordinatorConfig,
    McpOAuthCoordinatorError,
    McpOAuthIdeCoordinator,
)
from .mcp_oauth_lifecycle import OAuthFlowStatus, OAuthLifecycleError
from .parent_watchdog import start_parent_watchdog
from .prompt_queue import (
    DEFAULT_LEASE_SECONDS,
    DurablePromptQueue,
    HistoricalVerification,
    PromptLease,
    PromptLeaseLost,
    PromptQueueError,
    PromptQueueItem,
    PromptQueueStorageError,
    PromptState,
)
from .protocol import (
    MAX_REQUEST_BYTES as MAX_REQUEST_BYTES,
)
from .protocol import (
    ProtocolError,
    ProtocolRequest,
    RequestId,
    disk_problem,
    dumps_message,
    error_message,
    parse_request_line,
    redact_secrets,
    response_message,
    unexpected_error,
)
from .protocol import (
    reject_inline_secrets as _reject_inline_secrets,
)
from .session_search import (
    SessionSearchError,
    SessionSearchLimits,
    past_session_context_block,
    search_workspace_sessions,
)
from .skill_invocation import skill_context_message, validate_skill_invocation
from .stdio_transport import JsonLineBridge, claim_protocol_streams
from .structured_state import (
    DurableStructuredState,
    QuestionIdempotencyConflict,
    QuestionNotFound,
    QuestionStateError,
    StructuredStateError,
    TaskRevisionConflict,
)

SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
SESSION_ID_MAX_LENGTH = 128
IDE_SESSION_DIR_ROOT_ENV = "ALYSIS_IDE_SESSION_DIR_ROOT"
EVENT_REPLAY_MAX = 1_000
EVENT_REPLAY_RESPONSE_MAX = 500
DEFAULT_CLOSED_SESSION_HISTORY_MAX = 100
DEFAULT_JOB_HISTORY_MAX = 1_000
DEFAULT_SHUTDOWN_TIMEOUT_SECONDS = 2.0
# Extra time the parent watchdog allows the normal shutdown to finish before os._exit.
PARENT_EXIT_GRACE_SECONDS = 5.0
TRACE_EVENT_RESPONSE_MAX = 500
TRACE_ARTIFACT_DEFAULT_MAX_BYTES = 32 * 1024
TRACE_ARTIFACT_MAX_BYTES = 256 * 1024
TERMINAL_OUTPUT_RESPONSE_MAX_LINES = 500
TERMINAL_OUTPUT_DEFAULT_MAX_LINES = 200
TERMINAL_OUTPUT_DEFAULT_MAX_BYTES = 32 * 1024
TERMINAL_OUTPUT_MAX_BYTES = 256 * 1024
DEFAULT_HOST_ACTION_TIMEOUT_SECONDS = 30.0
HOST_ACTION_RESOLUTION_RETENTION_SECONDS = 300.0
HOST_ACTION_RESOLUTION_MAX = 512
APPROVAL_RESOLUTION_RETENTION_SECONDS = 300.0
APPROVAL_RESOLUTION_MAX = 512
FINAL_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})
_LEASE_RENEWAL_RETRY_SECONDS = 5.0
_THREAD_START = threading.Thread.start  # Actual stdlib start, before any owned test port.
ACTIVE_JOB_STATUSES = frozenset({"queued", "running", "cancellation_requested"})
FILE_APPROVAL_KINDS = frozenset(
    {
        "fs_write",
        "fs_edit",
        "fs_move",
        "fs_copy",
        "fs_delete",
        "fs_mkdir",
        "git_apply_patch",
    }
)
SHELL_APPROVAL_KINDS = frozenset({"shell_run", "shell_background"})
MAX_IDE_IMAGE_BYTES = MAX_IMAGE_BYTES
# Reviewed feedback reports kept for feedback.send; the oldest is dropped first.
MAX_PREPARED_FEEDBACK = 16
CHAT_SEND_ALLOWED_FIELDS = frozenset(
    {
        "session_id",
        "task_relation",
        "message",
        "instruction",
        "images",
        "image_paths",
        "context_blocks",
        "host_context",
        "kept_host_context",
        "kept_host_moments",
        "host_context_after",
        "person_request",
        "own_computer",
        "host_servers",
        "owl_setup_request",
        "owl_call",
        "owl_full_access",
        "skill",
        "explicit_plugin_skill",
        "idempotency_key",
        "memory_scope",
        "project_folders",
        "unattended",
    }
)
RUN_START_SESSION_FIELDS = frozenset(
    {
        "workspace",
        "session_dir",
        "mode",
        "session_id",
        "temperature",
        "stream",
        "verify_cmd",
        "verify_commands",
        "subagents_enabled",
        "no_log",
        "yes",
        "max_steps",
        "model",
        "base_url",
        "active_workdir",
        "active_workdir_relpath",
        "workspace_trusted",
        "host_capabilities",
        "host_mcp",
        "github_repository_policy",
        "google_mcp",
        "connector_mcp",
        "hub_apps",
        "hub_apps_exclude",
        "hub_app_target",
    }
)
RUN_START_TURN_FIELDS = CHAT_SEND_ALLOWED_FIELDS - {"session_id", "task_relation"}
RUN_START_ALLOWED_FIELDS = RUN_START_SESSION_FIELDS | RUN_START_TURN_FIELDS
SUPPORTED_IDE_IMAGE_MIME_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/tiff",
    }
)
TRACE_LEVELS = frozenset({"off", "compact", "full"})


class BridgeCancellationError(CooperativeCancellationError):
    pass


class BridgeSessionCleanupError(RuntimeError):
    """A retryable owned-resource cleanup failure with a secret-safe message."""


class BridgeCancellationToken(EventCancellationToken):
    error_class = BridgeCancellationError

    def __init__(self, job: BridgeJob) -> None:
        super().__init__(job.cancellation_event)
        self._job = job

    def note_progress(self) -> None:
        self._job.progressed_at = time.monotonic()


@dataclass(frozen=True, slots=True)
class ApprovalScopeRecord:
    kind: str
    scope: dict[str, Any]
    key: str
    grant_id: str = field(default_factory=lambda: f"sg_{uuid.uuid4().hex}")


@dataclass(frozen=True, slots=True)
class ResolvedApprovalRecord:
    response: dict[str, Any]
    resolved_at: float
    duplicate_error: bool = False


@dataclass
class PendingApprovalRecord:
    approval_id: str
    session_id: str
    kind: str
    reason: str
    preview: str
    files: list[str]
    command: str | None
    metadata: dict[str, Any]
    scope: dict[str, Any] | None
    scope_key: str | None
    allow_for_session_supported: bool
    allow_for_session_warning: str | None
    expires_at: str | None
    deadline: float
    done: threading.Event = field(default_factory=threading.Event)
    decision: ApprovalDecision | None = None
    response: dict[str, Any] | None = None
    result_status: str | None = None
    resolved: bool = False
    binding: ApprovalBinding | None = None


@dataclass(frozen=True, slots=True)
class ResolvedHostActionRecord:
    status: str
    resolved_at: float


@dataclass
class PendingHostActionRecord:
    host_action_id: str
    session_id: str
    job_id: str
    action: str
    arguments: dict[str, Any]
    workspace_fence: str
    capability_fingerprint: str
    expires_at: str
    deadline: float
    write_effect: bool = False
    phase: str = "execute"
    dispatched: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    error: HostActionError | None = None
    status: str = "pending"
    resolved: bool = False


@dataclass
class BridgeJob:
    job_id: str
    session_id: str
    created_at: str
    kind: str = "session_turn"
    status: str = "queued"
    started_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None
    exit_code: int | None = None
    error: str | None = None
    error_code: str | None = None
    thread: threading.Thread | None = None
    worker_reserved: bool = field(default=False, repr=False)
    worker_never_started: bool = field(default=False, repr=False)
    plan_id: str | None = None
    result: dict[str, Any] | None = None
    cancellable: bool = True
    cancellation_reason: str | None = None
    cancellation_requested_at: str | None = None
    event_count: int = 0
    dropped_event_count: int = 0
    prompt_id: str | None = None
    prompt_sequence: int | None = None
    prompt_lease_token: str | None = field(default=None, repr=False)
    prompt_lease_expires_at: float | None = field(default=None, repr=False)
    prompt_reconciliation_started: bool = field(default=False, repr=False)
    observed_inherited_execution: bool = field(default=False, repr=False)
    historical_verification: HistoricalVerification | None = field(default=None, repr=False)
    # Started without a person at the screen, such as a scheduled task: its approvals expire.
    unattended: bool = False
    cancellation_event: threading.Event = field(default_factory=threading.Event)
    # When the model last streamed anything, including reasoning and tool arguments.
    progressed_at: float | None = field(default=None, repr=False)


@dataclass
class BridgeSession:
    session_id: str
    root: Path
    mode: str
    surface: ProtocolEventSurface
    agent_session: Any
    artifact_store: ArtifactStore
    change_ledger: ChangeLedger | None = None
    checkpoint_guard: _CheckpointToolDispatchGuard | None = None
    checkpoint_setup: tuple[threading.Event, dict[str, Any]] | None = field(
        default=None, repr=False
    )
    # Why the last restore-point setup failed (for example Git is missing); None when it did not.
    checkpoint_failure: str | None = None
    # The files the running turn changed, told apart from what the person changes meanwhile.
    turn_files: TurnFiles | None = field(default=None, repr=False)
    structured_state: DurableStructuredState | None = None
    managed_browser: ManagedBrowserService | None = None
    # Conversations resumed into this one, by session id: their logs hold the person's earlier
    # words too, so words the person's host hides later leave them as well.
    resumed_logs: dict[str, Path] = field(default_factory=dict, repr=False)
    managed_browser_enabled: bool = True
    requested_workspace: Path | None = None
    active_job: BridgeJob | None = None
    last_job: BridgeJob | None = None
    forked_from_session_id: str | None = None
    # How the session's current persona was chosen ("config" until the IDE
    # sets one via session.persona.set, then "user"), mirroring the source
    # vocabulary of the persona_changed event.
    persona_source: str = "config"
    closed: bool = False
    close_when_idle: bool = False
    close_worker: threading.Thread | None = field(default=None, repr=False)
    close_attempted: bool = field(default=False, repr=False)
    close_error: BaseException | None = field(default=None, repr=False)
    # Private LR33 admission fences; never serialized or persisted.
    cancellation_transitions: int = field(default=0, repr=False)
    cancellation_uncertain: bool = field(default=False, repr=False)
    mutation_in_progress: bool = field(default=False, repr=False)
    mutation_effects_started: bool = field(default=False, repr=False)
    mutation_error: BaseException | None = field(default=None, repr=False)
    queue_mutation_lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    pending_images: list[str] = field(default_factory=list)
    # Steering messages earlier turns ended without reading (chat.steer.take hands them out).
    unread_steers: list[str] = field(default_factory=list)
    pending_approvals: dict[str, PendingApprovalRecord] = field(default_factory=dict)
    approved_approval_scopes: list[ApprovalScopeRecord] = field(default_factory=list)
    resolved_approvals: dict[str, ResolvedApprovalRecord] = field(default_factory=dict)
    approval_lock: threading.RLock = field(default_factory=threading.RLock)
    workspace_trusted: bool = False
    host_actions: frozenset[str] = field(default_factory=frozenset)
    host_approval_protocol: int = 0
    host_mcp: dict[str, Any] | None = None
    github_repository_policy: github_policy.RepositoryPolicy | None = None
    github_discovery: GitHubDiscoveryState = field(default_factory=GitHubDiscoveryState)
    google_mcp: list[dict[str, Any]] = field(default_factory=list)
    connector_mcp: list[dict[str, Any]] = field(default_factory=list)
    workspace_fence: str = ""
    host_capability_fingerprint: str = ""
    pending_host_actions: dict[str, PendingHostActionRecord] = field(default_factory=dict)
    resolved_host_actions: dict[str, ResolvedHostActionRecord] = field(default_factory=dict)
    host_action_lock: threading.RLock = field(default_factory=threading.RLock)
    close_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


# Built-in tools that cannot change the workspace: the registry's audited read-only set (the
# tools a read-only subagent may use), plus the original read names. Shell, MCP, delegation and
# unknown tools can change files indirectly and still wait for a restore baseline.
_CHECKPOINT_FREE_READ_TOOLS = frozenset(built_in_subagent_tool_names(exposure="readonly")) | (
    frozenset(
        {"fs_read", "fs_read_lines", "fs_list", "git_status", "git_diff", "session_artifact_read"}
    )
)


# These look at the whole project themselves right before they start.
_COMMAND_TOOLS = frozenset({"shell_run", "verify_run"})
_FILE_TOOLS = frozenset({"fs_write", "fs_edit", "fs_copy", "fs_move", "fs_delete"})


def _named_files(
    tool_name: str, arguments: dict[str, Any], resolve_rel_path: Callable[..., str] | None
) -> list[str] | None:
    """The files a step is about, or None when it doesn't name them."""
    if tool_name not in _FILE_TOOLS or resolve_rel_path is None:
        return None
    named: list[str] = []
    for field_name in ("path", "source_path", "destination_path"):
        raw_paths = [arguments.get(field_name)]
        if field_name == "path" and isinstance(arguments.get("paths"), list):
            raw_paths += arguments["paths"]
        for raw_path in filter(None, raw_paths):
            # A path that can't be used is refused by the step itself.
            with suppress(Exception):
                named.append(
                    resolve_rel_path(
                        raw_path=raw_path,
                        raw_base=arguments.get(f"{field_name}_base"),
                        field_name=field_name,
                        base_field_name=f"{field_name}_base",
                    )
                )
    return named or None


class _CheckpointToolDispatchGuard:
    """Prepare rollback storage before tools that can change the workspace."""

    def __init__(self, session_ref: dict[str, BridgeSession]) -> None:
        self._session_ref = session_ref
        self._prepared_job_id: str | None = None
        self._ready = False
        # The job whose restore-point setup failed: it goes on without restore points.
        self._unprotected_job_id: str | None = None
        self._children_running = False
        self._lock = threading.Lock()

    def _save_outside_changes(
        self,
        session: BridgeSession,
        *,
        paths: list[str] | None = None,
        project: dict[str, tuple[int, int]] | None = None,
    ) -> None:
        """Save what the person changed, so that an undo of Alysis's changes keeps it."""
        turn = getattr(session, "turn_files", None)
        # What a background child changes can't be told from what the person changes.
        if turn is None or self._children_running:
            return
        ledger = session.change_ledger
        if ledger is None:
            return
        try:
            ledger.save_outside_changes(session.session_id, turn, paths=paths, project=project)
        except Exception as exc:  # noqa: BLE001 - the step may go on without restore points
            session.change_ledger = None
            _warn_without_restore_points(session, exc)

    def before_command(self, root: Path, snapshot: dict[str, str]) -> None:
        """Take the look at the project that every command starts with, instead of another one."""
        session = self._session_ref.get("session")
        job = getattr(session, "active_job", None)
        with self._lock:
            if (
                session is None
                or job is None
                or not self._ready
                or self._prepared_job_id != job.job_id
                or root.resolve() != session.root.resolve()
            ):
                return
            self._save_outside_changes(
                session,
                project={
                    path: signature_size_and_time(signature) for path, signature in snapshot.items()
                },
            )

    def check_tool_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        resolve_rel_path: Callable[..., str] | None = None,
    ) -> None:
        session = self._session_ref.get("session")
        if session is None or not _checkpointing_supported(session):
            return
        job = session.active_job
        if job is None:
            return
        _check_job_cancelled(job)
        # Only audited built-ins bypass setup. Unknown tools, shell, MCP and
        # delegation can edit indirectly and must still share a baseline.
        if tool_name in _CHECKPOINT_FREE_READ_TOOLS:
            return
        with self._lock:
            _check_job_cancelled(job)
            if self._unprotected_job_id == job.job_id:
                return
            # Not ready is checked again on the next call: the baseline worker keeps running
            # and may have finished since.
            if self._prepared_job_id != job.job_id or not self._ready:
                self._ready = _prepare_change_ledger_with_deadline(session)
                self._prepared_job_id = job.job_id
                self._children_running = False
            if self._ready and tool_name not in _COMMAND_TOOLS:
                paths = _named_files(tool_name, arguments, resolve_rel_path)
                self._save_outside_changes(session, paths=paths)
            if tool_name == "subagent_spawn":
                self._children_running = True
            _check_job_cancelled(job)
            if not self._ready and getattr(session, "checkpoint_failure", None):
                # Restore points could not be set up (Git missing or storage failing), so waiting
                # would never help. The person was told this turn's changes can't be undone; the
                # change goes ahead, and the next turn tries the setup again.
                self._unprotected_job_id = job.job_id
                return
            if not self._ready:
                from ..agent.errors import AgentRuntimeError

                message = (
                    "The action did not run because the project's restore snapshot is still "
                    "being prepared. Try the same action again: it waits for the snapshot. "
                    "Do not work around this guard. Read-only inspection remains available."
                )
                raise AgentRuntimeError(
                    message,
                    result_payload={
                        "error": message,
                        "error_code": "checkpoint_unavailable",
                        "dispatch_state": "not_dispatched",
                        "retryable": True,
                        "recovery_class": "retry_same_action",
                    },
                )


class _TurnTouchedPathSet(set[str]):
    """Preserve cumulative session paths while recording repeated per-turn touches."""

    def __init__(
        self,
        values: Iterable[str] = (),
        *,
        on_touched: Callable[[set[str]], None] | None = None,
    ) -> None:
        super().__init__(str(value) for value in values)
        self.recorded: set[str] = set()
        self._on_touched = on_touched

    def add(self, element: str) -> None:
        self.update((element,))

    def update(self, *others: Iterable[str]) -> None:
        touched = {str(value) for values in others for value in values}
        self.recorded |= touched
        super().update(touched)
        if touched and self._on_touched is not None:
            self._on_touched(touched)

    def __ior__(self, other: Iterable[str]) -> _TurnTouchedPathSet:
        self.update(other)
        return self


_Answer = TypeVar("_Answer")


def create_session(**kwargs: Any) -> Any:
    # Protocol negotiation and management do not execute an agent. Load the
    # canonical factory only when the validated session creation path calls it.
    from ..agent.session import create_session as create

    return create(**kwargs)


def _while_loading_the_agent(ask: Callable[[], _Answer]) -> _Answer:
    """What ``ask`` returns or raises. It waits for a server, and the first session of a process
    needs the agent's many modules next: they load meanwhile instead of after it."""
    if "alysis_code.agent.session" in sys.modules:
        return ask()
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="alysis-before-session") as pool:
        answer = pool.submit(ask)
        # A module that can't load is named where the session is created, as before.
        with suppress(Exception):
            import_module("..agent.session", __package__)
        return answer.result()


class _DeferredManagedBrowserService:
    """An optional browser cannot prevent unrelated chat/file work from starting.

    Capture the configuration at session creation, but keep all browser data-root
    validation and private-directory creation on the existing first-use boundary.
    Closing an unused or retired session must never initialize a browser service.
    """

    def __init__(self, factory: Callable[[], ManagedBrowserService]) -> None:
        self._factory = factory
        self._service: ManagedBrowserService | None = None
        self._lock = threading.RLock()
        self._closed = False

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        def invoke(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                if self._closed:
                    raise BrowserError("The chat's browser service has closed.")
                if self._service is None:
                    self._service = self._factory()
                return getattr(self._service, name)(*args, **kwargs)

        return invoke

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            service, self._service = self._service, None
        if service is not None:
            service.close_all()


def _default_managed_browser_service(*, workspace_root: Path) -> ManagedBrowserService:
    config = ManagedBrowserConfig(workspace_roots=(workspace_root,))
    return cast(
        ManagedBrowserService,
        _DeferredManagedBrowserService(
            lambda: ManagedBrowserService(
                config=config,
                transport_factory=WebSocketCdpTransportFactory(),
            )
        ),
    )


class StdioBridge(JsonLineBridge):
    def __init__(
        self,
        *,
        role: str = "runtime",
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        create_session_fn: Callable[..., Any] = create_session,
        manage_plan_limits: bool = True,
        code_review_runner: Callable[[Path, Any, ReviewRequest], dict[str, Any]] | None = None,
        approval_timeout_seconds: float = DEFAULT_APPROVAL_TIMEOUT_SECONDS,
        host_action_timeout_seconds: float = DEFAULT_HOST_ACTION_TIMEOUT_SECONDS,
        event_replay_max: int = EVENT_REPLAY_MAX,
        closed_session_history_max: int = DEFAULT_CLOSED_SESSION_HISTORY_MAX,
        job_history_max: int = DEFAULT_JOB_HISTORY_MAX,
        shutdown_timeout_seconds: float = DEFAULT_SHUTDOWN_TIMEOUT_SECONDS,
        prompt_queue: DurablePromptQueue | None = None,
        prompt_queue_owner_id: str | None = None,
        permission_policy_store: PermissionPolicyStore | None = None,
        structured_state_factory: Callable[..., DurableStructuredState] = DurableStructuredState,
        managed_browser_factory: Callable[..., ManagedBrowserService] = (
            _default_managed_browser_service
        ),
        mcp_oauth_coordinator: McpOAuthIdeCoordinator | None = None,
        mcp_oauth_coordinator_factory: Callable[[], McpOAuthIdeCoordinator] | None = None,
    ) -> None:
        if role not in {"runtime", "plugin_projection"}:
            raise ValueError("Unsupported bridge role")
        self._role = role
        self._p2_readiness: dict[str, plugin_admission.Readiness] = {}
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        if role == "plugin_projection":
            # This read-only child never opens durable queues, OAuth or model state.
            self._sessions = {}
            self._runtime_fingerprint = runtime_instance_fingerprint(
                uuid.uuid4().hex, version=__version__
            )
            self._state_lock = threading.RLock()
            self._write_lock = threading.Lock()
            self._closed = False
            return
        from ..plan_limits import DesktopPlanLimits

        self._plan_limits = DesktopPlanLimits() if manage_plan_limits else None
        self._create_session = create_session_fn
        self._code_review_runner = code_review_runner
        self._sessions: dict[str, BridgeSession] = {}
        # The logs of the helpers each chat started, by the chat's and the helper's session ids.
        self._helper_logs: dict[str, dict[str, Path]] = {}
        self._jobs: dict[str, BridgeJob] = {}
        self._event_buffers: dict[str, deque[dict[str, Any]]] = {}
        self._event_dropped_counts: dict[str, int] = {}
        self._published_event_sequences: dict[str, int] = {}
        # session.trace.clear moves this per-session floor instead of touching
        # _event_buffers, so session.getEvents reconnect replay stays intact.
        self._trace_view_floors: dict[str, int] = {}
        self._event_replay_max = max(1, int(event_replay_max))
        self._closed_session_history_max = max(0, int(closed_session_history_max))
        self._job_history_max = max(1, int(job_history_max))
        self._shutdown_timeout_seconds = max(0.0, float(shutdown_timeout_seconds))
        self._approval_timeout_seconds = max(0.01, float(approval_timeout_seconds))
        self._host_action_timeout_seconds = max(0.01, float(host_action_timeout_seconds))
        self._prompt_queue = prompt_queue or DurablePromptQueue()
        self._prompt_queue_owner_id = (
            str(prompt_queue_owner_id or "").strip() or f"bridge-{uuid.uuid4().hex}"
        )
        # Lets the next engine see at once that this one is gone (stopped by its
        # host, or crashed), so a prompt it was running need not wait out its lease.
        hold_owner = getattr(self._prompt_queue, "hold_owner", None)
        if callable(hold_owner):
            with suppress(Exception):
                hold_owner(self._prompt_queue_owner_id)
        self._permission_policy_store = permission_policy_store or PermissionPolicyStore(
            default_permission_policy_path()
        )
        self._structured_state_factory = structured_state_factory
        self._managed_browser_factory = managed_browser_factory
        self._mcp_oauth_coordinator = mcp_oauth_coordinator
        self._mcp_oauth_coordinator_factory = mcp_oauth_coordinator_factory or (
            lambda: McpOAuthIdeCoordinator(
                config=McpOAuthCoordinatorConfig(
                    shutdown_wait_seconds=self._shutdown_timeout_seconds
                )
            )
        )
        self._runtime_fingerprint = runtime_instance_fingerprint(
            uuid.uuid4().hex,
            version=__version__,
        )
        # feedback.prepare keeps the exact reviewed bytes here until feedback.send.
        self._prepared_feedback: OrderedDict[str, feedback_delivery.PreparedFeedback] = (
            OrderedDict()
        )
        self._state_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._closed = False

    @property
    def role(self) -> str:
        return self._role

    def _runtime_health_payload(self) -> dict[str, Any]:
        payload = health_payload()
        if self.role == "plugin_projection":
            payload["capabilities"] = self._runtime_capabilities_payload()
        payload["runtime_instance_fingerprint"] = self._runtime_fingerprint
        return payload

    def _runtime_capabilities_payload(self) -> dict[str, Any]:
        payload = capabilities_payload()
        if self.role == "plugin_projection":
            payload["methods"] = list(plugin_projection.METHODS)
            payload["events"] = []
            payload["features"] = {"plugin_skill_projection_v1": dict(plugin_projection.CAPABILITY)}
        payload["runtime_instance_fingerprint"] = self._runtime_fingerprint
        return payload

    def close(self) -> None:
        if self.role == "plugin_projection":
            self._closed = True
            return
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._p2_retire()
            sessions = list(self._sessions.values())
            active: list[tuple[BridgeSession, BridgeJob]] = []
            workers: dict[int, threading.Thread] = {}
            for session in sessions:
                _reconcile_session_job_state(session)
                # A terminal event can precede the worker's final cleanup.
                # Retain both slots even after reconciliation moves the job.
                for retained_job in (session.active_job, session.last_job):
                    if retained_job is not None and retained_job.thread is not None:
                        workers[id(retained_job.thread)] = retained_job.thread
                job = session.active_job
                if _job_is_active(job) and job is not None:
                    _request_job_cancellation(job, "bridge_shutdown_interrupted")
                    active.append((session, job))

        # Approval cancellation takes the per-session approval lock.  Keep it
        # outside _state_lock so an approval emitter can never deadlock shutdown.
        for session, job in active:
            self._cancel_pending_approvals(session, "bridge_shutdown_interrupted")
            self._cancel_pending_host_actions(session, "bridge_shutdown_interrupted")
            session.surface.emit_warning(f"shutdown_active_job_interrupted {job.job_id}")

        for session in sessions:
            ask_to_stop = getattr(session.agent_session, "ask_processes_to_stop", None)
            if callable(ask_to_stop):
                with suppress(Exception):
                    ask_to_stop()

        deadline = time.monotonic() + self._shutdown_timeout_seconds
        current = threading.current_thread()
        for thread in workers.values():
            if thread is current or not thread.is_alive():
                continue
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

        with self._state_lock:
            for session, job in active:
                if _job_is_active(job):
                    _mark_job_completed(
                        job,
                        status="failed",
                        exit_code=1,
                        error="bridge_shutdown_interrupted",
                    )
                _reconcile_session_job_state(session)
            self._prune_terminal_jobs_locked()

        cleanup_errors: list[BridgeSessionCleanupError] = []
        for session in sessions:
            for attempt in range(2):
                try:
                    self._close_session(session)
                    break
                except BridgeSessionCleanupError as exc:
                    if attempt == 0 and time.monotonic() < deadline:
                        continue
                    cleanup_errors.append(exc)
                    break
        coordinator = self._mcp_oauth_coordinator
        if coordinator is not None:
            coordinator.close()
        release_owner = getattr(self._prompt_queue, "release_owner", None)
        if callable(release_owner):
            with suppress(Exception):
                release_owner(self._prompt_queue_owner_id)
        if cleanup_errors:
            raise BridgeSessionCleanupError(
                "One or more IDE sessions did not close cleanly after a bounded retry."
            ) from cleanup_errors[0]

    def process_line(self, line: str) -> None:
        request_id: RequestId = None
        request: ProtocolRequest | None = None
        try:
            request = parse_request_line(line)
            request_id = request.id
            if (
                request.method in {"chat.send", "run.start"}
                and "explicit_plugin_skill" in request.params
            ):
                plugin_admission.scoped_duplicates(line, "explicit_plugin_skill")
            if request.method == "host.action.respond":
                session = self._sessions.get(request.params.get("session_id"))
                pending = (
                    session.pending_host_actions.get(request.params.get("host_action_id"))
                    if session
                    else None
                )
                if pending is not None and pending.action == plugin_admission.ACTION:
                    plugin_admission.scoped_duplicates(line, "result")
            if (
                request.method in {"plugin.skills.list", "plugin.skills.read"}
                and self.role == "plugin_projection"
            ):
                plugin_projection.strict_frame(line)
            result, action = self._dispatch(request)
            self._write(response_message(request.id, result))
            self._p2_reply_written(request, result)
            if action is not None:
                action()
        except plugin_projection.PluginSkillUnavailable as exc:
            self._p2_reject_owned_response(request)
            self._p2_reply_failed(request)
            self._write(
                error_message(request_id, exc.code, exc.message, details={"reason": exc.reason})
            )
        except ProtocolError as e:
            self._p2_reject_owned_response(request)
            self._p2_reply_failed(request)
            answered = e.request_id if e.request_id is not None else request_id
            self._write(error_message(answered, *(disk_problem(e) or (e.code, e.message))))
        except ConfigError as e:
            # What is wrong with the saved settings, in the words `config.get` uses for it.
            self._p2_reject_owned_response(request)
            self._p2_reply_failed(request)
            self._write(error_message(request_id, "config_error", _redact_bridge_error(e)))
        except Exception as exc:  # noqa: BLE001 - unexpected exceptions may contain secrets
            self._p2_reject_owned_response(request)
            self._p2_reply_failed(request)
            # Only explicitly constructed ProtocolError messages are safe to
            # return to an IDE client. Provider, filesystem, SQLite, and test
            # double exceptions can embed credentials or caller-controlled
            # values in ``str(exc)``, so the catch-all boundary must not echo
            # their details onto the JSONL protocol.
            # A disk that takes no writes is named by its error number alone.
            self._write(error_message(request_id, *unexpected_error(exc)))

    def _write(self, payload: dict[str, Any]) -> None:
        with self._write_lock:
            self.stdout.write(dumps_message(payload))
            self.stdout.flush()

    def _dispatch(
        self, request: ProtocolRequest
    ) -> tuple[dict[str, Any], Callable[[], None] | None]:
        method = request.method
        if self.role == "plugin_projection" and method not in plugin_projection.METHODS:
            raise ProtocolError(
                "method_not_found", f"Unsupported method: {method}", request_id=request.id
            )
        if method in {"plugin.skills.list", "plugin.skills.read"}:
            if self.role != "plugin_projection":
                raise ProtocolError(
                    "method_not_found", f"Unsupported method: {method}", request_id=request.id
                )
            _reject_inline_secrets(request.params, request_id=request.id)
            return plugin_projection.project(method, request.params, request.id), None
        _reject_inline_secrets(request.params, request_id=request.id)
        if method == "initialize":
            return self._runtime_health_payload(), None
        if method == "health":
            return self._runtime_health_payload(), None
        if method == "getCapabilities":
            return self._runtime_capabilities_payload(), None
        if method == "session.prepare":
            from .session_preparation import prepare_for_sessions

            prepare_for_sessions()
            return {"prepared": True}, None
        if method == "bridge.shutdown":
            return {"status": "shutting_down"}, self.close
        if method == "session.artifactChecks":
            session = self._require_session(
                _required_str(request.params, "session_id", request_id=request.id),
                request_id=request.id,
            )
            tool = (getattr(session.agent_session, "tools", {}) or {}).get("artifact_check")
            reports = (getattr(tool, "metadata", {}) or {}).get("artifact_reports", [])
            return {"session_id": session.session_id, "reports": copy.deepcopy(reports)}, None
        if method == "session.outputArtifacts":
            from ..agent.task_artifact_binding import declared_changed_output_paths

            if set(request.params) != {"session_id", "job_id"}:
                raise ProtocolError(
                    "invalid_params",
                    "Output queries require the exact session and job.",
                    request_id=request.id,
                )
            session = self._require_session(
                _required_str(request.params, "session_id", request_id=request.id),
                request_id=request.id,
            )
            job_id = _required_str(request.params, "job_id", request_id=request.id)
            with self._state_lock:
                job = (
                    session.active_job
                    if getattr(session.active_job, "job_id", None) == job_id
                    else session.last_job
                )
                outcome = getattr(session.agent_session, "last_turn_outcome", None)
                state = getattr(session.agent_session, "_turn_execution_state", None)
                contract = getattr(state, "acceptance_contract", None)
                task_id = getattr(contract, "task_id", "")
                recorded = (getattr(job, "result", None) or {}).get("task_outcome", {})
                if (
                    job is None
                    or (session.active_job is not None and session.active_job is not job)
                    or job.job_id != job_id
                    or job.session_id != session.session_id
                    or job.status != "completed"
                    or job.exit_code != 0
                    or not task_id
                    or not isinstance(outcome, dict)
                    or outcome.get("terminal") is not True
                    or outcome.get("task_id") != task_id
                    or not isinstance(recorded, dict)
                    or recorded.get("task_id") != task_id
                ):
                    raise ProtocolError(
                        "output_artifacts_unavailable",
                        "The exact completed file turn is unavailable.",
                        request_id=request.id,
                    )
                requested_workspace = (session.requested_workspace or session.root).resolve()
                try:
                    output_prefix = requested_workspace.relative_to(
                        session.root.resolve()
                    ).as_posix()
                except ValueError as exc:
                    raise ProtocolError(
                        "output_artifacts_unavailable",
                        "The output workspace is outside its session.",
                        request_id=request.id,
                    ) from exc
                paths = declared_changed_output_paths(
                    state, relative_to=output_prefix, root=session.root
                )
            return {
                "session_id": session.session_id,
                "job_id": job_id,
                "task_id": task_id,
                "paths": paths,
            }, None
        if method == "session.create":
            result = self._session_create(request)
            created_session = self._require_session(
                str(result["session_id"]), request_id=request.id
            )
            if _saved_conversation_not_loaded(created_session):
                # session.resume loads it and then starts what still waits. Starting it here
                # would answer without the conversation, and the resume would add it again.
                return result, None
            return result, lambda: self._drain_prompt_queue(created_session)
        if method == "chat.send":
            return self._chat_send(request)
        if method == "chat.queue.list":
            return self._chat_queue_list(request), None
        if method == "chat.queue.get":
            return self._chat_queue_get(request), None
        if method == "chat.queue.delete":
            return self._chat_queue_delete(request), None
        if method == "chat.steer":
            return self._chat_steer(request), None
        if method == "chat.steer.take":
            return self._chat_steer_take(request), None
        if method == "checkpoint.list":
            return self._checkpoint_list(request), None
        if method == "checkpoint.diff":
            return self._checkpoint_diff(request), None
        if method == "checkpoint.revert":
            return self._checkpoint_revert(request), None
        if method == "checkpoint.redo":
            return self._checkpoint_redo(request), None
        if method == "checkpoint.branch":
            return self._checkpoint_branch(request), None
        if method == "session.tasks.get":
            return self._session_tasks_get(request), None
        if method == "session.tasks.replace":
            return self._session_tasks_replace(request), None
        if method in {
            "session.userQuestions.get",
            "session.userQuestions.answer",
            "session.userQuestions.touch",
        }:
            return self._session_user_questions(request), None
        if method == "session.questions.create":
            return self._session_questions_create(request), None
        if method == "session.questions.get":
            return self._session_questions_get(request), None
        if method == "session.questions.list":
            return self._session_questions_list(request), None
        if method == "session.questions.answer":
            return self._session_questions_answer(request), None
        if method == "session.questions.cancel":
            return self._session_questions_cancel(request), None
        if method == "run.start":
            return self._run_start(request)
        if method == "session.status":
            return self._session_status(request), None
        if method == "session.usage":
            return self._session_usage(request), None
        if method == "session.history":
            return self._session_history(request), None
        if method == "session.search":
            return self._session_search(request), None
        if method == "session.context":
            return self._session_context(request), None
        if method == "session.compact":
            return self._session_compact(request), None
        if method == "session.resume":
            result = self._session_resume(request)
            resumed_session = self._require_session(
                str(result["session_id"]), request_id=request.id
            )
            return result, lambda: self._resume_prompt_queue(resumed_session)
        if method == "session.fork":
            return self._session_fork(request), None
        if method == "session.images.list":
            return self._session_images_list(request), None
        if method == "session.images.add":
            return self._session_images_add(request), None
        if method == "session.images.clear":
            return self._session_images_clear(request), None
        if method == "session.setMode":
            return self._session_set_mode(request), None
        if method == "session.setModel":
            return self._session_set_model(request), None
        if method == "session.setProfile":
            return self._session_set_profile(request), None
        if method == "session.setStream":
            return self._session_set_stream(request), None
        if method == "session.setActiveWorkdir":
            return self._session_set_active_workdir(request), None
        if method == "session.modelInfo":
            return self._session_model_info(request), None
        if method == "session.personas.list":
            return self._session_personas_list(request), None
        if method == "session.persona.set":
            return self._session_persona_set(request), None
        if method == "session.subagents.status":
            return self._session_subagents_status(request), None
        if method == "session.subagents.setEnabled":
            return self._session_subagents_set_enabled(request), None
        if method == "session.trace.status":
            return self._session_trace_status(request), None
        if method == "session.trace.setLevel":
            return self._session_trace_set_level(request), None
        if method == "session.trace.listEvents":
            return self._session_trace_list_events(request), None
        if method == "session.trace.readArtifact":
            return self._session_trace_read_artifact(request), None
        if method == "session.trace.clear":
            return self._session_trace_clear(request), None
        if method == "session.terminals.list":
            return self._session_terminals_list(request), None
        if method == "session.terminals.show":
            return self._session_terminals_show(request), None
        if method == "session.terminals.kill":
            return self._session_terminals_kill(request), None
        if method == "session.terminals.clear":
            return self._session_terminals_clear(request), None
        if method == "session.clear":
            return self._session_clear(request), None
        if method == "session.cancel":
            return self._session_cancel(request), None
        if method == "session.close":
            return self._session_close(request), None
        if method == "approval.respond":
            return self._approval_respond(request), None
        if method == "host.action.dispatched":
            return self._host_action_dispatched(request), None
        if method == "host.action.respond":
            return self._host_action_respond(request), None
        if method == "permission.rules.list":
            return self._permission_rules_list(request), None
        if method == "permission.rules.grant":
            return self._permission_rules_grant(request), None
        if method == "permission.rules.revoke":
            return self._permission_rules_revoke(request), None
        if method == "permission.evaluate":
            return self._permission_evaluate(request), None
        if method == "permission.session.list":
            return self._permission_session_list(request), None
        if method == "permission.session.revoke":
            return self._permission_session_revoke(request), None
        if method == "code.review.start":
            return self._code_review_start(request)
        if method == "code.review.result":
            return self._code_review_job_result(request), None
        if method == "job.status":
            return self._job_status(request), None
        if method == "session.list":
            return self._session_list(request), None
        if method == "session.getEvents":
            return self._session_get_events(request), None
        if method == "artifact.list":
            return self._artifact_list(request), None
        if method == "artifact.read":
            return self._artifact_read(request), None
        if method == "mcp.server.status":
            return self._mcp_server_status(request), None
        if method == "mcp.server.enable":
            return self._mcp_server_enable(request), None
        if method == "mcp.server.disable":
            return self._mcp_server_disable(request), None
        if method == "mcp.server.restart":
            return self._mcp_server_restart(request), None
        if method == "browser.start":
            return self._browser_start(request), None
        if method == "browser.navigate":
            return self._browser_navigate(request), None
        if method == "browser.snapshot":
            return self._browser_snapshot(request), None
        if method == "browser.screenshot":
            return self._browser_screenshot(request), None
        if method == "browser.artifact.read":
            return self._browser_artifact_read(request), None
        if method == "browser.diagnostics":
            return self._browser_diagnostics(request), None
        if method == "browser.click":
            return self._browser_click(request), None
        if method == "browser.type":
            return self._browser_type(request), None
        if method == "browser.status":
            return self._browser_status(request), None
        if method == "browser.list":
            return self._browser_list(request), None
        if method == "browser.close":
            return self._browser_close(request), None
        if method == "feedback.prepare":
            return self._feedback_prepare(request), None
        if method == "feedback.send":
            return self._feedback_send(request), None
        if method in MANAGEMENT_METHODS:
            return (
                handle_management_method(
                    method,
                    request.params,
                    request_id=request.id,
                    stateful_handlers={
                        "mcp.auth.login.start": self._mcp_oauth_login_start,
                        "mcp.auth.login.status": self._mcp_oauth_login_status,
                        "mcp.auth.login.cancel": self._mcp_oauth_login_cancel,
                        "mcp.auth.logout": self._mcp_oauth_logout,
                    },
                ),
                None,
            )
        raise ProtocolError(
            "method_not_found", f"Unsupported method: {method}", request_id=request.id
        )

    def _oauth_coordinator(self) -> McpOAuthIdeCoordinator:
        with self._state_lock:
            coordinator = self._mcp_oauth_coordinator
            if coordinator is None:
                coordinator = self._mcp_oauth_coordinator_factory()
                self._mcp_oauth_coordinator = coordinator
            return coordinator

    def _mcp_oauth_login_start(
        self, params: dict[str, Any], request_id: RequestId
    ) -> dict[str, Any]:
        login = prepare_mcp_oauth_login_request(params, request_id=request_id)
        try:
            status = self._oauth_coordinator().start_authorization_code(login)
        except (McpOAuthCoordinatorError, OAuthLifecycleError) as exc:
            raise ProtocolError("mcp_oauth_error", str(exc), request_id=request_id) from exc
        return {
            **self._mcp_oauth_public_payload(status),
            "supported": True,
            "will_block": False,
            "browser_opened_by_bridge": False,
            "tokens_in_protocol_params": False,
            "authorization_code_in_protocol": False,
            "secret_values_included": False,
        }

    def _mcp_oauth_login_status(
        self, params: dict[str, Any], request_id: RequestId
    ) -> dict[str, Any]:
        login = prepare_mcp_oauth_login_request(params, request_id=request_id)
        flow_id = _required_str(params, "flow_id", request_id=request_id)
        try:
            status = self._oauth_coordinator().status(flow_id)
        except (McpOAuthCoordinatorError, OAuthLifecycleError) as exc:
            raise ProtocolError("mcp_oauth_error", str(exc), request_id=request_id) from exc
        if status.server_id != login.server_id:
            raise ProtocolError(
                "mcp_oauth_flow_not_found",
                "MCP OAuth flow was not found for this server.",
                request_id=request_id,
            )
        return {
            **self._mcp_oauth_public_payload(status),
            "tokens_in_protocol_params": False,
            "authorization_code_in_protocol": False,
            "secret_values_included": False,
        }

    def _mcp_oauth_login_cancel(
        self, params: dict[str, Any], request_id: RequestId
    ) -> dict[str, Any]:
        login = prepare_mcp_oauth_login_request(params, request_id=request_id)
        flow_id = _required_str(params, "flow_id", request_id=request_id)
        try:
            current = self._oauth_coordinator().status(flow_id)
            if current.server_id != login.server_id:
                raise ProtocolError(
                    "mcp_oauth_flow_not_found",
                    "MCP OAuth flow was not found for this server.",
                    request_id=request_id,
                )
            status = self._oauth_coordinator().cancel(flow_id)
        except ProtocolError:
            raise
        except (McpOAuthCoordinatorError, OAuthLifecycleError) as exc:
            raise ProtocolError("mcp_oauth_error", str(exc), request_id=request_id) from exc
        return {
            **self._mcp_oauth_public_payload(status),
            "changed": status.state.value == "cancelled",
            "tokens_in_protocol_params": False,
            "authorization_code_in_protocol": False,
            "secret_values_included": False,
        }

    @staticmethod
    def _mcp_oauth_public_payload(status: OAuthFlowStatus) -> dict[str, Any]:
        payload = status.to_public_dict()
        browser_url = payload.pop("authorization_url", None)
        if isinstance(browser_url, str) and browser_url:
            payload["browser_url"] = browser_url
        return payload

    def _mcp_oauth_logout(self, params: dict[str, Any], request_id: RequestId) -> dict[str, Any]:
        if params.get("yes") is not True and params.get("confirm") is not True:
            return {
                "changed": False,
                "action": {
                    "kind": "requires_confirmation",
                    "method": "mcp.auth.logout",
                    "reason": "clear stored MCP OAuth tokens",
                },
                "secret_values_included": False,
            }
        login = prepare_mcp_oauth_login_request(params, request_id=request_id)
        try:
            result = self._oauth_coordinator().logout(login.server_id)
        except (McpOAuthCoordinatorError, OAuthLifecycleError) as exc:
            raise ProtocolError("mcp_oauth_error", str(exc), request_id=request_id) from exc
        return {
            "server_id": result.server_id,
            "removed": result.local_credentials_removed,
            "changed": bool(result.local_credentials_removed or result.active_flows_cancelled),
            "active_flows_cancelled": result.active_flows_cancelled,
            "remote_revocation_attempted": result.remote_revocation_attempted,
            "remote_revocation_succeeded": result.remote_revocation_succeeded,
            "error_code": result.error_code,
            "secret_values_included": False,
        }

    def _apply_plan_limits(self, agent_session: Any) -> None:
        # ACP supplies its own source catalog. Desktop sessions use the account lookup.
        if self._plan_limits is not None:
            self._plan_limits.apply(agent_session)

    def _session_create(self, request: ProtocolRequest) -> dict[str, Any]:
        params = request.params
        _refuse_retired_computer_use_params(params, request_id=request.id)
        if "explicit_plugin_skill" in params:
            plugin_projection.fail()
        mode = _mode_param(params, request_id=request.id)
        task_output_directory = _task_output_directory_param(params, request_id=request.id)
        reasoning_effort = _reasoning_effort_param(params, request_id=request.id)
        product = _product_param(params, request_id=request.id)
        managed_browser_enabled = _optional_bool(
            params, "managed_browser_enabled", default=True, request_id=request.id
        )
        provider_request_phase_version = params.get("provider_request_phase_version")
        if "provider_request_phase_version" in params and (
            type(provider_request_phase_version) is not int or provider_request_phase_version != 1
        ):
            raise ProtocolError(
                "invalid_params", "provider_request_phase_version must be 1.", request_id=request.id
            )
        provider_phases = provider_request_phase_version == 1
        reasoning_trace_events = _optional_bool(
            params, "reasoning_trace", default=False, request_id=request.id
        )
        workspace = Path(str(params.get("workspace") or "."))
        requested_session_id = params.get("session_id")
        session_id = str(requested_session_id or make_session_id()).strip() or make_session_id()
        if requested_session_id is not None:
            _validate_session_id(session_id, request_id=request.id)
        with self._state_lock:
            existing = self._sessions.get(session_id)
            if existing is not None and not existing.closed:
                raise ProtocolError(
                    "duplicate_session_id",
                    "Session id is already active.",
                    request_id=request.id,
                )
            if existing is not None:
                self._remove_session_locked(session_id)
        cfg = clone_cfg(load_config())
        _apply_session_profile(cfg, params, request_id=request.id)
        _apply_config_overrides(cfg, params, request_id=request.id)
        _apply_session_sandbox_profile(cfg, params, request_id=request.id)
        cfg._run_reasoning_effort = reasoning_effort
        if not cfg.model:
            raise ProtocolError("config_error", "Model is not set.", request_id=request.id)
        yes = _optional_bool(params, "yes", default=False, request_id=request.id)
        no_log = _optional_bool(params, "no_log", default=False, request_id=request.id)
        max_steps = _positive_int_param(
            params,
            "max_steps",
            default=int(getattr(cfg, "max_steps", 1) or 1),
            request_id=request.id,
        )
        verify_cmd = _verify_commands_param(params, request_id=request.id)
        subagents_enabled = _optional_bool_or_none(
            params,
            "subagents_enabled",
            request_id=request.id,
        )
        workspace_trusted = _optional_bool(
            params,
            "workspace_trusted",
            default=False,
            request_id=request.id,
        )
        requested_host_actions = _host_capabilities_param(params, request_id=request.id)
        # An untrusted workspace never receives host-action capabilities.
        host_actions = requested_host_actions if workspace_trusted else frozenset()
        binding = _resolve_workspace(
            workspace,
            request_id=request.id,
        )
        root = binding.workspace_context.workspace_root
        # A host that opts in gets a session without a plugin that was turned off, removed or
        # changed since it read the plugin state, reported in host_plugins_dropped, instead of
        # a failed session for every plugin.
        drop_inactive_plugins = _optional_bool(
            params, "drop_inactive_host_plugins", default=False, request_id=request.id
        )
        dropped_host_plugins: list[dict[str, str]] = []
        host_mcp = None
        if workspace_trusted:
            try:
                host_mcp_catalog = normalize_host_mcp_catalog(params.get("host_mcp"))
                try:
                    host_mcp = bind_host_mcp_catalog(root, host_mcp_catalog)
                except HostActionError as exc:
                    if not drop_inactive_plugins or exc.code != "github_plugin_inactive":
                        raise
                    dropped_host_plugins.append(
                        {"plugin_id": GITHUB_PLUGIN_ID, "code": exc.code, "message": exc.message}
                    )
                    host_actions -= GITHUB_DISCOVERY_ACTIONS
            except HostActionError as exc:
                raise ProtocolError(exc.code, exc.message, request_id=request.id) from exc
        google_mcp = []
        if workspace_trusted:
            try:
                google_catalogs = normalize_google_catalogs(params.get("google_mcp"))
                if drop_inactive_plugins:
                    google_mcp, dropped = bind_active_google_catalogs(root, google_catalogs)
                    dropped_host_plugins.extend(dropped)
                    if google_catalogs and not google_mcp:
                        host_actions -= {GOOGLE_MCP_ACTION}
                else:
                    google_mcp = bind_google_catalogs(root, google_catalogs)
            except HostActionError as exc:
                raise ProtocolError(exc.code, exc.message, request_id=request.id) from exc
        if (GOOGLE_MCP_ACTION in host_actions) != bool(google_mcp):
            raise ProtocolError(
                "invalid_google_mcp",
                "google_mcp and mcp.google.call must be negotiated together.",
                request_id=request.id,
            )
        if mode == "readonly":
            google_mcp = [
                {**c, "tools": [t for t in c["tools"] if t["readOnly"]]} for c in google_mcp
            ]
        # The user's own online plugins (Plugins M2d): the app keeps the login and calls the
        # server; the engine binds only the descriptor the person approved, with their marks.
        connector_mcp = []
        if workspace_trusted:
            try:
                connector_catalogs = normalize_connector_catalogs(params.get("connector_mcp"))
                if drop_inactive_plugins:
                    connector_mcp, dropped = bind_active_connector_catalogs(
                        root, connector_catalogs
                    )
                    dropped_host_plugins.extend(dropped)
                    if connector_catalogs and not connector_mcp:
                        host_actions -= {CONNECTOR_MCP_ACTION}
                else:
                    connector_mcp = bind_connector_catalogs(root, connector_catalogs)
            except HostActionError as exc:
                raise ProtocolError(exc.code, exc.message, request_id=request.id) from exc
        if (CONNECTOR_MCP_ACTION in host_actions) != bool(connector_mcp):
            raise ProtocolError(
                "invalid_connector_mcp",
                "connector_mcp and mcp.connector.call must be negotiated together.",
                request_id=request.id,
            )
        # Apps of the catalog Alysis's server brokers (hub plugins): the engine loads the
        # signed-in account's connected apps itself and runs their calls with the account's own
        # key; the app only asks for them. Failing to load them never fails the session: the
        # result says why (hub_apps).
        # hub_apps_exclude leaves named apps out of this session entirely: the host's own rules
        # for it go further than those apps' tools can keep to.
        # hub_app_target names the account a Work continuation asks for: that app loads first and
        # only with that account, and the result says whether its tools are here (target_ready).
        hub_status: dict[str, Any] | None = None
        try:
            hub_exclude = hub_apps.excluded_hub_apps(params.get("hub_apps_exclude"))
            hub_target = hub_apps.hub_app_target(params.get("hub_app_target"))
        except ValueError as exc:
            raise ProtocolError("invalid_field", str(exc), request_id=request.id) from exc
        if _optional_bool(params, "hub_apps", default=False, request_id=request.id):
            hub_catalogs, hub_status = _while_loading_the_agent(
                partial(hub_apps.load_hub_catalogs, exclude=hub_exclude, target=hub_target)
            )
            connector_mcp = [*connector_mcp, *hub_catalogs]
        if mode == "readonly":
            connector_mcp = [
                {**c, "tools": [t for t in c["tools"] if t["readOnly"]]} for c in connector_mcp
            ]
        if hub_status is not None and hub_target is not None:
            hub_status["target_ready"] = hub_apps.hub_app_target_ready(connector_mcp, hub_target[0])
        if (GITHUB_MCP_ACTION in host_actions) != (host_mcp is not None):
            raise ProtocolError(
                "invalid_github_mcp",
                "host_mcp and mcp.github.call must be negotiated together.",
                request_id=request.id,
            )
        discovery_actions = host_actions & (GITHUB_DISCOVERY_ACTIONS - {GITHUB_MCP_ACTION})
        if host_mcp is not None and host_mcp["protocol_version"] == 2:
            if not GITHUB_DISCOVERY_ACTIONS <= host_actions:
                raise ProtocolError(
                    "invalid_github_mcp",
                    "GitHub MCP v2 requires discover, describe and call together.",
                    request_id=request.id,
                )
        elif discovery_actions:
            raise ProtocolError(
                "invalid_github_mcp",
                "GitHub discovery actions require a v2 bootstrap.",
                request_id=request.id,
            )
        if host_mcp is not None or env_get("ALYSIS_DESKTOP_GITHUB_POLICY") is not None:
            host_actions -= {"github.repo.read", "github.pr.list", "github.pr.create"}
        if host_mcp is not None:
            if mode == "readonly" and host_mcp["protocol_version"] == 1:
                host_mcp = {
                    **host_mcp,
                    "tools": [tool for tool in host_mcp["tools"] if tool["readOnly"]],
                }
        github_repository_policy = None
        # The opt-in already refused this plugin's catalog. Its stale sidecar
        # must not fail unrelated plugins or retain any repository authority.
        github_was_dropped = any(
            item["plugin_id"] == GITHUB_PLUGIN_ID for item in dropped_host_plugins
        )
        if "github_repository_policy" in params and workspace_trusted and not github_was_dropped:
            try:
                github_repository_policy = github_policy.RepositoryPolicy.parse(
                    params["github_repository_policy"]
                )
                github_repository_policy.assert_plugin_current(root)
            except HostActionError as exc:
                raise ProtocolError(exc.code, exc.message, request_id=request.id) from exc
        if github_repository_policy is None:
            # Keep a bound catalog privately for direct-MCP shadow suppression,
            # but expose none of its actions. Absence never means all repositories.
            host_actions -= github_policy.REPOSITORY_ACTIONS
        elif github_repository_policy.mode == "allow_list" and host_mcp is not None:
            if host_mcp["protocol_version"] != 2:
                host_actions -= GITHUB_DISCOVERY_ACTIONS
        session_log_dir = _session_log_dir_param(params, request_id=request.id)
        workspace_fence = f"wf_{uuid.uuid4().hex}"
        capability_fingerprint = _host_capability_fingerprint(
            root=root,
            workspace_trusted=workspace_trusted,
            actions=host_actions,
            host_mcp=host_mcp,
            github_repository_policy=github_repository_policy,
            google_mcp=google_mcp,
            connector_mcp=connector_mcp,
        )
        session_ref: dict[str, BridgeSession] = {}
        checkpoint_guard = _CheckpointToolDispatchGuard(session_ref)

        # Compose the browser service into the agent up front so model tools and
        # explicit browser.* protocol calls share one owner-scoped lifecycle.
        # The constructor is side-effect free; Chromium is launched only after
        # the corresponding approval-gated browser_start operation.
        managed_browser = None
        if managed_browser_enabled:
            try:
                managed_browser = self._managed_browser_factory(workspace_root=root)
            except BrowserError as exc:
                raise ProtocolError(
                    "managed_browser_unavailable", str(exc), request_id=request.id
                ) from exc

        def _managed_browser_cancelled() -> bool:
            bridge_session = session_ref.get("session")
            if bridge_session is None:
                return False
            job = bridge_session.active_job
            return bool(job is not None and job.cancellation_event.is_set())

        def _host_action_request(action: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return self._request_host_action(session_ref["session"], action, arguments)

        def _host_action_operation() -> str | None:
            bridge_session = session_ref.get("session")
            job = bridge_session.active_job if bridge_session is not None else None
            return job.job_id if job is not None else None

        _host_action_handler = OperationScopedHostActionHandler(
            _host_action_request, _host_action_operation
        )

        def _emit_provider_request_phase(envelope: dict[str, Any]) -> None:
            with self._state_lock:
                session = session_ref.get("session")
                if (
                    session is None
                    or session.closed
                    or envelope["session_id"] != session.session_id
                ):
                    return
                job = session.active_job
                if not _job_is_active(job) or envelope["job_id"] != job.job_id:
                    return
                if job.cancellation_event.is_set() and envelope["payload"]["phase"] != "settled":
                    return
                self._publish_event(envelope, self._write)

        surface = ProtocolEventSurface(
            context=EventContext(session_id=session_id),
            emit=self._record_and_write_event,
            sequencer=EventSequencer(),
            approval_handler=lambda approval_request, emit_event: self._request_approval(
                session_ref["session"],
                approval_request,
                emit_event,
            ),
            standing_approval_handler=lambda approval_request: self._standing_approval(
                session_ref["session"],
                approval_request,
            ),
            semantic_activity_events=True,
            reasoning_trace_events=reasoning_trace_events,
            stream_reset=_optional_bool(
                params, "stream_reset", default=False, request_id=request.id
            ),
            emit_provider_request_phase=_emit_provider_request_phase if provider_phases else None,
        )
        surface.host_action_approval_protocol = int(
            params.get("host_capabilities", {}).get("approval_protocol", 0)
        )
        console = make_console(file=io.StringIO(), force_terminal=False, width=120)
        if _optional_bool(params, "user_questions", default=False, request_id=request.id):
            from ..user_questions import UserQuestionBroker

            surface.host_managed_user_questions = True

            def _shown_question_timeout() -> float:
                bridge_session = session_ref.get("session")
                job = bridge_session.active_job if bridge_session is not None else None
                if job is not None and job.unattended:
                    return UNATTENDED_QUESTION_TIMEOUT_SECONDS
                return DEFAULT_QUESTION_TIMEOUT_SECONDS

            surface.user_questions = UserQuestionBroker(
                is_cancelled=_managed_browser_cancelled,
                shown_timeout_seconds=_shown_question_timeout,
            )
        if _optional_bool(params, "next_steps", default=False, request_id=request.id):
            # The desktop shows suggested next steps as one-click replies under the final answer.
            surface.host_renders_next_steps = True
        # The desktop says these below the reply in its own language. A note it doesn't name stays
        # in the reply, so a host never hides one that it doesn't know.
        surface.host_shows_outcome_notes = _optional_names(
            params, "outcome_notes", request_id=request.id
        )
        if _optional_bool(params, PLAN_HOST_OPT_IN, default=False, request_id=request.id):
            # The desktop shows the plan as a checklist: requirements noted, then the steps.
            setattr(surface, HOST_RENDERS_PLAN, True)
        agent_session: Any | None = None
        try:
            agent_session = self._create_session(
                cfg=cfg,
                root=root,
                mode=mode,
                runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
                yes=yes,
                max_steps=max_steps,
                no_log=no_log,
                api_key_override=None,
                console=console,
                surface=surface,
                non_interactive=True,
                **({"product": product} if product is not None else {}),
                eager_tool_schema_budget_tokens=DEFAULT_TOOL_SCHEMA_BUDGET_TOKENS,
                # An Owl host uses public web tools before waking its own computer.
                # This only prioritizes schemas that normal tool registration admits.
                **(
                    {"eager_builtin_tool_names": frozenset({"web_search", "web_fetch"})}
                    if not managed_browser_enabled
                    else {}
                ),
                enable_chat_turn_step_budget=True,
                chat_turn_fixed_override=(
                    max_steps if _param_is_present(params, "max_steps") else None
                ),
                verify_cmd=verify_cmd,
                subagents_enabled=subagents_enabled,
                workspace_binding=binding,
                managed_browser_service=managed_browser,
                managed_browser_owner_id=session_id,
                managed_browser_cancel_check=_managed_browser_cancelled,
                host_action_handler=_host_action_handler if host_actions else None,
                host_action_capabilities=host_actions,
                **({"host_mcp": host_mcp} if host_mcp is not None else {}),
                github_repository_policy=github_repository_policy,
                github_repository_policy_required=(
                    workspace_trusted
                    and not github_was_dropped
                    and (
                        host_mcp is not None
                        or github_repository_policy is not None
                        # APP offers connector access in every ordinary chat.
                        # Its repository listing alone does not bind the plugin.
                        or bool(
                            requested_host_actions
                            & (
                                github_policy.REPOSITORY_ACTIONS
                                - {"connectors.github.repositories"}
                            )
                        )
                    )
                ),
                **({"google_mcp": google_mcp} if google_mcp else {}),
                **({"connector_mcp": connector_mcp} if connector_mcp else {}),
                session_log_dir_override=session_log_dir,
                session_id_override=session_id,
                tool_dispatch_guard=checkpoint_guard,
            )
            active_workdir = _optional_str(params, "active_workdir", request_id=request.id)
            if active_workdir is None:
                active_workdir = _optional_str(
                    params,
                    "active_workdir_relpath",
                    request_id=request.id,
                )
            if active_workdir is not None:
                set_session_active_workdir(agent_session, active_workdir, source="ide_protocol")
            persona_source = "config"
            _attach_session_persona_registry(agent_session, cfg=cfg, root=root)
            # Start on the persona `alysis chat` would, with its mode, write scope
            # and model role in effect; a narrowing persona lowers the mode returned.
            persona_source = _apply_bridge_session_persona(agent_session)
            mode = str(getattr(agent_session, "mode", mode) or mode)
            self._apply_plan_limits(agent_session)
        except Exception as exc:
            if agent_session is not None:
                with suppress(Exception):
                    agent_session.close()
            if managed_browser is not None:
                with suppress(Exception):
                    managed_browser.close_all()
            with self._state_lock:
                self._remove_session_locked(session_id)
            if isinstance(exc, ConfigError):
                raise ProtocolError("config_error", str(exc), request_id=request.id) from exc
            if isinstance(exc, ProviderAuthError):
                # Engine-authored text ("Reconnect ChatGPT to authorize Alysis Code for plan
                # usage.", "The selected reasoning effort is not supported by this provider
                # and model."): every ProviderAuthError message is a fixed sentence or an
                # engine value, never provider or credential content, so the host can show
                # the user what to do instead of "an unexpected internal error".
                raise ProtocolError("provider_auth_error", str(exc), request_id=request.id) from exc
            raise
        if task_output_directory is not None:
            agent_session.host_task_output_directory = task_output_directory
        store = getattr(agent_session, "store", None)
        roots: list[ArtifactRoot] = []
        artifact_root = getattr(store, "session_artifact_root", None)
        if artifact_root is not None:
            roots.append(ArtifactRoot("session", Path(artifact_root)))
        tool_output_offloader = getattr(agent_session, "tool_output_offloader", None)
        offload_root = getattr(tool_output_offloader, "artifact_root", None)
        if offload_root is not None and (
            artifact_root is None or Path(offload_root).resolve() != Path(artifact_root).resolve()
        ):
            roots.append(ArtifactRoot("tool_output", Path(offload_root)))
        bridge_session = BridgeSession(
            session_id=session_id,
            root=root,
            mode=str(getattr(agent_session, "mode", mode)),
            persona_source=persona_source,
            surface=surface,
            agent_session=agent_session,
            artifact_store=ArtifactStore(roots),
            checkpoint_guard=checkpoint_guard,
            managed_browser=managed_browser,
            managed_browser_enabled=managed_browser_enabled,
            requested_workspace=binding.requested_path,
            workspace_trusted=workspace_trusted,
            host_actions=host_actions,
            host_approval_protocol=int(
                params.get("host_capabilities", {}).get("approval_protocol", 0)
            ),
            host_mcp=host_mcp,
            github_repository_policy=github_repository_policy,
            google_mcp=google_mcp,
            connector_mcp=connector_mcp,
            workspace_fence=workspace_fence,
            host_capability_fingerprint=capability_fingerprint,
        )
        session_ref["session"] = bridge_session
        # Words the person's host hides for good leave this bridge's copies too (hidden_words.py).
        keepers = list(getattr(agent_session, "hidden_word_keepers", None) or ())
        keepers.append(self._hidden_word_keeper(bridge_session))
        with suppress(AttributeError):
            agent_session.hidden_word_keepers = keepers
        with self._state_lock:
            self._sessions[session_id] = bridge_session
        self._bind_chat_mailbox(bridge_session)
        return {
            "session_id": session_id,
            "workspace_root": os.fspath(root),
            "mode": mode,
            "sandbox_mode": resolve_shell_sandbox_settings(cfg).mode,
            "session_dir": os.fspath(session_log_dir) if session_log_dir is not None else None,
            "reasoning_trace": reasoning_trace_events,
            **({"provider_request_phase_version": 1} if provider_phases else {}),
            "host_actions": _host_actions_session_payload(
                bridge_session,
                request_timeout_seconds=self._host_action_timeout_seconds,
            ),
            **(
                {"host_mcp": host_mcp_session_payload(host_mcp)}
                if host_mcp is not None and GITHUB_MCP_ACTION in host_actions
                else {}
            ),
            **({"google_mcp": google_session_payload(google_mcp)} if google_mcp else {}),
            **(
                {"connector_mcp": connector_session_payload(connector_mcp)} if connector_mcp else {}
            ),
            **({"host_plugins_dropped": dropped_host_plugins} if drop_inactive_plugins else {}),
            **({"hub_apps": hub_status} if hub_status is not None else {}),
        }

    def _live_mcp_manager(
        self,
        session: BridgeSession,
        *,
        request_id: RequestId,
    ) -> McpManager:
        manager = getattr(session.agent_session, "mcp_manager", None)
        if not isinstance(manager, McpManager):
            raise ProtocolError(
                "mcp_live_manager_unavailable",
                "The owning IDE session does not expose a live MCP manager.",
                request_id=request_id,
            )
        manager_session_id = str(manager.session_id or "").strip()
        if manager_session_id != session.session_id:
            raise ProtocolError(
                "mcp_owner_mismatch",
                "The live MCP manager is not owned by the requested IDE session.",
                request_id=request_id,
            )
        if manager.workspace_root.resolve() != session.root.resolve():
            raise ProtocolError(
                "mcp_owner_mismatch",
                "The live MCP manager is not bound to the requested IDE workspace.",
                request_id=request_id,
            )
        return manager

    def _mcp_server_request_context(
        self,
        request: ProtocolRequest,
        *,
        mutating: bool,
    ) -> tuple[BridgeSession, McpManager, str]:
        if mutating:
            self._require_workspace_trusted(request)
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        server_id = _required_str(request.params, "server_id", request_id=request.id)
        if mutating:
            with self._state_lock:
                _reconcile_session_job_state(session)
                if _session_busy(session):
                    raise ProtocolError(
                        "session_busy",
                        "MCP server lifecycle changes require an idle session.",
                        request_id=request.id,
                    )
        return session, self._live_mcp_manager(session, request_id=request.id), server_id

    def _mcp_server_status(self, request: ProtocolRequest) -> dict[str, Any]:
        session, manager, server_id = self._mcp_server_request_context(
            request,
            mutating=False,
        )
        try:
            status = manager.server_lifecycle_status(server_id=server_id)
        except (ConfigError, RuntimeError) as exc:
            raise _mcp_lifecycle_protocol_error(exc, request_id=request.id) from exc
        return {**status, "session_id": session.session_id}

    def _mcp_server_enable(self, request: ProtocolRequest) -> dict[str, Any]:
        session, manager, server_id = self._mcp_server_request_context(
            request,
            mutating=True,
        )
        try:
            result = manager.enable_server(server_id=server_id)
        except (ConfigError, RuntimeError) as exc:
            raise _mcp_lifecycle_protocol_error(exc, request_id=request.id) from exc
        return {**result, "session_id": session.session_id}

    def _mcp_server_disable(self, request: ProtocolRequest) -> dict[str, Any]:
        session, manager, server_id = self._mcp_server_request_context(
            request,
            mutating=True,
        )
        try:
            result = manager.disable_server(server_id=server_id)
        except (ConfigError, RuntimeError) as exc:
            raise _mcp_lifecycle_protocol_error(exc, request_id=request.id) from exc
        return {**result, "session_id": session.session_id}

    def _mcp_server_restart(self, request: ProtocolRequest) -> dict[str, Any]:
        session, manager, server_id = self._mcp_server_request_context(
            request,
            mutating=True,
        )
        try:
            result = manager.restart_server(server_id=server_id)
        except (ConfigError, RuntimeError) as exc:
            raise _mcp_lifecycle_protocol_error(exc, request_id=request.id) from exc
        return {**result, "session_id": session.session_id}

    def _bind_chat_mailbox(self, session):
        endpoint = getattr(session.agent_session, "chat_endpoint", None)
        if endpoint is None:
            return

        def dispatch(message_id):
            with self._state_lock:
                if (
                    self._closed
                    or session.closed
                    or session.close_when_idle
                    or _session_busy(session)
                    or _session_transition_pending(session)
                ):
                    return
                queued = self._prompt_queue.enqueue(
                    session_id=session.session_id,
                    idempotency_key="peer_" + message_id,
                    payload={
                        "message": "Incoming peer chat message",
                        "peer_message_id": message_id,
                        "image_paths": [],
                        "basket_image_paths": [],
                        "context_prompt": "",
                    },
                )
                if queued.item.state in {
                    PromptState.CANCELLED,
                    PromptState.FAILED,
                    PromptState.COMPLETED,
                }:
                    endpoint.store.abort_pending(
                        endpoint.id, message_id, "peer_job_" + queued.item.state.value
                    )
                    return
            self._drain_prompt_queue(session)

        endpoint.dispatch = dispatch

    def _p2_negotiate(self, session):
        plugin_admission.negotiate(session, self._runtime_capabilities_payload())
        expected = _host_capability_fingerprint(
            root=session.root,
            workspace_trusted=session.workspace_trusted,
            actions=session.host_actions,
            host_mcp=session.host_mcp,
            google_mcp=session.google_mcp,
            connector_mcp=session.connector_mcp,
            github_repository_policy=session.github_repository_policy,
        )
        if expected != session.host_capability_fingerprint:
            plugin_projection.fail("unsupported")

    def _p2_enqueue(self, session, request, key, payload):
        # Selected-only: arm before publication; the same state lock excludes a
        # prior worker's drain until the generated prompt id is attached. No wait
        # for ACK or host response ever holds this lock.
        candidate = plugin_admission.Readiness(request, session.session_id)
        with self._state_lock:
            if len(self._p2_readiness) >= 256:
                plugin_projection.fail("unavailable")
            queued = self._prompt_queue.enqueue(
                session_id=session.session_id,
                idempotency_key=key,
                payload=payload,
            )
            if queued.created:
                candidate.prompt_id = queued.item.prompt_id
                self._p2_readiness[candidate.prompt_id] = candidate
            # An idempotent replay does not create, replace, or release readiness.
            return queued

    def _p2_reply_written(self, request, result):
        with self._state_lock:
            ready = self._p2_readiness.get(result.get("prompt_id"))
            if ready is not None and ready.request is request and not ready.failed:
                ready.ready = True
                ready.event.set()

    def _p2_reply_failed(self, request):
        with self._state_lock:
            for key, ready in list(self._p2_readiness.items()):
                if ready.request is request and not ready.ready:
                    ready.failed = True
                    ready.event.set()
                    job = self._jobs.get(key)
                    if job is None or job.thread is None:
                        self._p2_readiness.pop(key, None)
                        with suppress(PromptQueueError):
                            self._prompt_queue.delete_pending(
                                session_id=ready.session_id, prompt_id=key
                            )
                        if job is not None:
                            _mark_job_completed(
                                job,
                                status="failed",
                                exit_code=1,
                                error=plugin_projection.MESSAGE,
                                result={
                                    **task_outcome_fields(
                                        None, exit_code=1, reason="terminal_error"
                                    ),
                                    "error_code": "plugin_skill_unavailable",
                                    "error_details": {"reason": "unavailable"},
                                },
                            )

    def _p2_reject_owned_response(self, request):
        """A malformed owned admission reply is terminal, never retryable.

        Generic host actions retain their existing retry behavior. Wrong-owner
        traffic cannot consume another turn's pending admission.
        """
        if request is None or request.method != "host.action.respond":
            return
        params = request.params
        if not all(
            isinstance(params.get(k), str)
            for k in ("session_id", "host_action_id", "workspace_fence", "capability_fingerprint")
        ):
            return
        with self._state_lock:
            session = self._sessions.get(params["session_id"])
            if session is None:
                return
            with session.host_action_lock:
                pending = session.pending_host_actions.get(params["host_action_id"])
                if (
                    pending is None
                    or pending.resolved
                    or pending.action != plugin_admission.ACTION
                    or session.active_job is None
                    or session.active_job.job_id != pending.job_id
                    or session.active_job.cancellation_event.is_set()
                    or params["workspace_fence"] != pending.workspace_fence
                    or params["workspace_fence"] != session.workspace_fence
                    or params["capability_fingerprint"] != pending.capability_fingerprint
                    or params["capability_fingerprint"] != session.host_capability_fingerprint
                ):
                    return
                self._resolve_host_action_error_locked(
                    session,
                    pending,
                    HostActionError("invalid_host_action_result", plugin_projection.MESSAGE),
                    status="failed",
                )

    def _p2_retire(self, *, prompt_id=None, session_id=None):
        with self._state_lock:
            for key, ready in list(self._p2_readiness.items()):
                if (prompt_id is None or key == prompt_id) and (
                    session_id is None or ready.session_id == session_id
                ):
                    ready.failed = True
                    ready.event.set()
                    self._p2_readiness.pop(key, None)

    def _p2_live(self, session, job):
        _check_job_cancelled(job)
        plugin_admission.check_deadline(session)
        with self._state_lock:
            if (
                self._closed
                or session.closed
                or session.close_when_idle
                or session.active_job is not job
                or not _job_is_active(job)
            ):
                plugin_projection.fail("stale")

    def _p2_admit(self, session, job, value, message):
        from ..extensions.plugin_skills import explicit_plugin_skill_message

        selected = plugin_admission.selection(value)
        with self._state_lock:
            ready = self._p2_readiness.get(job.prompt_id)
        self._p2_live(session, job)
        if ready is None or ready.session_id != session.session_id:
            plugin_projection.fail("stale")
        deadline = time.monotonic() + self._host_action_timeout_seconds
        while not ready.event.wait(0.025):
            self._p2_live(session, job)
            if time.monotonic() >= deadline:
                plugin_projection.fail("unavailable")
        self._p2_live(session, job)
        if ready.failed or not ready.ready:
            plugin_projection.fail("unavailable")
        self._p2_negotiate(session)
        skill = plugin_admission.resolve(session, selected)
        fingerprint = session.host_capability_fingerprint
        try:
            reply = self._exchange_host_action(
                session,
                plugin_admission.ACTION,
                selected,
                phase="execute",
                prepared_token=None,
                write_effect=False,
            )
        except HostActionError:
            self._p2_live(session, job)
            plugin_projection.fail("unavailable")
        self._p2_live(session, job)
        if session.host_capability_fingerprint != fingerprint:
            plugin_projection.fail("stale")
        reply = plugin_admission.result(reply)
        if not reply["admit"]:
            plugin_projection.fail(reply["reason"])
        plugin_admission.resolve(session, selected, expected=skill)
        self._p2_live(session, job)
        return explicit_plugin_skill_message(skill, message)

    def _chat_send(
        self,
        request: ProtocolRequest,
        *,
        run_start_fingerprint: str | None = None,
        ack_request: ProtocolRequest | None = None,
    ) -> tuple[dict[str, Any], Callable[[], None]]:
        params = request.params
        _reject_unsupported_chat_send_fields(params, request_id=request.id)
        session = self._require_session(
            _required_str(params, "session_id", request_id=request.id), request_id=request.id
        )
        message = _message_param(params, request_id=request.id)
        if not message:
            raise ProtocolError("invalid_request", "message is required.", request_id=request.id)
        selected = None
        if "explicit_plugin_skill" in params:
            selected = plugin_admission.selection(params["explicit_plugin_skill"])
            if "skill" in params:
                plugin_projection.fail()
            self._p2_negotiate(session)
            plugin_admission.resolve(session, selected)
        from ..local_memory import validate_scope

        try:
            memory_scope = validate_scope(params.get("memory_scope"))
            from ..project_folders import validate_folders

            project_folders = validate_folders(params.get("project_folders"))
        except (ValueError, OSError) as exc:
            raise ProtocolError("invalid_field", str(exc), request_id=request.id) from exc
        task_relation = _task_relation_param(session, params, message, request_id=request.id)
        unattended = _optional_bool(params, "unattended", default=False, request_id=request.id)
        skill = validate_skill_invocation(
            session.agent_session,
            params.get("skill"),
            request_id=request.id,
        )
        turn_image_paths = _image_paths_param(
            params, workspace_root=session.root, request_id=request.id
        )
        try:
            context_ignore = _make_context_ignore_predicate(session.root)
            context_bundle = sanitize_context_blocks(
                params.get("context_blocks") or [],
                workspace_roots=[session.root],
                is_ignored=context_ignore,
                path_policy=lambda path, _kind: (
                    "deny" if classify_sensitive_path(path).sensitive else "allow"
                ),
            )
        except ContextValidationError as exc:
            raise ProtocolError(exc.code, exc.message, request_id=request.id) from exc
        try:
            host_context = host_context_param(params.get("host_context"))
            # Context the host allows to stay in the conversation once sent (ide.host_context).
            kept_host_context = host_context_param(params.get("kept_host_context"))
            # Kept too, but said of this message alone, such as its time.
            kept_host_moments = host_context_param(params.get("kept_host_moments"))
            if (
                len(host_context) + len(kept_host_context) + len(kept_host_moments)
                > MAX_HOST_CONTEXT_PARTS
            ):
                raise HostContextError(
                    f"host_context takes at most {MAX_HOST_CONTEXT_PARTS} parts."
                )
        except HostContextError as exc:
            raise ProtocolError("invalid_field", str(exc), request_id=request.id) from exc
        host_context_after = _optional_bool(
            params, "host_context_after", default=False, request_id=request.id
        )
        try:
            # The host vouches that the person's own request started this turn, and names what
            # that permits inside the owl's own computer (person_request.py), and names the owl's
            # own computer, which nothing there waits for, whoever started the turn, and the
            # built-in servers it runs itself, whose tools follow the approval level.
            own_computer = own_computer_grant(params.get("person_request"))
            every_turn = every_turn_grant(params.get("own_computer"), params.get("host_servers"))
            if every_turn is not None:
                own_computer = every_turn.merged(own_computer)
        except PersonRequestError as exc:
            raise ProtocolError("invalid_field", str(exc), request_id=request.id) from exc
        owl_setup = params.get("owl_setup_request")
        if owl_setup is not None:
            steps = parse_owl_setup(
                {key: value for key, value in owl_setup.items() if key != "chief"}
                if isinstance(owl_setup, dict)
                else None
            )
            if steps is None or not isinstance(owl_setup.get("chief", False), bool):
                raise ProtocolError(
                    "invalid_field",
                    'owl_setup_request must be {"folder": string, "apps": string, "chief": bool}'
                    ', with "answering": bool on the reply after a setup request.',
                    request_id=request.id,
                )
            owl_setup = {**steps, "chief": owl_setup.get("chief") is True}
        owl_call = params.get("owl_call")
        if owl_call is not None and not (
            isinstance(owl_call, dict)
            and set(owl_call) <= {"room"}
            and isinstance(owl_call.get("room", False), bool)
        ):
            raise ProtocolError(
                "invalid_field", 'owl_call must be {"room": true | false}.', request_id=request.id
            )
        owl_full_access = params.get("owl_full_access", False)
        if not isinstance(owl_full_access, bool):
            raise ProtocolError(
                "invalid_field", "owl_full_access must be true or false.", request_id=request.id
            )
        raw_idempotency_key = params.get("idempotency_key")
        if raw_idempotency_key is not None and not isinstance(raw_idempotency_key, str):
            raise ProtocolError(
                "invalid_field", "idempotency_key must be a string.", request_id=request.id
            )
        idempotency_key = str(raw_idempotency_key or uuid.uuid4().hex).strip()
        with self._state_lock:
            _reconcile_session_job_state(session)
            basket_image_paths = list(session.pending_images)
            image_paths = _dedupe_paths([*basket_image_paths, *turn_image_paths])
        queue_payload: dict[str, Any] = {
            "message": message,
            "image_paths": image_paths,
            "basket_image_paths": basket_image_paths,
            "context": context_bundle.to_dict(),
            "context_prompt": context_bundle.to_prompt(),
            "memory_scope": memory_scope,
            "project_folders": project_folders,
        }
        if host_context:
            queue_payload["host_context"] = host_context
        if kept_host_context:
            queue_payload["kept_host_context"] = kept_host_context
        if kept_host_moments:
            queue_payload["kept_host_moments"] = kept_host_moments
        if host_context_after:
            queue_payload["host_context_after"] = True
        if own_computer is not None:
            queue_payload["own_computer_grant"] = own_computer.to_payload()
        if owl_setup is not None:
            queue_payload["owl_setup_request"] = owl_setup
        if owl_call is not None:
            queue_payload["owl_call"] = {"room": owl_call.get("room") is True}
        if owl_full_access:
            queue_payload["owl_full_access"] = True
        if selected is not None:
            queue_payload["explicit_plugin_skill"] = selected
        if task_relation is not None:
            queue_payload["task_relation"] = task_relation
        if skill is not None:
            queue_payload["skill"] = skill
        if unattended:
            queue_payload["unattended"] = True
        if run_start_fingerprint is not None:
            queue_payload["run_start_fingerprint"] = run_start_fingerprint
        with session.queue_mutation_lock:
            with self._state_lock:
                _assert_session_admission(session, request_id=request.id)
            try:
                queued = (
                    self._p2_enqueue(
                        session, ack_request or request, idempotency_key, queue_payload
                    )
                    if selected is not None
                    else self._prompt_queue.enqueue(
                        session_id=session.session_id,
                        idempotency_key=idempotency_key,
                        payload=queue_payload,
                    )
                )
            except PromptQueueError as exc:
                raise ProtocolError("prompt_queue_error", str(exc), request_id=request.id) from exc
            item = queued.item
            with self._state_lock:
                if queued.created and basket_image_paths:
                    # The basket belongs to the next accepted prompt, not the next
                    # completed prompt. Reserving it here prevents queued follow-ups
                    # from inheriting the same images while preserving retry safety.
                    _remove_pending_images(session, basket_image_paths)
                _reconcile_session_job_state(session)
                job = self._jobs.get(item.prompt_id)
                if job is None:
                    self._prune_terminal_jobs_locked(reserve=1)
                    job = BridgeJob(
                        job_id=item.prompt_id,
                        session_id=session.session_id,
                        created_at=_timestamp_iso(item.created_at),
                        kind="session_turn",
                        status=item.state.value,
                        prompt_id=item.prompt_id,
                        prompt_sequence=item.sequence,
                    )
                    self._jobs[job.job_id] = job
                idle = not _session_busy(session)

        # An admitted human message takes priority over an automatically
        # activated peer turn. Invalid sends and idempotent replays do not.
        endpoint = getattr(session.agent_session, "chat_endpoint", None)
        if queued.created and endpoint is not None:
            endpoint.interrupt_peer()

        def _start() -> None:
            session.surface.emit_activity(
                ActivityEvent(
                    activity_id=f"prompt-{item.prompt_id}",
                    kind="plan",
                    operation="queue_prompt",
                    display_title="Queued follow-up",
                    status="running" if idle else "queued",
                    summary=f"Prompt {item.sequence} is {'starting' if idle else 'queued'}.",
                )
            )
            if idle:
                self._drain_prompt_queue(session)
            if not queued.created and item.state is PromptState.RUNNING:
                self._schedule_prompt_reconciliation(session, job)

        response_status = item.state.value
        if item.state is PromptState.PENDING:
            response_status = "started" if idle else "queued"
        elif item.state is PromptState.RUNNING:
            response_status = "running"
        return {
            "session_id": session.session_id,
            "job_id": job.job_id,
            "prompt_id": item.prompt_id,
            "queue_sequence": item.sequence,
            "status": response_status,
            "created": queued.created,
        }, _start

    def _chat_queue_list(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        limit = _positive_int_param(
            request.params, "limit", default=100, upper=500, request_id=request.id
        )
        after_sequence = _non_negative_int_param(
            request.params, "after_sequence", default=0, request_id=request.id
        )
        try:
            items = self._prompt_queue.list(
                session_id=session.session_id,
                states=request.params.get("states"),
                limit=limit,
                after_sequence=after_sequence,
            )
        except PromptQueueError as exc:
            raise ProtocolError("prompt_queue_error", str(exc), request_id=request.id) from exc
        return {
            "session_id": session.session_id,
            "items": [_prompt_queue_item_payload(item) for item in items],
            "next_sequence": items[-1].sequence if items else after_sequence,
        }

    def _chat_queue_get(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        prompt_id = _required_str(request.params, "prompt_id", request_id=request.id)
        try:
            item = self._prompt_queue.get(session_id=session.session_id, prompt_id=prompt_id)
        except PromptQueueError as exc:
            raise ProtocolError("prompt_queue_error", str(exc), request_id=request.id) from exc
        if item is None:
            raise ProtocolError(
                "prompt_not_found", "Queued prompt was not found.", request_id=request.id
            )
        return _prompt_queue_item_payload(item, include_preview=True)

    def _chat_queue_delete(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        prompt_id = _required_str(request.params, "prompt_id", request_id=request.id)
        try:
            item = self._prompt_queue.delete_pending(
                session_id=session.session_id, prompt_id=prompt_id
            )
        except PromptQueueError as exc:
            raise ProtocolError("prompt_queue_error", str(exc), request_id=request.id) from exc
        with self._state_lock:
            self._p2_retire(prompt_id=prompt_id)
            job = self._jobs.get(prompt_id)
            if job is not None and job.status == "queued":
                _mark_job_completed(job, status="cancelled", exit_code=130, error="queue_deleted")
        session.surface.emit_activity(
            ActivityEvent(
                activity_id=f"prompt-{prompt_id}",
                kind="plan",
                operation="delete_queued_prompt",
                display_title="Removed queued follow-up",
                status="cancelled",
            )
        )
        return _prompt_queue_item_payload(item)

    def _chat_steer(self, request: ProtocolRequest) -> dict[str, Any]:
        """Add a user message to the running turn, read at its next step.

        This feeds the same steering inbox the TUI uses (``agent/steering.py``).
        The turn delivers it as a durable user message and logs
        ``steer_message_delivered``. Without a running turn there is nothing to
        steer, so the host sends the message with ``chat.send`` instead.
        """
        qualified = "expected_job_id" in request.params
        expected_job_id = request.params.get("expected_job_id")
        if qualified and (
            not isinstance(expected_job_id, str)
            or len(expected_job_id) > 256
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@/-]*", expected_job_id) is None
        ):
            raise ProtocolError(
                "invalid_field",
                "expected_job_id must be a valid identifier.",
                request_id=request.id,
            )
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
            allow_closing=qualified,
        )
        message = _message_param(request.params, request_id=request.id)
        with self._state_lock:
            _reconcile_session_job_state(session)
            job = session.active_job
            # Bind qualified admission to the exact live turn under the same lock
            # that protects cancellation, replacement and the final checkpoint.
            if qualified and (
                self._closed
                or self._sessions.get(session.session_id) is not session
                or session.closed
                or session.close_when_idle
                or _session_transition_pending(session)
                or job is None
                or not job.worker_reserved
                or job.job_id != expected_job_id
                or job.kind != "session_turn"
                or job.status != "running"
                or not job.cancellable
                or job.cancellation_event.is_set()
            ):
                raise ProtocolError(
                    "steer_target_changed",
                    "The intended turn is no longer available for steering.",
                    request_id=request.id,
                )
            if not _job_is_active(job) or job is None:
                raise ProtocolError(
                    "session_idle",
                    "No turn is running to steer; send the message with chat.send.",
                    request_id=request.id,
                )
            if job.kind != "session_turn":
                raise ProtocolError(
                    "session_busy",
                    "The session is running a job that does not take messages.",
                    request_id=request.id,
                )
            inbox = steer_inbox_for(session.agent_session, create=True)
            if inbox is None:
                raise ProtocolError(
                    "steering_unavailable",
                    "This session cannot take messages during a turn.",
                    request_id=request.id,
                )
            dropped_before = inbox.dropped_count()
            queued = inbox.send(message)
            return {
                "session_id": session.session_id,
                "job_id": job.job_id,
                "accepted": True,
                "pending": inbox.pending_count(),
                # Older waiting messages this call pushed out (the inbox keeps the newest 16).
                "dropped": inbox.dropped_count() - dropped_before,
                # The inbox shortens long messages; the turn reads the shortened text.
                "truncated": queued != message,
            }

    def _chat_steer_take(self, request: ProtocolRequest) -> dict[str, Any]:
        """Return the steering messages finished turns did not read, oldest first.

        A turn reads steering only between its steps, so a message can arrive
        after its last step. The bridge holds such messages when the turn ends,
        so a later turn never reads them; the TUI starts them as a turn of their
        own, and this hands them to the host to do the same. A running turn's
        own messages stay with it.
        """
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        with self._state_lock:
            _reconcile_session_job_state(session)
            messages = list(session.unread_steers)
            session.unread_steers.clear()
            if not _session_busy(session):
                inbox = steer_inbox_for(session.agent_session)
                if inbox is not None:
                    messages.extend(inbox.drain())
        return {"session_id": session.session_id, "messages": messages}

    def _feedback_prepare(self, request: ProtocolRequest) -> dict[str, Any]:
        """Build a private report for the user to review; nothing is sent yet.

        The same report the TUI's "Send to Alysis" builds (``feedback_delivery``):
        the redacted description, the engine version and, only when asked, the
        last messages of the session, its recent failure records (stops, model-call
        retries, warnings) plus OS and Python version. A session that is
        not open in this bridge is read from its retained log (``workspace`` and an
        optional ``session_dir`` as in ``session.create``); without a session_id the
        report has no conversation. The exact
        bytes stay in this bridge until ``feedback.send``. ``report`` is that payload as
        an object for the host to show, after the bridge's secret redaction; the bytes
        sent are the redacted ones too.
        """
        params = request.params
        feedback = params.get("feedback")
        if not isinstance(feedback, str):
            raise ProtocolError(
                "invalid_field", "feedback must be a string.", request_id=request.id
            )
        include_diagnostics = _optional_bool(
            params, "include_diagnostics", default=False, request_id=request.id
        )
        session_id = _optional_str(params, "session_id", request_id=request.id)
        with self._state_lock:
            live = self._sessions.get(session_id) if session_id else None
        active_session: Any = None
        if session_id and live is not None and not live.closed:
            session = self._require_session(session_id, request_id=request.id)
            root, active_session = session.root, session.agent_session
        else:
            workspace = _required_str(params, "workspace", request_id=request.id)
            binding = _resolve_workspace(Path(workspace), request_id=request.id)
            root = binding.workspace_context.workspace_root
            if session_id and include_diagnostics:
                active_session = _retained_feedback_session(
                    params, session_id, request_id=request.id
                )
        try:
            prepared = feedback_delivery.prepare_feedback(
                workspace_root=root,
                feedback_text=feedback,
                include_diagnostics=include_diagnostics,
                active_session=active_session,
            )
        except FeedbackReportError as exc:
            raise ProtocolError("feedback_invalid", str(exc), request_id=request.id) from exc
        # Every result passes the bridge's redaction before the host shows it. Send exactly
        # that text, so a span the host showed as hidden never leaves the computer.
        report = json.loads(prepared.body)
        shown = redact_secrets(report)
        if shown != report:
            body = json.dumps(shown, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(body) > feedback_delivery.MAX_REQUEST_BYTES:
                raise ProtocolError(
                    "feedback_invalid",
                    "Report is too large. Turn off diagnostics.",
                    request_id=request.id,
                )
            prepared = feedback_delivery.PreparedFeedback(
                prepared.report_id, prepared.endpoint, body
            )
        with self._state_lock:
            self._prepared_feedback[prepared.report_id] = prepared
            while len(self._prepared_feedback) > MAX_PREPARED_FEEDBACK:
                self._prepared_feedback.popitem(last=False)
        return {
            "report_id": prepared.report_id,
            "report": shown,
            "include_diagnostics": include_diagnostics,
            "signed_in": feedback_delivery.has_alysis_sign_in(),
        }

    def _feedback_send(self, request: ProtocolRequest) -> dict[str, Any]:
        """Send exactly the bytes ``feedback.prepare`` reviewed for this report_id.

        Signed in, the report is tied to the Alysis account; otherwise it goes
        anonymously. A retry with the same report_id is safe: the server returns
        the same receipt and never stores it twice. Each network step waits at most
        15 s. A refusal names its reason (rate limit, sign-in, size) in the error code.
        """
        report_id = _required_str(request.params, "report_id", request_id=request.id)
        with self._state_lock:
            prepared = self._prepared_feedback.get(report_id)
        if prepared is None:
            raise ProtocolError(
                "feedback_not_prepared",
                "This report is no longer prepared. Prepare it again, then send.",
                request_id=request.id,
            )
        try:
            receipt = feedback_delivery.send_feedback(prepared)
        except FeedbackReportError as exc:
            raise ProtocolError(
                _feedback_delivery_code(exc), str(exc), request_id=request.id
            ) from exc
        return {
            "report_id": receipt.report_id,
            "created_at": receipt.created_at,
            "anonymous": receipt.anonymous,
        }

    def _checkpoint_list(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        limit = _positive_int_param(
            request.params, "limit", default=100, upper=500, request_id=request.id
        )
        try:
            ledger = self._change_ledger_for_session(session)
            ledger.ensure_baseline(session.session_id)
            checkpoints = ledger.list(session.session_id, limit=limit)
            review = (
                _checkpoint_review(ledger, checkpoints[0])
                if request.params.get("review") is True and checkpoints
                else None
            )
        except ChangeLedgerError as exc:
            raise ProtocolError("checkpoint_error", str(exc), request_id=request.id) from exc
        return {
            "session_id": session.session_id,
            "checkpoints": [_checkpoint_payload(item) for item in checkpoints],
            **({"review": review} if review is not None else {}),
        }

    def _checkpoint_diff(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        checkpoint_id = _required_str(request.params, "checkpoint_id", request_id=request.id)
        max_bytes = _positive_int_param(
            request.params,
            "max_bytes",
            default=2 * 1024 * 1024,
            upper=16 * 1024 * 1024,
            request_id=request.id,
        )
        try:
            result = self._change_ledger_for_session(session).diff(
                session.session_id, checkpoint_id, max_bytes=max_bytes
            )
        except ChangeLedgerError as exc:
            raise ProtocolError("checkpoint_error", str(exc), request_id=request.id) from exc
        return {"session_id": session.session_id, **result}

    def _checkpoint_revert(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._checkpoint_mutation_session(request)
        checkpoint_id = _required_str(request.params, "checkpoint_id", request_id=request.id)
        only = _chosen_files_param(request.params, request_id=request.id)
        try:
            ledger = self._change_ledger_for_session(session)
            # Who chose the files has seen in the review which ones an undo leaves.
            left_out = (
                ledger.files_left_out(ledger.get(checkpoint_id)) if only is None else LeftOut()
            )
            result = ledger.revert(session.session_id, checkpoint_id, only=only)
        except StaleWorkspaceError as exc:
            raise ProtocolError("stale_workspace", str(exc), request_id=request.id) from exc
        except ChangeLedgerError as exc:
            raise ProtocolError("checkpoint_error", str(exc), request_id=request.id) from exc
        session.surface.emit_activity(
            ActivityEvent(
                activity_id=f"checkpoint-{result.checkpoint_id}",
                kind="edit",
                operation="revert_checkpoint",
                display_title="Reverted agent changes",
                status="succeeded",
                files=tuple(record.path for record in result.changes),
            )
        )
        if any(left_out):
            # The request is answered with an error, so that no app says that all changes are undone.
            raise ProtocolError(
                "checkpoint_files_left",
                _undo_left_files_message(
                    left_out,
                    limit_mb=ledger.max_file_bytes // (1024 * 1024),
                    others_undone=bool(result.changes),
                ),
                request_id=request.id,
            )
        return {"session_id": session.session_id, "checkpoint": _checkpoint_payload(result)}

    def _checkpoint_redo(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._checkpoint_mutation_session(request)
        try:
            result = self._change_ledger_for_session(session).redo(
                session.session_id,
                expected_checkpoint_id=_optional_str(
                    request.params, "expected_checkpoint_id", request_id=request.id
                ),
                only=_chosen_files_param(request.params, request_id=request.id),
            )
        except StaleWorkspaceError as exc:
            raise ProtocolError("stale_workspace", str(exc), request_id=request.id) from exc
        except ChangeLedgerError as exc:
            raise ProtocolError("checkpoint_error", str(exc), request_id=request.id) from exc
        session.surface.emit_activity(
            ActivityEvent(
                activity_id=f"checkpoint-{result.checkpoint_id}",
                kind="edit",
                operation="redo_checkpoint",
                display_title="Restored agent changes",
                status="succeeded",
                files=tuple(record.path for record in result.changes),
            )
        )
        return {"session_id": session.session_id, "checkpoint": _checkpoint_payload(result)}

    def _checkpoint_branch(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        checkpoint_id = _required_str(request.params, "checkpoint_id", request_id=request.id)
        name = _required_str(request.params, "name", request_id=request.id)
        try:
            ref = self._change_ledger_for_session(session).create_branch(
                session.session_id, name, checkpoint_id
            )
        except ChangeLedgerError as exc:
            raise ProtocolError("checkpoint_error", str(exc), request_id=request.id) from exc
        return {
            "session_id": session.session_id,
            "checkpoint_id": checkpoint_id,
            "ref": ref,
        }

    def _session_tasks_get(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        target_session_id = (
            _optional_str(request.params, "target_session_id", request_id=request.id)
            or session.session_id
        )
        try:
            ledger = self._structured_state_for_session(
                session, request_id=request.id
            ).get_task_ledger(session_id=target_session_id)
        except StructuredStateError as exc:
            raise ProtocolError("structured_state_error", str(exc), request_id=request.id) from exc
        return {
            "session_id": session.session_id,
            "target_session_id": target_session_id,
            **ledger.public_payload(),
        }

    def _session_tasks_replace(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        tasks = request.params.get("tasks")
        if not isinstance(tasks, list):
            raise ProtocolError("invalid_field", "tasks must be an array.", request_id=request.id)
        expected_revision = _non_negative_int_param(
            request.params, "expected_revision", default=0, request_id=request.id
        )
        try:
            ledger = self._structured_state_for_session(
                session, request_id=request.id
            ).replace_tasks(
                session_id=session.session_id,
                expected_revision=expected_revision,
                tasks=tasks,
            )
        except TaskRevisionConflict as exc:
            return {
                "session_id": session.session_id,
                "updated": False,
                "conflict": True,
                "current_revision": exc.current_revision,
            }
        except StructuredStateError as exc:
            raise ProtocolError("structured_state_error", str(exc), request_id=request.id) from exc
        session.surface.emit_activity(
            ActivityEvent(
                activity_id=f"tasks-{session.session_id}-{ledger.revision}",
                kind="plan",
                operation="update_task_state",
                display_title="Updated task progress",
                status="succeeded",
                summary=f"Task state revision {ledger.revision} contains {len(ledger.tasks)} item(s).",
            )
        )
        return {
            "session_id": session.session_id,
            "updated": True,
            "conflict": False,
            **ledger.public_payload(),
        }

    def _session_user_questions(self, request: ProtocolRequest) -> dict[str, Any]:
        from ..user_questions import question_broker

        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        job_id = _required_str(request.params, "job_id", request_id=request.id)
        job = session.active_job or (
            session.last_job if request.method == "session.userQuestions.get" else None
        )
        broker = question_broker(session.surface)
        if broker is None or job is None or job.job_id != job_id:
            raise ProtocolError(
                "question_unavailable",
                "This question no longer belongs to the active turn.",
                request_id=request.id,
            )
        if request.method != "session.userQuestions.get":
            if not _job_is_active(job) or job.cancellation_event.is_set():
                raise ProtocolError(
                    "question_unavailable", "This turn has ended.", request_id=request.id
                )
            identifier = _required_str(request.params, "request_id", request_id=request.id)
            try:
                accepted = (
                    broker.touch(identifier)
                    if request.method.endswith(".touch")
                    else broker.submit(identifier, request.params.get("answers"))
                )
            except (ValueError, TypeError) as exc:
                raise ProtocolError("invalid_answer", str(exc), request_id=request.id) from exc
            if not accepted:
                raise ProtocolError(
                    "question_expired", "This question has already ended.", request_id=request.id
                )
        if _job_is_active(job):
            # The host asks for questions to show them.
            broker.shown()
        questions = broker.snapshots(finished=not _job_is_active(job))
        for question in questions:
            # Hosts know four states, and refuse the whole reply for another one. A question that
            # a message closed has ended for them like a stopped one.
            if question["status"] == "dismissed":
                question["status"] = "cancelled"
        return {"session_id": session.session_id, "job_id": job_id, "questions": questions}

    def _session_questions_create(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        questions = request.params.get("questions")
        if not isinstance(questions, list):
            raise ProtocolError(
                "invalid_field", "questions must be an array.", request_id=request.id
            )
        idempotency_key = _required_str(request.params, "idempotency_key", request_id=request.id)
        expires_in = request.params.get("expires_in_seconds", 3600.0)
        try:
            result = self._structured_state_for_session(
                session, request_id=request.id
            ).create_question_set(
                session_id=session.session_id,
                idempotency_key=idempotency_key,
                questions=questions,
                expires_in_seconds=expires_in,
            )
        except QuestionIdempotencyConflict as exc:
            raise ProtocolError(
                "question_idempotency_conflict", str(exc), request_id=request.id
            ) from exc
        except StructuredStateError as exc:
            raise ProtocolError("structured_state_error", str(exc), request_id=request.id) from exc
        payload = result.question_set.public_payload()
        if result.created:
            session.surface.emit_activity(
                ActivityEvent(
                    activity_id=f"questions-{result.question_set.question_set_id}",
                    kind="plan",
                    operation="ask_structured_question",
                    display_title="Waiting for your decision",
                    status="blocked",
                    summary=f"Alysis Code needs {len(result.question_set.questions)} decision(s) to continue.",
                )
            )
        return {"session_id": session.session_id, "created": result.created, **payload}

    def _session_questions_get(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        question_set_id = _required_str(request.params, "question_set_id", request_id=request.id)
        try:
            item = self._structured_state_for_session(
                session, request_id=request.id
            ).get_question_set(
                session_id=session.session_id,
                question_set_id=question_set_id,
            )
        except StructuredStateError as exc:
            raise ProtocolError("structured_state_error", str(exc), request_id=request.id) from exc
        if item is None:
            raise ProtocolError(
                "question_not_found", "Question set was not found.", request_id=request.id
            )
        return {"session_id": session.session_id, **item.public_payload()}

    def _session_questions_list(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        statuses = request.params.get("statuses")
        if statuses is not None and not isinstance(statuses, list):
            raise ProtocolError(
                "invalid_field", "statuses must be an array.", request_id=request.id
            )
        limit = _positive_int_param(
            request.params, "limit", default=50, upper=200, request_id=request.id
        )
        try:
            items = self._structured_state_for_session(
                session, request_id=request.id
            ).list_question_sets(
                session_id=session.session_id,
                statuses=statuses,
                limit=limit,
            )
        except StructuredStateError as exc:
            raise ProtocolError("structured_state_error", str(exc), request_id=request.id) from exc
        return {
            "session_id": session.session_id,
            "question_sets": [item.public_payload() for item in items],
            "count": len(items),
        }

    def _session_questions_answer(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        question_set_id = _required_str(request.params, "question_set_id", request_id=request.id)
        answers = request.params.get("answers")
        if not isinstance(answers, dict):
            raise ProtocolError(
                "invalid_field", "answers must be an object.", request_id=request.id
            )
        state = self._structured_state_for_session(session, request_id=request.id)
        try:
            lease = state.claim_question_set(
                session_id=session.session_id,
                question_set_id=question_set_id,
                resolver_id=f"bridge:{request.id}",
                lease_seconds=30.0,
            )
            if lease is None:
                raise ProtocolError(
                    "question_busy",
                    "Question set is being resolved by another client.",
                    request_id=request.id,
                )
            try:
                answered = state.answer_question_set(
                    session_id=session.session_id,
                    question_set_id=question_set_id,
                    lease_token=lease.lease_token,
                    answers=answers,
                )
            except Exception:
                with suppress(StructuredStateError):
                    state.release_question_set(
                        session_id=session.session_id,
                        question_set_id=question_set_id,
                        lease_token=lease.lease_token,
                    )
                raise
        except ProtocolError:
            raise
        except QuestionNotFound as exc:
            raise ProtocolError("question_not_found", str(exc), request_id=request.id) from exc
        except QuestionStateError as exc:
            raise ProtocolError("question_state_error", str(exc), request_id=request.id) from exc
        except StructuredStateError as exc:
            raise ProtocolError("structured_state_error", str(exc), request_id=request.id) from exc
        session.surface.emit_activity(
            ActivityEvent(
                activity_id=f"questions-{question_set_id}",
                kind="plan",
                operation="answer_structured_question",
                display_title="Decision received",
                status="succeeded",
            )
        )
        return {"session_id": session.session_id, **answered.public_payload()}

    def _session_questions_cancel(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        question_set_id = _required_str(request.params, "question_set_id", request_id=request.id)
        try:
            cancelled = self._structured_state_for_session(
                session, request_id=request.id
            ).cancel_question_set(
                session_id=session.session_id,
                question_set_id=question_set_id,
            )
        except QuestionNotFound as exc:
            raise ProtocolError("question_not_found", str(exc), request_id=request.id) from exc
        except QuestionStateError as exc:
            raise ProtocolError("question_state_error", str(exc), request_id=request.id) from exc
        except StructuredStateError as exc:
            raise ProtocolError("structured_state_error", str(exc), request_id=request.id) from exc
        return {"session_id": session.session_id, **cancelled.public_payload()}

    def _structured_state_for_session(
        self, session: BridgeSession, *, request_id: RequestId
    ) -> DurableStructuredState:
        if session.structured_state is None:
            try:
                session.structured_state = self._structured_state_factory(
                    owner_id="alysis-ide-bridge-v1",
                    workspace_root=session.root,
                )
            except StructuredStateError as exc:
                raise ProtocolError(
                    "structured_state_unavailable", str(exc), request_id=request_id
                ) from exc
        return session.structured_state

    def _managed_browser_for_session(
        self, session: BridgeSession, *, request_id: RequestId
    ) -> ManagedBrowserService:
        if not session.managed_browser_enabled:
            raise ProtocolError(
                "managed_browser_disabled",
                "The host disabled the engine's browser for this session.",
                request_id=request_id,
            )
        if session.managed_browser is None:
            try:
                session.managed_browser = self._managed_browser_factory(workspace_root=session.root)
            except BrowserError as exc:
                raise ProtocolError(
                    "managed_browser_unavailable", str(exc), request_id=request_id
                ) from exc
        return session.managed_browser

    def _checkpoint_mutation_session(self, request: ProtocolRequest) -> BridgeSession:
        self._require_workspace_trusted(request)
        self._require_confirmation(request)
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        with self._state_lock:
            _reconcile_session_job_state(session)
            if _session_busy(session):
                raise ProtocolError(
                    "session_busy",
                    "Checkpoint changes require an idle session.",
                    request_id=request.id,
                )
        return session

    def _change_ledger_for_session(self, session: BridgeSession) -> ChangeLedger:
        if session.change_ledger is None:
            session.change_ledger = ChangeLedger(session.root)
        return session.change_ledger

    def _run_start(self, request: ProtocolRequest) -> tuple[dict[str, Any], Callable[[], None]]:
        params = dict(request.params)
        _reject_unsupported_run_start_fields(params, request_id=request.id)
        if "message" not in params and "instruction" in params:
            params["message"] = params["instruction"]
        explicit_session_id = "session_id" in params
        created_session: BridgeSession | None = None
        run_start_fingerprint: str | None = None
        if explicit_session_id:
            session_options = sorted(set(params) & (RUN_START_SESSION_FIELDS - {"session_id"}))
            if session_options:
                raise ProtocolError(
                    "unsupported_turn_option",
                    "run.start with an existing session only accepts turn params; use session.setMode, session.setModel, session.setStream, or session.setActiveWorkdir for live session changes.",
                    request_id=request.id,
                )
        else:
            raw_idempotency_key = params.get("idempotency_key")
            if raw_idempotency_key is not None and not isinstance(raw_idempotency_key, str):
                raise ProtocolError(
                    "invalid_field", "idempotency_key must be a string.", request_id=request.id
                )
            idempotency_key = str(raw_idempotency_key or uuid.uuid4().hex).strip()
            params["idempotency_key"] = idempotency_key
            binding = _resolve_workspace(
                Path(str(params.get("workspace") or ".")), request_id=request.id
            )
            workspace_root = binding.workspace_context.workspace_root
            session_id = _run_start_session_id(workspace_root, idempotency_key)
            run_start_fingerprint = _run_start_request_fingerprint(
                workspace_root=workspace_root,
                params=params,
            )
            create_params = {
                key: value for key, value in params.items() if key in RUN_START_SESSION_FIELDS
            }
            with self._state_lock:
                existing = self._sessions.get(session_id)
                if existing is not None and existing.closed:
                    self._remove_session_locked(session_id)
                    existing = None
            if existing is None:
                create_params["session_id"] = session_id
                create_request = ProtocolRequest(
                    id=request.id,
                    method="session.create",
                    params=create_params,
                    protocol_version=request.protocol_version,
                )
                created = self._session_create(create_request)
                params["session_id"] = created["session_id"]
                with self._state_lock:
                    created_session = self._sessions.get(created["session_id"])
            else:
                params["session_id"] = existing.session_id
        turn_params = {key: value for key, value in params.items() if key in RUN_START_TURN_FIELDS}
        turn_params["session_id"] = params["session_id"]
        chat_request = ProtocolRequest(
            id=request.id,
            method="chat.send",
            params=turn_params,
            protocol_version=request.protocol_version,
        )
        try:
            return self._chat_send(
                chat_request,
                run_start_fingerprint=run_start_fingerprint,
                ack_request=request,
            )
        except Exception:
            if created_session is not None:
                self._close_session(created_session)
                with self._state_lock:
                    self._sessions.pop(created_session.session_id, None)
                    self._event_buffers.pop(created_session.session_id, None)
                    self._event_dropped_counts.pop(created_session.session_id, None)
                    self._published_event_sequences.pop(created_session.session_id, None)
                    self._trace_view_floors.pop(created_session.session_id, None)
            raise

    def _schedule_prompt_reconciliation(
        self,
        session: BridgeSession,
        job: BridgeJob,
    ) -> None:
        """Observe a replayed live lease without ever executing it twice.

        A replacement bridge can receive the same durable ``run.start`` while
        the previous bridge's lease is still live. Polling the queue lets this
        bridge mirror a terminal result or reclaim an expired lease. The queue
        lease and durable turn-start marker remain the execution fence.
        """

        with self._state_lock:
            if job.prompt_reconciliation_started:
                return
            job.prompt_reconciliation_started = True

        def _finish_reconciliation() -> None:
            with self._state_lock:
                job.prompt_reconciliation_started = False

        def _reconcile() -> None:
            if self._closed or session.closed:
                _finish_reconciliation()
                return
            try:
                item = self._prompt_queue.get(
                    session_id=session.session_id,
                    prompt_id=job.prompt_id or job.job_id,
                )
            except PromptQueueError:
                _finish_reconciliation()
                return
            if item is None:
                _finish_reconciliation()
                return
            if item.state in {
                PromptState.COMPLETED,
                PromptState.CANCELLED,
                PromptState.FAILED,
            }:
                receipt = None
                if (
                    item.state is PromptState.COMPLETED
                    and job.observed_inherited_execution
                    and job.session_id == session.session_id
                    and job.prompt_id == item.prompt_id
                    and job.prompt_sequence == item.sequence
                ):
                    with suppress(PromptQueueError):
                        receipt = self._prompt_queue.completed_historical_verification(
                            session_id=session.session_id,
                            prompt_id=item.prompt_id,
                            sequence=item.sequence,
                        )
                with self._state_lock:
                    job.historical_verification = receipt
                    status = item.state.value
                    _mark_job_completed(
                        job,
                        status=status,
                        exit_code=0 if item.state is PromptState.COMPLETED else 1,
                        error=item.error_code,
                    )
                    _reconcile_session_job_state(session)
                    job.prompt_reconciliation_started = False
                self._drain_prompt_queue(session)
                return
            try:
                reclaimable = self._prompt_queue.is_reclaimable(
                    session_id=session.session_id,
                    prompt_id=item.prompt_id,
                )
            except PromptQueueError:
                _finish_reconciliation()
                return
            if reclaimable:
                with self._state_lock:
                    if _session_transition_pending(session) or (
                        session.active_job is not None and session.active_job.worker_reserved
                    ):
                        job.prompt_reconciliation_started = False
                        return
                    if session.active_job is job:
                        session.active_job = None
                    job.status = "queued"
                    job.prompt_reconciliation_started = False
                self._drain_prompt_queue(session)
                return
            timer = threading.Timer(1.0, _reconcile)
            timer.daemon = True
            timer.start()

        _reconcile()

    def _resume_prompt_queue(self, session: BridgeSession) -> None:
        """Attach a replacement session to a live inherited queue lease."""

        try:
            running = self._prompt_queue.list(
                session_id=session.session_id,
                states=[PromptState.RUNNING],
                limit=2,
            )
        except PromptQueueError as exc:
            session.surface.emit_error("prompt_queue_recovery_failed", str(exc), False)
            return
        if not running:
            self._drain_prompt_queue(session)
            return
        item = running[0]
        with self._state_lock:
            if (
                _session_transition_pending(session)
                or session.closed
                or session.close_when_idle
                or (session.active_job is not None and session.active_job.worker_reserved)
            ):
                return
            job = self._jobs.get(item.prompt_id)
            if job is None:
                self._prune_terminal_jobs_locked(reserve=1)
                job = BridgeJob(
                    job_id=item.prompt_id,
                    session_id=session.session_id,
                    created_at=_timestamp_iso(item.created_at),
                    kind="session_turn",
                )
                self._jobs[job.job_id] = job
            job.status = "running"
            job.prompt_id = item.prompt_id
            job.prompt_sequence = item.sequence
            job.prompt_lease_expires_at = item.lease_expires_at
            job.observed_inherited_execution = (
                job.session_id == session.session_id and item.execution_started_at is not None
            )
            session.active_job = job
        self._schedule_prompt_reconciliation(session, job)

    def _drain_prompt_queue(self, session: BridgeSession) -> None:
        while True:
            with self._state_lock:
                _reconcile_session_job_state(session)
                if (
                    self._closed
                    or session.closed
                    or session.close_when_idle
                    or session.mutation_in_progress
                    or _session_busy(session)
                ):
                    return
                try:
                    lease = self._prompt_queue.claim_next(
                        session_id=session.session_id,
                        owner_id=self._prompt_queue_owner_id,
                        lease_seconds=DEFAULT_LEASE_SECONDS,
                    )
                except PromptQueueError as exc:
                    session.surface.emit_error("prompt_queue_claim_failed", str(exc), False)
                    return
                if lease is None:
                    return
                item = lease.item
                job = self._jobs.get(item.prompt_id)
                if job is None:
                    self._prune_terminal_jobs_locked(reserve=1)
                    job = BridgeJob(
                        job_id=item.prompt_id,
                        session_id=session.session_id,
                        created_at=_timestamp_iso(item.created_at),
                        kind="session_turn",
                    )
                    self._jobs[job.job_id] = job
                job.status = "queued"
                job.prompt_id = item.prompt_id
                job.prompt_sequence = item.sequence
                job.prompt_lease_token = lease.lease_token
                job.prompt_lease_expires_at = lease.expires_at
                job.unattended = item.payload.get("unattended") is True
                session.active_job = job

            payload = item.payload
            message = payload.get("message")
            image_paths = payload.get("image_paths", [])
            basket_image_paths = payload.get("basket_image_paths", [])
            context_prompt = payload.get("context_prompt", "")
            host_context = payload.get("host_context", [])
            kept_host_context = payload.get("kept_host_context", [])
            kept_host_moments = payload.get("kept_host_moments", [])
            host_context_after = payload.get("host_context_after") is True
            try:
                task_relation = _task_relation_param(session, payload, message, request_id=None)
                valid_task_relation = True
            except ProtocolError:
                task_relation = None
                valid_task_relation = False
            try:
                queued_grant = OwnComputerGrant.from_payload(payload.get("own_computer_grant"))
                valid_grant = True
            except PersonRequestError:
                queued_grant = None
                valid_grant = False
            if (
                not valid_task_relation
                or not valid_grant
                or not isinstance(message, str)
                or not isinstance(context_prompt, str)
                or not _is_string_list(host_context)
                or not _is_string_list(kept_host_context)
                or not _is_string_list(kept_host_moments)
                or not _is_string_list(image_paths)
                or not _is_string_list(basket_image_paths)
            ):
                with suppress(PromptQueueError):
                    self._prompt_queue.fail(
                        session_id=session.session_id,
                        prompt_id=item.prompt_id,
                        lease_token=lease.lease_token,
                        error_code="invalid_payload",
                    )
                with self._state_lock:
                    _mark_job_completed(
                        job, status="failed", exit_code=1, error="invalid_queue_payload"
                    )
                    _reconcile_session_job_state(session)
                session.surface.emit_error(
                    "invalid_queue_payload", "Queued prompt data was invalid.", False
                )
                self._p2_retire(prompt_id=item.prompt_id)
                continue

            if _prompt_completed_in_store(session, item.prompt_id):
                try:
                    self._prompt_queue.complete(
                        session_id=session.session_id,
                        prompt_id=item.prompt_id,
                        lease_token=lease.lease_token,
                    )
                except PromptQueueError as exc:
                    session.surface.emit_error("prompt_queue_reconcile_failed", str(exc), False)
                    return
                with self._state_lock:
                    _mark_job_completed(job, status="completed", exit_code=0)
                    _reconcile_session_job_state(session)
                session.surface.emit_activity(
                    ActivityEvent(
                        activity_id=f"prompt-{item.prompt_id}",
                        kind="plan",
                        operation="reconcile_prompt",
                        display_title="Recovered completed work",
                        status="succeeded",
                    )
                )
                self._p2_retire(prompt_id=item.prompt_id)
                continue

            if item.execution_started_at is not None or _prompt_started_in_store(
                session, item.prompt_id
            ):
                # A prior process durably crossed the execution boundary but
                # never recorded completion. Retrying automatically could
                # duplicate shell/network side effects, so fail closed and let
                # the user explicitly retry with a fresh prompt.
                with suppress(PromptQueueError):
                    self._prompt_queue.fail(
                        session_id=session.session_id,
                        prompt_id=item.prompt_id,
                        lease_token=lease.lease_token,
                        error_code="interrupted_indeterminate",
                    )
                with self._state_lock:
                    _mark_job_completed(
                        job,
                        status="failed",
                        exit_code=1,
                        error="interrupted_indeterminate",
                    )
                    _reconcile_session_job_state(session)
                session.surface.emit_activity(
                    ActivityEvent(
                        activity_id=f"prompt-{item.prompt_id}",
                        kind="plan",
                        operation="recover_prompt",
                        display_title="Interrupted work needs review",
                        status="failed",
                        summary="Automatic retry was stopped to avoid duplicate side effects.",
                    )
                )
                session.surface.emit_warning(
                    f"prompt_recovery_stopped {item.prompt_id} reason=interrupted_indeterminate"
                )
                self._p2_retire(prompt_id=item.prompt_id)
                continue

            thread = self._make_job_thread(
                session,
                job,
                target=self._run_session_turn,
                args=(
                    session,
                    job,
                    message,
                    list(image_paths),
                    list(basket_image_paths),
                    context_prompt,
                    lease,
                ),
                kwargs={
                    "skill": payload.get("skill"),
                    **(
                        {"peer_message_id": payload["peer_message_id"]}
                        if "peer_message_id" in payload
                        else {}
                    ),
                    "memory_scope": payload.get("memory_scope"),
                    "project_folders": payload.get("project_folders"),
                    "task_relation": task_relation,
                    **({"host_context": list(host_context)} if host_context else {}),
                    **({"kept_host_context": list(kept_host_context)} if kept_host_context else {}),
                    **({"kept_host_moments": list(kept_host_moments)} if kept_host_moments else {}),
                    **({"host_context_after": True} if host_context_after else {}),
                    **({"own_computer_grant": queued_grant} if queued_grant else {}),
                    **(
                        {"owl_setup_request": payload["owl_setup_request"]}
                        if isinstance(payload.get("owl_setup_request"), dict)
                        else {}
                    ),
                    **(
                        {"owl_call": payload["owl_call"]}
                        if isinstance(payload.get("owl_call"), dict)
                        else {}
                    ),
                    **({"owl_full_access": True} if payload.get("owl_full_access") is True else {}),
                    **(
                        {"explicit_plugin_skill": payload["explicit_plugin_skill"]}
                        if "explicit_plugin_skill" in payload
                        else {}
                    ),
                },
                name=f"alysis-ide-{job.job_id}",
                daemon=True,
            )
            if self._start_job_thread(session, job, thread):
                return
            with suppress(PromptQueueError):
                self._prompt_queue.fail(
                    session_id=session.session_id,
                    prompt_id=item.prompt_id,
                    lease_token=lease.lease_token,
                    error_code="job_start_failed",
                )
            self._p2_retire(prompt_id=item.prompt_id)
            # The failed claim is terminal, so keep draining later prompts rather
            # than leaving the session idle until the original lease expires.
            continue

    def _run_session_turn(
        self,
        session: BridgeSession,
        job: BridgeJob,
        message: str,
        image_paths: list[str],
        basket_image_paths: list[str],
        context_prompt: str = "",
        prompt_lease: PromptLease | None = None,
        *,
        skill: dict[str, str] | None = None,
        explicit_plugin_skill: dict[str, str] | None = None,
        memory_scope: dict[str, Any] | None = None,
        project_folders: list[str] | None = None,
        task_relation: str | None = None,
        peer_message_id: str | None = None,
        host_context: list[str] | None = None,
        kept_host_context: list[str] | None = None,
        kept_host_moments: list[str] | None = None,
        host_context_after: bool = False,
        own_computer_grant: OwnComputerGrant | None = None,
        owl_setup_request: dict[str, Any] | None = None,
        owl_call: dict[str, Any] | None = None,
        owl_full_access: bool = False,
    ) -> None:
        session.surface.with_job(job.job_id)
        if peer_message_id is None:
            session.agent_session.memory_scope = memory_scope
            session.agent_session.project_folders = project_folders or []
        # Set for every turn, so a grant never outlives the prompt it came with.
        session.agent_session.own_computer_grant = (
            own_computer_grant if peer_message_id is None else None
        )
        # And for the person's request that the owl set itself up: a peer's turn never is one.
        session.agent_session.owl_setup_request = (
            owl_setup_request if peer_message_id is None else None
        )
        # The same for the live call the turn is on: a peer's turn is never read aloud.
        session.agent_session.owl_call = owl_call if peer_message_id is None else None
        # And for the person's Full access: a peer's turn never runs on it.
        session.agent_session.owl_full_access = owl_full_access and peer_message_id is None
        heartbeat_stop = threading.Event()
        heartbeat_lost = threading.Event()
        heartbeat: threading.Thread | None = None
        checkpoint_supported = _checkpointing_supported(session)
        turn_touched_paths: set[str] = set()
        turn_files: TurnFiles | None = None
        previous_outcome = getattr(session.agent_session, "last_turn_outcome", None)

        def turn_outcome_fields(exit_code: int, reason: str = "completed") -> dict[str, Any]:
            current = getattr(session.agent_session, "last_turn_outcome", None)
            # Rejected input and failures before run_turn must not reuse a
            # prior accepted task's verdict or attribute its identity here.
            fields = task_outcome_fields(
                None if current is previous_outcome else current,
                exit_code=exit_code,
                reason=reason,
            )
            outcome = fields["task_outcome"]
            if reason == "cancelled":
                outcome.update(
                    outcome="cancelled", verified_success=False, reason=reason, exit_code=exit_code
                )
            elif exit_code != 0 and outcome["outcome"] in {
                "verified_success",
                "completed_unverified",
            }:
                outcome.update(
                    outcome="incomplete", verified_success=False, reason=reason, exit_code=exit_code
                )
            fields["verified_success"] = outcome["verified_success"]
            return fields

        try:
            if prompt_lease is not None:
                self._prompt_queue.mark_execution_started(
                    session_id=session.session_id,
                    prompt_id=prompt_lease.item.prompt_id,
                    lease_token=prompt_lease.lease_token,
                )
                heartbeat = threading.Thread(
                    target=self._prompt_lease_heartbeat,
                    args=(session, job, prompt_lease, heartbeat_stop, heartbeat_lost),
                    name=f"alysis-lease-{job.job_id}",
                    daemon=True,
                )
                heartbeat.start()
            edit_context = (
                session.surface.observe_committed_edits(session.root)
                if isinstance(session.surface, ProtocolEventSurface)
                else nullcontext()
            )
            with edit_context:
                with self._state_lock:
                    _mark_job_running(job)
                self._apply_plan_limits(session.agent_session)
                started_recorded = _append_prompt_store_event(
                    session, "ide_prompt_started", job.prompt_id
                )
                if checkpoint_supported and not started_recorded:
                    raise RuntimeError("Could not persist the prompt execution marker.")
                session.surface.emit_info(f"job_started {job.job_id}")
                session.surface.emit_activity(
                    ActivityEvent(
                        activity_id=f"prompt-{job.prompt_id or job.job_id}",
                        kind="plan",
                        operation="execute_prompt",
                        display_title="Working on request",
                        status="running",
                    )
                )
                session.turn_files = TurnFiles()
                if checkpoint_supported and session.checkpoint_guard is None:
                    # Alternate session implementations without a dispatch hook still
                    # need an eager baseline. Production sessions prepare it lazily,
                    # before the first tool; text-only replies never need Git storage.
                    _prepare_change_ledger_with_deadline(session)
                _check_job_cancelled(job)
                turn_files = session.turn_files
                cumulative_touched = getattr(
                    session.agent_session, "workspace_touched_paths", set()
                )
                tracker = _TurnTouchedPathSet(
                    cumulative_touched if isinstance(cumulative_touched, set) else (),
                    on_touched=lambda paths: _note_touched_files(session, turn_files, paths),
                )
                session.agent_session.workspace_touched_paths = tracker
                turn_touched_paths = tracker.recorded
                # Captured files, diagnostics and terminal output are context,
                # never the accepted instruction or its durable task identity.
                # Keep their untrusted wrapper in the existing per-turn channel.
                context_messages = [context_prompt] if context_prompt.strip() else []
                # What the host added to the person's message (the time, recalled passages,
                # notes) is context in the same channel, never the request.
                added = host_context_message(list(host_context or []))
                if added and not host_context_after:
                    context_messages.insert(0, added)
                # After the conversation instead, where dropping it at the next message changes
                # nothing that came before, so the provider's cache of the conversation holds.
                session.agent_session.turn_context_after = added if host_context_after else None
                # What the host allows to stay joins the conversation where it is sent and stays
                # there, so later requests start the same way; parts the conversation already
                # holds are not repeated.
                # A message of another chat brings nothing of the host's, so it takes nothing away.
                conversation = getattr(session.agent_session, "messages", None) or []
                if peer_message_id is None and drop_outdated_context(
                    conversation, kept_host_context or []
                ):
                    session.agent_session.store.append("turn_context_dropped", {})
                session.agent_session.kept_turn_context = kept_turn_context(
                    list(kept_host_context or []),
                    kept_context_digests(conversation),
                    kept_host_moments or [],
                )
                if explicit_plugin_skill is not None:
                    if skill is not None:
                        plugin_projection.fail()
                    context_messages.append(
                        self._p2_admit(session, job, explicit_plugin_skill, message)
                    )
                if skill is not None:
                    # Resolve against this session's effective, plugin-filtered registry again
                    # after queue recovery. Instructions never become permanent chat messages.
                    context_messages.append(skill_context_message(session.agent_session, skill))
                    session.surface.emit_activity(
                        ActivityEvent(
                            activity_id=f"skill-{job.prompt_id or job.job_id}",
                            kind="read",
                            operation="skill_invoke",
                            display_title=f"Using {skill['name']}",
                            status="succeeded",
                        )
                    )
                with github_argument_scope(
                    session.github_repository_policy is not None
                    and session.github_repository_policy.mode == "allow_list"
                ):
                    if peer_message_id is not None:
                        endpoint = getattr(session.agent_session, "chat_endpoint", None)
                        if endpoint is None:
                            raise RuntimeError("Peer messaging is unavailable for this session.")
                        exit_code = int(
                            endpoint.run_peer_turn(
                                peer_message_id,
                                cancellation_token=BridgeCancellationToken(job),
                            )
                            or 0
                        )
                    elif image_paths:
                        exit_code = int(
                            _run_agent_turn_with_optional_cancellation(
                                session.agent_session,
                                message,
                                image_paths=image_paths,
                                ephemeral_user_messages=context_messages,
                                task_relation=task_relation,
                                cancellation_token=BridgeCancellationToken(job),
                            )
                            or 0
                        )
                    else:
                        exit_code = int(
                            _run_agent_turn_with_optional_cancellation(
                                session.agent_session,
                                message,
                                ephemeral_user_messages=context_messages,
                                task_relation=task_relation,
                                cancellation_token=BridgeCancellationToken(job),
                            )
                            or 0
                        )
            if heartbeat_lost.is_set():
                raise PromptLeaseLost("Prompt lease is no longer valid.")
            with self._state_lock:
                # Serialize the final cancellation checkpoint with session.cancel's
                # transition.  Otherwise Stop can set cancellation_requested after
                # the checkpoint but before this completion write, allowing a late
                # success to overwrite the accepted cancellation request.
                _check_job_cancelled(job)
                job.cancellable = False
                outcome_fields = turn_outcome_fields(exit_code)
                if not checkpoint_supported:
                    # Lightweight protocol test/fallback sessions (and sensitive
                    # host-context sessions) do not own a durable SessionStore.
                    # Preserve the historical observable completion timing while
                    # the queue transaction settles immediately afterward.
                    _mark_job_completed(
                        job, status="completed", exit_code=exit_code, result=outcome_fields
                    )
            checkpoint = self._capture_turn_checkpoint(
                session, job, message="IDE chat turn", paths=turn_touched_paths
            )
            if checkpoint is not None:
                shared = turn_files.shared & turn_touched_paths if turn_files is not None else set()
                changed_files = sorted({record.path for record in checkpoint.changes} | shared)
            elif turn_files is not None and turn_files.nothing_changed:
                changed_files = []
            else:
                changed_files = sorted(turn_touched_paths)
            completed_recorded = _append_prompt_store_event(
                session,
                "ide_prompt_completed",
                job.prompt_id,
                checkpoint_id=checkpoint.checkpoint_id if checkpoint is not None else None,
            )
            if checkpoint_supported and not completed_recorded:
                raise RuntimeError("Could not persist the prompt completion marker.")
            heartbeat_stop.set()
            if heartbeat is not None:
                heartbeat.join(timeout=1.0)
            if prompt_lease is not None:
                receipt = None
                if (
                    exit_code == 0
                    and getattr(session.agent_session, "last_turn_outcome", None)
                    is not previous_outcome
                    and completed_recorded
                ):
                    receipt = _historical_verification_receipt(outcome_fields["task_outcome"])
                # The time may have run out while the computer slept after the last renewal.
                self._prompt_queue.renew(
                    session_id=session.session_id,
                    prompt_id=prompt_lease.item.prompt_id,
                    lease_token=prompt_lease.lease_token,
                )
                self._prompt_queue.complete(
                    session_id=session.session_id,
                    prompt_id=prompt_lease.item.prompt_id,
                    lease_token=prompt_lease.lease_token,
                    **({"historical_verification": receipt} if receipt is not None else {}),
                )
            with self._state_lock:
                _mark_job_completed(
                    job,
                    status="completed",
                    exit_code=exit_code,
                    result={
                        **outcome_fields,
                        "checkpoint_id": (
                            checkpoint.checkpoint_id if checkpoint is not None else None
                        ),
                        "changed_files": changed_files,
                        "omitted_paths": (
                            list(checkpoint.omitted_paths) if checkpoint is not None else []
                        ),
                        "non_revertible_paths": (
                            list(checkpoint.non_revertible_paths) if checkpoint is not None else []
                        ),
                        "fully_revertible": bool(
                            checkpoint is not None and not checkpoint.non_revertible_paths
                        ),
                    },
                )
                if basket_image_paths:
                    _remove_pending_images(session, basket_image_paths)
                _reconcile_session_job_state(session)
            session.surface.emit_activity(
                ActivityEvent(
                    activity_id=f"prompt-{job.prompt_id or job.job_id}",
                    kind="plan",
                    operation="execute_prompt",
                    display_title=(
                        "Request verified"
                        if outcome_fields["verified_success"]
                        else "Request finished · unverified"
                    ),
                    status=(
                        "succeeded"
                        if outcome_fields["verified_success"]
                        else "completed_unverified"
                    ),
                    metadata={
                        "task_outcome": outcome_fields["task_outcome"]["outcome"],
                        "verified_success": outcome_fields["verified_success"],
                    },
                    summary=(
                        f"Checkpoint {checkpoint.checkpoint_id[:8]} recorded."
                        if checkpoint is not None
                        else None
                    ),
                    files=tuple(changed_files),
                )
            )
            session.surface.emit_info(f"job_{job.status} {job.job_id} exit_code={exit_code}")
        except BridgeCancellationError as e:
            error_message_text = _redact_bridge_error(e.reason or "cancelled_by_user")
            self._capture_turn_checkpoint(
                session, job, message="IDE chat turn (failed)", paths=turn_touched_paths
            )
            heartbeat_stop.set()
            if heartbeat is not None:
                heartbeat.join(timeout=1.0)
            if prompt_lease is not None:
                with suppress(PromptQueueError):
                    self._prompt_queue.cancel_claimed(
                        session_id=session.session_id,
                        prompt_id=prompt_lease.item.prompt_id,
                        lease_token=prompt_lease.lease_token,
                    )
            with self._state_lock:
                _mark_job_completed(
                    job,
                    status="cancelled",
                    exit_code=130,
                    error=error_message_text,
                    result=turn_outcome_fields(130, "cancelled"),
                )
                _reconcile_session_job_state(session)
            session.surface.emit_warning(f"job_cancelled {job.job_id} reason={error_message_text}")
        except Exception as e:  # noqa: BLE001
            self._capture_turn_checkpoint(
                session, job, message="IDE chat turn (failed)", paths=turn_touched_paths
            )
            heartbeat_stop.set()
            if heartbeat is not None:
                heartbeat.join(timeout=1.0)
            with self._state_lock:
                # A failure observed after an accepted Stop is reported as that
                # cancellation. A lost prompt lease also sets the cancellation
                # event, but it remains an execution failure.
                cancelled = (
                    job.cancellation_event.is_set()
                    and not heartbeat_lost.is_set()
                    and not isinstance(e, PromptLeaseLost)
                )
                deadline = getattr(session.agent_session, "execution_deadline", None)
                p2_deadline = explicit_plugin_skill is not None and (
                    isinstance(e, DeadlineExhausted)
                    or (deadline is not None and deadline.is_exhausted())
                )
                p2_reason = (
                    "cancelled"
                    if cancelled
                    else "deadline_exhausted"
                    if p2_deadline
                    else "terminal_error"
                )
                p2_exit = 130 if cancelled else BUDGET_STOP_EXIT_CODE if p2_deadline else 1
                safe_error = _redact_bridge_error(
                    (job.cancellation_reason or "cancelled_by_user")
                    if cancelled
                    else "run deadline exhausted during plugin skill admission"
                    if p2_deadline
                    else e
                )
            if prompt_lease is not None:
                with suppress(PromptQueueError):
                    if cancelled:
                        self._prompt_queue.cancel_claimed(
                            session_id=session.session_id,
                            prompt_id=prompt_lease.item.prompt_id,
                            lease_token=prompt_lease.lease_token,
                        )
                    else:
                        self._prompt_queue.fail(
                            session_id=session.session_id,
                            prompt_id=prompt_lease.item.prompt_id,
                            lease_token=prompt_lease.lease_token,
                            error_code=(
                                "lease_lost"
                                if isinstance(e, PromptLeaseLost)
                                else "execution_failed"
                            ),
                        )
            with self._state_lock:
                _mark_job_completed(
                    job,
                    status="cancelled" if cancelled else "failed",
                    exit_code=p2_exit,
                    error=safe_error,
                    result={
                        **turn_outcome_fields(p2_exit, p2_reason),
                        **(
                            {"owl_failure": exception_facts(e, structured=True)}
                            if getattr(session.agent_session, "owl_turn_updates", False)
                            and not cancelled
                            else {}
                        ),
                        **(
                            {
                                "error_code": "plugin_skill_unavailable",
                                "error_details": {"reason": e.reason},
                            }
                            if isinstance(e, plugin_projection.PluginSkillUnavailable)
                            and not cancelled
                            and not p2_deadline
                            else {}
                        ),
                    },
                )
                _reconcile_session_job_state(session)
            if cancelled:
                session.surface.emit_warning(f"job_cancelled {job.job_id} reason={safe_error}")
            else:
                session.surface.emit_error(
                    "plugin_skill_unavailable"
                    if isinstance(e, plugin_projection.PluginSkillUnavailable) and not p2_deadline
                    else "job_failed",
                    safe_error,
                    False,
                )
        finally:
            heartbeat_stop.set()
            session.agent_session.own_computer_grant = None
            session.agent_session.owl_setup_request = None
            session.agent_session.owl_call = None
            session.agent_session.owl_full_access = False
            with self._state_lock:
                if explicit_plugin_skill is not None and job.prompt_id is not None:
                    self._p2_retire(prompt_id=job.prompt_id)
                _reconcile_session_job_state(session)
                self._prune_terminal_jobs_locked()
                # Steering this turn did not read must not reach the next turn.
                _hold_unread_steers(session)
            session.surface.with_job(None)
            self._drain_prompt_queue(session)

    def _prompt_lease_heartbeat(
        self,
        session: BridgeSession,
        job: BridgeJob,
        lease: PromptLease,
        stop: threading.Event,
        lost: threading.Event,
    ) -> None:
        interval = max(1.0, min(30.0, DEFAULT_LEASE_SECONDS / 3.0))
        wait = interval
        while not stop.wait(wait):
            try:
                renewed = self._prompt_queue.renew(
                    session_id=session.session_id,
                    prompt_id=lease.item.prompt_id,
                    lease_token=lease.lease_token,
                    lease_seconds=DEFAULT_LEASE_SECONDS,
                )
            except PromptQueueStorageError:
                # A busy disk or database, which says nothing about who holds the prompt.
                wait = _LEASE_RENEWAL_RETRY_SECONDS
                continue
            except PromptQueueError:
                lost.set()
                job.cancellation_event.set()
                return
            wait = interval
            job.prompt_lease_expires_at = renewed.expires_at

    def _capture_turn_checkpoint(
        self,
        session: BridgeSession,
        job: BridgeJob,
        *,
        message: str,
        paths: Iterable[str],
    ) -> Checkpoint | None:
        """Save the files the turn changed. A failure is reported and never ends the turn."""
        if session.change_ledger is None or session.turn_files is None or not paths:
            return None
        try:
            return session.change_ledger.capture_turn(
                session.session_id, session.turn_files, turn_id=job.job_id, message=message
            )
        except Exception as exc:  # noqa: BLE001 - how the turn ended is already decided
            _warn_without_restore_points(session, exc)
            return None

    def _mark_job_without_start_locked(
        self, session: BridgeSession, job: BridgeJob, message: str
    ) -> None:
        # The caller holds state ownership through the no-start decision, so a
        # concurrent cancel cannot publish an observer for an unstarted thread.
        job.worker_never_started = True
        job.worker_reserved = False
        _mark_job_completed(job, status="failed", exit_code=1, error=message)
        _reconcile_session_job_state(session)
        self._prune_terminal_jobs_locked()

    def _report_job_start_failure(
        self, session: BridgeSession, job: BridgeJob, message: str
    ) -> None:
        try:
            session.surface.emit_error("job_start_failed", message, False)
        finally:
            if session.close_when_idle:
                self._schedule_session_close_after_job(session, job)

    def _finish_job_without_start(
        self, session: BridgeSession, job: BridgeJob, message: str
    ) -> None:
        """Constructor failure: no native start was attempted."""
        with self._state_lock:
            self._mark_job_without_start_locked(session, job, message)
        self._report_job_start_failure(session, job, message)

    def _make_job_thread(
        self, session: BridgeSession, job: BridgeJob, **kwargs: Any
    ) -> threading.Thread | None:
        try:
            return threading.Thread(**kwargs)
        except Exception as exc:  # No start is invoked by the Thread constructor.
            message = _redact_bridge_error(f"job_start_failed: {exc}")
            self._finish_job_without_start(session, job, message)
            return None

    def _start_job_thread(
        self,
        session: BridgeSession,
        job: BridgeJob,
        thread: threading.Thread | None,
    ) -> bool:
        """Retain the original worker, including ambiguous start ownership."""
        if thread is None:  # The constructor path already retired known no-start.
            return False
        message: str | None = None
        known_no_start = False
        original_run = thread.run

        def run_owned() -> None:
            finished = False
            try:
                original_run()
                finished = True
            finally:
                with self._state_lock:
                    if finished:
                        job.worker_reserved = False
                        _reconcile_session_job_state(session)
                    else:
                        session.cancellation_uncertain = True
                    closing = (
                        finished
                        and session.close_when_idle
                        and not _session_transition_pending(session)
                    )
                if closing:
                    self._schedule_session_close_after_job(session, job)
                elif finished and (job.kind == "session_turn" or job.cancellation_event.is_set()):
                    self._drain_prompt_queue(session)

        with self._state_lock:
            job.thread = thread
            job.worker_reserved = True
            thread.run = run_owned
            try:
                thread.start()
            except BaseException as exc:
                # CPython's original Thread.start reports failure to create the
                # native thread with this RuntimeError. Other start overrides,
                # interruptions, or a published identity remain uncertain.
                known_no_start = (
                    getattr(thread.start, "__func__", None) is _THREAD_START
                    and isinstance(exc, RuntimeError)
                    and str(exc) == "can't start new thread"
                    and thread.ident is None
                    and not thread._started.is_set()
                )
                if not known_no_start:
                    session.cancellation_uncertain = True
                if not isinstance(exc, Exception):
                    raise
                message = _redact_bridge_error(f"job_start_failed: {exc}")
                if known_no_start:
                    self._mark_job_without_start_locked(session, job, message)
                else:
                    _mark_job_completed(job, status="failed", exit_code=1, error=message)
        if message is not None:
            self._report_job_start_failure(session, job, message)
            return False
        return True

    def _session_status(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        with self._state_lock:
            _reconcile_session_job_state(session)
        return _session_status_payload(session)

    def _session_usage(self, request: ProtocolRequest) -> dict[str, Any]:
        session_id = _required_str(request.params, "session_id", request_id=request.id)
        with self._state_lock:
            session = self._sessions.get(session_id)
        if session is None or session.closed:
            return retained_session_usage(request.params, request_id=request.id)
        usage = getattr(session.agent_session, "usage_summary", None)
        by_model = usage.by_model_rows() if hasattr(usage, "by_model_rows") else []
        totals = usage.totals() if hasattr(usage, "totals") else {"calls": 0}
        records = usage.records() if hasattr(usage, "records") else []
        return {
            "session_id": session.session_id,
            "by_model": by_model,
            "totals": totals,
            "call_count": int(totals.get("calls", len(records)) if isinstance(totals, dict) else 0),
        }

    def _session_history(self, request: ProtocolRequest) -> dict[str, Any]:
        params = request.params
        session = self._require_session(
            _required_str(params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        pattern = _required_str(params, "pattern", request_id=request.id)
        max_results = _positive_int_param(
            params,
            "max_results",
            default=50,
            upper=500,
            request_id=request.id,
        )
        max_text_chars = _positive_int_param(
            params,
            "max_text_chars",
            default=500,
            upper=4000,
            request_id=request.id,
        )
        matches: list[dict[str, Any]] = []
        lowered = pattern.casefold()
        messages = getattr(session.agent_session, "messages", [])
        scanned_count = 0
        truncated = False
        if isinstance(messages, list):
            for index, message in enumerate(messages, start=1):
                scanned_count += 1
                content = _message_content_text(message)
                if lowered in content.casefold():
                    redacted_text = str(redact_secrets(content))
                    matches.append(
                        {
                            "kind": "message",
                            "path": f"session:{session.session_id}",
                            "line": index,
                            "text": redacted_text[:max_text_chars],
                            "text_truncated": len(redacted_text) > max_text_chars,
                        }
                    )
                if len(matches) >= max_results:
                    truncated = index < len(messages)
                    break
        if len(matches) < max_results:
            store = getattr(session.agent_session, "store", None)
            artifact_root = getattr(store, "session_artifact_root", None)
            try:
                artifact_result = history_search(
                    root=session.root,
                    session_id=session.session_id,
                    session_artifact_root=(
                        Path(artifact_root) if artifact_root is not None else None
                    ),
                    pattern=re.escape(pattern),
                    max_results=max_results - len(matches),
                    max_file_bytes=200_000,
                    max_total_bytes=2 * 1024 * 1024,
                    max_snippet_chars=max_text_chars,
                    include_history=True,
                    include_tool_outputs=True,
                    include_memory=True,
                )
            except HistorySearchError:
                artifact_result = {"matches": [], "truncated": False, "scanned_files": 0}
            matches.extend(list(artifact_result.get("matches") or []))
            scanned_count += int(artifact_result.get("scanned_files") or 0)
            truncated = truncated or bool(artifact_result.get("truncated"))
        return {
            "session_id": session.session_id,
            "pattern": pattern,
            "matches": matches,
            "redacted": True,
            "secret_values_included": False,
            "max_results": max_results,
            "max_text_chars": max_text_chars,
            "truncated": truncated,
            "scanned_count": scanned_count,
        }

    def _session_search(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        query = _required_str(request.params, "query", request_id=request.id)
        max_results = _positive_int_param(
            request.params,
            "max_results",
            default=25,
            upper=50,
            request_id=request.id,
        )
        max_sessions = _positive_int_param(
            request.params,
            "max_sessions",
            default=30,
            upper=50,
            request_id=request.id,
        )
        try:
            result = search_workspace_sessions(
                sessions_dir=_session_log_dir(session.agent_session),
                workspace_root=session.root,
                query=query,
                limits=SessionSearchLimits(
                    max_sessions=max_sessions,
                    max_results=max_results,
                ),
            )
        except SessionSearchError as exc:
            raise ProtocolError("invalid_session_search", str(exc), request_id=request.id) from exc
        for item in result["results"]:
            item["context_block"] = past_session_context_block(item)
        result["session_id"] = session.session_id
        return result

    def _session_context(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        totals_only = _optional_bool(
            request.params, "totals_only", default=False, request_id=request.id
        )
        cfg = getattr(session.agent_session, "cfg", None)
        model_name = str(getattr(cfg, "model", "") or "")
        messages = _session_messages(session.agent_session)
        message_count = len(messages)
        pinned_prefix_len = _pinned_prefix_len(session.agent_session, messages)
        context_left = _call_context_left(session.agent_session)
        from ..llm.base import effective_tools_for_client

        tool_list = _session_tool_list(session.agent_session)
        client = getattr(session.agent_session, "client", None)
        if client is not None:
            tool_list = effective_tools_for_client(client, tool_list)
        # The local estimate and the categories each go over the whole conversation. A
        # caller that asks for the totals alone gets the same totals without the detail,
        # and the estimate is then made only when no measured context supplies the total.
        breakdown = (
            None
            if totals_only and context_left is not None
            else estimate_request_token_breakdown(
                messages=messages,
                tool_list=tool_list,
                pinned_prefix_len=pinned_prefix_len,
            ).to_payload()
        )
        detail: dict[str, Any] = {}
        if not totals_only:
            from ..provider_usage import session_provider_usage

            detail = {
                "context_categories": context_categories(
                    messages,
                    tool_list,
                    pinned_prefix_len=pinned_prefix_len,
                    registered_tools=getattr(session.agent_session, "tools", {}) or {},
                ),
                "provider_usage": session_provider_usage(session.agent_session),
                "token_breakdown": breakdown,
            }
        if context_left is not None:
            model_name = str(getattr(context_left, "model_name", "") or model_name)
            max_input_tokens = _non_negative_int_or_none(
                getattr(context_left, "max_input_tokens", None)
            )
            used_input_tokens = _non_negative_int_or_none(
                getattr(context_left, "used_input_tokens", None)
            )
            remaining_tokens = _non_negative_int_or_none(
                getattr(context_left, "remaining_tokens", None)
            )
            percent_left = _float_or_none(getattr(context_left, "percent_left", None))
            effective_input_budget = _non_negative_int_or_none(
                getattr(context_left, "effective_input_budget", None)
            )
            effective_remaining_tokens = _non_negative_int_or_none(
                getattr(context_left, "effective_remaining_tokens", None)
            )
            effective_percent_left = _float_or_none(
                getattr(context_left, "effective_percent_left", None)
            )
            token_usage_available = used_input_tokens is not None
            confidence = str(getattr(context_left, "token_count_confidence", "estimated"))
            count_source = str(getattr(context_left, "token_count_source", "local_estimate"))
            source = count_source if token_usage_available else "unavailable"
            return {
                "session_id": session.session_id,
                "model_name": model_name,
                "max_input_tokens": max_input_tokens,
                "used_input_tokens": used_input_tokens,
                "remaining_tokens": remaining_tokens,
                "percent_left": percent_left,
                "source": source,
                "provider_metadata_source": str(getattr(context_left, "source", "") or ""),
                "approximate": token_usage_available
                and confidence not in {"authoritative", "reported"},
                "count_source": count_source,
                "count_confidence": confidence,
                **detail,
                "token_usage_available": token_usage_available,
                "message_count": message_count,
                "pinned_prefix_len": pinned_prefix_len,
                "effective_input_budget": effective_input_budget,
                **{
                    name: value
                    for name in ("plan_max_input_tokens", "effective_max_output_tokens")
                    if (value := _non_negative_int_or_none(getattr(context_left, name, None)))
                    is not None
                },
                "effective_remaining_tokens": effective_remaining_tokens,
                "effective_percent_left": effective_percent_left,
                "context_window_tokens": _non_negative_int_or_none(
                    getattr(context_left, "context_window_tokens", None)
                ),
                "context_window_remaining_tokens": _non_negative_int_or_none(
                    getattr(context_left, "context_window_remaining_tokens", None)
                ),
                "context_window_percent_left": _float_or_none(
                    getattr(context_left, "context_window_percent_left", None)
                ),
                "startup_baseline_tokens": _non_negative_int_or_none(
                    getattr(context_left, "startup_baseline_tokens", None)
                ),
                "dynamic_context_budget_tokens": _non_negative_int_or_none(
                    getattr(context_left, "dynamic_context_budget_tokens", None)
                ),
                "dynamic_context_used_tokens": _non_negative_int_or_none(
                    getattr(context_left, "dynamic_context_used_tokens", None)
                ),
                "dynamic_context_remaining_tokens": _non_negative_int_or_none(
                    getattr(context_left, "dynamic_context_remaining_tokens", None)
                ),
                "dynamic_context_percent_left": _float_or_none(
                    getattr(context_left, "dynamic_context_percent_left", None)
                ),
                "compactions_applied": _compactions_applied(session.agent_session),
            }
        used_input_tokens = int(breakdown["total_tokens"])
        return {
            "session_id": session.session_id,
            "model_name": model_name,
            "max_input_tokens": None,
            "used_input_tokens": used_input_tokens,
            "remaining_tokens": None,
            "percent_left": None,
            "source": "tokenizer_estimate",
            "count_source": "local_estimate",
            "count_confidence": "estimated",
            **detail,
            "provider_metadata_source": None,
            "approximate": True,
            "token_usage_available": True,
            "message_count": message_count,
            "pinned_prefix_len": pinned_prefix_len,
            "effective_input_budget": None,
            "effective_remaining_tokens": None,
            "effective_percent_left": None,
            "compactions_applied": _compactions_applied(session.agent_session),
        }

    def _session_compact(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        if _session_busy(session):
            raise ProtocolError(
                "session_busy",
                "Wait for the current turn before compacting.",
                request_id=request.id,
            )
        focus = _optional_str(request.params, "focus", request_id=request.id)
        self._apply_plan_limits(session.agent_session)
        messages = _session_messages(session.agent_session)
        tool_list = _session_tool_list(session.agent_session)
        compactor = getattr(session.agent_session, "conversation_compactor", None)
        compact_fn = getattr(compactor, "compact_now", None)
        tokens_before = estimate_request_tokens(messages, tool_list)
        chunks_before = int(
            getattr(getattr(compactor, "state", None), "history_chunk_index", 0) or 0
        )
        pins_before = len(getattr(getattr(compactor, "state", None), "pins", []) or [])
        if compactor is None or not callable(compact_fn):
            return {
                "session_id": session.session_id,
                "supported": False,
                "changed": False,
                "focus": focus,
                "tokens_before": tokens_before,
                "tokens_after": tokens_before,
                "tokens_delta": 0,
                "message_count": len(messages),
                "source": "tokenizer_estimate",
                "approximate": True,
                "reason": "Conversation compaction is disabled or unavailable for this session.",
            }
        model = str(
            getattr(getattr(session.agent_session, "client", None), "model", "")
            or getattr(getattr(session.agent_session, "cfg", None), "model", "")
            or ""
        )
        before_fingerprint = _messages_fingerprint(messages)
        try:
            new_messages, changed = compact_fn(
                messages=messages,
                tool_list=tool_list,
                main_model=model,
                focus=focus,
            )
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError(
                "session_compaction_failed",
                str(redact_secrets(f"Session compaction failed: {exc}")),
                request_id=request.id,
            ) from exc
        if isinstance(new_messages, list):
            session.agent_session.messages = new_messages
        if changed:
            # What was read before may now be in the archived part only.
            read_ledger = getattr(session.agent_session, "read_ledger", None)
            if read_ledger is not None:
                read_ledger.reset()
            plan_after_compaction(session.agent_session)
            invalidate = getattr(session.agent_session, "invalidate_request_context", None)
            if callable(invalidate):
                invalidate(reason="manual_compaction")
        messages_after = _session_messages(session.agent_session)
        tokens_after = estimate_request_tokens(messages_after, tool_list)
        changed_bool = bool(changed) and _messages_fingerprint(messages_after) != before_fingerprint
        if changed_bool:
            store = getattr(session.agent_session, "store", None)
            if store is not None and callable(getattr(store, "append", None)):
                startup = getattr(session.agent_session, "startup_messages", [])
                store.append(
                    "conversation_summary_updated",
                    {
                        "active_conversation_messages": [
                            message for message in messages_after if message not in startup
                        ]
                    },
                )
        chunks_after = int(
            getattr(getattr(compactor, "state", None), "history_chunk_index", 0) or 0
        )
        pins_after = len(getattr(getattr(compactor, "state", None), "pins", []) or [])
        return {
            "session_id": session.session_id,
            "supported": True,
            "changed": changed_bool,
            "focus": focus,
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            "tokens_delta": tokens_after - tokens_before,
            "message_count": len(messages_after),
            "source": "tokenizer_estimate",
            "approximate": True,
            "chunks_before": chunks_before,
            "chunks_after": chunks_after,
            "pins_before": pins_before,
            "pins_after": pins_after,
        }

    def _session_fork(self, request: ProtocolRequest) -> dict[str, Any]:
        """Copy dialogue to a fresh sibling worktree, never approvals, tools or checkpoints."""
        import subprocess

        source = self._require_session(
            _required_str(request.params, "source_session_id", request_id=request.id),
            request_id=request.id,
        )
        target = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        if source is target or not source.workspace_trusted or not target.workspace_trusted:
            raise ProtocolError(
                "invalid_fork", "Fork requires two trusted sessions.", request_id=request.id
            )

        def common_dir(root: Path) -> Path:
            env = {
                key: value
                for key, value in os.environ.items()
                if key
                not in {
                    "GIT_DIR",
                    "GIT_COMMON_DIR",
                    "GIT_WORK_TREE",
                    "GIT_INDEX_FILE",
                    "GIT_OBJECT_DIRECTORY",
                    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                }
            }
            result = subprocess.run(
                build_git_cmd(root, ["rev-parse", "--git-common-dir"], env=env),
                capture_output=True,
                **command_text(),
                timeout=10,
                check=True,
                env=build_git_process_env(env),
            )
            return (root / result.stdout.strip()).resolve(strict=True)

        try:
            related = common_dir(source.root) == common_dir(target.root)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ProtocolError(
                "invalid_fork", "Cannot verify worktree ownership.", request_id=request.id
            ) from exc
        if not related or source.root == target.root:
            raise ProtocolError(
                "invalid_fork",
                "Sessions must belong to different worktrees of the same repository.",
                request_id=request.id,
            )
        with self._state_lock:
            for session in (source, target):
                _reconcile_session_job_state(session)
                if _session_busy(session):
                    raise ProtocolError(
                        "session_busy",
                        "Finish or stop the active task before moving it.",
                        request_id=request.id,
                    )
            messages = getattr(target.agent_session, "messages", None)
            startup = getattr(target.agent_session, "startup_messages", None)
            fresh = (
                messages == startup
                if isinstance(startup, list)
                else not any(
                    m.get("role") in {"user", "assistant", "tool"}
                    for m in messages or []
                    if isinstance(m, dict)
                )
            )
            if (
                not isinstance(messages, list)
                or not fresh
                or target.last_job is not None
                or target.forked_from_session_id
            ):
                raise ProtocolError(
                    "invalid_fork",
                    "The destination must be a new conversation.",
                    request_id=request.id,
                )
            history = []
            size = 0
            source_messages = getattr(source.agent_session, "messages", [])
            source_startup = getattr(source.agent_session, "startup_messages", [])
            if source_startup and source_messages[: len(source_startup)] == source_startup:
                source_messages = source_messages[len(source_startup) :]
            for message in reversed(source_messages):
                if not isinstance(message, dict) or message.get("role") not in {
                    "user",
                    "assistant",
                }:
                    continue
                content = message.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                content = str(redact_secrets(content))
                size += len(content.encode("utf-8"))
                if len(history) >= 200 or size > 256_000:
                    break
                history.append({"role": message["role"], "content": content})
            history.reverse()
            store = getattr(target.agent_session, "store", None)
            if store is None or not callable(getattr(store, "append", None)):
                raise ProtocolError(
                    "invalid_fork",
                    "Conversation persistence is unavailable.",
                    request_id=request.id,
                )
            for message in history:
                store.append(f"{message['role']}_message", {"content": message["content"]})
            messages.extend(history)
            target.forked_from_session_id = source.session_id
            for message in history:
                target.surface.emit_message_end(message["content"], role=message["role"])
            return {
                "session_id": target.session_id,
                "source_session_id": source.session_id,
                "history_count": len(history),
            }

    def _run_session_mutation(
        self,
        session: BridgeSession,
        request: ProtocolRequest,
        operation: Callable[[ProtocolRequest], dict[str, Any]],
    ) -> dict[str, Any]:
        safe_release = False
        original_error: BaseException | None = None
        try:
            with session.queue_mutation_lock:
                with self._state_lock:
                    _assert_session_admission(session, request_id=request.id)
                    session.mutation_in_progress = True
                    session.mutation_effects_started = False
                    session.mutation_error = None
                try:
                    return operation(request)
                except BaseException as exc:
                    original_error = exc
                    raise
                finally:
                    with self._state_lock:
                        # The real clear/resume producers mark the first possible
                        # effect. A read/validation refusal can release deferred
                        # original-worker progress; partial mutation cannot.
                        safe_release = (
                            original_error is None or not session.mutation_effects_started
                        )
                        if safe_release:
                            session.mutation_in_progress = False
                            _reconcile_session_job_state(session)
                        else:
                            session.mutation_error = original_error
        finally:
            if safe_release:
                # Outside queue/state locks, on both success and known no-effect
                # refusal. Preserve the original refusal if the wakeup itself
                # encounters uncertainty; retain that secondary error and fence.
                try:
                    self._drain_prompt_queue(session)
                except BaseException as wakeup_error:
                    with self._state_lock:
                        session.mutation_error = wakeup_error
                        session.mutation_in_progress = True
                    if original_error is None:
                        raise

    def keep_helper(self, session_id: str, helper_id: str) -> None:
        """A helper works in a session of its own on what the chat told it: words hidden in the
        chat leave that session too, also once it is closed."""
        with self._state_lock:
            helper = self._sessions.get(helper_id)
            store = getattr(getattr(helper, "agent_session", None), "store", None)
            path = getattr(store, "path", None)
            if path is not None:
                self._helper_logs.setdefault(session_id, {})[helper_id] = Path(path)

    def without_hidden_words(self, session_id: str, text: str) -> str:
        """What a chat tells a helper, without the words hidden in it before the helper began."""
        from ..hidden_words import mask_text

        with self._state_lock:
            chat = self._sessions.get(session_id)
        store = getattr(getattr(chat, "agent_session", None), "store", None)
        return mask_text(text, getattr(store, "hidden_forms", ()))

    def _hidden_word_keeper(self, session: BridgeSession) -> Callable[[tuple[str, ...]], bool]:
        """What this bridge keeps of a session's words, cleared when the person's host hides some
        of them for good: its queued prompts, the logs of conversations resumed into it, and the
        same of the helpers it told them."""

        def keep(forms: tuple[str, ...]) -> bool:
            from ..hidden_words import hide_in_files, hide_when_turn_ends
            from ..session_store import hide_words_in_log, sanitize_session_id

            with self._state_lock:
                helpers = dict(self._helper_logs.get(session.session_id, {}))
                logs = {**session.resumed_logs, **helpers}
                live = {
                    target: self._sessions[target]
                    for target in logs
                    if target in self._sessions and not self._sessions[target].closed
                }
            cleared = self._prompt_queue.hide_words(
                session_ids=[session.session_id, *logs], forms=forms
            )
            for target, log in logs.items():
                agent_session = getattr(live.get(target), "agent_session", None)
                if agent_session is not None and target in helpers:
                    hide_when_turn_ends(agent_session, forms)
                store = getattr(agent_session, "store", None)
                if store is not None and hasattr(store, "hide_words"):
                    # A live session writes its own log; it masks it under its own lock.
                    cleared = store.hide_words(forms) is True and cleared
                else:
                    cleared = hide_words_in_log(log, forms) and cleared
                cleared = (
                    hide_in_files(log.parent / sanitize_session_id(target), forms, skip=[log])
                    and cleared
                )
            return cleared

        return keep

    def _session_resume(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        return self._run_session_mutation(session, request, self._session_resume_unfenced)

    def _session_resume_unfenced(self, request: ProtocolRequest) -> dict[str, Any]:
        params = request.params
        session = self._require_session(
            _required_str(params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        target = _required_str(params, "target_session_id", request_id=request.id)
        from ..cli_impl.commands.chat_resume_helpers import (
            _build_chat_resume_context_message,
            _chat_resume_model_window,
            _insert_chat_resume_context_message,
            _is_chat_resume_context_message,
            _load_chat_resume_messages,
            _normalize_chat_resume_session_id,
            _resolve_chat_resume_session_path,
        )

        normalized_target = _normalize_chat_resume_session_id(target)
        if normalized_target is None:
            raise ProtocolError(
                "invalid_session_id",
                "target_session_id contains unsupported characters.",
                request_id=request.id,
            )
        with self._state_lock:
            active_source = self._sessions.get(normalized_target)
            if (
                normalized_target != session.session_id
                and active_source is not None
                and not active_source.closed
            ):
                raise ProtocolError(
                    "resume_session_active",
                    "The retained session is still active and cannot share a checkpoint lineage.",
                    request_id=request.id,
                )
        max_messages = _bounded_int(
            params.get("max_messages"),
            default=200,
            upper=500,
            request_id=request.id,
        )
        sessions_dir = _session_log_dir(session.agent_session)
        target_path = _resolve_chat_resume_session_path(
            sessions_dir=sessions_dir,
            session_id=normalized_target,
        )
        if target_path is None:
            raise ProtocolError(
                "resume_session_not_found",
                "Retained session log was not found.",
                request_id=request.id,
            )
        with self._state_lock:
            # Adoption/warning and all later history/store/evidence/queue changes
            # are effectful. An error from here is not a no-effect refusal.
            session.mutation_effects_started = True
            if normalized_target != session.session_id:
                session.resumed_logs[normalized_target] = target_path
        try:
            checkpoint_lineage = None
            if shutil.which("git") is None and not checkpoint_storage_exists(session.root):
                # A fresh machine can restore a conversation without Git. Existing checkpoint
                # state must still take the normal adoption path and fail closed if unavailable.
                session.surface.emit_warning(
                    "Conversation history can be restored, but file checkpoints need Git. "
                    "Install Git to use checkpoint recovery."
                )
            else:
                checkpoint_lineage = self._change_ledger_for_session(session).adopt_session(
                    session.session_id,
                    normalized_target,
                )
        except ChangeLedgerError as exc:
            raise ProtocolError(
                "checkpoint_recovery_failed", str(exc), request_id=request.id
            ) from exc
        memory_head: list[int] = []
        messages = _load_chat_resume_messages(
            target_path, memory_head=memory_head, turn_context=True
        )
        total_history_messages = len(messages)
        full_history = _optional_bool(params, "full_history", default=False, request_id=request.id)
        replay_messages = (
            messages[-max_messages:]
            if not full_history and total_history_messages > max_messages
            else messages
        )
        replay_messages = redact_message(replay_messages)
        # The bound is what the host shows. The model keeps the conversation's memory (pins,
        # summary, receipts) in front of the newest whole turns, within the same bound; those
        # turns are among the messages shown, already redacted.
        model_messages = replay_messages
        if len(replay_messages) < total_history_messages:
            head, start = _chat_resume_model_window(
                messages, head_length=memory_head[0], max_messages=max_messages
            )
            shown_from = total_history_messages - len(replay_messages)
            model_messages = [
                *redact_message(messages[:head]),
                *replay_messages[start - shown_from :],
            ]
        target_messages = getattr(session.agent_session, "messages", None)
        if not isinstance(target_messages, list):
            raise ProtocolError(
                "resume_not_supported",
                "Live session does not expose mutable message history for resume replay.",
                request_id=request.id,
            )
        before_count = len(target_messages)
        bounded = total_history_messages > len(replay_messages)
        resume_context_message = (
            None if bounded else _build_chat_resume_context_message(target_path)
        )
        context_message = resume_context_message
        context_inserted = False
        if context_message:
            context_inserted = _insert_chat_resume_context_message(
                session.agent_session,
                str(redact_secrets(context_message)),
            )
        target_messages.extend(model_messages)
        compactor = getattr(session.agent_session, "conversation_compactor", None)
        adopt_memory = getattr(compactor, "adopt_context_messages", None)
        if callable(adopt_memory):
            adopt_memory(model_messages[: memory_head[0]])
        from ..provider_usage import restore_provider_usage

        # Before the plan and what ended join the end of the chat: the provider hasn't counted them.
        restore_provider_usage(session.agent_session, target_path)
        if bounded:
            # It counted messages this chat no longer has.
            session.agent_session.request_context_measurement = None
        saved_events = list(read_session_events(target_path))
        plan_resume(
            session.agent_session,
            saved_events,
            other_log=normalized_target != session.session_id,
        )
        tell_ended_programs(session.agent_session, saved_events)
        after_count = len(target_messages)
        store = getattr(session.agent_session, "store", None)
        if (
            store is not None
            and callable(getattr(store, "append", None))
            and _optional_bool(params, "persist", default=True, request_id=request.id)
        ):
            startup = getattr(session.agent_session, "startup_messages", [])
            retained_messages = [message for message in target_messages if message not in startup]
            store.append(
                "conversation_summary_updated", {"active_conversation_messages": retained_messages}
            )
        if _optional_bool(params, "emit_history", default=False, request_id=request.id):
            for message in replay_messages:
                if _is_chat_resume_context_message(message):
                    continue
                if message.get("role") in {"user", "assistant"} and isinstance(
                    message.get("content"), str
                ):
                    session.surface.emit_message_end(message["content"], role=message["role"])
        if normalized_target != session.session_id:
            # Like the terminal's /resume, the resumed session's persona (mode, write
            # scope, model role) comes back with its history. A session that continues
            # its own log restored it at session.create. Never under a running task.
            with self._state_lock:
                _reconcile_session_job_state(session)
                persona_busy = _job_is_active(session.active_job)
            chat_loop = _ensure_chat_loop_facade()
            if not persona_busy and chat_loop._load_resumed_persona(
                session.agent_session, target_path
            ):
                chat_loop._reapply_resumed_persona(
                    session=session.agent_session, console=None, log_path=target_path
                )
                session.mode = str(
                    getattr(session.agent_session, "mode", session.mode) or session.mode
                )
                session.persona_source = "resume"
                self._apply_plan_limits(session.agent_session)
                session.surface.emit_status_update(
                    mode=session.mode,
                    model=str(
                        getattr(getattr(session.agent_session, "cfg", None), "model", "") or ""
                    ),
                )
        # Verification provenance follows the adopted conversation lineage.
        from ..cli_impl.commands.chat_resume_helpers import _restore_chat_resume_evidence

        _restore_chat_resume_evidence(
            session.agent_session, path=target_path, source_session_id=normalized_target
        )
        try:
            queue_recovery = self._prompt_queue.rebind_recoverable(
                source_session_id=normalized_target,
                target_session_id=session.session_id,
            )
        except PromptQueueError as exc:
            raise ProtocolError(
                "prompt_queue_recovery_failed", str(exc), request_id=request.id
            ) from exc
        from ..chat_messaging_runtime import rebind_chat_messaging

        rebind_chat_messaging(session.agent_session, normalized_target)
        self._bind_chat_mailbox(session)
        return {
            "session_id": session.session_id,
            "resumed_session_id": normalized_target,
            "resumed": True,
            "message": "Retained session context was replayed into the live IDE session from the bounded session log.",
            "history_count": len(replay_messages),
            "history_count_total": total_history_messages,
            "bounded": bounded,
            "max_messages": max_messages,
            "source": "retained_session_log_replay",
            # Workspace evidence was restored; no conversation objective was.
            "task_state_recovery": "not_restored",
            "task_id": None,
            "model_context_replay_supported": True,
            "resume_context_loaded": context_inserted,
            "resume_context_skipped_reason": "bounded_replay" if bounded else None,
            "messages_before": before_count,
            "messages_after": after_count,
            "queued_prompts_rebound": queue_recovery["pending"],
            "expired_prompts_recovered": queue_recovery["recovered"],
            "active_prompts_observed": queue_recovery["active"],
            "checkpoint_lineage_adopted": checkpoint_lineage is not None,
            "checkpoint_lineage_session_id": checkpoint_lineage,
        }

    def _session_images_list(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        with self._state_lock:
            return _session_images_payload(session)

    def _session_images_add(self, request: ProtocolRequest) -> dict[str, Any]:
        params = request.params
        session = self._require_session(
            _required_str(params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        image_paths = _image_paths_param(params, workspace_root=session.root, request_id=request.id)
        if not image_paths:
            raise ProtocolError(
                "missing_field",
                "session.images.add requires images or image_paths.",
                request_id=request.id,
            )
        replace = _optional_bool(params, "replace", default=False, request_id=request.id)
        with self._state_lock:
            before = len(session.pending_images)
            if replace:
                session.pending_images = []
            session.pending_images = _dedupe_paths([*session.pending_images, *image_paths])
            payload = _session_images_payload(session)
            payload.update(
                {
                    "added_count": len(session.pending_images) - (0 if replace else before),
                    "replaced": replace,
                }
            )
            return payload

    def _session_images_clear(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        with self._state_lock:
            count_before = len(session.pending_images)
            session.pending_images.clear()
            return {
                "session_id": session.session_id,
                "cleared": True,
                "count_before": count_before,
                "count_after": 0,
                "images": [],
            }

    def _session_set_mode(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        mode = _mode_param(request.params, request_id=request.id)
        # The stdio protocol has no next-message staging handshake. Keep its
        # contract explicit: an idle session may switch immediately; an active
        # turn is rejected instead of rebuilding the tools underneath it. The
        # exception is a host that asks for a stricter mode during the turn: the
        # turn takes it over itself, before its next step.
        during_turn = _optional_bool(
            request.params, "during_turn", default=False, request_id=request.id
        )

        def _apply(agent_session: Any, stricter: str) -> None:
            _apply_agent_session_mode(agent_session, stricter)
            session.mode = str(getattr(agent_session, "mode", stricter) or stricter)

        with self._state_lock:
            _reconcile_session_job_state(session)
            job = session.active_job
            taken_over = (
                during_turn
                and job is not None
                and job.kind == "session_turn"
                and _job_is_active(job)
                and choose_stricter_permissions(session.agent_session, mode, _apply)
            )
            if not taken_over and _session_busy(session):
                raise ProtocolError(
                    "session_busy",
                    "Cancel or wait for the active turn before changing Permissions.",
                    request_id=request.id,
                )
            if not taken_over:
                _apply(session.agent_session, mode)
                session.agent_session.stricter_permissions = None
        if taken_over:
            stop_looser_helpers(session.agent_session, mode)
            return {**_session_status_payload(session), "next_step_mode": mode}
        session.surface.emit_status_update(
            mode=session.mode,
            model=str(getattr(getattr(session.agent_session, "cfg", None), "model", "") or ""),
        )
        return _session_status_payload(session)

    def _session_set_model(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        cfg = getattr(session.agent_session, "cfg", None)
        if cfg is None:
            raise ProtocolError(
                "config_error", "Session config is unavailable.", request_id=request.id
            )
        model = _required_str(request.params, "model", request_id=request.id)
        profile = _optional_str(request.params, "profile", request_id=request.id)
        extra = getattr(cfg, "extra_fields", None) or {}
        if profile and (
            request.params.get("reload_profile") is True
            or profile != str(extra.get("active_profile") or "")
        ):
            return self._session_use_profile(session, profile, model, request_id=request.id)
        # A refused change leaves the session as it was, so what it reports is what it runs on.
        cfg = clone_cfg(cfg)
        cfg.model = model
        base_url = _optional_str(request.params, "base_url", request_id=request.id)
        if base_url:
            _apply_config_overrides(cfg, {"base_url": base_url}, request_id=request.id)
        _refresh_agent_session_config(session.agent_session, cfg)
        self._apply_plan_limits(session.agent_session)
        session.surface.emit_status_update(mode=session.mode, model=model)
        return _session_status_payload(session)

    def _session_use_profile(
        self, session: BridgeSession, profile: str, model: str, *, request_id: RequestId
    ) -> dict[str, Any]:
        """Run this one session on another saved profile. Unlike session.setProfile it saves
        nothing: what the person uses everywhere else stays as it is."""
        from .provider_switch import switch_session_provider

        saved = load_config()
        pictures = _pictures_on_profile(saved, profile)
        with self._state_lock:
            _reconcile_session_job_state(session)
            if _session_busy(session):
                raise ProtocolError(
                    "session_busy",
                    "Finish or stop the current task before switching providers.",
                    request_id=request_id,
                )
            # The profile as it is saved now, with this conversation's own settings.
            cfg = clone_cfg(session.agent_session.cfg)
            _use_saved_profile(cfg, saved, profile, model=model, request_id=request_id)
            cfg.image_generation = pictures
            switch_session_provider(
                session.agent_session,
                cfg,
                refresh=_refresh_agent_session_config,
                persist=lambda: None,
            )
        self._apply_plan_limits(session.agent_session)
        session.surface.emit_status_update(mode=session.mode, model=cfg.model)
        return _session_status_payload(session)

    def _session_set_profile(self, request: ProtocolRequest) -> dict[str, Any]:
        from ..profiles import get_profile
        from .provider_switch import switch_session_provider

        self._require_workspace_trusted(request)
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        name = _required_str(request.params, "name", request_id=request.id)
        model = _optional_str(request.params, "model", request_id=request.id)
        pictures = _pictures_on_profile(load_config(), name)
        with self._state_lock:
            _reconcile_session_job_state(session)
            if _session_busy(session):
                raise ProtocolError(
                    "session_busy",
                    "Finish or stop the current task before switching providers.",
                    request_id=request.id,
                )
            saved_cfg = clone_cfg(load_config())
            opened = config_snapshot(saved_cfg)
            profile = get_profile(saved_cfg, name)
            if profile is None:
                raise ProtocolError(
                    "config_error", f"Unknown provider profile: {name}", request_id=request.id
                )
            if model:
                profile = replace(profile, default_model=model)
                add_profile(saved_cfg, profile, allow_auth_profile_update=True)
            set_active_profile(saved_cfg, name)
            # Keep this conversation's permissions, budgets, and workspace settings.
            cfg = clone_cfg(session.agent_session.cfg)
            add_profile(cfg, profile, allow_auth_profile_update=True)
            set_active_profile(cfg, name)
            cfg.image_generation = pictures
            switch_session_provider(
                session.agent_session,
                cfg,
                refresh=_refresh_agent_session_config,
                persist=lambda: save_config_changes(
                    saved_cfg, since=opened, loader=load_config, saver=save_config
                ),
            )
        self._apply_plan_limits(session.agent_session)
        session.surface.emit_status_update(mode=session.mode, model=cfg.model)
        return _session_status_payload(session)

    def _session_set_stream(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        cfg = getattr(session.agent_session, "cfg", None)
        if cfg is None:
            raise ProtocolError(
                "config_error", "Session config is unavailable.", request_id=request.id
            )
        cfg.stream = _required_bool(request.params, "stream", request_id=request.id)
        _refresh_agent_session_config(session.agent_session, cfg)
        self._apply_plan_limits(session.agent_session)
        session.surface.emit_status_update(
            mode=session.mode, model=str(getattr(cfg, "model", "") or "")
        )
        return _session_status_payload(session)

    def _session_set_active_workdir(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        path = _required_str(request.params, "path", request_id=request.id)
        payload = set_session_active_workdir(
            session.agent_session,
            path,
            source="ide_protocol",
        )
        return {"session_id": session.session_id, **payload}

    def _session_model_info(self, request: ProtocolRequest) -> dict[str, Any]:
        params = request.params
        session = self._require_session(
            _required_str(params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        cfg = getattr(session.agent_session, "cfg", None)
        if cfg is None:
            cfg = clone_cfg(load_config())
        explicit_model = _optional_str(params, "model", request_id=request.id)
        model = str(explicit_model or getattr(cfg, "model", "") or "").strip()
        if not model:
            raise ProtocolError("missing_field", "model is unavailable.", request_id=request.id)
        profile = str(getattr(cfg, "profile", "") or "")
        active_profile = ""
        extra = getattr(cfg, "extra_fields", None)
        if isinstance(extra, dict):
            active_profile = str(extra.get("active_profile") or "")
        base_url = str(getattr(cfg, "base_url", "") or "")
        registry = getattr(session.agent_session, "model_registry", None)
        registry_unknown = False
        if registry is None:
            try:
                from ..model_registry import ModelRegistry

                registry = ModelRegistry(cfg=cfg, api_key=None)
            except Exception:
                registry_unknown = True
        metadata = None
        if registry is not None:
            try:
                metadata = registry.get(model)
            except Exception:
                registry_unknown = True
        return {
            "session_id": session.session_id,
            "model": str(redact_secrets(model)),
            "provider": (active_profile or profile or str(getattr(cfg, "provider", "") or "")),
            "profile": active_profile or profile or None,
            # The endpoint is always returned redacted.
            "base_url": str(redact_secrets(base_url)) if base_url else None,
            "base_url_redacted": bool(base_url),
            "context_window": (
                int(metadata.context_window_tokens)
                if metadata is not None
                else _optional_int_attr(cfg, "context_window")
            ),
            # An unknown model must not be treated as image-capable merely
            # because the IDE method exists.
            "vision_support": bool(metadata.supports_vision) if metadata is not None else False,
            "tool_support": bool(
                getattr(
                    getattr(session.agent_session, "client", None), "supports_tool_calling", False
                )
            ),
            "streaming_support": bool(getattr(cfg, "stream", False)),
            "source": "config" if explicit_model else "active_session",
            "source_metadata": {
                "provider_reported": False,
                "config": True,
                "registry": metadata is not None,
                "unknown": registry_unknown or metadata is None,
            },
            "secret_values_included": False,
        }

    def _session_personas_list(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        cfg = getattr(session.agent_session, "cfg", None)
        if not persona_modes_enabled(cfg):
            # An honest disabled snapshot, not an error: the IDE renders the
            # kill-switch state instead of a failure.
            return {
                "session_id": session.session_id,
                "enabled": False,
                "active": DEFAULT_PERSONA,
                "active_source": session.persona_source,
                "personas": [],
            }
        registry = getattr(session.agent_session, "persona_registry", None)
        return {
            "session_id": session.session_id,
            "enabled": True,
            "active": normalize_persona(
                getattr(session.agent_session, "persona", DEFAULT_PERSONA), registry
            ),
            "active_source": session.persona_source,
            "personas": [
                _persona_definition_payload(definition)
                for definition in _ordered_persona_definitions(registry)
            ],
        }

    def _session_persona_set(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        cfg = getattr(session.agent_session, "cfg", None)
        # Guard order mirrors the /persona chat command exactly: enabled
        # check, name validation, mid-job block, no-op short circuit, then the
        # chat loop's shared application primitive.
        if not persona_modes_enabled(cfg):
            raise ProtocolError(
                "persona_modes_disabled",
                "Persona modes are disabled.",
                request_id=request.id,
            )
        requested = _required_str(request.params, "persona", request_id=request.id).lower()
        registry = getattr(session.agent_session, "persona_registry", None)
        if not is_persona_name(requested, registry):
            valid = ", ".join(
                definition.name for definition in _ordered_persona_definitions(registry)
            )
            raise ProtocolError(
                "invalid_persona",
                f"Unknown persona. Valid personas: {valid}.",
                request_id=request.id,
            )
        # The chat loop never swaps the tool surface mid-turn; the bridge must
        # not rebuild it under a running job either.
        with self._state_lock:
            _reconcile_session_job_state(session)
            if _session_busy(session):
                raise ProtocolError(
                    "persona_change_busy",
                    "Cannot change persona while a task is running.",
                    request_id=request.id,
                )
        target = normalize_persona(requested, registry)
        definition = get_persona(target, registry)
        current = normalize_persona(
            getattr(session.agent_session, "persona", DEFAULT_PERSONA), registry
        )
        if target == current:
            # Same persona: succeed without reapplying and without emitting
            # a persona_changed event.
            return {
                "session_id": session.session_id,
                "persona": current,
                "effective_mode": str(
                    getattr(session.agent_session, "mode", session.mode) or session.mode
                ),
                "model_role": definition.model_role,
                "changed": False,
            }
        try:
            # The shared chat-loop primitive owns clamp, write-scope
            # narrowing/restore, the sticky persona model swap, the
            # environment-context refresh, and the persona_changed emission
            # through this session's protocol surface (exactly once).
            effective_mode = _apply_agent_session_persona(
                session.agent_session, persona=target, source="user"
            )
        except Exception as exc:  # noqa: BLE001 - swap/rebuild errors may embed provider details
            raise ProtocolError(
                "persona_change_failed",
                "Failed to change persona.",
                request_id=request.id,
            ) from exc
        session.mode = str(getattr(session.agent_session, "mode", effective_mode) or effective_mode)
        session.persona_source = "user"
        self._apply_plan_limits(session.agent_session)
        session.surface.emit_status_update(
            mode=session.mode,
            model=str(getattr(getattr(session.agent_session, "cfg", None), "model", "") or ""),
        )
        return {
            "session_id": session.session_id,
            "persona": definition.name,
            "effective_mode": effective_mode,
            "model_role": definition.model_role,
            "changed": True,
        }

    def _session_subagents_status(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        return _session_subagents_payload(session)

    def _session_subagents_set_enabled(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        enabled = _required_bool(request.params, "enabled", request_id=request.id)
        cfg = getattr(session.agent_session, "cfg", None)
        previous = bool(getattr(session.agent_session, "subagents_enabled", False))
        session.agent_session.subagents_enabled = enabled
        if cfg is not None:
            cfg.subagents_enabled = enabled
            session.agent_session.cfg = cfg
        payload = _session_subagents_payload(session)
        payload.update(
            {
                "changed": previous != enabled,
                "previous_enabled": previous,
                "audit": {
                    "changed_fields": ["subagents_enabled"] if previous != enabled else [],
                    "source": "ide_protocol",
                    "secret_values_included": False,
                },
            }
        )
        return payload

    def _session_trace_status(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        with self._state_lock:
            retained = len(self._trace_visible_events_locked(session.session_id))
        return _session_trace_status_payload(session, retained)

    def _session_trace_set_level(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        level = _trace_level_param(request.params, request_id=request.id)
        if level == "full":
            self._require_confirmation(request)
        previous = _session_trace_level(session)
        applied = _set_session_trace_level(session, level)
        with self._state_lock:
            retained = len(self._trace_visible_events_locked(session.session_id))
        payload = _session_trace_status_payload(session, retained)
        payload.update(
            {
                "changed": previous != applied,
                "previous_level": previous,
                "full_trace_confirmed": level == "full",
                "audit": {
                    "changed_fields": ["trace_level"] if previous != applied else [],
                    "secret_values_included": False,
                    "source": "ide_protocol",
                },
            }
        )
        return payload

    def _session_trace_list_events(self, request: ProtocolRequest) -> dict[str, Any]:
        session_id = _required_str(request.params, "session_id", request_id=request.id)
        session = self._require_session(session_id, request_id=request.id)
        max_events = _bounded_int(
            request.params.get("max_events"),
            default=EVENT_REPLAY_RESPONSE_MAX,
            upper=TRACE_EVENT_RESPONSE_MAX,
            request_id=request.id,
        )
        max_bytes = _bounded_int(
            request.params.get("max_bytes"),
            default=TRACE_ARTIFACT_DEFAULT_MAX_BYTES,
            upper=TRACE_ARTIFACT_MAX_BYTES,
            request_id=request.id,
        )
        after_sequence = _optional_int(
            request.params.get("after_sequence"),
            request_id=request.id,
        )
        with self._state_lock:
            retained = self._trace_visible_events_locked(session.session_id)
        result = _bounded_trace_events(
            retained,
            max_events=max_events,
            max_bytes=max_bytes,
            after_sequence=after_sequence,
        )
        result.update(
            {
                "session_id": session.session_id,
                "level": _session_trace_level(session),
                "redacted": True,
                "secret_values_included": False,
                "max_events": max_events,
                "max_bytes": max_bytes,
            }
        )
        return result

    def _session_trace_read_artifact(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        artifact_id = _required_str(request.params, "artifact_id", request_id=request.id)
        max_bytes = _bounded_int(
            request.params.get("max_bytes"),
            default=TRACE_ARTIFACT_DEFAULT_MAX_BYTES,
            upper=TRACE_ARTIFACT_MAX_BYTES,
            request_id=request.id,
        )
        try:
            payload = session.artifact_store.read(artifact_id, max_bytes=max_bytes)
        except ProtocolError as e:
            raise ProtocolError(e.code, e.message, request_id=request.id) from e
        content = str(payload.get("content") or "")
        redacted = str(redact_secrets(content))
        payload.update(
            {
                "session_id": session.session_id,
                "content": redacted,
                "redacted": True,
                "secret_values_included": False,
                "max_bytes": max_bytes,
            }
        )
        return payload

    def _session_trace_clear(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        # Clearing the trace only advances the per-session visibility floor.
        # The underlying event buffer is the session.getEvents reconnect
        # replay ring and must survive a trace clear.
        with self._state_lock:
            visible_before = len(self._trace_visible_events_locked(session.session_id))
            buffer = self._event_buffers.get(session.session_id)
            highest = int(buffer[-1]["sequence"]) if buffer else 0
            previous_floor = self._trace_view_floors.get(session.session_id, 0)
            self._trace_view_floors[session.session_id] = max(previous_floor, highest)
        return {
            "session_id": session.session_id,
            "cleared": True,
            "events_before": visible_before,
            "events_after": 0,
            "replay_preserved": True,
            "redacted": True,
            "secret_values_included": False,
        }

    def _session_terminals_list(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        manager = _terminal_manager(session)
        if manager is None:
            return _terminals_unavailable_payload(session)
        previews = _started_previews(session)
        try:
            summaries = manager.list()
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError(
                "terminals_unavailable",
                str(redact_secrets(f"Terminal manager failed: {exc}")),
                request_id=request.id,
            ) from exc
        return {
            "session_id": session.session_id,
            "supported": True,
            "available": True,
            "terminals": [
                {
                    **_terminal_summary_payload(summary, session.root),
                    "address": _terminal_address(manager, summary),
                }
                for summary in summaries
            ],
            "count": len(summaries),
            "previews": [_preview_payload(preview, session.root) for preview in previews],
            "redacted": True,
            "secret_values_included": False,
            "arbitrary_shell_execution": False,
            "interactive_pty_streaming": False,
        }

    def _session_terminals_show(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        process_id = _required_str(request.params, "process_id", request_id=request.id)
        manager = _terminal_manager(session)
        if manager is None:
            payload = _terminals_unavailable_payload(session)
            payload.update({"process_id": process_id, "lines": []})
            return payload
        since = _optional_int(request.params.get("since"), request_id=request.id) or 0
        max_lines = _bounded_int(
            request.params.get("max_lines"),
            default=TERMINAL_OUTPUT_DEFAULT_MAX_LINES,
            upper=TERMINAL_OUTPUT_RESPONSE_MAX_LINES,
            request_id=request.id,
        )
        max_bytes = _bounded_int(
            request.params.get("max_bytes"),
            default=TERMINAL_OUTPUT_DEFAULT_MAX_BYTES,
            upper=TERMINAL_OUTPUT_MAX_BYTES,
            request_id=request.id,
        )
        try:
            snapshot = manager.read(process_id, since=since)
        except KeyError as exc:
            raise ProtocolError(
                "terminal_not_found", "Background terminal was not found.", request_id=request.id
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError(
                "terminals_unavailable",
                str(redact_secrets(f"Terminal read failed: {exc}")),
                request_id=request.id,
            ) from exc
        return _terminal_snapshot_payload(
            session,
            snapshot,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    def _session_terminals_kill(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        self._require_confirmation(request)
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        process_id = _required_str(request.params, "process_id", request_id=request.id)
        if any(preview["service_id"] == process_id for preview in _started_previews(session)):
            return self._stop_preview(session, process_id, request)
        manager = _terminal_manager(session)
        if manager is None:
            payload = _terminals_unavailable_payload(session)
            payload.update({"process_id": process_id, "killed": False})
            return payload
        try:
            snapshot = manager.kill(process_id)
        except KeyError as exc:
            raise ProtocolError(
                "terminal_not_found", "Background terminal was not found.", request_id=request.id
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError(
                "terminal_kill_failed",
                str(redact_secrets(f"Terminal kill failed: {exc}")),
                request_id=request.id,
            ) from exc
        payload = _terminal_snapshot_payload(
            session,
            snapshot,
            max_lines=TERMINAL_OUTPUT_DEFAULT_MAX_LINES,
            max_bytes=TERMINAL_OUTPUT_DEFAULT_MAX_BYTES,
        )
        payload.update({"killed": True})
        return payload

    def _stop_preview(
        self, session: BridgeSession, service_id: str, request: ProtocolRequest
    ) -> dict[str, Any]:
        try:
            result = session.agent_session.durable_service_manager.stop(service_id)
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError(
                "terminal_kill_failed",
                str(redact_secrets(f"Preview stop failed: {exc}")),
                request_id=request.id,
            ) from exc
        return {
            "session_id": session.session_id,
            "process_id": service_id,
            "supported": True,
            "available": True,
            "killed": bool(result.get("stopped")),
            "status": str(result.get("status") or ""),
            "redacted": True,
            "secret_values_included": False,
            "arbitrary_shell_execution": False,
            "interactive_pty_streaming": False,
        }

    def _session_terminals_clear(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        self._require_confirmation(request)
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        process_id = _required_str(request.params, "process_id", request_id=request.id)
        manager = _terminal_manager(session)
        if manager is None:
            payload = _terminals_unavailable_payload(session)
            payload.update({"process_id": process_id, "cleared": False})
            return payload
        clear_fn = getattr(manager, "clear", None)
        if not callable(clear_fn):
            return {
                "session_id": session.session_id,
                "process_id": process_id,
                "supported": False,
                "available": True,
                "cleared": False,
                "reason": "The active terminal manager does not support clearing retained output.",
                "redacted": True,
                "secret_values_included": False,
                "arbitrary_shell_execution": False,
                "interactive_pty_streaming": False,
            }
        try:
            result = clear_fn(process_id)
        except KeyError as exc:
            raise ProtocolError(
                "terminal_not_found", "Background terminal was not found.", request_id=request.id
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError(
                "terminal_clear_failed",
                str(redact_secrets(f"Terminal clear failed: {exc}")),
                request_id=request.id,
            ) from exc
        return {
            "session_id": session.session_id,
            "process_id": process_id,
            "supported": True,
            "available": True,
            "cleared": True,
            "result": redact_secrets(result),
            "redacted": True,
            "secret_values_included": False,
            "arbitrary_shell_execution": False,
            "interactive_pty_streaming": False,
        }

    def _session_clear(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        return self._run_session_mutation(session, request, self._session_clear_unfenced)

    def _session_clear_unfenced(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        with self._state_lock:
            _reconcile_session_job_state(session)
            if _session_busy(session):
                raise ProtocolError(
                    "session_busy",
                    "Cancel or wait for the active turn before clearing this session.",
                    request_id=request.id,
                )
        with self._state_lock:
            # SQLite cancellation can have an uncertain outcome, before any
            # in-memory history/steering/approval mutation runs.
            session.mutation_effects_started = True
        try:
            cancelled_prompts = self._prompt_queue.cancel_pending_for_session(
                session_id=session.session_id
            )
        except PromptQueueError as exc:
            raise ProtocolError("prompt_queue_error", str(exc), request_id=request.id) from exc
        messages = getattr(session.agent_session, "messages", None)
        before = len(messages) if isinstance(messages, list) else 0
        if isinstance(messages, list):
            if getattr(session.agent_session, "startup_messages", None):
                # The instructions, the saved record, the summary and what was already read
                # have to start over together, as they do for the terminal's /clear.
                _ensure_chat_loop_facade()._reset_chat_conversation(
                    session=session.agent_session, trigger="user_command", reset_evidence=True
                )
                messages = session.agent_session.messages
            else:
                messages.clear()
        with self._state_lock:
            session.pending_images.clear()
            _hold_unread_steers(session)
            session.unread_steers.clear()
        self._clear_session_approvals(session)
        self._clear_session_host_actions(session)
        after = len(messages) if isinstance(messages, list) else 0
        return {
            "session_id": session.session_id,
            "cleared": isinstance(messages, list),
            "messages_before": before,
            "messages_after": after,
            "queued_prompts_cancelled": cancelled_prompts,
        }

    def _session_close(self, request: ProtocolRequest) -> dict[str, Any]:
        """Retire an idle session, including its worker, before reusing this process."""

        session_id = _required_str(request.params, "session_id", request_id=request.id)
        with self._state_lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise ProtocolError(
                    "session_not_found", "Session was not found.", request_id=request.id
                )
            _reconcile_session_job_state(session)
            if _job_is_active(session.active_job):
                raise ProtocolError(
                    "session_busy",
                    "Cancel the active job before closing its session.",
                    request_id=request.id,
                )
            # Terminal events can precede the worker's finally block. Fence queue draining
            # and new sends before waiting; a timeout never makes this session reusable.
            session.close_when_idle = True
            jobs = [*self._jobs.values(), session.active_job, session.last_job]
            workers = list(
                {
                    job.thread
                    for job in jobs
                    if job is not None and job.session_id == session_id and job.thread is not None
                }
            )
            if session.close_worker is not None:
                workers.append(session.close_worker)
        try:
            # Retiring the session must also retire queued follow-ups. Otherwise a
            # new session with the same chat id could pick up the old task's work.
            self._prompt_queue.cancel_pending_for_session(session_id=session_id)
        except PromptQueueError as exc:
            raise ProtocolError("prompt_queue_error", str(exc), request_id=request.id) from exc
        deadline = time.monotonic() + self._shutdown_timeout_seconds
        for worker in workers:
            if worker is threading.current_thread():
                raise ProtocolError(
                    "session_busy", "The session worker is still active.", request_id=request.id
                )
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
            if worker.is_alive():
                raise ProtocolError(
                    "session_busy", "The session worker has not finished.", request_id=request.id
                )
        try:
            self._close_session(session)
        except BridgeSessionCleanupError as exc:
            raise ProtocolError(
                "session_cleanup_incomplete", str(exc), request_id=request.id
            ) from exc
        with self._state_lock:
            # Forget private bindings, event history and old request/job ids. A later
            # session.create can use the chat id without inheriting any of that authority.
            if self._sessions.get(session_id) is session:
                self._remove_session_locked(session_id)
        return {"session_id": session_id, "status": "closed", "worker_settled": True}

    def _session_cancel(self, request: ProtocolRequest) -> dict[str, Any]:
        qualified = "job_id" in request.params
        job_id = request.params.get("job_id")
        if qualified and (
            not isinstance(job_id, str)
            or len(job_id) > 256
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@/-]*", job_id) is None
        ):
            raise ProtocolError(
                "invalid_field", "job_id must be a valid identifier.", request_id=request.id
            )
        session_id = _required_str(request.params, "session_id", request_id=request.id)
        session = self._require_session(session_id, request_id=request.id, allow_closing=True)
        reason = (
            _optional_str(request.params, "reason", request_id=request.id) or "cancelled_by_user"
        )
        close_when_idle = _optional_bool(
            request.params, "close_when_idle", default=False, request_id=request.id
        )
        with self._state_lock:
            if self._sessions.get(session.session_id) is not session or session.closed:
                raise ProtocolError(
                    "session_not_found", "Session was not found.", request_id=request.id
                )
            if qualified:
                job = self._jobs.get(job_id)
                if job is None or job.session_id != session.session_id:
                    raise ProtocolError(
                        "job_not_found", "Job was not found.", request_id=request.id
                    )
                if job.status in FINAL_JOB_STATUSES:
                    # Retained history is read-only, even when another job owns S.
                    return {
                        "session_id": session.session_id,
                        "job_id": job.job_id,
                        "status": job.status,
                        "state": job.status,
                        "job": _job_summary(job),
                        "close_when_idle": False,
                        "queued_prompts_cancelled": 0,
                    }
                if session.active_job is not job or not _job_is_active(job):
                    raise ProtocolError(
                        "job_not_found", "Job was not found.", request_id=request.id
                    )
            else:
                # Only absence selects the deliberately session-wide legacy path.
                _reconcile_session_job_state(session)
                job = session.active_job
            if (
                session.mutation_in_progress
                or session.cancellation_uncertain
                or session.close_lock.locked()
                or session.close_attempted
                or session.close_error is not None
            ):
                raise ProtocolError(
                    "session_busy", "Session transition is still settling.", request_id=request.id
                )
            if not qualified and (
                session.cancellation_transitions
                or (not _job_is_active(job) and _session_worker_pending(session))
            ):
                raise ProtocolError(
                    "session_busy",
                    "Session cancellation or original worker is still settling.",
                    request_id=request.id,
                )
            active = _job_is_active(job)
            session.cancellation_transitions += 1
            if close_when_idle or not active:
                session.close_when_idle = True
            if active:
                assert job is not None
                result = _request_job_cancellation(job, reason)
                response = {
                    "session_id": session.session_id,
                    "job_id": job.job_id,
                    "status": result["status"],
                    "state": result["state"],
                    "job": _job_summary(job),
                    "close_when_idle": session.close_when_idle,
                    "queued_prompts_cancelled": 0,
                }
            else:
                response = {
                    "session_id": session.session_id,
                    "status": "closed",
                    "state": "closed",
                    "job": None,
                    "close_when_idle": False,
                    "queued_prompts_cancelled": 0,
                }
        settled = False
        try:
            if close_when_idle:
                # Queue -> state is the only nested order. Admission was fenced
                # before releasing state; an already admitted enqueue finishes first.
                with session.queue_mutation_lock:
                    response["queued_prompts_cancelled"] = (
                        self._prompt_queue.cancel_pending_for_session(session_id=session.session_id)
                    )
                # Wake selected admission only after the exact cancellation was
                # recorded; main transition ownership still fences new work.
                self._p2_retire(session_id=session.session_id)
            if active:
                if response["status"] == "cancellation_requested":
                    self._cancel_pending_approvals(session, reason)
                    self._cancel_pending_host_actions(session, reason)
                    session.surface.emit_warning(
                        f"cancellation_requested {job.job_id} reason={job.cancellation_reason}"
                    )
                elif response["status"] == "non_cancellable":
                    session.surface.emit_warning(f"cancel_rejected {job.job_id} non_cancellable")
            else:
                self._close_session(session, cancellation_owner=True)
            settled = True
        except PromptQueueError as exc:
            raise ProtocolError("prompt_queue_error", str(exc), request_id=request.id) from exc
        except BridgeSessionCleanupError as exc:
            raise ProtocolError(
                "browser_cleanup_incomplete", str(exc), request_id=request.id
            ) from exc
        finally:
            with self._state_lock:
                if settled:
                    session.cancellation_transitions -= 1
                    _reconcile_session_job_state(session)
                else:
                    # Do not retry/clear unknown session-wide effects on a new job.
                    session.cancellation_uncertain = True
                close = (
                    settled
                    and active
                    and session.close_when_idle
                    and not session.cancellation_transitions
                )
        if close:
            self._schedule_session_close_after_job(session, job)
        elif settled and active and not session.close_when_idle:
            self._drain_prompt_queue(session)
        return response

    def _schedule_session_close_after_job(self, session: BridgeSession, job: BridgeJob) -> None:
        """Reserve one consumer; close_when_idle remains the pending intent."""
        with self._state_lock:
            if session.closed or session.close_attempted or session.close_error is not None:
                return
            if not session.close_when_idle or session.cancellation_uncertain:
                return
            if job.thread is None and not job.worker_never_started:
                return  # Original start/known-no-start owner must hand back.
            if session.close_worker is not None:
                return  # Reservation includes pre-start; is_alive is not an ACK.
            try:
                worker = threading.Thread(
                    target=self._close_session_after_job,
                    args=(session, job),
                    name=f"alysis-ide-close-{session.session_id[:12]}",
                    daemon=True,
                )
                session.close_worker = worker
                worker.start()
            except BaseException as exc:
                # Even scheduling uncertainty remains owned, without retries.
                session.close_error = exc
                if not isinstance(exc, Exception):
                    raise
                session.surface.emit_error(
                    "session_close_schedule_failed",
                    str(redact_secrets(f"Could not schedule abandoned session cleanup: {exc}")),
                    False,
                )

    def _close_session_after_job(self, session: BridgeSession, job: BridgeJob) -> None:
        current = threading.current_thread()
        try:
            thread = job.thread
            if not job.worker_never_started:
                if thread is None or thread is current:
                    raise BridgeSessionCleanupError("Original worker retirement is unknown.")
                thread.join()
            with self._state_lock:
                _reconcile_session_job_state(session)
                if (
                    _session_transition_pending(session)
                    or _session_worker_pending(session)
                    or _job_is_active(session.active_job)
                ):
                    # Relinquish atomically with the readiness decision. The
                    # last outstanding transition can now reserve its consumer,
                    # even while this old observer is still exiting.
                    if session.close_worker is current:
                        session.close_worker = None
                    return
                if session.closed or session.close_attempted or session.close_error is not None:
                    return
                session.close_attempted = True
            # A single cleanup attempt; errors do not spawn retry observers.
            self._close_session(session)
        except BaseException as exc:
            with self._state_lock:
                if session.close_error is None:
                    session.close_error = exc
            if not isinstance(exc, Exception):
                raise
            session.surface.emit_error("session_cleanup_incomplete", str(exc), False)
        finally:
            with self._state_lock:
                if session.close_worker is current:
                    session.close_worker = None

    def _host_action_dispatched(self, request: ProtocolRequest) -> dict[str, Any]:
        if set(request.params) != {
            "session_id",
            "host_action_id",
            "workspace_fence",
            "capability_fingerprint",
        }:
            raise ProtocolError(
                "invalid_host_dispatch",
                "Unexpected dispatch receipt fields.",
                request_id=request.id,
            )
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        key = _required_str(request.params, "host_action_id", request_id=request.id)
        with session.host_action_lock:
            pending = session.pending_host_actions.get(key)
            if (
                session.host_approval_protocol != 1
                or pending is None
                or pending.resolved
                or pending.action == plugin_admission.ACTION
                or pending.phase != "execute"
                or time.monotonic() >= pending.deadline
                or request.params.get("workspace_fence") != pending.workspace_fence
                or request.params.get("capability_fingerprint") != pending.capability_fingerprint
                or session.active_job is None
                or session.active_job.job_id != pending.job_id
                or session.active_job.cancellation_event.is_set()
            ):
                raise ProtocolError(
                    "stale_host_action",
                    "Dispatch authority is no longer current.",
                    request_id=request.id,
                )
            if pending.dispatched:
                raise ProtocolError(
                    "duplicate_host_dispatch",
                    "This action already crossed its dispatch boundary.",
                    request_id=request.id,
                )
            pending.dispatched = True
        return {"status": "dispatched", "host_action_id": key}

    def _host_action_respond(self, request: ProtocolRequest) -> dict[str, Any]:
        unsupported_fields = sorted(
            set(request.params)
            - {
                "session_id",
                "host_action_id",
                "workspace_fence",
                "capability_fingerprint",
                "ok",
                "result",
                "error",
            }
        )
        if unsupported_fields:
            raise ProtocolError(
                "invalid_host_action_response",
                "Host action response contains unsupported fields.",
                request_id=request.id,
            )
        session_id = _required_str(request.params, "session_id", request_id=request.id)
        host_action_id = _required_str(request.params, "host_action_id", request_id=request.id)
        _validate_host_action_id(host_action_id, request_id=request.id)
        workspace_fence = _required_str(request.params, "workspace_fence", request_id=request.id)
        _validate_workspace_fence(workspace_fence, request_id=request.id)
        capability_fingerprint = _required_str(
            request.params, "capability_fingerprint", request_id=request.id
        )
        _validate_host_capability_fingerprint(capability_fingerprint, request_id=request.id)
        ok = _required_bool(request.params, "ok", request_id=request.id)
        session = self._require_session(session_id, request_id=request.id, allow_closing=True)
        if not secrets.compare_digest(workspace_fence, session.workspace_fence):
            raise ProtocolError(
                "host_action_workspace_fence_mismatch",
                "Host action response does not match the owning workspace fence.",
                request_id=request.id,
            )
        if not secrets.compare_digest(capability_fingerprint, session.host_capability_fingerprint):
            raise ProtocolError(
                "host_action_capability_fence_mismatch",
                "Host action response does not match the negotiated capability set.",
                request_id=request.id,
            )

        raw_result = request.params.get("result")
        raw_error = request.params.get("error")
        if ok:
            if not isinstance(raw_result, dict) or raw_error is not None:
                raise ProtocolError(
                    "invalid_host_action_response",
                    "Successful host action responses require result and must omit error.",
                    request_id=request.id,
                )
        elif not isinstance(raw_error, dict) or raw_result is not None:
            raise ProtocolError(
                "invalid_host_action_response",
                "Failed host action responses require error and must omit result.",
                request_id=request.id,
            )

        with session.host_action_lock:
            self._prune_resolved_host_actions_locked(session, time.monotonic())
            pending = session.pending_host_actions.get(host_action_id)
            if pending is None:
                resolved = session.resolved_host_actions.get(host_action_id)
                if resolved is None:
                    raise ProtocolError(
                        "unknown_host_action",
                        "No pending host action exists with that id.",
                        request_id=request.id,
                    )
                code = (
                    "duplicate_host_action_response"
                    if resolved.status in {"completed", "failed"}
                    else "stale_host_action_response"
                )
                raise ProtocolError(
                    code,
                    "Host action was already resolved and this response was rejected.",
                    request_id=request.id,
                )
            if pending.resolved:
                code = (
                    "duplicate_host_action_response"
                    if pending.status in {"completed", "failed"}
                    else "stale_host_action_response"
                )
                raise ProtocolError(
                    code,
                    "Host action was already resolved and this response was rejected.",
                    request_id=request.id,
                )
            if time.monotonic() > pending.deadline:
                self._resolve_host_action_error_locked(
                    session,
                    pending,
                    HostActionError(
                        "host_action_timeout",
                        "The dispatched host write may have completed; inspect its outcome before retrying."
                        if pending.write_effect
                        and (pending.dispatched or session.host_approval_protocol != 1)
                        else "The IDE host action response arrived after its deadline.",
                        retryable=not pending.write_effect
                        or (session.host_approval_protocol == 1 and not pending.dispatched),
                        dispatch_state="dispatched"
                        if pending.dispatched
                        else "not_dispatched"
                        if session.host_approval_protocol == 1
                        else "unknown",
                    ),
                    status="expired",
                )
                self._emit_host_action_cancelled(session, pending, "deadline_exceeded")
                raise ProtocolError(
                    "stale_host_action_response",
                    "Host action response arrived after its deadline and was rejected.",
                    request_id=request.id,
                )

            try:
                if ok:
                    assert isinstance(raw_result, dict)
                    if pending.phase == "discard" and session.host_approval_protocol == 1:
                        if raw_result != {"discarded": True}:
                            raise HostActionError(
                                "invalid_host_preparation", "Invalid discard receipt."
                            )
                        normalized_result = {"discarded": True}
                    elif pending.phase == "prepare" and session.host_approval_protocol == 1:
                        required_fields = {
                            "preparation_id",
                            "required",
                            "write_effect",
                            "kind",
                            "reason",
                            "preview",
                            "target",
                        }
                        # Optional: the connector approval context, and the effect of a verified
                        # plugin's reviewed change ("own_change", checked in _request_host_action).
                        if not required_fields <= set(raw_result) or not set(
                            raw_result
                        ) <= required_fields | {"context", "effect"}:
                            raise HostActionError(
                                "invalid_host_preparation", "Unexpected host preparation fields."
                            )
                        normalized_result = _json_clone(raw_result)
                        if "context" in normalized_result:
                            try:
                                normalized_result["context"] = normalize_connector_approval_context(
                                    normalized_result["context"]
                                )
                            except ValueError as exc:
                                raise HostActionError(
                                    "invalid_host_preparation",
                                    str(exc),
                                    dispatch_state="not_dispatched",
                                ) from exc
                        if json_size_bytes(normalized_result) > HOST_ACTION_MAX_RESULT_BYTES:
                            raise HostActionError(
                                "invalid_host_preparation", "Host preparation is too large."
                            )
                    elif pending.action in _REMOTE_MCP_RESULT_ACTIONS:
                        # A remote server's result the engine can't use fails that tool call, not
                        # the host channel and the turn (review M2D1-C1).
                        try:
                            normalized_result = normalize_host_action_result(
                                pending.action, raw_result
                            )
                        except HostActionError:
                            normalized_result = None
                            pending.error = HostActionError(
                                "invalid_host_action_result",
                                "The server's result could not be used (too large or not valid"
                                " text). If this was a change, check its outcome before retrying.",
                                retryable=False,
                                dispatch_state="dispatched",
                            )
                            pending.status = "failed"
                    else:
                        normalized_result = normalize_host_action_result(pending.action, raw_result)
                    if pending.status != "failed":
                        pending.result = normalized_result
                        pending.status = "completed"
                else:
                    assert isinstance(raw_error, dict)
                    host_code, host_message, retryable = normalize_host_error(raw_error)
                    pending.error = HostActionError(
                        "host_action_failed",
                        str(redact_secrets(host_message)),
                        retryable=retryable and not pending.write_effect,
                        host_error_code=host_code,
                        dispatch_state="dispatched"
                        if pending.dispatched
                        else "not_dispatched"
                        if session.host_approval_protocol == 1
                        else "unknown",
                    )
                    pending.status = "failed"
            except HostActionError as exc:
                raise ProtocolError(exc.code, exc.message, request_id=request.id) from exc

            pending.resolved = True
            session.resolved_host_actions[host_action_id] = ResolvedHostActionRecord(
                status=pending.status,
                resolved_at=time.monotonic(),
            )
            pending.done.set()
            return {
                "status": "applied",
                "session_id": session.session_id,
                "host_action_id": pending.host_action_id,
                "action": pending.action,
                "outcome": "result" if pending.status == "completed" else "error",
            }

    def _permission_rules_list(self, request: ProtocolRequest) -> dict[str, Any]:
        _ = request
        try:
            rules = self._permission_policy_store.list_rules()
        except PermissionPolicyError as exc:
            raise ProtocolError("permission_policy_error", str(exc), request_id=request.id) from exc
        return {
            "rules": [rule.to_public_dict() for rule in rules],
            "command_patterns_redacted": True,
        }

    def _permission_rules_grant(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_confirmation(request)
        effect = _required_str(request.params, "effect", request_id=request.id)
        try:
            rule = self._permission_policy_store.grant(
                effect,
                tool_pattern=_optional_str(request.params, "tool_pattern", request_id=request.id),
                path_pattern=_optional_str(request.params, "path_pattern", request_id=request.id),
                command_pattern=_optional_str(
                    request.params, "command_pattern", request_id=request.id
                ),
                source="ide_user",
            )
        except PermissionPolicyError as exc:
            raise ProtocolError("invalid_permission_rule", str(exc), request_id=request.id) from exc
        return {"status": "granted", "rule": rule.to_public_dict()}

    def _permission_rules_revoke(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_confirmation(request)
        rule_id = _required_str(request.params, "rule_id", request_id=request.id)
        try:
            removed = self._permission_policy_store.revoke(rule_id)
        except PermissionPolicyError as exc:
            raise ProtocolError("invalid_permission_rule", str(exc), request_id=request.id) from exc
        return {"status": "revoked" if removed else "not_found", "rule_id": rule_id}

    def _permission_evaluate(self, request: ProtocolRequest) -> dict[str, Any]:
        tool_name = _required_str(request.params, "tool_name", request_id=request.id)
        raw_paths = request.params.get("paths", [])
        if not isinstance(raw_paths, list) or any(not isinstance(path, str) for path in raw_paths):
            raise ProtocolError(
                "invalid_field", "paths must be an array of strings.", request_id=request.id
            )
        paths = [path.strip() for path in raw_paths if path.strip()]
        command = _optional_str(request.params, "command", request_id=request.id)
        workspace = _optional_str(request.params, "workspace", request_id=request.id)
        sensitive, external_directory = _permission_path_safety_flags(paths, workspace)
        try:
            evaluation = self._permission_policy_store.evaluate(
                PermissionRequest.create(
                    tool_name,
                    paths=paths,
                    command=command,
                    workspace_root=workspace,
                    sensitive=sensitive,
                    external_directory=external_directory,
                )
            )
        except PermissionPolicyError as exc:
            raise ProtocolError(
                "invalid_permission_request", str(exc), request_id=request.id
            ) from exc
        return _permission_evaluation_payload(evaluation)

    def _permission_session_list(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        with session.approval_lock:
            grants = [
                {
                    "id": grant.grant_id,
                    "kind": grant.kind,
                    "scope_type": _scope_type(grant.scope),
                    "source": "session",
                }
                for grant in session.approved_approval_scopes
            ]
        return {"session_id": session.session_id, "grants": grants}

    def _permission_session_revoke(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        grant_id = _required_str(request.params, "grant_id", request_id=request.id)
        removed = False
        with session.approval_lock:
            for index, grant in enumerate(session.approved_approval_scopes):
                if grant.grant_id == grant_id:
                    del session.approved_approval_scopes[index]
                    removed = True
                    break
        return {
            "session_id": session.session_id,
            "grant_id": grant_id,
            "status": "revoked" if removed else "not_found",
        }

    def _job_status(self, request: ProtocolRequest) -> dict[str, Any]:
        job_id = _required_str(request.params, "job_id", request_id=request.id)
        with self._state_lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise ProtocolError("job_not_found", "Job was not found.", request_id=request.id)
        summary = _job_summary(job)
        if job.historical_verification is not None and job.result is None:
            summary["historical_verification"] = job.historical_verification.as_payload()
        return summary

    def _approval_respond(self, request: ProtocolRequest) -> dict[str, Any]:
        session_id = _approval_required_str(request.params, "session_id", request_id=request.id)
        approval_id = _approval_required_str(request.params, "approval_id", request_id=request.id)
        allow = _approval_required_bool(request.params, "allow", request_id=request.id)
        allow_for_session = _approval_required_bool(
            request.params,
            "allow_for_session",
            request_id=request.id,
        )
        session = self._require_session_for_approval(session_id, request_id=request.id)
        return self._resolve_approval(
            session=session,
            approval_id=approval_id,
            allow=allow,
            allow_for_session=allow_for_session,
            response_bindings=request.params,
            request_id=request.id,
        )

    def _session_list(self, request: ProtocolRequest) -> dict[str, Any]:
        _ = request
        with self._state_lock:
            for session in self._sessions.values():
                _reconcile_session_job_state(session)
            sessions = [_session_summary(session) for session in self._sessions.values()]
        return {"sessions": sessions}

    def _session_get_events(self, request: ProtocolRequest) -> dict[str, Any]:
        session_id = _required_str(request.params, "session_id", request_id=request.id)
        _validate_session_id(session_id, request_id=request.id)
        max_events = _bounded_int(
            request.params.get("max_events"),
            default=EVENT_REPLAY_RESPONSE_MAX,
            upper=EVENT_REPLAY_RESPONSE_MAX,
            request_id=request.id,
        )
        after_sequence = _optional_int(
            request.params.get("after_sequence"),
            request_id=request.id,
        )
        with self._state_lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise ProtocolError(
                    "session_not_found", "Session was not found.", request_id=request.id
                )
            retained = list(self._event_buffers.get(session_id, ()))
            dropped_count = int(self._event_dropped_counts.get(session_id, 0))
        if not retained:
            return {
                "session_id": session_id,
                "events": [],
                "truncated": False,
                "lowest_retained_sequence": None,
                "highest_retained_sequence": None,
                "max_events": max_events,
                "dropped_event_count": dropped_count,
            }
        lowest = int(retained[0]["sequence"])
        highest = int(retained[-1]["sequence"])
        if after_sequence is None:
            selected = retained[-max_events:]
            truncated = len(retained) > len(selected)
        else:
            selected_all = [event for event in retained if int(event["sequence"]) > after_sequence]
            selected = selected_all[:max_events]
            truncated = after_sequence < lowest - 1 or len(selected_all) > len(selected)
        return {
            "session_id": session_id,
            "events": selected,
            "truncated": truncated,
            "lowest_retained_sequence": lowest,
            "highest_retained_sequence": highest,
            "max_events": max_events,
            "dropped_event_count": dropped_count,
        }

    def _artifact_list(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        try:
            payload = session.artifact_store.list(
                max_items=request.params.get("max_items"),
                max_depth=request.params.get("max_depth"),
            )
        except ProtocolError as e:
            raise ProtocolError(e.code, e.message, request_id=request.id) from e
        payload["session_id"] = session.session_id
        return payload

    def _artifact_read(self, request: ProtocolRequest) -> dict[str, Any]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        artifact_id = _required_str(request.params, "artifact_id", request_id=request.id)
        try:
            payload = session.artifact_store.read(
                artifact_id,
                max_bytes=request.params.get("max_bytes"),
            )
        except ProtocolError as e:
            raise ProtocolError(e.code, e.message, request_id=request.id) from e
        payload["session_id"] = session.session_id
        return payload

    def _browser_context(
        self, request: ProtocolRequest
    ) -> tuple[BridgeSession, ManagedBrowserService]:
        session = self._require_session(
            _required_str(request.params, "session_id", request_id=request.id),
            request_id=request.id,
        )
        return session, self._managed_browser_for_session(session, request_id=request.id)

    def _browser_start(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        session, browser = self._browser_context(request)
        legacy_allow_local = _optional_bool(
            request.params,
            "allow_local_destinations",
            default=False,
            request_id=request.id,
        )
        raw_scope = _optional_str(request.params, "network_scope", request_id=request.id)
        scope = raw_scope or ("local_network" if legacy_allow_local else "public")
        if scope not in {"public", "public_loopback", "local_network"}:
            raise ProtocolError(
                "invalid_field",
                "network_scope must be public or public_loopback.",
                request_id=request.id,
            )
        if raw_scope is not None and legacy_allow_local:
            raise ProtocolError(
                "invalid_field",
                "Use network_scope instead of combining it with allow_local_destinations.",
                request_id=request.id,
            )
        allow_local = scope != "public"
        loopback_only = scope == "public_loopback"
        if allow_local:
            self._require_confirmation(request)
        try:
            status = browser.start(
                session.session_id,
                executable_path=_optional_str(
                    request.params, "executable_path", request_id=request.id
                ),
                allow_local_destinations=allow_local,
                local_destinations_loopback_only=loopback_only,
            )
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        return {"session_id": session.session_id, **_browser_status_payload(status)}

    def _browser_navigate(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        session, browser = self._browser_context(request)
        try:
            payload = browser.navigate(
                session.session_id,
                _required_str(request.params, "browser_session_id", request_id=request.id),
                _required_str(request.params, "url", request_id=request.id),
                timeout=_optional_browser_timeout(request.params, request_id=request.id),
            )
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        return _browser_protocol_payload(session.session_id, payload)

    def _browser_snapshot(self, request: ProtocolRequest) -> dict[str, Any]:
        session, browser = self._browser_context(request)
        try:
            payload = browser.snapshot(
                session.session_id,
                _required_str(request.params, "browser_session_id", request_id=request.id),
                kind=_optional_str(request.params, "kind", request_id=request.id) or "semantic",
                timeout=_optional_browser_timeout(request.params, request_id=request.id),
            )
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        return _browser_protocol_payload(session.session_id, payload)

    def _browser_screenshot(self, request: ProtocolRequest) -> dict[str, Any]:
        session, browser = self._browser_context(request)
        try:
            artifact = browser.screenshot(
                session.session_id,
                _required_str(request.params, "browser_session_id", request_id=request.id),
                full_page=_optional_bool(
                    request.params, "full_page", default=False, request_id=request.id
                ),
                timeout=_optional_browser_timeout(request.params, request_id=request.id),
            )
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        return {"session_id": session.session_id, **_browser_artifact_payload(artifact)}

    def _browser_artifact_read(self, request: ProtocolRequest) -> dict[str, Any]:
        session, browser = self._browser_context(request)
        browser_session_id = _required_str(
            request.params, "browser_session_id", request_id=request.id
        )
        try:
            payload = browser.read_artifact(
                session.session_id,
                browser_session_id,
                _required_str(request.params, "artifact_id", request_id=request.id),
                offset=_non_negative_int_param(
                    request.params, "offset", default=0, request_id=request.id
                ),
                max_bytes=_positive_int_param(
                    request.params,
                    "max_bytes",
                    default=256 * 1024,
                    upper=1024 * 1024,
                    request_id=request.id,
                ),
            )
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        return {
            "session_id": session.session_id,
            "browser_session_id": browser_session_id,
            **payload,
        }

    def _browser_diagnostics(self, request: ProtocolRequest) -> dict[str, Any]:
        session, browser = self._browser_context(request)
        max_events = (
            None
            if request.params.get("max_events") is None
            else _positive_int_param(
                request.params,
                "max_events",
                default=100,
                upper=500,
                request_id=request.id,
            )
        )
        try:
            payload = browser.diagnostics(
                session.session_id,
                _required_str(request.params, "browser_session_id", request_id=request.id),
                max_events=max_events,
                timeout=_optional_browser_timeout(request.params, request_id=request.id),
            )
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        return _browser_protocol_payload(session.session_id, payload)

    def _browser_click(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        session, browser = self._browser_context(request)
        try:
            payload = browser.click(
                session.session_id,
                _required_str(request.params, "browser_session_id", request_id=request.id),
                _required_str(request.params, "selector", request_id=request.id),
                timeout=_optional_browser_timeout(request.params, request_id=request.id),
            )
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        return _browser_protocol_payload(session.session_id, payload)

    def _browser_type(self, request: ProtocolRequest) -> dict[str, Any]:
        self._require_workspace_trusted(request)
        session, browser = self._browser_context(request)
        try:
            payload = browser.type_text(
                session.session_id,
                _required_str(request.params, "browser_session_id", request_id=request.id),
                _required_str(request.params, "selector", request_id=request.id),
                _required_str(request.params, "text", request_id=request.id),
                replace=_optional_bool(
                    request.params, "replace", default=True, request_id=request.id
                ),
                timeout=_optional_browser_timeout(request.params, request_id=request.id),
            )
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        return _browser_protocol_payload(session.session_id, payload)

    def _browser_status(self, request: ProtocolRequest) -> dict[str, Any]:
        session, browser = self._browser_context(request)
        try:
            status = browser.status(
                session.session_id,
                _required_str(request.params, "browser_session_id", request_id=request.id),
            )
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        return {"session_id": session.session_id, **_browser_status_payload(status)}

    def _browser_list(self, request: ProtocolRequest) -> dict[str, Any]:
        session, browser = self._browser_context(request)
        try:
            statuses = browser.list(session.session_id)
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        items = [_browser_status_payload(status) for status in statuses]
        return {"session_id": session.session_id, "browsers": items, "count": len(items)}

    def _browser_close(self, request: ProtocolRequest) -> dict[str, Any]:
        session, browser = self._browser_context(request)
        delete_artifacts = _optional_bool(
            request.params, "delete_artifacts", default=True, request_id=request.id
        )
        if not delete_artifacts:
            raise ProtocolError(
                "unsupported_artifact_retention",
                "Closed browser screenshots cannot be retained because they would no longer have an owned read lifecycle.",
                request_id=request.id,
            )
        self._require_confirmation(request)
        browser_session_id = _required_str(
            request.params, "browser_session_id", request_id=request.id
        )
        try:
            closed = browser.close(
                session.session_id,
                browser_session_id,
                delete_artifacts=delete_artifacts,
            )
        except BrowserError as exc:
            raise ProtocolError("browser_error", str(exc), request_id=request.id) from exc
        return {
            "session_id": session.session_id,
            "browser_session_id": browser_session_id,
            "status": "closed" if closed else "not_found",
        }

    def _code_review_start(
        self, request: ProtocolRequest
    ) -> tuple[dict[str, Any], Callable[[], None]]:
        self._require_workspace_trusted(request)
        session_id = _required_str(request.params, "session_id", request_id=request.id)
        review_request = _code_review_request(request.params, request_id=request.id)
        with self._state_lock:
            session = self._require_session(session_id, request_id=request.id)
            _reconcile_session_job_state(session)
            if _session_busy(session):
                raise ProtocolError(
                    "session_busy",
                    "Session already has a running job.",
                    request_id=request.id,
                )
            job = BridgeJob(
                job_id=_make_job_id(),
                session_id=session.session_id,
                created_at=_now_iso(),
                kind="code_review",
            )
            self._register_job_locked(session, job)

        def _start() -> None:
            thread = self._make_job_thread(
                session,
                job,
                target=self._run_code_review_job,
                args=(session, job, review_request),
                name=f"alysis-ide-code-review-{job.job_id}",
                daemon=True,
            )
            self._start_job_thread(session, job, thread)

        return {
            "session_id": session.session_id,
            "job_id": job.job_id,
            "scope": review_request.scope.value,
            "status": "started",
        }, _start

    def _run_code_review_job(
        self,
        session: BridgeSession,
        job: BridgeJob,
        review_request: ReviewRequest,
    ) -> None:
        session.surface.with_job(job.job_id)
        try:
            with self._state_lock:
                _mark_job_running(job)
            session.surface.emit_info(
                f"code_review_started {job.job_id} scope={review_request.scope.value}"
            )
            _check_job_cancelled(job)
            if self._code_review_runner is not None:
                review_payload = self._code_review_runner(
                    session.root,
                    session.agent_session,
                    review_request,
                )
            else:
                review_payload = _review_code(
                    session, review_request, BridgeCancellationToken(job)
                ).to_dict()
            _check_job_cancelled(job)
            result = {
                "session_id": session.session_id,
                "job_id": job.job_id,
                "status": "completed",
                **_json_object(review_payload),
            }
            with self._state_lock:
                _mark_job_completed(job, status="completed", exit_code=0, result=result)
                _reconcile_session_job_state(session)
            session.surface.emit_status_update(mode=session.mode)
            session.surface.emit_info(
                f"code_review_completed {job.job_id} scope={review_request.scope.value}"
            )
        except BridgeCancellationError as e:
            message = str(redact_secrets(e.reason or "cancelled_by_user"))
            with self._state_lock:
                _mark_job_completed(job, status="cancelled", exit_code=130, error=message)
                _reconcile_session_job_state(session)
            session.surface.emit_warning(f"code_review_cancelled {job.job_id} reason={message}")
        except Exception as e:  # noqa: BLE001
            message = str(redact_secrets(f"Code review failed: {e}"))
            with self._state_lock:
                job.error_code = "code_review_failed"
                _mark_job_completed(job, status="failed", exit_code=1, error=message)
                _reconcile_session_job_state(session)
            session.surface.emit_error("code_review_failed", message, False)
        finally:
            with self._state_lock:
                _reconcile_session_job_state(session)
                self._prune_terminal_jobs_locked()
            session.surface.with_job(None)

    def _code_review_job_result(self, request: ProtocolRequest) -> dict[str, Any]:
        job_id = _required_str(request.params, "job_id", request_id=request.id)
        job = self._require_job(job_id, request_id=request.id)
        if job.kind != "code_review":
            raise ProtocolError(
                "invalid_job",
                "Job is not a generic code review job.",
                request_id=request.id,
            )
        if job.status in ACTIVE_JOB_STATUSES:
            return {
                "session_id": job.session_id,
                "job_id": job.job_id,
                "status": job.status,
                "state": job.status,
                "complete": False,
                "cancellable": bool(job.cancellable and job.status in {"queued", "running"}),
                "cancellation_requested": job.cancellation_event.is_set(),
            }
        if job.status == "cancelled":
            return {
                "session_id": job.session_id,
                "job_id": job.job_id,
                "status": "cancelled",
                "state": "cancelled",
                "complete": True,
                "cancelled": True,
                "cancellation_reason": job.cancellation_reason,
                "job": _job_summary(job),
            }
        if job.status == "failed":
            raise ProtocolError(
                job.error_code or "code_review_failed",
                job.error or "Code review job failed.",
                request_id=request.id,
            )
        if job.result is None:
            raise ProtocolError(
                "code_review_failed",
                "Code review job completed without a result.",
                request_id=request.id,
            )
        return job.result

    def _request_host_action(
        self, session: BridgeSession, action: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if action == plugin_admission.ACTION:
            raise HostActionError(
                "unsupported_host_action", "Internal admission is not a tool action."
            )
        policy_owner = session.github_repository_policy
        arguments = github_policy.guard_arguments(
            session.github_repository_policy, action, arguments, session.github_discovery
        )
        if session.host_approval_protocol != 1:
            return self._exchange_host_action(session, action, arguments)
        prepared = self._exchange_host_action(session, action, arguments, phase="prepare")
        if (
            action in github_policy.REPOSITORY_ACTIONS
            and session.github_repository_policy is not policy_owner
        ):
            github_policy.fail()
        token = prepared.get("preparation_id")
        if not isinstance(token, str) or not re.fullmatch(r"pa_[a-f0-9]{32}", token):
            raise HostActionError(
                "invalid_host_preparation",
                "The host did not bind this action.",
                dispatch_state="not_dispatched",
            )
        for key in ("required", "write_effect"):
            if type(prepared.get(key)) is not bool:
                raise HostActionError(
                    "invalid_host_preparation",
                    "Invalid host effect descriptor.",
                    dispatch_state="not_dispatched",
                )
        context = None
        if "context" in prepared:
            try:
                context = normalize_connector_approval_context(prepared["context"])
            except ValueError as exc:
                raise HostActionError(
                    "invalid_host_preparation", str(exc), dispatch_state="not_dispatched"
                ) from exc
            # Only a plugin Alysis reviewed may be labelled verified in the approval. Hub apps
            # never come through the app: the engine runs their calls.
            if context["connector"] == "Verified" and not (
                action == CONNECTOR_MCP_ACTION and is_verified_connector(arguments.get("plugin_id"))
            ):
                raise HostActionError(
                    "invalid_host_preparation",
                    "Only a verified plugin's call can be labelled verified.",
                    dispatch_state="not_dispatched",
                )
            if context["connector"] == "Hub":
                raise HostActionError(
                    "invalid_host_preparation",
                    "A hub app's call is the engine's own, never the app's.",
                    dispatch_state="not_dispatched",
                )
        # A custom plugin's tool is a read only when the person marked it so in the descriptor
        # the engine verified; the host can't turn an unmarked tool into a read.
        if action == CONNECTOR_MCP_ACTION and not prepared["write_effect"]:
            _, connector_tool = _connector_catalog_tool(
                session, normalize_host_action_arguments(action, arguments)
            )
            if not connector_tool["readOnly"]:
                with suppress(HostActionError):
                    self._exchange_host_action(
                        session, action, arguments, phase="discard", prepared_token=token
                    )
                raise HostActionError(
                    "invalid_host_preparation",
                    "The host described a call the person didn't mark as reading only.",
                    dispatch_state="not_dispatched",
                )
        if session.mode == "readonly" and prepared["write_effect"]:
            with suppress(HostActionError):
                self._exchange_host_action(
                    session, action, arguments, phase="discard", prepared_token=token
                )
            raise HostActionError(
                "approval_denied_by_policy",
                "This action is unavailable in Read only.",
                dispatch_state="not_dispatched",
            )
        # Alysis's approval policy for plugins (an automatic review): main may describe a
        # reviewed change tool of a verified plugin as "own_change": it only changes the person's
        # own items in their account and can be undone. That change follows the chat's approval
        # mode, the AI reviewer and saved rules. Every other remote write still asks a person on
        # every call, also in Full Access. Main enforces the same rule before it sends anything.
        own_change = False
        if "effect" in prepared:
            if not (
                prepared["effect"] == "own_change"
                and action == CONNECTOR_MCP_ACTION
                and prepared["write_effect"]
                and is_verified_connector(arguments.get("plugin_id"))
            ):
                with suppress(HostActionError):
                    self._exchange_host_action(
                        session, action, arguments, phase="discard", prepared_token=token
                    )
                raise HostActionError(
                    "invalid_host_preparation",
                    "Only a verified plugin's reviewed change can follow the approval mode.",
                    dispatch_state="not_dispatched",
                )
            own_change = True
        preview = str(prepared.get("preview", action))[:10000]
        tool_metadata: dict[str, Any] = {}
        if action == CONNECTOR_MCP_ACTION:
            catalog, connector_tool = _connector_catalog_tool(
                session, normalize_host_action_arguments(action, arguments)
            )
            tool_metadata = {
                "mcp_server_id": catalog["server_id"],
                "mcp_tool_id": connector_tool["name"],
                **(
                    {"tool_server_rule": "ask_every_call"}
                    if not connector_tool["readOnly"] and not own_change
                    else {}
                ),
                **({"connector_effect": "own_change"} if own_change else {}),
            }
            # Use the existing MCP approval contract so the desktop can display
            # the exact reviewed arguments instead of only the connector label.
            preview = (
                f"Run MCP tool\nserver: {catalog['server_id']}\ntool: {connector_tool['name']}\nargs:\n"
                + json.dumps(redact_secrets(arguments["arguments"]), ensure_ascii=False)
            )
        request = ApprovalRequest(
            kind=str(prepared.get("kind", "host_action"))[:128],
            reason=str(prepared.get("reason", "This action needs authorization."))[:2000],
            preview=preview,
            command=action,
            metadata={
                "access": "write" if prepared["write_effect"] else "read",
                "host_action": action,
                "target": str(prepared.get("target", ""))[:2000],
                "prepared_action": token,
                **tool_metadata,
                **({"connector_context": context} if context is not None else {}),
                # The user's rule: remote connector writes always ask a person,
                # one call at a time, even in Full Access, except a verified plugin's
                # change in the person's own account (own_change, above).
                **(
                    {"mandatory_explicit_approval": True, "always_ask_person": True}
                    if prepared["write_effect"]
                    and action in REMOTE_CONNECTOR_WRITE_ACTIONS
                    and not own_change
                    else {}
                ),
            },
        )
        try:
            decision = decide_action_approval(
                request,
                mode=session.mode,
                root=session.root,
                surface=session.surface,
                can_ask_person=True,
                reviewer=getattr(session.agent_session, "approval_reviewer", None),
                requires_authorization=prepared["required"] or prepared["write_effect"],
            )
        except Exception:
            with suppress(HostActionError):
                self._exchange_host_action(
                    session, action, arguments, phase="discard", prepared_token=token
                )
            raise
        if not decision.allow:
            with suppress(HostActionError):
                self._exchange_host_action(
                    session, action, arguments, phase="discard", prepared_token=token
                )
            state = decision.status or "denied"
            raise HostActionError(
                "approval_" + state,
                "This action was not dispatched: approval " + state + ".",
                dispatch_state="not_dispatched",
            )
        job = session.active_job
        if session.closed or job is None or job.cancellation_event.is_set():
            raise HostActionError(
                "host_action_cancelled",
                "The owning task changed before dispatch.",
                dispatch_state="not_dispatched",
            )
        if (
            action in github_policy.REPOSITORY_ACTIONS
            and session.github_repository_policy is not policy_owner
        ):
            github_policy.fail()
        return self._exchange_host_action(
            session,
            action,
            arguments,
            phase="execute",
            prepared_token=token,
            write_effect=prepared["write_effect"],
        )

    def _exchange_host_action(
        self,
        session: BridgeSession,
        action: str,
        arguments: dict[str, Any],
        *,
        phase: str = "execute",
        prepared_token: str | None = None,
        write_effect: bool | None = None,
    ) -> dict[str, Any]:
        if action == plugin_admission.ACTION:
            self._p2_negotiate(session)
            if phase != "execute" or prepared_token is not None or write_effect is not False:
                plugin_projection.fail("unsupported")
        policy_owner = session.github_repository_policy
        normalized_action = str(action or "").strip()
        if not session.workspace_trusted:
            raise HostActionError(
                "host_action_workspace_untrusted",
                "IDE host actions are unavailable in an untrusted workspace.",
            )
        if normalized_action not in session.host_actions:
            raise HostActionError(
                "host_action_not_negotiated",
                "The IDE host did not negotiate this action for the owning session.",
            )
        arguments = github_policy.guard_arguments(
            session.github_repository_policy, normalized_action, arguments, session.github_discovery
        )
        normalized_arguments = normalize_host_action_arguments(normalized_action, arguments)
        if normalized_action == GOOGLE_MCP_ACTION:
            catalog = next(
                (c for c in session.google_mcp if c["service"] == normalized_arguments["service"]),
                None,
            )
            if catalog is None:
                raise HostActionError(
                    "google_plugin_inactive", "Google service was not negotiated."
                )
            assert_google_current(session.root, catalog)
            tool = next(
                (t for t in catalog["tools"] if t["name"] == normalized_arguments["name"]), None
            )
            if tool is None or (session.mode == "readonly" and not tool["readOnly"]):
                raise HostActionError(
                    "google_tool_unavailable", "Google tool is not enabled for this session."
                )
        if normalized_action == CONNECTOR_MCP_ACTION:
            catalog, tool = _connector_catalog_tool(session, normalized_arguments)
        if session.host_mcp is not None and (
            normalized_action in GITHUB_DISCOVERY_ACTIONS or normalized_action.startswith("github.")
        ):
            assert_host_mcp_current(session.root, session.host_mcp)
        if normalized_action in github_policy.REPOSITORY_ACTIONS:
            session.github_repository_policy.assert_plugin_current(session.root)
        if normalized_action in GITHUB_DISCOVERY_ACTIONS:
            if session.host_mcp is None:
                raise HostActionError(
                    "github_plugin_inactive", "The GitHub MCP plugin was not negotiated."
                )
            if session.host_mcp["protocol_version"] == 2:
                from ..mcp.github_discovery import discovery_arguments

                normalized_arguments = discovery_arguments(normalized_action, normalized_arguments)
            elif normalized_action == GITHUB_MCP_ACTION and set(normalized_arguments) != {
                "name",
                "arguments",
            }:
                raise HostActionError(
                    "invalid_github_mcp", "GitHub MCP v1 cannot execute a v2 call."
                )
        if normalized_action == GITHUB_MCP_ACTION and session.host_mcp["protocol_version"] == 1:
            tool = next(
                (
                    tool
                    for tool in session.host_mcp["tools"]
                    if tool["name"] == normalized_arguments["name"]
                ),
                None,
            )
            if tool is None or (session.mode == "readonly" and not tool["readOnly"]):
                raise HostActionError(
                    "github_mcp_tool_unavailable", "The MCP tool is not enabled for this session."
                )
        argument_limit = (
            connector_argument_limit(catalog)
            if normalized_action == CONNECTOR_MCP_ACTION
            else HOST_ACTION_MAX_ARGUMENT_BYTES
        )
        if json_size_bytes(normalized_arguments) > argument_limit:
            raise HostActionError(
                "host_action_arguments_too_large",
                "IDE host action arguments exceed the allowed size.",
            )

        with self._state_lock:
            _reconcile_session_job_state(session)
            job = session.active_job
            if session.closed or session.close_when_idle or not _job_is_active(job):
                raise HostActionError(
                    "host_action_session_inactive",
                    "IDE host actions require an active owning session job.",
                    dispatch_state="not_dispatched",
                )
            assert job is not None
            if job.cancellation_event.is_set():
                raise HostActionError(
                    "host_action_cancelled",
                    "The owning session job was cancelled before the IDE host action started.",
                    dispatch_state="not_dispatched",
                )

        # Old hosts cannot report a dispatch boundary. Classify their supported
        # actions conservatively so a timed-out mutation is never auto-retryable.
        effect = bool(write_effect)
        if session.host_approval_protocol == 0:
            effect = normalized_action not in {
                "tasks.list",
                "tasks.status",
                "debug.list",
                "debug.status",
                "github.repo.read",
                "github.pr.list",
                "mcp.github.discover",
                "mcp.github.describe",
                "terminal.list",
                "terminal.read",
                "connectors.status",
                "connectors.plugins.search",
                "connectors.plugins.offer",
                "connectors.github.repositories",
                "browser.list",
                "browser.read",
                "browser.snapshot",
                "browser.screenshot",
                "browser.open",
                "browser.navigate",
                "browser.back",
                "browser.forward",
                "browser.scroll",
            }
            if normalized_action in {GOOGLE_MCP_ACTION, CONNECTOR_MCP_ACTION} or (
                normalized_action == GITHUB_MCP_ACTION and session.host_mcp["protocol_version"] == 1
            ):
                effect = not tool["readOnly"]
        if (
            normalized_action in GITHUB_DISCOVERY_ACTIONS
            and session.host_mcp["protocol_version"] == 2
        ):
            with session.host_action_lock:
                session.github_discovery.begin(job.job_id)
                session.github_discovery.check(
                    normalized_action, normalized_arguments, readonly=session.mode == "readonly"
                )
                if normalized_action == GITHUB_MCP_ACTION:
                    loaded = session.github_discovery.loaded[
                        (normalized_arguments["target_id"], normalized_arguments["name"])
                    ]
                    effect = not loaded["readOnly"]

        host_action_id = f"ha_{uuid.uuid4().hex}"
        pending = PendingHostActionRecord(
            host_action_id=host_action_id,
            session_id=session.session_id,
            job_id=job.job_id,
            action=normalized_action,
            arguments=normalized_arguments,
            workspace_fence=session.workspace_fence,
            capability_fingerprint=session.host_capability_fingerprint,
            expires_at=_expires_at(self._host_action_timeout_seconds),
            deadline=time.monotonic() + self._host_action_timeout_seconds,
            write_effect=effect if phase == "execute" else False,
            phase=phase,
        )
        with session.host_action_lock:
            self._prune_resolved_host_actions_locked(session, time.monotonic())
            session.pending_host_actions[host_action_id] = pending

        session.surface.emit(
            ProtocolPayloadEvent(
                "host_action_requested",
                {
                    "protocol_version": HOST_ACTION_PROTOCOL_VERSION,
                    "host_action_id": pending.host_action_id,
                    "action": pending.action,
                    "arguments": _json_clone(pending.arguments),
                    "workspace_root": os.fspath(session.root),
                    "workspace_fence": pending.workspace_fence,
                    "capability_fingerprint": pending.capability_fingerprint,
                    "expires_at": pending.expires_at,
                    "max_result_bytes": HOST_ACTION_MAX_RESULT_BYTES,
                    "job_id": pending.job_id,
                    **(
                        {"phase": phase, "preparation_id": prepared_token}
                        if session.host_approval_protocol == 1
                        else {}
                    ),
                },
            )
        )

        cancellation_to_emit: tuple[PendingHostActionRecord, str] | None = None
        try:
            while not pending.done.wait(timeout=0.05):
                if normalized_action == plugin_admission.ACTION:
                    self._p2_live(session, job)
                with session.host_action_lock:
                    if pending.resolved:
                        break
                    if job.cancellation_event.is_set():
                        reason = _bounded_host_action_reason(
                            job.cancellation_reason or "cancelled_by_user"
                        )
                        self._resolve_host_action_error_locked(
                            session,
                            pending,
                            HostActionError(
                                "host_action_cancelled",
                                "The IDE host action was cancelled with its owning session job.",
                                dispatch_state="dispatched"
                                if pending.dispatched
                                else "not_dispatched"
                                if session.host_approval_protocol == 1
                                else "unknown",
                            ),
                            status="cancelled",
                        )
                        cancellation_to_emit = (pending, reason)
                        break
                    if time.monotonic() > pending.deadline:
                        self._resolve_host_action_error_locked(
                            session,
                            pending,
                            HostActionError(
                                "host_action_timeout",
                                "The dispatched host write may have completed; inspect its outcome before retrying."
                                if pending.write_effect
                                and (pending.dispatched or session.host_approval_protocol != 1)
                                else "The IDE host action did not respond before its deadline.",
                                retryable=not pending.write_effect
                                or (session.host_approval_protocol == 1 and not pending.dispatched),
                                dispatch_state="dispatched"
                                if pending.dispatched
                                else "not_dispatched"
                                if session.host_approval_protocol == 1
                                else "unknown",
                            ),
                            status="expired",
                        )
                        cancellation_to_emit = (pending, "deadline_exceeded")
                        break

            if cancellation_to_emit is not None:
                self._emit_host_action_cancelled(session, *cancellation_to_emit)
            with session.host_action_lock:
                if pending.error is not None:
                    raise pending.error
                if pending.result is None:
                    raise HostActionError(
                        "host_action_failed",
                        "The IDE host action ended without a bounded result.",
                    )
                try:
                    if normalized_action in github_policy.REPOSITORY_ACTIONS:
                        if (
                            session.github_repository_policy is not policy_owner
                            or session.closed
                            or session.active_job is not job
                            or job.cancellation_event.is_set()
                            or session.host_capability_fingerprint != pending.capability_fingerprint
                        ):
                            github_policy.fail()
                        session.github_repository_policy.assert_plugin_current(session.root)
                        github_policy.guard_arguments(
                            session.github_repository_policy,
                            normalized_action,
                            normalized_arguments,
                            session.github_discovery,
                        )
                        if phase == "execute":
                            github_policy.guard_result(
                                session.github_repository_policy,
                                normalized_action,
                                pending.result,
                                normalized_arguments,
                            )
                except HostActionError as exc:
                    # A refusal after transmission cannot claim that nothing was sent.
                    raise HostActionError(
                        exc.code,
                        exc.message,
                        retryable=False,
                        dispatch_state="dispatched"
                        if pending.dispatched
                        else "unknown"
                        if phase == "execute"
                        else "not_dispatched",
                    ) from exc
                if (
                    normalized_action in GITHUB_DISCOVERY_ACTIONS
                    and session.host_mcp["protocol_version"] == 2
                ):
                    assert_host_mcp_current(session.root, session.host_mcp)
                    if (
                        job.cancellation_event.is_set()
                        or session.closed
                        or session.active_job is not job
                    ):
                        raise HostActionError(
                            "host_action_cancelled",
                            "The owning GitHub operation changed before result delivery.",
                        )
                    session.github_discovery.check(
                        normalized_action, normalized_arguments, readonly=session.mode == "readonly"
                    )
                    if phase == "execute" and normalized_action != GITHUB_MCP_ACTION:
                        session.github_discovery.record(
                            normalized_action,
                            normalized_arguments,
                            pending.result,
                            readonly=session.mode == "readonly",
                        )
                return _json_clone(pending.result)
        finally:
            with session.host_action_lock:
                session.pending_host_actions.pop(host_action_id, None)
                self._prune_resolved_host_actions_locked(session, time.monotonic())

    def _resolve_host_action_error_locked(
        self,
        session: BridgeSession,
        pending: PendingHostActionRecord,
        error: HostActionError,
        *,
        status: str,
    ) -> bool:
        if pending.resolved:
            return False
        pending.error = error
        pending.status = status
        pending.resolved = True
        session.resolved_host_actions[pending.host_action_id] = ResolvedHostActionRecord(
            status=status,
            resolved_at=time.monotonic(),
        )
        pending.done.set()
        return True

    def _emit_host_action_cancelled(
        self,
        session: BridgeSession,
        pending: PendingHostActionRecord,
        reason: str,
    ) -> None:
        session.surface.emit(
            ProtocolPayloadEvent(
                "host_action_cancelled",
                {
                    "protocol_version": HOST_ACTION_PROTOCOL_VERSION,
                    "host_action_id": pending.host_action_id,
                    "action": pending.action,
                    "workspace_fence": pending.workspace_fence,
                    "capability_fingerprint": pending.capability_fingerprint,
                    "reason": _bounded_host_action_reason(reason),
                },
            )
        )

    def _cancel_pending_host_actions(self, session: BridgeSession, reason: str) -> None:
        clean_reason = _bounded_host_action_reason(reason)
        cancelled: list[PendingHostActionRecord] = []
        with session.host_action_lock:
            for pending in list(session.pending_host_actions.values()):
                resolved = self._resolve_host_action_error_locked(
                    session,
                    pending,
                    HostActionError(
                        "host_action_cancelled",
                        "The IDE host action was cancelled with its owning session.",
                        dispatch_state="dispatched"
                        if pending.dispatched
                        else "not_dispatched"
                        if session.host_approval_protocol == 1
                        else "unknown",
                    ),
                    status="cancelled",
                )
                if resolved:
                    cancelled.append(pending)
        for pending in cancelled:
            self._emit_host_action_cancelled(session, pending, clean_reason)

    def _clear_session_host_actions(self, session: BridgeSession) -> None:
        self._p2_retire(session_id=session.session_id)
        self._cancel_pending_host_actions(session, "session_cleared")
        with session.host_action_lock:
            self._prune_resolved_host_actions_locked(session, time.monotonic())

    def _prune_resolved_host_actions_locked(
        self,
        session: BridgeSession,
        now: float,
    ) -> None:
        cutoff = now - HOST_ACTION_RESOLUTION_RETENTION_SECONDS
        for host_action_id, resolved in list(session.resolved_host_actions.items()):
            if resolved.resolved_at < cutoff:
                session.resolved_host_actions.pop(host_action_id, None)
        overflow = len(session.resolved_host_actions) - HOST_ACTION_RESOLUTION_MAX
        if overflow <= 0:
            return
        oldest = sorted(
            session.resolved_host_actions.items(),
            key=lambda item: item[1].resolved_at,
        )
        for host_action_id, _resolved in oldest[:overflow]:
            session.resolved_host_actions.pop(host_action_id, None)

    def _standing_approval(
        self,
        session: BridgeSession,
        approval_request: ApprovalRequest,
    ) -> StandingApproval | None:
        """What the permission rules and session grants decide, without showing a prompt.

        The same rules :meth:`_request_approval` applies before it shows the card, in the same
        order: a deny rule wins; credential files, folders outside the project and "ask"
        rules need a person; an allow rule or an earlier "allow for session" grant
        decides the rest. ``None`` means no rule applies (the reviewer may decide).
        """

        kind = _approval_kind(approval_request)
        metadata = approval_request.metadata if isinstance(approval_request.metadata, dict) else {}
        from ..agent.artifact_output_observation import FileMetadataApproval
        from ..agent.scoped_access import SandboxAccessApproval

        authentication = (
            isinstance(approval_request, SandboxAccessApproval) and approval_request.authentication
        )
        # These host-owned requests retain the OS boundary. Metadata inspection
        # reads only the exact output's lstat data, never contents or workspace code.
        review_external = isinstance(
            approval_request, (SandboxAccessApproval, FileMetadataApproval)
        )
        files, sensitive, external_directory = _permission_paths(approval_request, session.root)
        try:
            evaluation = self._permission_policy_store.evaluate(
                PermissionRequest.create(
                    kind,
                    paths=files,
                    command=approval_request.command or approval_request.preview,
                    workspace_root=session.root,
                    sensitive=sensitive,
                    external_directory=external_directory,
                ),
                review_external=review_external,
            )
        except PermissionPolicyError:
            return StandingApproval("deny", "the permission rules could not be read")
        if evaluation.decision is PolicyEffect.DENY:
            return StandingApproval("deny", "a permission rule denies this")
        if (
            sensitive
            or authentication
            or (external_directory and not review_external)
            or metadata.get("mandatory_explicit_approval") is True
            or metadata.get("allow_for_session_disabled") is True
            or metadata.get("always_ask_person") is True
        ):
            return StandingApproval("ask_person", "this always needs your approval")
        asks_first = getattr(session.agent_session, "person_asks_first", None)
        if callable(asks_first) and asks_first(approval_request):
            return StandingApproval("ask_person", "you chose to be asked before this")
        if evaluation.decision is PolicyEffect.ASK and evaluation.matched_rule_id is not None:
            return StandingApproval("ask_person", "a permission rule asks every time")
        lets_read = getattr(session.agent_session, "owl_routine_reads", None)
        if callable(lets_read) and (answer := lets_read(approval_request)):
            if isinstance(answer, str):
                return StandingApproval("deny", answer, settled=True)
            return StandingApproval("allow", "a routine reads its own owl's chats", settled=True)
        if evaluation.decision is PolicyEffect.ALLOW and approval_request.outside_folder is None:
            return StandingApproval("allow", "a permission rule allows this")
        scope, scope_key, _warning = _approval_scope_for_request(
            kind, approval_request, session.root
        )
        if scope is None or scope_key is None or approval_request_is_destructive(approval_request):
            return None
        with session.approval_lock:
            self._prune_resolved_approvals_locked(session, time.monotonic())
            if _approved_scope_matches(session.approved_approval_scopes, kind, scope):
                return StandingApproval("allow", "you allowed this earlier in this session")
        return None

    def _request_approval(
        self,
        session: BridgeSession,
        approval_request: ApprovalRequest,
        emit_event: Callable[[Any], None],
    ) -> ApprovalDecision:
        approval_id = uuid.uuid4().hex
        kind = _approval_kind(approval_request)
        scope, scope_key, scope_warning = _approval_scope_for_request(
            kind, approval_request, session.root
        )
        allow_for_session_supported = scope is not None and scope_key is not None
        context = session.surface.context
        request_metadata = (
            approval_request.metadata if isinstance(approval_request.metadata, dict) else {}
        )
        current_tool_call_id = getattr(session.surface, "current_tool_call_id", None)
        tool_call_id = current_tool_call_id() if callable(current_tool_call_id) else None
        tool_call_id = (
            tool_call_id
            or str(
                request_metadata.get("tool_call_id") or request_metadata.get("call_id") or ""
            ).strip()
            or None
        )
        with self._state_lock:
            active_job = session.active_job
            job_id = context.job_id or (active_job.job_id if active_job is not None else None)
            job = self._jobs.get(job_id, active_job) if job_id is not None else None
        timeout_seconds = self._approval_timeout_seconds
        if job is not None and job.unattended:
            timeout_seconds = min(timeout_seconds, UNATTENDED_APPROVAL_TIMEOUT_SECONDS)
        if context.job_id is None and job_id is not None:
            # Helper threads do not inherit the surface's thread-local job.
            # Emit under the same server-owned job already bound below.
            emit_event = _emit_under_job(session.surface, job_id, emit_event)
        operation_id = (
            context.run_id or str(request_metadata.get("operation_id") or "").strip() or job_id
        )
        binding = build_approval_binding(
            approval_request,
            project_root=session.root,
            runtime_fingerprint=self._runtime_fingerprint,
            mode=session.mode,
            operation_id=operation_id,
            job_id=job_id,
            tool_call_id=tool_call_id,
            allow_for_session_supported=allow_for_session_supported,
        )
        if binding.destructive and allow_for_session_supported:
            scope = None
            scope_key = None
            allow_for_session_supported = False
            scope_warning = (
                "Allow for session is unavailable because destructive actions always require "
                "a fresh explicit decision."
            )
            binding = build_approval_binding(
                approval_request,
                project_root=session.root,
                runtime_fingerprint=self._runtime_fingerprint,
                mode=session.mode,
                operation_id=operation_id,
                job_id=job_id,
                tool_call_id=tool_call_id,
                allow_for_session_supported=False,
            )
        pending = PendingApprovalRecord(
            approval_id=approval_id,
            session_id=session.session_id,
            kind=kind,
            reason=str(approval_request.reason or ""),
            preview=str(approval_request.preview or ""),
            files=approval_file_paths(approval_request.files, project_root=session.root),
            command=str(approval_request.command) if approval_request.command is not None else None,
            metadata=_json_object(approval_request.metadata),
            scope=scope,
            scope_key=scope_key,
            allow_for_session_supported=allow_for_session_supported,
            allow_for_session_warning=None if allow_for_session_supported else scope_warning,
            expires_at=_expires_at(timeout_seconds),
            deadline=(time.monotonic() + timeout_seconds),
            binding=binding,
        )
        mandatory_explicit_approval = (
            pending.metadata.get("mandatory_explicit_approval") is True
            or pending.metadata.get("allow_for_session_disabled") is True
        )

        rule_paths, sensitive, external_directory = _permission_paths(
            approval_request, session.root
        )
        mandatory_explicit_approval = mandatory_explicit_approval or sensitive or external_directory
        if mandatory_explicit_approval:
            pending.allow_for_session_supported = False
            pending.allow_for_session_warning = "This operation requires one-time approval."
            pending.metadata["allow_for_session_disabled"] = True
        try:
            policy_evaluation = self._permission_policy_store.evaluate(
                PermissionRequest.create(
                    kind,
                    paths=rule_paths,
                    command=pending.command or pending.preview,
                    workspace_root=session.root,
                    sensitive=sensitive,
                    external_directory=external_directory,
                )
            )
        except PermissionPolicyError:
            policy_evaluation = PermissionEvaluation(
                decision=PolicyEffect.DENY,
                reason="permission_policy_error",
                matched_rule_id="override:policy_error",
                matched_rule_source="builtin_safety",
                specificity=2_147_483_647,
            )

        if (
            policy_evaluation.decision is PolicyEffect.ASK
            and policy_evaluation.matched_rule_id is not None
        ):
            pending.allow_for_session_supported = False
            pending.allow_for_session_warning = (
                pending.allow_for_session_warning
                or "The permission rule requires approval each time."
            )
            pending.metadata["allow_for_session_disabled"] = True

        # The response must bind the policy the user actually sees, including
        # one-time safety and explicit ask rules applied above.
        if pending.allow_for_session_supported != allow_for_session_supported:
            pending.binding = build_approval_binding(
                approval_request,
                project_root=session.root,
                runtime_fingerprint=self._runtime_fingerprint,
                mode=session.mode,
                operation_id=operation_id,
                job_id=job_id,
                tool_call_id=tool_call_id,
                allow_for_session_supported=pending.allow_for_session_supported,
            )

        if policy_evaluation.decision is PolicyEffect.DENY:
            decision = ApprovalDecision(allow=False, allow_for_session=False)
            pending.decision = decision
            pending.result_status = "denied_by_policy"
            emit_event(
                InfoEmitted(
                    message=(
                        "approval_auto_denied "
                        f"approval_id={approval_id} reason={policy_evaluation.reason}"
                    )
                )
            )
            emit_event(_approval_result_event(pending, decision, "denied_by_policy"))
            return decision

        if (
            not mandatory_explicit_approval
            and policy_evaluation is not None
            and policy_evaluation.decision is PolicyEffect.ALLOW
            and approval_request.outside_folder is None
        ):
            emit_event(
                InfoEmitted(
                    message=(
                        "approval_auto_allowed "
                        f"approval_id={approval_id} reason=persistent_permission_rule"
                    )
                )
            )
            return ApprovalDecision(allow=True, allow_for_session=False)
        auto_allowed = False
        with session.approval_lock:
            self._prune_resolved_approvals_locked(session, time.monotonic())
            # Stop and shutdown set their flag, then release the approvals registered so far. One
            # that arrives after that would have nobody left to release it, so it is never shown.
            if (
                self._closed
                or session.closed
                or (job is not None and job.cancellation_event.is_set())
            ):
                reason = (job.cancellation_reason if job is not None else None) or "session_closed"
                return ApprovalDecision(allow=False, status=f"cancelled:{reason}")
            if (
                pending.allow_for_session_supported
                and (
                    policy_evaluation.matched_rule_id is None
                    or policy_evaluation.decision is PolicyEffect.ALLOW
                )
                and _approved_scope_matches(session.approved_approval_scopes, kind, scope)
            ):
                auto_allowed = True
            else:
                session.pending_approvals[approval_id] = pending

        if auto_allowed:
            emit_event(
                InfoEmitted(
                    message=(
                        "approval_auto_allowed "
                        f"approval_id={approval_id} reason=allow_for_session_match"
                    )
                )
            )
            return ApprovalDecision(allow=True, allow_for_session=True)

        emit_event(_approval_prompt_event(pending))

        try:
            if not _answered_in_time(pending):
                with session.approval_lock:
                    if not pending.resolved:
                        self._expire_pending_approval_locked(session, pending)

            with session.approval_lock:
                decision = pending.decision or ApprovalDecision(allow=False)
                result_status = pending.result_status or ("allowed" if decision.allow else "denied")
                # _resolve_approval records a session grant exactly once. Adding it
                # again here could resurrect a grant revoked before this waiter ran.
            emit_event(_approval_result_event(pending, decision, result_status))
            return replace(decision, status=result_status)
        finally:
            with session.approval_lock:
                session.pending_approvals.pop(approval_id, None)
                self._prune_resolved_approvals_locked(session, time.monotonic())

    def _resolve_approval(
        self,
        *,
        session: BridgeSession,
        approval_id: str,
        allow: bool,
        allow_for_session: bool,
        response_bindings: dict[str, Any],
        request_id: RequestId,
    ) -> dict[str, Any]:
        now = time.monotonic()
        with session.approval_lock:
            self._prune_resolved_approvals_locked(session, now)
            pending = session.pending_approvals.get(approval_id)
            if pending is None:
                resolved = session.resolved_approvals.get(approval_id)
                if resolved is not None:
                    if resolved.duplicate_error:
                        raise ProtocolError(
                            "duplicate_response",
                            "Approval id was already resolved by a previous response.",
                            request_id=request_id,
                        )
                    return _json_clone(resolved.response)
                raise ProtocolError(
                    "unknown_approval",
                    "No pending approval exists with that id.",
                    request_id=request_id,
                )

            if pending.resolved:
                if pending.response is not None and pending.response.get("status") == "expired":
                    return _json_clone(pending.response)
                raise ProtocolError(
                    "duplicate_response",
                    "Approval id was already resolved by a previous response.",
                    request_id=request_id,
                )

            if now > pending.deadline:
                self._expire_pending_approval_locked(session, pending)
                return _json_clone(pending.response or _approval_response(pending, "expired"))

            if pending.binding is not None:
                current_policy_fingerprint = approval_policy_fingerprint(
                    mode=session.mode,
                    kind=pending.kind,
                    destructive=pending.binding.destructive,
                    allow_for_session_supported=pending.allow_for_session_supported,
                )
                if current_policy_fingerprint != pending.binding.policy_fingerprint:
                    self._invalidate_pending_approval_locked(
                        session,
                        pending,
                        status="stale",
                    )
                    raise ProtocolError(
                        "stale_approval",
                        "Approval policy changed while the action was waiting.",
                        request_id=request_id,
                    )
                _validate_optional_approval_bindings(
                    response_bindings,
                    pending,
                    request_id=request_id,
                )

            requested_session_allow = bool(allow_for_session)
            effective_session_allow = (
                bool(allow)
                and requested_session_allow
                and pending.allow_for_session_supported
                and pending.scope is not None
                and pending.scope_key is not None
            )
            warning = pending.allow_for_session_warning
            if requested_session_allow and not effective_session_allow:
                warning = warning or (
                    "Allow for session was downgraded to allow once because this approval "
                    "does not have an exact session-safe scope."
                )
                pending.allow_for_session_warning = warning

            decision = ApprovalDecision(
                allow=bool(allow),
                allow_for_session=effective_session_allow,
            )
            pending.decision = decision
            pending.result_status = "allowed" if decision.allow else "denied"
            pending.response = _approval_response(pending, "applied", decision=decision)
            pending.resolved = True
            if decision.allow and decision.allow_for_session:
                self._remember_approval_scope_locked(session, pending)
            session.resolved_approvals[approval_id] = ResolvedApprovalRecord(
                response=_json_clone(pending.response),
                resolved_at=now,
                duplicate_error=True,
            )
            pending.done.set()
            return _json_clone(pending.response)

    def _expire_pending_approval_locked(
        self,
        session: BridgeSession,
        pending: PendingApprovalRecord,
    ) -> None:
        decision = ApprovalDecision(allow=False, allow_for_session=False)
        pending.decision = decision
        pending.result_status = "expired"
        pending.response = _approval_response(pending, "expired", decision=decision)
        pending.resolved = True
        session.resolved_approvals[pending.approval_id] = ResolvedApprovalRecord(
            response=_json_clone(pending.response),
            resolved_at=time.monotonic(),
            duplicate_error=False,
        )
        pending.done.set()

    def _invalidate_pending_approval_locked(
        self,
        session: BridgeSession,
        pending: PendingApprovalRecord,
        *,
        status: str,
    ) -> None:
        decision = ApprovalDecision(allow=False, allow_for_session=False)
        pending.decision = decision
        pending.result_status = status
        pending.response = _approval_response(pending, status, decision=decision)
        pending.resolved = True
        session.resolved_approvals[pending.approval_id] = ResolvedApprovalRecord(
            response=_json_clone(pending.response),
            resolved_at=time.monotonic(),
            duplicate_error=False,
        )
        pending.done.set()

    def _remember_approval_scope_locked(
        self,
        session: BridgeSession,
        pending: PendingApprovalRecord,
    ) -> None:
        if pending.scope is None or pending.scope_key is None:
            return
        if any(record.key == pending.scope_key for record in session.approved_approval_scopes):
            return
        session.approved_approval_scopes.append(
            ApprovalScopeRecord(kind=pending.kind, scope=pending.scope, key=pending.scope_key)
        )

    def _prune_resolved_approvals_locked(self, session: BridgeSession, now: float) -> None:
        cutoff = now - APPROVAL_RESOLUTION_RETENTION_SECONDS
        for approval_id, resolved in list(session.resolved_approvals.items()):
            if resolved.resolved_at < cutoff:
                session.resolved_approvals.pop(approval_id, None)
        overflow = len(session.resolved_approvals) - APPROVAL_RESOLUTION_MAX
        if overflow <= 0:
            return
        oldest = sorted(
            session.resolved_approvals.items(),
            key=lambda item: item[1].resolved_at,
        )
        for approval_id, _resolved in oldest[:overflow]:
            session.resolved_approvals.pop(approval_id, None)

    def _clear_session_approvals(self, session: BridgeSession) -> None:
        with session.approval_lock:
            for pending in list(session.pending_approvals.values()):
                if not pending.resolved:
                    self._expire_pending_approval_locked(session, pending)
            session.pending_approvals.clear()
            session.approved_approval_scopes.clear()
            session.resolved_approvals.clear()

    def _cancel_pending_approvals(self, session: BridgeSession, reason: str) -> None:
        clean_reason = str(redact_secrets(reason or "cancelled_by_user"))
        with session.approval_lock:
            for pending in list(session.pending_approvals.values()):
                if pending.resolved:
                    continue
                decision = ApprovalDecision(allow=False, allow_for_session=False)
                pending.decision = decision
                pending.result_status = f"cancelled:{clean_reason}"
                pending.response = _approval_response(pending, "cancelled", decision=decision)
                pending.resolved = True
                session.resolved_approvals[pending.approval_id] = ResolvedApprovalRecord(
                    response=_json_clone(pending.response),
                    resolved_at=time.monotonic(),
                    duplicate_error=False,
                )
                pending.done.set()
            session.pending_approvals.clear()

    def _require_session_for_approval(
        self,
        session_id: str,
        *,
        request_id: RequestId,
    ) -> BridgeSession:
        try:
            return self._require_session(session_id, request_id=request_id)
        except ProtocolError as e:
            if e.code == "invalid_session_id":
                raise ProtocolError("invalid_request", e.message, request_id=request_id) from e
            raise

    def _require_session(
        self,
        session_id: str,
        *,
        request_id: RequestId,
        allow_closing: bool = False,
    ) -> BridgeSession:
        clean = session_id.strip()
        _validate_session_id(clean, request_id=request_id)
        with self._state_lock:
            session = self._sessions.get(clean)
        if session is None or session.closed:
            raise ProtocolError(
                "session_not_found", "Session was not found.", request_id=request_id
            )
        if session.close_when_idle and not allow_closing:
            raise ProtocolError(
                "session_closing",
                "Session cancellation is settling and owned resources are closing.",
                request_id=request_id,
            )
        return session

    def _register_job_locked(self, session: BridgeSession, job: BridgeJob) -> None:
        _assert_session_admission(session)
        self._prune_terminal_jobs_locked(reserve=1)
        from ..user_questions import question_broker

        questions = question_broker(session.surface)
        if questions is not None:
            questions.reset()
        session.active_job = job
        self._jobs[job.job_id] = job

    def _prune_terminal_jobs_locked(self, *, reserve: int = 0) -> None:
        target = max(0, self._job_history_max - max(0, reserve))
        if len(self._jobs) <= target:
            return
        for job_id, job in list(self._jobs.items()):
            if len(self._jobs) <= target:
                break
            if job.status in FINAL_JOB_STATUSES:
                self._jobs.pop(job_id, None)

    def _remove_session_locked(self, session_id: str) -> None:
        self._p2_retire(session_id=session_id)
        self._sessions.pop(session_id, None)
        self._event_buffers.pop(session_id, None)
        self._event_dropped_counts.pop(session_id, None)
        self._published_event_sequences.pop(session_id, None)
        self._trace_view_floors.pop(session_id, None)
        for job_id, job in list(self._jobs.items()):
            if job.session_id == session_id:
                self._jobs.pop(job_id, None)

    def _prune_closed_sessions_locked(self) -> None:
        closed_ids = [
            session_id for session_id, session in self._sessions.items() if session.closed
        ]
        excess = max(0, len(closed_ids) - self._closed_session_history_max)
        for session_id in closed_ids[:excess]:
            self._remove_session_locked(session_id)

    def _require_job(self, job_id: str, *, request_id: RequestId) -> BridgeJob:
        with self._state_lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise ProtocolError("job_not_found", "Job was not found.", request_id=request_id)
        return job

    def _close_session(self, session: BridgeSession, *, cancellation_owner: bool = False) -> None:
        with session.close_lock:
            with self._state_lock:
                if session.closed:
                    return
                if (
                    session.mutation_in_progress
                    or session.cancellation_uncertain
                    or (session.cancellation_transitions and not cancellation_owner)
                ):
                    raise BridgeSessionCleanupError(
                        "Session cancellation or mutation is still settling."
                    )
                if _session_worker_pending(session):
                    raise BridgeSessionCleanupError("Original worker is still settling.")
                session.close_when_idle = True
                self._p2_retire(session_id=session.session_id)
            self._clear_session_approvals(session)
            self._clear_session_host_actions(session)
            if session.managed_browser is not None:
                try:
                    session.managed_browser.close_all()
                except Exception as exc:
                    raise BridgeSessionCleanupError(
                        "Managed browser cleanup is incomplete; the session remains blocked."
                    ) from exc
            try:
                session.agent_session.close()
            except Exception as exc:
                raise BridgeSessionCleanupError(
                    "Agent session cleanup is incomplete; retry session close."
                ) from exc
            with self._state_lock:
                session.closed = True
            if session.host_actions:
                with suppress(Exception):
                    session.surface.emit(
                        ProtocolPayloadEvent(
                            "session_closed",
                            {
                                "protocol_version": HOST_ACTION_PROTOCOL_VERSION,
                                "workspace_fence": session.workspace_fence,
                                "capability_fingerprint": session.host_capability_fingerprint,
                            },
                        )
                    )
            with self._state_lock:
                self._prune_closed_sessions_locked()

    def _require_workspace_trusted(self, request: ProtocolRequest) -> None:
        trusted = _optional_bool_or_none(
            request.params,
            "workspace_trusted",
            request_id=request.id,
        )
        if trusted is not True:
            raise ProtocolError(
                "workspace_trust_required",
                "This IDE method mutates workspace-local Alysis Code state and requires workspace_trusted=true.",
                request_id=request.id,
            )

    def _require_confirmation(self, request: ProtocolRequest) -> None:
        yes = _optional_bool(request.params, "yes", default=False, request_id=request.id)
        confirm = _optional_bool(
            request.params,
            "confirm",
            default=False,
            request_id=request.id,
        )
        if not yes and not confirm:
            raise ProtocolError(
                "confirmation_required",
                "This method requires yes=true or confirm=true.",
                request_id=request.id,
            )

    def _trace_visible_events_locked(self, session_id: str) -> list[dict[str, Any]]:
        floor = self._trace_view_floors.get(session_id, 0)
        retained = self._event_buffers.get(session_id, ())
        return [event for event in retained if int(event.get("sequence") or 0) > floor]

    def _buffer_event_locked(self, clean_payload: dict[str, Any]) -> None:
        session_id = str(clean_payload.get("session_id") or "")
        if not session_id:
            return
        buffer = self._event_buffers.setdefault(session_id, deque(maxlen=self._event_replay_max))
        dropped_now = len(buffer) >= self._event_replay_max
        if dropped_now:
            self._event_dropped_counts[session_id] = (
                self._event_dropped_counts.get(session_id, 0) + 1
            )
        buffer.append(_json_clone(clean_payload))
        job_id = str(clean_payload.get("job_id") or "")
        if job_id:
            job = self._jobs.get(job_id)
            if job is not None:
                job.event_count += 1
                if dropped_now:
                    job.dropped_event_count += 1
                job.updated_at = _now_iso()

    def _publish_event(
        self,
        payload: dict[str, Any],
        write: Callable[[dict[str, Any]], None],
        *,
        replay: bool = False,
    ) -> None:
        # Producer threads can finish building envelopes in a different order
        # from their sequence allocations. Advance the wire cursor where replay
        # and the pipe become observable, including events excluded from replay.
        with self._state_lock:
            session_id = payload["session_id"]
            sequence = self._published_event_sequences.get(session_id, 0) + 1
            self._published_event_sequences[session_id] = sequence
            event = {**payload, "sequence": sequence}
            if replay:
                self._buffer_event_locked(event)
            write(event)

    def _record_and_write_event(self, payload: dict[str, Any]) -> None:
        clean_payload = redact_secrets(payload)
        if not isinstance(clean_payload, dict):
            return
        self._publish_event(clean_payload, self._write, replay=True)


def _browser_public_url(raw_url: Any) -> str | None:
    value = str(raw_url or "").strip()
    if not value:
        return None
    try:
        split = urlsplit(value)
        scheme = split.scheme.lower()
        hostname = split.hostname
        if scheme not in {"http", "https"} or not hostname:
            return None
        host = f"[{hostname}]" if ":" in hostname else hostname
        if split.port is not None:
            host = f"{host}:{split.port}"
        public_url = urlunsplit((scheme, host, split.path or "/", "", ""))
    except (TypeError, ValueError):
        return None
    return str(redact_secrets(public_url))


def _browser_status_payload(status: BrowserSessionStatus) -> dict[str, Any]:
    network_scope = "public"
    if status.allow_local_destinations:
        network_scope = (
            "public_loopback"
            if bool(getattr(status, "local_destinations_loopback_only", False))
            else "local_network"
        )
    return {
        "browser_session_id": status.session_id,
        "product": status.product,
        "state": status.state,
        "created_at": status.created_at,
        "allow_local_destinations": status.allow_local_destinations,
        "network_scope": network_scope,
        "active_url": _browser_public_url(status.active_url),
        "artifact_count": status.artifact_count,
    }


def _browser_artifact_payload(artifact: BrowserArtifact) -> dict[str, Any]:
    browser_session_id = artifact.artifact_id.split(":", 2)[1]
    return {
        "browser_session_id": browser_session_id,
        "artifact_id": artifact.artifact_id,
        "media_type": artifact.media_type,
        "size_bytes": artifact.size_bytes,
        "sha256": artifact.sha256,
    }


def _browser_protocol_payload(ide_session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    clean = redact_secrets(payload)
    if not isinstance(clean, dict):
        raise ProtocolError("browser_error", "Browser result was invalid.")
    if "url" in payload:
        # Navigation results are model-visible and persisted by IDE clients.
        # Redaction alone cannot recognize every signed/OAuth query parameter,
        # so apply the same structural URL minimization used by status/list.
        clean["url"] = _browser_public_url(payload.get("url"))
    browser_session_id = str(clean.pop("session_id", "") or "")
    return {
        "session_id": ide_session_id,
        "browser_session_id": browser_session_id,
        **clean,
    }


def _optional_browser_timeout(params: dict[str, Any], *, request_id: RequestId) -> float | None:
    raw = params.get("timeout_seconds")
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ProtocolError(
            "invalid_field", "timeout_seconds must be a positive number.", request_id=request_id
        )
    try:
        timeout = float(raw)
    except (TypeError, ValueError) as exc:
        raise ProtocolError(
            "invalid_field", "timeout_seconds must be a positive number.", request_id=request_id
        ) from exc
    if not 0.05 <= timeout <= 300 or timeout != timeout:
        raise ProtocolError(
            "invalid_field",
            "timeout_seconds must be between 0.05 and 300.",
            request_id=request_id,
        )
    return timeout


def _approval_kind(request: ApprovalRequest) -> str:
    return str(request.kind or "").strip() or "generic"


def _approval_scope_for_request(
    kind: str,
    request: ApprovalRequest,
    project: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:

    if _is_command_scoped_approval_kind(kind):
        command = _approval_command_scope_text(kind, request)
        if not command:
            return None, None, "Allow for session requires an exact command scope."
        folder = (_raw_approval_scope(request) or {}).get("cwd") or request.metadata.get("cwd")
        if project is not None:
            folder = command_folder(folder, project)
        scope = exact_command_scope(command, kind=kind, cwd=folder)
        return scope, _scope_key(scope), None

    if _is_file_approval_kind(kind):
        files = _normalized_files(request.files)
        if not files:
            return None, None, "Allow for session requires an exact file path set."
        scope = exact_file_set_scope(files, operation=kind)
        scope["kind"] = kind
        return scope, _scope_key(scope), None

    if kind == "verify_run":
        raw_scope = _raw_approval_scope(request)
        if _scope_type(raw_scope) == SCOPE_EXACT_VERIFY_COMMAND_SET:
            scope = dict(raw_scope or {})
            scope["type"] = SCOPE_EXACT_VERIFY_COMMAND_SET
            scope["kind"] = kind
            return scope, _scope_key(scope), None
        commands = _verification_commands_from_preview(request.preview)
        if not commands:
            return None, None, "Allow for session requires an exact verification command set."
        scope = exact_verify_command_set_scope(commands)
        scope["kind"] = kind
        return scope, _scope_key(scope), None

    return None, None, "Allow for session is unavailable for this approval kind."


def _approval_command_scope_text(kind: str, request: ApprovalRequest) -> str:
    if kind in SHELL_APPROVAL_KINDS:
        return str(request.command or request.preview or "").strip()
    if kind.startswith("mcp_tool_run:"):
        # "Allow for this session" covers one MCP tool (its alias), whatever the arguments.
        # Destructive MCP tools never get a session scope (see _request_approval).
        return str(request.command or "").strip()
    return str(request.preview or request.command or "").strip()


def _is_command_scoped_approval_kind(kind: str) -> bool:
    return (
        kind in SHELL_APPROVAL_KINDS
        or kind.startswith("custom_tool_run:")
        or kind.startswith("mcp_")
        or kind.startswith("mcp_tool_run:")
    )


def _is_file_approval_kind(kind: str) -> bool:
    return kind in FILE_APPROVAL_KINDS


def _raw_approval_scope(request: ApprovalRequest) -> dict[str, Any] | None:
    raw_scope = request.allow_for_session_scope
    if isinstance(raw_scope, dict):
        return dict(raw_scope)
    metadata = request.metadata
    if isinstance(metadata, dict):
        candidate = metadata.get("allow_for_session_scope")
        if isinstance(candidate, dict):
            return dict(candidate)
    return None


def _scope_type(scope: dict[str, Any] | None) -> str:
    if not isinstance(scope, dict):
        return ""
    return str(scope.get("type") or scope.get("scope_type") or "").strip()


def _verification_commands_from_preview(preview: str) -> list[str]:
    commands: list[str] = []
    for line in str(preview or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("$ "):
            command = stripped[2:].strip()
            if command:
                commands.append(command)
    return commands


def _approved_scope_matches(
    approved_scopes: list[ApprovalScopeRecord],
    kind: str,
    scope: dict[str, Any] | None,
) -> bool:
    if scope is None:
        return False
    scope_type = _scope_type(scope)
    for approved in approved_scopes:
        approved_type = _scope_type(approved.scope)
        if approved_type != scope_type or approved.kind != kind:
            continue
        if scope_type == SCOPE_EXACT_COMMAND_HASH:
            if all(approved.scope.get(part) == scope.get(part) for part in ("command_hash", "cwd")):
                return True
        elif scope_type == SCOPE_EXACT_FILE_SET:
            requested_files = set(_string_list(scope.get("files")))
            approved_files = set(_string_list(approved.scope.get("files")))
            if requested_files and requested_files.issubset(approved_files):
                return True
        elif scope_type == SCOPE_EXACT_VERIFY_COMMAND_SET:
            if approved.scope.get("commands_hash") == scope.get(
                "commands_hash"
            ) and approved.scope.get("command_count") == scope.get("command_count"):
                return True
    return False


def _emit_under_job(
    surface: Any, job_id: str, emit_event: Callable[[Any], None]
) -> Callable[[Any], None]:
    def emit(event: Any) -> None:
        previous_job = surface.context.job_id
        surface.with_job(job_id)
        try:
            emit_event(event)
        finally:
            surface.with_job(previous_job)

    return emit


def _approval_prompt_event(pending: PendingApprovalRecord) -> ProtocolPayloadEvent:
    metadata = dict(pending.metadata)
    metadata.setdefault("approval_kind", pending.kind)
    metadata.setdefault("kind", pending.kind)
    binding_payload = _approval_binding_payload(pending)
    return ProtocolPayloadEvent(
        "prompt_for_input",
        {
            "prompt_id": pending.approval_id,
            "prompt_text": pending.preview
            or pending.reason
            or f"Approval required: {pending.kind}",
            "kind": "approval",
            "approval_id": pending.approval_id,
            "approval_kind": pending.kind,
            "reason": pending.reason,
            "preview": pending.preview,
            "files": list(pending.files),
            "command": pending.command,
            "metadata": metadata,
            "expires_at": pending.expires_at,
            "scope": pending.scope,
            "allow_for_session_supported": pending.allow_for_session_supported,
            "allow_for_session_scope": pending.scope
            if pending.allow_for_session_supported
            else None,
            "allow_for_session_warning": pending.allow_for_session_warning,
            **binding_payload,
        },
    )


def _approval_result_event(
    pending: PendingApprovalRecord,
    decision: ApprovalDecision,
    status: str,
) -> ProtocolPayloadEvent:
    metadata = {
        "status": status,
        "allow": bool(decision.allow),
        "allow_for_session": bool(decision.allow_for_session),
        "allow_for_session_supported": pending.allow_for_session_supported,
    }
    binding_payload = _approval_binding_payload(pending, include_action=False)
    return ProtocolPayloadEvent(
        "prompt_for_input",
        {
            "kind": "approval_result",
            "approval_id": pending.approval_id,
            "status": status,
            "allow": bool(decision.allow),
            "allow_for_session": bool(decision.allow_for_session),
            "allow_for_session_supported": pending.allow_for_session_supported,
            "metadata": metadata,
            **binding_payload,
        },
    )


def _approval_response(
    pending: PendingApprovalRecord,
    status: str,
    *,
    decision: ApprovalDecision | None = None,
) -> dict[str, Any]:
    decision = decision or pending.decision or ApprovalDecision(allow=False)
    return {
        "session_id": pending.session_id,
        "approval_id": pending.approval_id,
        "status": status,
        "allow": bool(decision.allow),
        "allow_for_session": bool(decision.allow_for_session),
        "allow_for_session_supported": pending.allow_for_session_supported,
        "allow_for_session_scope": pending.scope if pending.allow_for_session_supported else None,
        "allow_for_session_warning": pending.allow_for_session_warning,
        **_approval_binding_payload(pending, include_action=False),
    }


def _approval_binding_payload(
    pending: PendingApprovalRecord,
    *,
    include_action: bool = True,
) -> dict[str, Any]:
    if pending.binding is None:
        return {}
    payload = pending.binding.renderer_payload()
    if not include_action:
        payload.pop("action", None)
    return _json_clone(redact_secrets(payload))


def _validate_optional_approval_bindings(
    params: dict[str, Any],
    pending: PendingApprovalRecord,
    *,
    request_id: RequestId,
) -> None:
    binding = pending.binding
    if binding is None:
        return
    expected: dict[str, str | None] = {
        "action_fingerprint": binding.action_fingerprint,
        "project_fingerprint": binding.project_fingerprint,
        "runtime_fingerprint": binding.runtime_fingerprint,
        "policy_fingerprint": binding.policy_fingerprint,
        "operation_id": binding.operation_id,
        "job_id": binding.job_id,
        "tool_call_id": binding.tool_call_id,
        "expires_at": pending.expires_at,
    }
    for field_name, expected_value in expected.items():
        if field_name not in params:
            continue
        supplied = params[field_name]
        if supplied is not None and not isinstance(supplied, str):
            raise ProtocolError(
                "invalid_request",
                f"{field_name} must be a string or null.",
                request_id=request_id,
            )
        normalized = supplied.strip() if isinstance(supplied, str) else None
        if normalized != expected_value:
            raise ProtocolError(
                "approval_binding_mismatch",
                f"{field_name} does not match the pending approval.",
                request_id=request_id,
            )


def _scope_key(scope: dict[str, Any]) -> str:
    return json.dumps(scope, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _normalized_files(files: Any) -> list[str]:
    if not isinstance(files, list | tuple):
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for item in files:
        text = str(item).strip().replace("\\", "/")
        if not text or text in seen:
            continue
        seen.add(text)
        normalized.append(text)
    return sorted(normalized)


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list | tuple):
        return []
    return [str(item) for item in value if str(item)]


def _json_object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return json.loads(json.dumps(value, ensure_ascii=True, default=str))


def _answered_in_time(pending: PendingApprovalRecord) -> bool:
    """Wait for the person's answer until the time of day the card names.

    That time counts too: Windows leaves the time a computer sleeps out of a wait, so a wait alone
    would go on long after the card's offer ended.
    """
    ends = datetime.fromisoformat(pending.expires_at) if pending.expires_at else None
    while not pending.done.wait(timeout=min(1.0, max(0.0, pending.deadline - time.monotonic()))):
        if time.monotonic() >= pending.deadline or (ends is not None and datetime.now(UTC) >= ends):
            return False
    return True


def _expires_at(timeout_seconds: float) -> str:
    return (
        (datetime.now(UTC) + timedelta(seconds=max(0.0, timeout_seconds)))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _mcp_lifecycle_protocol_error(
    exc: ConfigError | RuntimeError,
    *,
    request_id: RequestId,
) -> ProtocolError:
    if isinstance(exc, McpError):
        # MCP transport/client errors can contain a server-controlled stderr
        # tail or remote response body. Pattern redaction is defense in depth,
        # not proof that arbitrary credential material was recognized, so the
        # IDE protocol never echoes those diagnostics.
        return ProtocolError(
            "mcp_lifecycle_error",
            "The MCP server lifecycle operation failed. Server diagnostics were withheld; "
            "review the server configuration in a trusted local environment, then retry or "
            "recreate the IDE session.",
            request_id=request_id,
        )
    return ProtocolError(
        "mcp_lifecycle_error",
        str(redact_secrets(str(exc))),
        request_id=request_id,
    )


def _task_output_directory_param(params: dict[str, Any], *, request_id: RequestId) -> str | None:
    """session.create's task_output_directory: the host's default output folder for this session.

    The same value a host may set at launch as ALYSIS_DESKTOP_TASK_OUTPUT_DIRECTORY, given per
    session so one engine started ahead of time can serve any chat. Checked against the task
    when used (host_output_directory); a location, never a filesystem grant.
    """
    if "task_output_directory" not in params:
        return None
    value = params["task_output_directory"]
    if not isinstance(value, str) or not value.strip() or "\x00" in value or len(value) > 4096:
        raise ProtocolError(
            "invalid_params", "task_output_directory must be a folder path.", request_id=request_id
        )
    return value


def _reasoning_effort_param(params: dict[str, Any], *, request_id: RequestId) -> str | None:
    """session.create's reasoning_effort: the effort chosen for this session.

    The same value a host may set at launch as ALYSIS_RUN_REASONING_EFFORT ("auto": the model's
    own), given per session so one engine started ahead of time can serve any chat. Null: the
    saved settings decide, whatever this process was launched with. Whether the session's model
    offers the effort is checked where the value is used.
    """
    if "reasoning_effort" not in params:
        return None
    value = params["reasoning_effort"]
    if value is None:
        return ""
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise ProtocolError(
            "invalid_params",
            "reasoning_effort must be the name of an effort.",
            request_id=request_id,
        )
    return value.strip()


def _product_param(params: dict[str, Any], *, request_id: RequestId) -> str | None:
    """session.create's product: the product the host opened this session in, which the
    session names as itself ("work" or "code"). Absent: the Engine's default, Alysis Code."""
    if "product" not in params:
        return None
    value = params["product"]
    if not isinstance(value, str) or value not in PRODUCT_OPENINGS:
        raise ProtocolError(
            "invalid_params",
            f"product must be one of: {', '.join(sorted(PRODUCT_OPENINGS))}.",
            request_id=request_id,
        )
    return value


def _mode_param(params: dict[str, Any], *, request_id: RequestId) -> str:
    mode = str(params.get("mode") or "review").strip().lower()
    if mode not in SUPPORTED_MODES:
        raise ProtocolError(
            "invalid_mode",
            f"Unsupported mode: {mode or '(missing)'}.",
            request_id=request_id,
        )
    return mode


def _review_code(
    session: BridgeSession, request: ReviewRequest, token: BridgeCancellationToken
) -> CodeReviewResult:
    """Review with the models of the ``review_models`` setting, else with the chat's own client."""
    from ..cli_impl.tui.review_client import create_engine_for_review_models, dispose_review_engine

    client = getattr(session.agent_session, "client", None)
    if client is None:
        raise RuntimeError("Active session has no provider client for code review.")
    engine = create_engine_for_review_models(
        session.root,
        session.agent_session.cfg,
        token,
        api_key=str(getattr(session.agent_session, "api_key", "") or ""),
    ) or CodeReviewEngine(
        session.root,
        ChatReviewerClient(
            client,
            cancellation_token=token,
            stream=getattr(session.agent_session, "stream", True),
        ),
    )
    try:
        return engine.review(request, cancellation_token=token)
    finally:
        dispose_review_engine(engine)


def _code_review_request(params: dict[str, Any], *, request_id: RequestId) -> ReviewRequest:
    scope = str(params.get("scope") or "working_tree").strip().lower()
    try:
        if scope == "working_tree":
            review = ReviewRequest.working_tree()
        elif scope == "branch":
            review = ReviewRequest.branch(
                base=_required_str(params, "base", request_id=request_id),
                head=_optional_str(params, "head", request_id=request_id) or "HEAD",
            )
        elif scope == "commit":
            review = ReviewRequest.commit(_required_str(params, "revision", request_id=request_id))
        elif scope == "range":
            review = ReviewRequest.revision_range(
                base=_required_str(params, "base", request_id=request_id),
                head=_required_str(params, "head", request_id=request_id),
            )
        else:
            raise InvalidReviewRequest(f"unsupported review scope: {scope or '(missing)'}")
        wanted = _optional_str(params, "instructions", request_id=request_id) or ""
        review = replace(review, instructions=wanted)
        review.validate()
        return review
    except InvalidReviewRequest as exc:
        raise ProtocolError(
            "invalid_review_request",
            str(redact_secrets(exc)),
            request_id=request_id,
        ) from exc


def _apply_session_sandbox_profile(
    cfg: Any, params: dict[str, Any], *, request_id: RequestId
) -> None:
    if "sandbox_profile" in params:
        profile = _optional_str(params, "sandbox_profile", request_id=request_id) or "default"
        if profile not in {"default", "strict", "warn", "off"}:
            raise ProtocolError(
                "invalid_field", "Unsupported sandbox_profile.", request_id=request_id
            )
        if profile != "default":
            apply_sandbox_mode_to_config(cfg, profile)


def _apply_session_profile(cfg: Any, params: dict[str, Any], *, request_id: RequestId) -> None:
    """session.create's profile: the saved profile this one session runs on."""
    profile = _optional_str(params, "profile", request_id=request_id)
    if profile:
        model = str(params.get("model") or "").strip()
        _use_saved_profile(cfg, cfg, profile, model=model, request_id=request_id)


def _pictures_on_profile(saved: Any, name: str) -> Any:
    """The image generation of a session once it runs on the saved profile ``name``.

    A session's own settings name the image service and key of the connection it was opened on:
    kept, they would send the next connection's key there.
    """
    from ..account_images import session_image_generation
    from ..profiles import get_profile

    if get_profile(saved, name) is None:
        return saved.image_generation
    cfg = clone_cfg(saved)
    set_active_profile(cfg, name)
    return session_image_generation(cfg)


def _use_saved_profile(
    cfg: Any, saved: Any, name: str, *, model: str, request_id: RequestId
) -> None:
    """Put one session's config on a saved profile, and on ``model`` when it names one."""
    from ..profiles import (
        SUBSCRIPTION_SELECTION_REQUIRED_KEY,
        get_profile,
        update_active_profile_defaults,
    )

    profile = get_profile(saved, name)
    if profile is None:
        raise ProtocolError(
            "config_error", f"Unknown provider profile: {name}", request_id=request_id
        )
    if saved is not cfg:
        add_profile(cfg, profile, allow_auth_profile_update=True)
    set_active_profile(cfg, profile.name)
    # A session on a profile runs the engine's own agent on it.
    cfg.execution.backend = "native"
    cfg.execution.runtime = None
    if model and profile.auth_provider:
        # A subscription runs only on a model the person chose, and for this session they chose
        # this one. The effort they chose belongs to the model they chose it with.
        effort = profile.reasoning_effort if profile.default_model == model else None
        update_active_profile_defaults(
            cfg,
            default_model=model,
            reasoning_effort=effort or "auto",
            allow_subscription_selection=True,
        )
        cfg.extra_fields.pop(SUBSCRIPTION_SELECTION_REQUIRED_KEY, None)
    if model:
        cfg.model = model


def _apply_config_overrides(cfg: Any, params: dict[str, Any], *, request_id: RequestId) -> None:
    model = str(params.get("model") or "").strip()
    base_url = str(params.get("base_url") or "").strip()
    if model:
        cfg.model = model
    if base_url:
        normalized_base_url = _validate_ide_base_url(base_url, request_id=request_id)
        cfg.base_url = normalized_base_url
        _activate_transient_native_profile(
            cfg,
            model=str(getattr(cfg, "model", "") or "").strip(),
            base_url=normalized_base_url,
        )
    if "temperature" in params and params.get("temperature") is not None:
        try:
            temperature = float(params["temperature"])
        except (TypeError, ValueError) as exc:
            raise ProtocolError(
                "invalid_field", "temperature must be a number.", request_id=request_id
            ) from exc
        if not 0 <= temperature <= 2:
            raise ProtocolError(
                "invalid_field",
                "temperature must be between 0 and 2.",
                request_id=request_id,
            )
        _apply_legacy_temperature_override(cfg, temperature)
    if "stream" in params:
        cfg.stream = _optional_bool(
            params, "stream", default=bool(getattr(cfg, "stream", False)), request_id=request_id
        )


def _redact_bridge_error(value: Any) -> str:
    """Redact a bridge failure before it can reach a job, event, or response."""

    from ..failure_category import is_provider_billing_error
    from ..llm.types import LLMError
    from ..llm_error_display import friendly_llm_error_message

    display = (
        friendly_llm_error_message(value)
        if isinstance(value, LLMError) and is_provider_billing_error(value)
        else str(value)
    )
    return str(redact_secrets(display))


def _validate_ide_base_url(base_url: str, *, request_id: RequestId) -> str:
    try:
        normalized = validate_base_url(base_url)
        parsed = urlparse(normalized)
    except (ConfigError, ValueError) as exc:
        raise ProtocolError(
            "invalid_base_url",
            "base_url must be an absolute HTTP(S) URL without userinfo, query, or fragment.",
            request_id=request_id,
        ) from exc
    if parsed.username is not None or parsed.password is not None:
        raise ProtocolError(
            "invalid_base_url",
            "base_url must be an absolute HTTP(S) URL without userinfo, query, or fragment.",
            request_id=request_id,
        )
    return normalized


def _activate_transient_native_profile(cfg: Any, *, model: str, base_url: str) -> None:
    """Detach an IDE endpoint override from the persisted active auth profile.

    ``cfg`` is the per-session deep clone created by the bridge. A fresh profile
    name prevents stored profile credentials from shadowing the API key forwarded
    by the extension, while ``api_key_env`` keeps the secret outside the protocol.
    This helper deliberately does not save the cloned config.
    """

    profile = ProfileSpec(
        name=f"ide-native-{uuid.uuid4().hex}",
        protocol=OPENAI_COMPAT_PROTOCOL,
        base_url=base_url,
        api_key_env="ALYSIS_API_KEY",
        default_model=model,
        # Only the address is the session's own; the effort stays the one chosen in settings.
        reasoning_effort=str(getattr(cfg, "llm_reasoning_effort", "") or "") or None,
    )
    add_profile(cfg, profile)
    set_active_profile(cfg, profile.name)


def _ensure_chat_loop_facade() -> Any:
    """Inject the chat-loop globals the interactive CLI facade normally provides.

    ``cli_impl.chat.loop`` resolves a handful of helpers from its module
    globals (``_rebuild_session_tools_for_mode``,
    ``refresh_session_environment_context_message``, ...) that the
    interactive ``alysis chat`` startup copies in from the CLI module. The
    bridge reuses the loop's mutation primitives (``_apply_chat_effective_mode``,
    ``_apply_chat_persona``, ``_apply_config_menu_changes_to_session``) without
    that startup, so every session mutation from the IDE (Plan/Act switch,
    model picker, stream toggle) died with ``NameError`` and surfaced as
    "The IDE bridge encountered an unexpected internal error". ``setdefault``
    keeps a facade that already ran authoritative.
    """
    from ..agent.prompt_context import (
        refresh_session_environment_context_message,
        refresh_session_workspace_binding_context_message,
    )
    from ..cli_impl.chat import loop as chat_loop
    from ..cli_impl.commands.startup import _refresh_chat_hud_context_cache
    from ..cli_impl.commands.welcome import _rebuild_session_tools_for_mode

    loop_globals = chat_loop.__dict__
    loop_globals.setdefault("_rebuild_session_tools_for_mode", _rebuild_session_tools_for_mode)
    loop_globals.setdefault(
        "refresh_session_environment_context_message",
        refresh_session_environment_context_message,
    )
    loop_globals.setdefault(
        "refresh_session_workspace_binding_context_message",
        refresh_session_workspace_binding_context_message,
    )
    loop_globals.setdefault("_refresh_chat_hud_context_cache", _refresh_chat_hud_context_cache)
    return chat_loop


def _apply_agent_session_mode(agent_session: Any, mode: str) -> None:
    """Switch a bridge session's mode through the chat loop's mutation primitive."""
    chat_loop = _ensure_chat_loop_facade()
    chat_loop._apply_chat_effective_mode(
        session=agent_session,
        next_mode=mode,
    )


def _apply_agent_session_persona(agent_session: Any, *, persona: str, source: str) -> str:
    """Apply a persona through the chat loop's single mutation primitive.

    The bridge deliberately reuses ``_apply_chat_persona`` instead of
    reimplementing the clamp/write-scope/model-swap/restore logic; the same
    injection shim as ``_refresh_agent_session_config`` covers bridges
    embedded without the full CLI facade wiring.
    """
    chat_loop = _ensure_chat_loop_facade()
    return str(
        chat_loop._apply_chat_persona(
            session=agent_session,
            persona=persona,
            source=source,
        )
    )


def _apply_bridge_session_persona(agent_session: Any) -> str:
    """Start a new bridge session on the persona ``alysis chat`` would.

    The IDE creates each turn's session under the chat's own id, so the new
    session continues the chat's log. When that log records a persona it is
    applied again, as ``/resume`` does (``_reapply_resumed_persona``);
    otherwise the configured ``default_persona`` is applied once, as chat
    startup does (``_apply_startup_persona``). Applying the default every time
    would log it over the persona the chat switched to. Returns the source the
    session reports: "resume" or "config".
    """
    chat_loop = _ensure_chat_loop_facade()
    if chat_loop._load_resumed_persona(agent_session):
        chat_loop._reapply_resumed_persona(session=agent_session, console=None)
        return "resume"
    chat_loop._apply_startup_persona(session=agent_session, console=None)
    return "config"


def _attach_session_persona_registry(agent_session: Any, *, cfg: Any, root: Path) -> None:
    """Give bridge sessions the custom-persona registry interactive chat builds.

    ``create_session`` loads ``.alysis_personas`` only for interactive chat
    runtimes (the bridge creates sessions with ``non_interactive=True``), so
    the bridge attaches the registry itself. The loader keeps the chat path's
    discipline: fail-closed parsing, builtins never shadowed, custom persona
    bodies stay marked untrusted, and loader failures never break session
    creation.
    """
    if not persona_modes_enabled(cfg):
        return
    if getattr(agent_session, "persona_registry", None) is not None:
        return
    try:
        loaded, warnings = load_custom_personas(root)
    except Exception:  # noqa: BLE001 - custom personas must not break session create
        loaded, warnings = {}, ()
    with suppress(Exception):
        agent_session.persona_registry = dict(loaded) or None
        agent_session.persona_registry_warnings = tuple(warnings)


def _refresh_agent_session_config(agent_session: Any, cfg: Any) -> None:
    chat_loop = _ensure_chat_loop_facade()
    chat_loop._apply_config_menu_changes_to_session(session=agent_session, cfg=cfg)


def _resolve_workspace(
    path: Path,
    *,
    request_id: RequestId,
) -> Any:
    """The folder a host names. It is one a person opened there or a task's own, never where a
    command happened to start, so it may hold any number of files."""
    try:
        return resolve_startup_workspace_binding(
            requested_path=path,
            interactive=False,
            create_if_missing=False,
            allow_broad_workspace=False,
            chosen_folder=True,
            source="ide_protocol",
            action=WorkspaceAction.CHAT,
            console=None,
            allow_subprocess=True,
        )
    except WorkspaceBindingError as e:
        raise ProtocolError("workspace_rejected", str(e), request_id=request_id) from e


def _make_job_id() -> str:
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"job_{ts}_{uuid.uuid4().hex[:8]}"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# Results from remote MCP servers: one the engine can't use fails that call, not the channel.
_REMOTE_MCP_RESULT_ACTIONS = frozenset({"mcp.github.call", "mcp.google.call", "mcp.connector.call"})


def _required_str(params: dict[str, Any], field: str, *, request_id: RequestId) -> str:
    value = params.get(field)
    if value is None or str(value).strip() == "":
        raise ProtocolError("missing_field", f"{field} is required.", request_id=request_id)
    if not isinstance(value, str):
        raise ProtocolError("invalid_field", f"{field} must be a string.", request_id=request_id)
    return value.strip()


def _approval_required_str(
    params: dict[str, Any],
    field: str,
    *,
    request_id: RequestId,
) -> str:
    value = params.get(field)
    if value is None or str(value).strip() == "":
        raise ProtocolError("invalid_request", f"{field} is required.", request_id=request_id)
    if not isinstance(value, str):
        raise ProtocolError("invalid_request", f"{field} must be a string.", request_id=request_id)
    return value.strip()


def _message_param(params: dict[str, Any], *, request_id: RequestId) -> str:
    if "message" in params:
        return _required_str(params, "message", request_id=request_id)
    if "instruction" in params:
        return _required_str(params, "instruction", request_id=request_id)
    raise ProtocolError("missing_field", "message is required.", request_id=request_id)


def _model_reads_images(cfg: Any) -> bool:
    if not str(getattr(cfg, "model", "") or ""):
        return False
    from ..model_registry import model_reads_images

    try:
        return model_reads_images(cfg)
    except Exception:  # noqa: BLE001 - an unreadable catalog means text only, never a failed status.
        return False


def _session_status_payload(session: BridgeSession) -> dict[str, Any]:
    cfg = getattr(session.agent_session, "cfg", None)
    messages = getattr(session.agent_session, "messages", None)
    active_workdir = None
    active_workdir_relpath = None
    try:
        active_workdir = os.fspath(resolve_session_active_workdir_path(session.agent_session))
        active_workdir_relpath = resolve_session_active_workdir_relpath(session.agent_session)
    except Exception:  # noqa: BLE001 - status should remain best effort.
        pass
    return {
        "session_id": session.session_id,
        "workspace_root": os.fspath(session.root),
        "mode": session.mode,
        "persona": normalize_persona(
            getattr(session.agent_session, "persona", DEFAULT_PERSONA),
            getattr(session.agent_session, "persona_registry", None),
        ),
        "persona_source": session.persona_source,
        "closed": bool(session.closed),
        "active_job": _job_summary(session.active_job) if session.active_job else None,
        "last_job": _job_summary(session.last_job) if session.last_job else None,
        "model": str(getattr(cfg, "model", "") or ""),
        # Host-mounted MCP servers: how many of each one's tools go with every request.
        "mcp_up_front": list(getattr(session.agent_session, "mcp_up_front", None) or []),
        # Whether the model takes images: in a prompt and in tool results alike.
        "model_reads_images": _model_reads_images(cfg),
        "base_url": str(redact_secrets(getattr(cfg, "base_url", "") or "")),
        "base_url_redacted": False,
        "temperature": getattr(cfg, "temperature", None),
        "stream": bool(getattr(cfg, "stream", False)),
        "max_steps": int(getattr(cfg, "max_steps", 0) or 0),
        "no_log": bool(getattr(session.agent_session, "no_log", False)),
        "yes": bool(getattr(session.agent_session, "yes", False)),
        "subagents_enabled": bool(getattr(cfg, "subagents_enabled", False)),
        "active_workdir": active_workdir,
        "active_workdir_relpath": active_workdir_relpath,
        "effective_verification_commands": _list_of_strings(
            getattr(session.agent_session, "verify_cmd", getattr(cfg, "verify_commands", []))
        ),
        "message_count": len(messages) if isinstance(messages, list) else 0,
        "pending_images": len(session.pending_images),
        "pending_approvals": len(session.pending_approvals),
        "pending_host_actions": len(session.pending_host_actions),
        "host_actions": sorted(session.host_actions),
        "workspace_trusted": session.workspace_trusted,
    }


def _ordered_persona_definitions(registry: Any) -> list[Any]:
    """Builtins in definition order, then customs sorted by name.

    The same ordering the TUI persona picker and ``next_persona`` cycling use.
    """
    personas = all_personas(registry)
    order = list(PERSONA_NAMES)
    if registry:
        order += sorted(str(name) for name in registry if name not in BUILTIN_PERSONAS)
    return [personas[name] for name in order if name in personas]


def _persona_definition_payload(definition: Any) -> dict[str, Any]:
    # Deliberately excludes overlay_prompt and prompt_trust: the IDE renders
    # names and postures, never prompt bodies. The wire vocabulary for
    # source_scope is fixed at builtin|custom; the loader's finer-grained
    # project/user provenance both map to custom.
    source_scope = str(definition.source_scope)
    return {
        "name": str(definition.name),
        "description": str(definition.description),
        "default_exec_mode": str(definition.default_exec_mode),
        "model_role": str(definition.model_role),
        "source_scope": "builtin" if source_scope == "builtin" else "custom",
        "allow_write_globs": [str(glob) for glob in definition.allow_write_globs],
    }


def _session_subagents_payload(session: BridgeSession) -> dict[str, Any]:
    cfg = getattr(session.agent_session, "cfg", None)
    registry = getattr(session.agent_session, "subagent_registry", None)
    available = sorted(str(name) for name in registry) if isinstance(registry, dict) else []
    enabled = bool(getattr(session.agent_session, "subagents_enabled", False))
    if cfg is not None:
        enabled = bool(getattr(cfg, "subagents_enabled", enabled))
    return {
        "session_id": session.session_id,
        "enabled": enabled,
        "available": available,
        "available_count": len(available),
        "explicit_execution_supported": False,
        "explicit_execution_policy": "IDE v1 supports status/toggle only; explicit subagent execution remains CLI-only until a separate approval and lifecycle model exists.",
        "lifecycle_event": "subagent_state_changed",
        "execution_lifecycle": "in_turn_parent_owned",
        "cancellation": "parent_job",
        "independently_resumable": False,
        "secret_values_included": False,
    }


def _trace_level_param(params: dict[str, Any], *, request_id: RequestId) -> str:
    level = str(params.get("level") or "").strip().lower()
    if level not in TRACE_LEVELS:
        raise ProtocolError(
            "invalid_trace_level",
            "Trace level must be off, compact, or full.",
            request_id=request_id,
        )
    return level


def _session_trace_level(session: BridgeSession) -> str:
    level = str(getattr(session.surface, "trace_level", "") or "").strip().lower()
    return level if level in TRACE_LEVELS else "compact"


def _set_session_trace_level(session: BridgeSession, level: str) -> str:
    setter = getattr(session.surface, "set_trace_level", None)
    if callable(setter):
        applied = str(setter(level) or "").strip().lower()
    else:
        session.surface.trace_level = level
        applied = level
    if applied not in TRACE_LEVELS:
        applied = "compact"
    agent_surface = getattr(session.agent_session, "surface", None)
    if agent_surface is not session.surface:
        agent_setter = getattr(agent_surface, "set_trace_level", None)
        if callable(agent_setter):
            agent_setter(applied)
        elif agent_surface is not None:
            with suppress(Exception):
                agent_surface.trace_level = applied
    return applied


def _session_trace_status_payload(session: BridgeSession, retained_events: int) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "supported": True,
        "level": _session_trace_level(session),
        "reasoning_events": bool(getattr(session.surface, "reasoning_trace_events", False)),
        "levels": sorted(TRACE_LEVELS),
        "retained_events": retained_events,
        "redacted": True,
        "secret_values_included": False,
        "max_events": TRACE_EVENT_RESPONSE_MAX,
        "max_bytes": TRACE_ARTIFACT_MAX_BYTES,
        "full_trace_requires_confirmation": True,
        "raw_provider_headers_included": False,
        "environment_variables_included": False,
    }


def _bounded_trace_events(
    events: list[dict[str, Any]],
    *,
    max_events: int,
    max_bytes: int,
    after_sequence: int | None,
) -> dict[str, Any]:
    if after_sequence is None:
        selected_all = events[-max_events:]
        truncated_by_event_count = len(events) > len(selected_all)
    else:
        selected_after = [
            event for event in events if int(event.get("sequence") or 0) > after_sequence
        ]
        selected_all = selected_after[:max_events]
        truncated_by_event_count = len(selected_after) > len(selected_all)
    selected: list[dict[str, Any]] = []
    bytes_used = 0
    truncated_by_bytes = False
    for event in selected_all:
        safe_event = redact_secrets(_json_clone(event))
        encoded = json.dumps(safe_event, ensure_ascii=True, sort_keys=True).encode(
            "utf-8",
            errors="replace",
        )
        if selected and bytes_used + len(encoded) > max_bytes:
            truncated_by_bytes = True
            break
        if not selected and len(encoded) > max_bytes:
            truncated_by_bytes = True
            break
        selected.append(safe_event)
        bytes_used += len(encoded)
    return {
        "events": selected,
        "count": len(selected),
        "total_retained": len(events),
        "bytes": bytes_used,
        "truncated": truncated_by_event_count or truncated_by_bytes,
        "truncated_by_event_count": truncated_by_event_count,
        "truncated_by_bytes": truncated_by_bytes,
        "lowest_retained_sequence": int(events[0]["sequence"]) if events else None,
        "highest_retained_sequence": int(events[-1]["sequence"]) if events else None,
    }


def _terminal_manager(session: BridgeSession) -> Any | None:
    manager = getattr(session.agent_session, "terminal_manager", None)
    if manager is None:
        return None
    if not callable(getattr(manager, "list", None)):
        return None
    return manager


def _started_previews(session: BridgeSession) -> list[dict[str, Any]]:
    manager = getattr(session.agent_session, "durable_service_manager", None)
    return [] if manager is None else manager.started_previews()


def _terminal_address(manager: Any, summary: Any) -> str | None:
    address_of = getattr(manager, "address", None)
    if not callable(address_of):
        return None
    try:
        address = address_of(summary.process_id)
    except KeyError:
        # Taken off the manager's list since the summary was made.
        return None
    if address is None:
        return None
    shown = str(redact_secrets(address))
    # An address with its secret blacked out opens nothing: the page without it can ask.
    return shown if shown == address else address.split("?", 1)[0].split("#", 1)[0]


def _preview_payload(preview: dict[str, Any], root: Path) -> dict[str, Any]:
    cwd = Path(preview["cwd"])
    try:
        cwd_rel = cwd.relative_to(root.resolve()).as_posix()
    except ValueError:
        cwd_rel = None
    return {
        "process_id": preview["service_id"],
        "cwd": str(redact_secrets(os.fspath(cwd))),
        "cwd_relpath": cwd_rel,
        "status": "running" if preview["running"] else "exited",
        "exit_code": preview["exit_code"],
        "started_at": _wall_timestamp_iso(preview["started_at_wall"]),
        "address": preview["address"],
    }


def _terminals_unavailable_payload(session: BridgeSession) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "supported": False,
        "available": False,
        "reason": "Background terminals are unavailable because this session has no terminal manager.",
        "terminals": [],
        "count": 0,
        "redacted": True,
        "secret_values_included": False,
        "arbitrary_shell_execution": False,
        "interactive_pty_streaming": False,
    }


def _terminal_summary_payload(summary: Any, root: Path) -> dict[str, Any]:
    cwd = Path(getattr(summary, "cwd", root))
    cwd_text = os.fspath(cwd)
    try:
        cwd_rel = cwd.resolve().relative_to(root.resolve()).as_posix()
    except Exception:  # noqa: BLE001 - terminal summary remains best effort.
        cwd_rel = None
    return {
        "process_id": str(redact_secrets(str(getattr(summary, "process_id", "") or ""))),
        "cmd": str(redact_secrets(str(getattr(summary, "cmd", "") or "")))[:500],
        "cwd": str(redact_secrets(cwd_text)),
        "cwd_relpath": cwd_rel,
        "status": str(getattr(summary, "status", "") or ""),
        "exit_code": _non_negative_int_or_none(getattr(summary, "exit_code", None)),
        "runtime_s": _float_or_none(getattr(summary, "runtime_s", None)),
        "started_at": _wall_timestamp_iso(getattr(summary, "started_at_wall", None)),
    }


def _terminal_snapshot_payload(
    session: BridgeSession,
    snapshot: Any,
    *,
    max_lines: int,
    max_bytes: int,
) -> dict[str, Any]:
    lines_raw = list(getattr(snapshot, "lines", ()) or ())
    lines: list[dict[str, Any]] = []
    bytes_used = 0
    truncated_by_bytes = False
    selected_raw = lines_raw[-max_lines:]
    truncated_by_line_count = len(lines_raw) > len(selected_raw)
    for line in selected_raw:
        text = str(redact_secrets(str(getattr(line, "text", "") or "")))
        encoded_len = len(text.encode("utf-8", errors="replace"))
        if lines and bytes_used + encoded_len > max_bytes:
            truncated_by_bytes = True
            break
        if not lines and encoded_len > max_bytes:
            text_bytes = text.encode("utf-8", errors="replace")[:max_bytes]
            text = text_bytes.decode("utf-8", errors="replace")
            encoded_len = len(text.encode("utf-8", errors="replace"))
            truncated_by_bytes = True
        bytes_used += encoded_len
        lines.append(
            {
                "seq": int(getattr(line, "seq", 0) or 0),
                "stream": str(getattr(line, "stream", "") or ""),
                "text": text,
                "ts": _wall_timestamp_iso(getattr(line, "ts", None)),
            }
        )
    return {
        "session_id": session.session_id,
        "supported": True,
        "available": True,
        "process_id": str(redact_secrets(str(getattr(snapshot, "process_id", "") or ""))),
        "status": str(getattr(snapshot, "status", "") or ""),
        "exit_code": _non_negative_int_or_none(getattr(snapshot, "exit_code", None)),
        "failure_reason": redact_secrets(getattr(snapshot, "failure_reason", None)),
        "lines": lines,
        "line_count": len(lines),
        "next_seq": int(getattr(snapshot, "next_seq", 0) or 0),
        "dropped_lines": int(getattr(snapshot, "dropped_lines", 0) or 0),
        "runtime_s": _float_or_none(getattr(snapshot, "runtime_s", None)),
        "started_at": _wall_timestamp_iso(getattr(snapshot, "started_at_wall", None)),
        "total_bytes": int(getattr(snapshot, "total_bytes", 0) or 0),
        "bytes": bytes_used,
        "max_lines": max_lines,
        "max_bytes": max_bytes,
        "truncated": truncated_by_line_count or truncated_by_bytes,
        "truncated_by_line_count": truncated_by_line_count,
        "truncated_by_bytes": truncated_by_bytes,
        "redacted": True,
        "secret_values_included": False,
        "arbitrary_shell_execution": False,
        "interactive_pty_streaming": False,
    }


def _wall_timestamp_iso(value: Any) -> str | None:
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _optional_int_attr(value: Any, attr: str) -> int | None:
    raw = getattr(value, attr, None)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _required_bool(params: dict[str, Any], field: str, *, request_id: RequestId) -> bool:
    if field not in params:
        raise ProtocolError("missing_field", f"{field} is required.", request_id=request_id)
    value = params[field]
    if not isinstance(value, bool):
        raise ProtocolError("invalid_field", f"{field} must be a boolean.", request_id=request_id)
    return value


def _approval_required_bool(
    params: dict[str, Any],
    field: str,
    *,
    request_id: RequestId,
) -> bool:
    if field not in params:
        raise ProtocolError("invalid_request", f"{field} is required.", request_id=request_id)
    value = params[field]
    if not isinstance(value, bool):
        raise ProtocolError(
            "invalid_request",
            f"{field} must be a boolean.",
            request_id=request_id,
        )
    return value


def _optional_bool(
    params: dict[str, Any],
    field: str,
    *,
    default: bool,
    request_id: RequestId,
) -> bool:
    if field not in params:
        return default
    value = params[field]
    if not isinstance(value, bool):
        raise ProtocolError("invalid_field", f"{field} must be a boolean.", request_id=request_id)
    return value


def _optional_bool_or_none(
    params: dict[str, Any],
    field: str,
    *,
    request_id: RequestId,
) -> bool | None:
    if field not in params:
        return None
    value = params[field]
    if not isinstance(value, bool):
        raise ProtocolError("invalid_field", f"{field} must be a boolean.", request_id=request_id)
    return value


def _optional_names(params: dict[str, Any], field: str, *, request_id: RequestId) -> frozenset[str]:
    value = params.get(field, [])
    if (
        not isinstance(value, list)
        or len(value) > 100
        or any(not isinstance(item, str) or not item or len(item) > 100 for item in value)
    ):
        raise ProtocolError(
            "invalid_field", f"{field} must be a list of names.", request_id=request_id
        )
    return frozenset(value)


def _optional_str(params: dict[str, Any], field: str, *, request_id: RequestId) -> str | None:
    value = params.get(field)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ProtocolError("invalid_field", f"{field} must be a string.", request_id=request_id)
    clean = value.strip()
    return clean or None


def _session_log_dir_param(
    params: dict[str, Any],
    *,
    request_id: RequestId,
) -> Path | None:
    raw = _optional_str(params, "session_dir", request_id=request_id)
    if raw is None:
        return None
    if "\x00" in raw:
        raise ProtocolError(
            "invalid_session_dir",
            "session_dir contains an unsupported null byte.",
            request_id=request_id,
        )
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise ProtocolError(
            "invalid_session_dir",
            "session_dir must be an absolute path controlled by the IDE host.",
            request_id=request_id,
        )
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ProtocolError(
            "invalid_session_dir",
            f"session_dir could not be resolved: {exc}",
            request_id=request_id,
        ) from exc
    if resolved.exists() and not resolved.is_dir():
        raise ProtocolError(
            "invalid_session_dir",
            "session_dir must identify a directory.",
            request_id=request_id,
        )

    trusted_root_raw = str(env_get(IDE_SESSION_DIR_ROOT_ENV) or "").strip()
    if trusted_root_raw:
        trusted_root_candidate = Path(trusted_root_raw)
        if not trusted_root_candidate.is_absolute():
            raise ProtocolError(
                "invalid_session_dir_root",
                f"{IDE_SESSION_DIR_ROOT_ENV} must be an absolute path.",
                request_id=request_id,
            )
        try:
            trusted_root = trusted_root_candidate.resolve(strict=False)
            resolved.relative_to(trusted_root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ProtocolError(
                "session_dir_outside_trusted_root",
                f"session_dir must stay inside {IDE_SESSION_DIR_ROOT_ENV}.",
                request_id=request_id,
            ) from exc
    return resolved


def _param_is_present(params: dict[str, Any], field: str) -> bool:
    return field in params and params[field] is not None


def _positive_int_param(
    params: dict[str, Any],
    field: str,
    *,
    default: int,
    request_id: RequestId,
    upper: int | None = None,
) -> int:
    if field not in params or params[field] is None:
        return default
    try:
        value = int(params[field])
    except (TypeError, ValueError) as exc:
        raise ProtocolError(
            "invalid_field", f"{field} must be a positive integer.", request_id=request_id
        ) from exc
    if value <= 0:
        raise ProtocolError(
            "invalid_field", f"{field} must be a positive integer.", request_id=request_id
        )
    if upper is not None:
        value = min(value, upper)
    return value


def _non_negative_int_param(
    params: dict[str, Any],
    field: str,
    *,
    default: int,
    request_id: RequestId,
) -> int:
    if field not in params or params[field] is None:
        return default
    raw = params[field]
    if isinstance(raw, bool):
        raise ProtocolError(
            "invalid_field", f"{field} must be a non-negative integer.", request_id=request_id
        )
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ProtocolError(
            "invalid_field", f"{field} must be a non-negative integer.", request_id=request_id
        ) from exc
    if value < 0:
        raise ProtocolError(
            "invalid_field", f"{field} must be a non-negative integer.", request_id=request_id
        )
    return value


def _verify_commands_param(params: dict[str, Any], *, request_id: RequestId) -> list[str] | None:
    raw: Any
    if "verify_commands" in params:
        raw = params.get("verify_commands")
    elif "verify_cmd" in params:
        raw = params.get("verify_cmd")
    else:
        return None
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        return [text] if text else []
    if isinstance(raw, list):
        commands: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                raise ProtocolError(
                    "invalid_field",
                    "verify_commands must contain only strings.",
                    request_id=request_id,
                )
            text = item.strip()
            if text:
                commands.append(text)
        return commands
    raise ProtocolError(
        "invalid_field",
        "verify_cmd must be a string or verify_commands must be an array of strings.",
        request_id=request_id,
    )


# Session options of the removed Computer Use feature. An older host that still
# asks for one gets a clear refusal instead of an ordinary session it did not
# ask for.
RETIRED_COMPUTER_USE_SESSION_FIELDS = frozenset(
    {
        "sensitive_media",
        "computer_use_destination",
        "computer_use_host",
        "computer_use_evidence_version",
        "browser_start_host",
        "computer_start_resolved_host",
    }
)


def _refuse_retired_computer_use_params(
    params: dict[str, Any],
    *,
    request_id: RequestId,
) -> None:
    retired = sorted(
        key
        for key in RETIRED_COMPUTER_USE_SESSION_FIELDS
        if key in params and params[key] is not None and params[key] is not False
    )
    if retired:
        raise ProtocolError(
            "unsupported_session_option",
            "Computer Use is no longer available in this version of Alysis. "
            f"Remove these session options: {', '.join(retired)}.",
            request_id=request_id,
        )


def _reject_unsupported_chat_send_fields(
    params: dict[str, Any],
    *,
    request_id: RequestId,
) -> None:
    unsupported = sorted(set(params) - CHAT_SEND_ALLOWED_FIELDS)
    if unsupported:
        raise ProtocolError(
            "unsupported_turn_option",
            "chat.send only accepts message/instruction and approved image paths for an existing session.",
            request_id=request_id,
        )


def _reject_unsupported_run_start_fields(
    params: dict[str, Any],
    *,
    request_id: RequestId,
) -> None:
    _refuse_retired_computer_use_params(params, request_id=request_id)
    # Retired Computer Use options sent switched off are ignored, as session.create does.
    unsupported = sorted(
        set(params) - RUN_START_ALLOWED_FIELDS - RETIRED_COMPUTER_USE_SESSION_FIELDS
    )
    if unsupported:
        raise ProtocolError(
            "unsupported_run_option",
            "run.start received unsupported option(s): " + ", ".join(unsupported),
            request_id=request_id,
        )


def _image_paths_param(
    params: dict[str, Any],
    *,
    workspace_root: Path,
    request_id: RequestId,
) -> list[str]:
    raw = params.get("images", params.get("image_paths"))
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ProtocolError(
            "invalid_field",
            "images must be an array of workspace-relative paths.",
            request_id=request_id,
        )
    resolved: list[str] = []
    root = workspace_root.resolve()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ProtocolError(
                "invalid_field",
                "images must contain non-empty strings.",
                request_id=request_id,
            )
        candidate = Path(item).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        if candidate.is_symlink():
            raise ProtocolError(
                "image_symlink_rejected",
                "Image paths may not be symlinks.",
                request_id=request_id,
            )
        resolved_path = candidate.resolve()
        try:
            resolved_path.relative_to(root)
        except ValueError as exc:
            raise ProtocolError(
                "image_path_outside_workspace",
                "Image paths must stay inside the resolved workspace.",
                request_id=request_id,
            ) from exc
        if not resolved_path.exists():
            raise ProtocolError(
                "image_not_found", "Image path does not exist.", request_id=request_id
            )
        if not resolved_path.is_file():
            raise ProtocolError(
                "image_not_file", "Image path must be a regular file.", request_id=request_id
            )
        try:
            size = resolved_path.stat().st_size
        except OSError as exc:
            raise ProtocolError(
                "image_not_found", "Image path could not be inspected.", request_id=request_id
            ) from exc
        if size > MAX_IDE_IMAGE_BYTES:
            raise ProtocolError(
                "image_too_large",
                f"Image exceeds the maximum supported size ({MAX_IDE_IMAGE_BYTES} bytes).",
                request_id=request_id,
            )
        mime, _encoding = mimetypes.guess_type(os.fspath(resolved_path))
        if mime not in SUPPORTED_IDE_IMAGE_MIME_TYPES:
            raise ProtocolError(
                "unsupported_image_type",
                "Unsupported image type.",
                request_id=request_id,
            )
        resolved.append(os.fspath(resolved_path))
    return resolved


def _image_entry(path: str, *, workspace_root: Path) -> dict[str, Any]:
    resolved_path = Path(path).resolve()
    try:
        relpath = os.fspath(resolved_path.relative_to(workspace_root.resolve()))
    except ValueError:
        relpath = None
    try:
        size_bytes = resolved_path.stat().st_size
    except OSError:
        size_bytes = None
    mime, _encoding = mimetypes.guess_type(os.fspath(resolved_path))
    payload: dict[str, Any] = {
        "relpath": relpath,
        "mime_type": mime,
        "size_bytes": size_bytes,
        "path": os.fspath(resolved_path),
    }
    return payload


def _session_images_payload(session: BridgeSession) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "images": [
            _image_entry(path, workspace_root=session.root) for path in session.pending_images
        ],
        "count": len(session.pending_images),
        "max_bytes": MAX_IDE_IMAGE_BYTES,
        "binary_jsonl": False,
    }


def _dedupe_paths(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for path in paths:
        clean = os.fspath(Path(path).resolve())
        if clean in seen:
            continue
        seen.add(clean)
        out.append(clean)
    return out


def _remove_pending_images(session: BridgeSession, used_paths: list[str]) -> None:
    used = set(_dedupe_paths(used_paths))
    session.pending_images = [
        path for path in session.pending_images if os.fspath(Path(path).resolve()) not in used
    ]


def _session_messages(agent_session: Any) -> list[dict[str, Any]]:
    messages = getattr(agent_session, "messages", None)
    if not isinstance(messages, list):
        return []
    return [message for message in messages if isinstance(message, dict)]


def _session_tool_list(agent_session: Any) -> list[dict[str, Any]] | None:
    tool_list = getattr(agent_session, "tool_list", None)
    if not isinstance(tool_list, list):
        return None
    return [tool for tool in tool_list if isinstance(tool, dict)]


def _messages_fingerprint(messages: list[dict[str, Any]]) -> str:
    return json.dumps(messages, sort_keys=True, ensure_ascii=True, default=str)


def _pinned_prefix_len(agent_session: Any, messages: list[dict[str, Any]]) -> int:
    try:
        pinned_prefix_len = int(getattr(agent_session, "pinned_prefix_len", 0) or 0)
    except (TypeError, ValueError):
        pinned_prefix_len = 0
    compactor = getattr(agent_session, "conversation_compactor", None)
    state = getattr(compactor, "state", None)
    if pinned_prefix_len <= 0 and state is not None:
        try:
            pinned_prefix_len = int(getattr(state, "pinned_prefix_len", 0) or 0)
        except (TypeError, ValueError):
            pinned_prefix_len = 0
    return max(0, min(pinned_prefix_len, len(messages)))


def _compactions_applied(agent_session: Any) -> int:
    """How many times the session's conversation has been compacted since it started."""
    count = getattr(
        getattr(agent_session, "conversation_compactor", None), "compactions_applied", 0
    )
    return count if type(count) is int and count > 0 else 0


def _call_context_left(agent_session: Any) -> Any | None:
    context_left = getattr(agent_session, "context_left", None)
    if not callable(context_left):
        return None
    try:
        return context_left()
    except Exception:  # noqa: BLE001 - context remains best-effort in status-like calls.
        return None


def _non_negative_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_FEEDBACK_STATUS_CODES = {
    404: "feedback_unavailable",
    409: "feedback_conflict",
    413: "feedback_too_large",
    429: "feedback_rate_limited",
}


def _feedback_delivery_code(exc: FeedbackReportError) -> str:
    """The protocol error code for a refused or unconfirmed report."""
    if not isinstance(exc, feedback_delivery.FeedbackDeliveryError):
        return "feedback_delivery_failed"
    if exc.status_code == 401:
        return "feedback_sign_in_expired" if exc.signed_in else "feedback_sign_in_required"
    return _FEEDBACK_STATUS_CODES.get(exc.status_code, "feedback_delivery_failed")


@dataclass(frozen=True)
class _RetainedFeedbackSession:
    """A chat that is not open, as feedback diagnostics read it: messages and failure records."""

    messages: list[dict[str, Any]]
    events: list[dict[str, Any]] = field(default_factory=list)


def _retained_feedback_session(
    params: dict[str, Any], session_id: str, *, request_id: RequestId
) -> _RetainedFeedbackSession:
    """Read a retained chat log the way session.resume rebuilds it; nothing is written."""
    from ..cli_impl.commands.chat_resume_helpers import (
        _load_chat_resume_messages,
        _normalize_chat_resume_session_id,
        _resolve_chat_resume_session_path,
    )
    from ..session_store import read_session_events

    normalized = _normalize_chat_resume_session_id(session_id)
    if normalized is None:
        raise ProtocolError(
            "invalid_session_id",
            "session_id contains unsupported characters.",
            request_id=request_id,
        )
    sessions_dir = _session_log_dir_param(params, request_id=request_id) or resolve_sessions_dir(
        load_config()
    )
    path = _resolve_chat_resume_session_path(sessions_dir=sessions_dir, session_id=normalized)
    if path is None:
        raise ProtocolError("session_not_found", "Session was not found.", request_id=request_id)
    # Only the latest failure records are kept while reading, so a long log stays cheap.
    recent: deque[dict[str, Any]] = deque(maxlen=feedback_delivery.MAX_RECENT_ERRORS)
    try:
        for event in read_session_events(path):
            if event.get("type") in feedback_delivery.RECENT_ERROR_EVENT_TYPES:
                recent.append(event)
    except OSError:
        recent.clear()  # The messages are still reported; the records are best-effort.
    return _RetainedFeedbackSession(_load_chat_resume_messages(path), list(recent))


def _session_log_dir(agent_session: Any) -> Path:
    store = getattr(agent_session, "store", None)
    sessions_dir = getattr(store, "sessions_dir", None)
    if sessions_dir is not None:
        return Path(sessions_dir)
    cfg = getattr(agent_session, "cfg", None)
    if cfg is not None:
        return resolve_sessions_dir(cfg)
    return resolve_sessions_dir(load_config())


def _timestamp_iso(value: float) -> str:
    try:
        return datetime.fromtimestamp(float(value), tz=UTC).isoformat()
    except (TypeError, ValueError, OverflowError):
        return _now_iso()


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _make_context_ignore_predicate(root: Path) -> Callable[[Path], bool]:
    resolved_root = root.resolve()
    cache: dict[str, bool] = {}

    def _is_ignored(path: Path) -> bool:
        try:
            relative = path.resolve(strict=False).relative_to(resolved_root).as_posix()
        except ValueError:
            return True
        if relative in cache:
            return cache[relative]
        if relative == "." or relative.split("/", 1)[0] in {".git", ".alysis"}:
            cache[relative] = True
            return True
        cache[relative] = relative in _git_check_ignored(resolved_root, [relative])
        return cache[relative]

    return _is_ignored


def _prompt_queue_item_payload(
    item: PromptQueueItem, *, include_preview: bool = False
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "session_id": item.session_id,
        "prompt_id": item.prompt_id,
        "sequence": item.sequence,
        "state": item.state.value,
        "created_at": _timestamp_iso(item.created_at),
        "updated_at": _timestamp_iso(item.updated_at),
        "attempts": item.attempts,
        "terminal_at": (_timestamp_iso(item.terminal_at) if item.terminal_at is not None else None),
        "error_code": item.error_code,
    }
    if include_preview:
        message = item.payload.get("message")
        preview = str(redact_secrets(message)) if isinstance(message, str) else ""
        payload["message_preview"] = preview[:500]
        payload["message_truncated"] = len(preview) > 500
    return payload


def _checkpoint_payload(checkpoint: Checkpoint) -> dict[str, Any]:
    return {
        "checkpoint_id": checkpoint.checkpoint_id,
        "session_id": checkpoint.session_id,
        "turn_id": checkpoint.turn_id,
        "step_id": checkpoint.step_id,
        "parent_id": checkpoint.parent_id,
        "kind": checkpoint.kind,
        "created_at": checkpoint.created_at,
        "message": checkpoint.message,
        "changes": [record.__dict__ for record in checkpoint.changes],
        "omitted_paths": list(checkpoint.omitted_paths),
        "non_revertible_paths": list(checkpoint.non_revertible_paths),
        "fully_revertible": not checkpoint.non_revertible_paths,
        "reverts_id": checkpoint.reverts_id,
        "redoes_id": checkpoint.redoes_id,
    }


def _checkpoint_review(ledger: ChangeLedger, checkpoint: Checkpoint) -> dict[str, Any]:
    """What to know about the files of a checkpoint before its undo or redo."""
    undo = checkpoint.kind not in {"baseline", "revert"}
    left_out = ledger.files_left_out(checkpoint) if undo else LeftOut()
    return {
        "during_commands": [
            {"path": path, "maybe_others": maybe_others}
            for path, maybe_others in sorted(ledger.changed_during_commands(checkpoint).items())
        ]
        if undo
        else [],
        "edited_since": ledger.edited_since(checkpoint),
        "left_out": left_out.shared,
        "too_large": left_out.too_large,
        "repositories": left_out.repositories,
        "limit_mb": ledger.max_file_bytes // (1024 * 1024),
    }


def _chosen_files_param(params: dict[str, Any], *, request_id: RequestId) -> list[str] | None:
    chosen = params.get("files")
    if chosen is None:
        return None
    if not isinstance(chosen, list) or not all(isinstance(path, str) and path for path in chosen):
        raise ProtocolError(
            "invalid_params", "files must be a list of file paths", request_id=request_id
        )
    return chosen


def _permission_evaluation_payload(evaluation: Any) -> dict[str, Any]:
    return {
        "decision": evaluation.decision.value,
        "reason": evaluation.reason,
        "matched_rule_id": evaluation.matched_rule_id,
        "matched_rule_source": evaluation.matched_rule_source,
        "specificity": evaluation.specificity,
    }


def _permission_paths(
    request: ApprovalRequest, workspace_root: str | os.PathLike[str]
) -> tuple[list[str], bool, bool]:
    """What the permission rules compare, and whether it is sensitive or outside the project.

    A rule names files of the project and can't hold a path outside it. In an outside folder that
    the person or the reviewer already admitted, a rule that denies or asks still counts for a
    file of that name. One that allows does not: it was given for the project's file.
    """

    if request.outside_folder is None:
        files = _normalized_files(request.files)
        return files, *_permission_path_safety_flags(files, os.fspath(workspace_root))
    sensitive = any(classify_sensitive_path(path).sensitive for path in request.files)
    names = [os.path.relpath(path, request.outside_folder) for path in request.files]
    return _normalized_files(names), sensitive, False


def _permission_path_safety_flags(
    paths: list[str], workspace_root: str | os.PathLike[str] | None
) -> tuple[bool, bool]:
    """Detect sensitive and symlink-escaped targets before policy matching.

    ``PermissionPolicy`` also performs platform-neutral lexical normalization,
    but this bridge runs on the filesystem that will execute the operation and
    can therefore resolve existing symlinks.  Without this host-side check, a
    workspace-relative symlink to an external directory could bypass the
    non-allowable external-directory safety override.
    """

    sensitive = any(classify_sensitive_path(path).sensitive for path in paths)
    if workspace_root is None:
        return sensitive, False
    try:
        root = Path(workspace_root).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        # Invalid roots are handled by policy validation. Do not infer that an
        # arbitrary path is safe when host resolution itself failed.
        return sensitive, True
    external = False
    for raw_path in paths:
        try:
            candidate = Path(raw_path).expanduser()
            if not candidate.is_absolute():
                candidate = root / candidate
            resolved = candidate.resolve(strict=False)
            resolved.relative_to(root)
        except (OSError, RuntimeError, ValueError):
            external = True
            continue
        sensitive = sensitive or classify_sensitive_path(resolved).sensitive
    return sensitive, external


def _append_prompt_store_event(
    session: BridgeSession,
    event_type: str,
    prompt_id: str | None,
    *,
    checkpoint_id: str | None = None,
) -> bool:
    if not prompt_id:
        return False
    store = getattr(session.agent_session, "store", None)
    append = getattr(store, "append", None)
    if not callable(append):
        return False
    payload: dict[str, Any] = {"prompt_id": prompt_id}
    if checkpoint_id:
        payload["checkpoint_id"] = checkpoint_id
    try:
        append(event_type, payload)
    except Exception:
        return False
    return True


def _checkpointing_supported(session: BridgeSession) -> bool:
    store = getattr(session.agent_session, "store", None)
    return callable(getattr(store, "events_snapshot", None)) and callable(
        getattr(store, "append", None)
    )


# The first restore point of a chat reads every file in the workspace (twice, to detect files
# changing under it) and shells out to git. Later requests only save what changed since. On Windows with real-time antivirus scanning each file open
# costs milliseconds: a 1,100-file repository measured 20-24 s. It starts before the first
# action that may change files (text-only replies never need it), and that action waits for
# it, cancellably and with a visible "Preparing restore points" activity, instead of being
# refused. The wait goes on for as long as the worker gets somewhere; reads stay available.
_CHANGE_LEDGER_SETUP_QUIET_SECONDS = 300.0
_CHANGE_LEDGER_SETUP_NOTICE_SECONDS = 1.0


def _active_job_id(session: BridgeSession) -> str | None:
    job = getattr(session, "active_job", None)
    return None if job is None else job.job_id


def _start_change_ledger_setup(
    session: BridgeSession,
) -> tuple[threading.Event, dict[str, Any]]:
    """Start the one shared restore-point worker unless one is running; never waits."""

    setup = getattr(session, "checkpoint_setup", None)
    if setup is not None:
        return setup
    existing_ledger = session.change_ledger
    session.change_ledger = None
    outcome: dict[str, Any] = {"steps": 0, "job_id": _active_job_id(session)}
    done = threading.Event()
    session.checkpoint_setup = (done, outcome)

    def _count_step() -> None:
        outcome["steps"] += 1

    def _build() -> None:
        try:
            with reporting_progress_to(_count_step):
                ledger = (
                    existing_ledger if existing_ledger is not None else ChangeLedger(session.root)
                )
                ledger.begin_turn(session.session_id)
            outcome["ledger"] = ledger
        except Exception as exc:  # noqa: BLE001 - reported and retried on the next request
            outcome["error"] = exc
        finally:
            done.set()

    threading.Thread(target=_build, name="alysis-ledger-init", daemon=True).start()
    return done, outcome


def _note_touched_files(session: BridgeSession, turn: TurnFiles | None, paths: set[str]) -> None:
    ledger = session.change_ledger
    if ledger is None or turn is None:
        return
    try:
        # For the next engine: this one may be ended before the turn is saved.
        ledger.note_touched(session.session_id, paths)
        ledger.note_left(session.session_id, turn, paths)
    except Exception as exc:  # noqa: BLE001 - the step itself is done
        session.change_ledger = None
        _warn_without_restore_points(session, exc)


def _emit_restore_point_activity(session: BridgeSession, status: str) -> None:
    emit_activity = getattr(session.surface, "emit_activity", None)
    if not callable(emit_activity):
        return
    emit_activity(
        ActivityEvent(
            activity_id=f"restore-points-{session.session_id}"[:128],
            kind="git",
            operation="prepare_restore_points",
            display_title="Preparing restore points",
            status=status,  # type: ignore[arg-type]
            summary=("Saving the project's current state once per chat, so changes can be undone."),
        )
    )


def _undo_left_files_message(left_out: LeftOut, *, limit_mb: int, others_undone: bool) -> str:
    # The app shows these sentences in the person's language and knows them word for word.
    def not_undone(files: list[str]) -> str:
        named = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
        return f"{named} wasn't undone" if len(files) == 1 else f"{named} weren't undone"

    reasons = (
        (left_out.shared, "changes made outside this chat may be in there too"),
        (left_out.too_large, f"restore points leave out files over {limit_mb} MB"),
        (left_out.repositories, "restore points leave out repositories inside the project"),
    )
    sentences = [f"{not_undone(files)}, because {reason}." for files, reason in reasons if files]
    if others_undone:
        sentences.append("Alysis's other file changes are undone.")
    return " ".join(sentences)


def _warn_without_restore_points(session: BridgeSession, error: Exception) -> str:
    reason = str(error) or type(error).__name__
    # The app shows its own notice for these opening words.
    session.surface.emit_warning(
        "Restore points are unavailable in this chat, so changes made in this turn can't be "
        f"undone from Alysis. They still go ahead. Reason: {reason}"
    )
    return reason


def _prepare_change_ledger_with_deadline(
    session: BridgeSession,
    *,
    quiet_seconds: float = _CHANGE_LEDGER_SETUP_QUIET_SECONDS,
) -> bool:
    """Wait, cancellably, for the one shared restore-point worker while it makes progress.

    The worker is started at most once per setup and outlives a wait given up, so a later
    call (in the same request or the next) adopts its result. A result from an earlier request
    shows the project as it was then, so the present state is saved once more on top of it. The
    dispatch guard blocks writes until a caller has adopted a completed result. A wait longer than
    ``_CHANGE_LEDGER_SETUP_NOTICE_SECONDS`` is shown as a "Preparing restore points" activity.
    """
    done, outcome = _start_change_ledger_setup(session)
    session.checkpoint_failure = None
    started = time.monotonic()

    def watched() -> ProgressWatch:
        return ProgressWatch(
            PatientLimit(quiet_s=quiet_seconds, longest_s=math.inf),
            lambda: WorkDone(cpu_s=0.0, processes=outcome["steps"]),
        )

    watch = watched()
    announced = outcome.get("shown_as_blocked", False)
    while True:
        job = getattr(session, "active_job", None)
        if job is not None:
            _check_job_cancelled(job)
        if done.wait(timeout=0.1):
            if "error" in outcome or outcome["job_id"] == _active_job_id(session):
                break
            session.checkpoint_setup = None
            session.change_ledger = outcome["ledger"]
            done, outcome = _start_change_ledger_setup(session)
            watch = watched()
            continue
        if not announced and time.monotonic() - started >= _CHANGE_LEDGER_SETUP_NOTICE_SECONDS:
            _emit_restore_point_activity(session, "running")
            announced = True
        if watch.verdict() is not None:
            if announced:
                _emit_restore_point_activity(session, "blocked")
                outcome["shown_as_blocked"] = True
            session.surface.emit_warning(
                "Restore snapshots are still being prepared. Actions that may change files "
                "are paused; file reading and Git review remain available. "
                "This computer may be busy. The preparation goes on."
            )
            return False
    session.checkpoint_setup = None
    error = outcome.get("error")
    if error is not None:
        if announced:
            _emit_restore_point_activity(session, "failed")
        session.checkpoint_failure = _warn_without_restore_points(session, error)
        return False
    if announced:
        _emit_restore_point_activity(session, "succeeded")
    session.change_ledger = outcome["ledger"]
    return True


def _saved_conversation_not_loaded(session: BridgeSession) -> bool:
    """Whether a session just created continues a log that holds earlier messages."""
    since = getattr(getattr(session.agent_session, "store", None), "events_since", None)
    if not callable(since):
        return False
    events, _cursor = since(0)
    return any(event.get("type") == "user_message" for event in events)


def _prompt_completed_in_store(session: BridgeSession, prompt_id: str) -> bool:
    return _prompt_event_in_store(session, prompt_id, "ide_prompt_completed")


def _prompt_started_in_store(session: BridgeSession, prompt_id: str) -> bool:
    return _prompt_event_in_store(session, prompt_id, "ide_prompt_started")


def _prompt_event_in_store(session: BridgeSession, prompt_id: str, event_type: str) -> bool:
    store = getattr(session.agent_session, "store", None)
    snapshot = getattr(store, "events_snapshot", None)
    if not callable(snapshot):
        return False
    try:
        events = snapshot()
    except Exception:
        return False
    if not isinstance(events, list):
        return False
    for event in reversed(events):
        if not isinstance(event, dict) or event.get("type") != event_type:
            continue
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("prompt_id") == prompt_id:
            return True
    return False


def _message_content_text(message: Any) -> str:
    content = message.get("content") if isinstance(message, dict) else message
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list | tuple | dict):
        try:
            return json.dumps(content, ensure_ascii=True, sort_keys=True)
        except (TypeError, ValueError):
            return str(content)
    return str(content)


def _session_transition_pending(session: BridgeSession) -> bool:
    return bool(
        session.cancellation_transitions
        or session.cancellation_uncertain
        or session.mutation_in_progress
    )


def _session_worker_pending(session: BridgeSession) -> bool:
    # Reconciliation may move a terminal worker to last_job before its wrapper
    # physically returns. Direct cleanup must retain that original custody too.
    return any(
        job is not None
        and (
            job.worker_reserved
            or (job.thread is not None and not job.worker_never_started and job.thread.is_alive())
        )
        for job in (session.active_job, session.last_job)
    )


def _session_busy(session: BridgeSession) -> bool:
    return bool(
        session.cancellation_transitions
        or session.cancellation_uncertain
        or (session.active_job is not None and session.active_job.worker_reserved)
        or _job_is_active(session.active_job)
    )


def _assert_session_admission(session: BridgeSession, *, request_id: RequestId = None) -> None:
    if session.closed or session.close_when_idle:
        raise ProtocolError(
            "session_closing",
            "Session cancellation is settling and owned resources are closing.",
            request_id=request_id,
        )
    if _session_transition_pending(session) or (
        session.active_job is not None
        and session.active_job.worker_reserved
        and session.active_job.status in FINAL_JOB_STATUSES
    ):
        raise ProtocolError(
            "session_busy", "Session transition is still settling.", request_id=request_id
        )


def _reconcile_session_job_state(session: BridgeSession) -> None:
    if _session_transition_pending(session):
        return
    job = session.active_job
    if job is not None and job.status in FINAL_JOB_STATUSES and not job.worker_reserved:
        session.last_job = job
        session.active_job = None


def _hold_unread_steers(session: BridgeSession) -> None:
    """Move steering left in the inbox to the session's unread list (newest 16 kept)."""
    inbox = steer_inbox_for(session.agent_session)
    if inbox is None:
        return
    unread = inbox.drain()
    if unread:
        session.unread_steers.extend(unread)
        del session.unread_steers[:-MAX_PENDING_STEER_MESSAGES]


def _job_is_active(job: BridgeJob | None) -> bool:
    return job is not None and job.status in ACTIVE_JOB_STATUSES


def _historical_verification_receipt(outcome: dict[str, Any]) -> HistoricalVerification | None:
    if type(outcome.get("schema_version")) is not int or outcome["schema_version"] != 1:
        return None
    if outcome.get("terminal") is not True:
        return None
    status = outcome.get("outcome")
    artifacts = outcome.get("artifact_checks")
    if (
        status not in ("verified_success", "completed_unverified")
        or outcome.get("verified_success") is not (status == "verified_success")
        or not isinstance(artifacts, list)
    ):
        return None
    receipt = HistoricalVerification(status, outcome.get("observed_passing_checks"), len(artifacts))
    return receipt if receipt.valid() else None


def _mark_job_running(job: BridgeJob) -> None:
    if job.status in FINAL_JOB_STATUSES:
        return
    now = _now_iso()
    if job.status != "cancellation_requested":
        job.status = "running"
    job.started_at = job.started_at or now
    job.updated_at = now


def _mark_job_completed(
    job: BridgeJob,
    *,
    status: str,
    exit_code: int | None = None,
    error: str | None = None,
    result: dict[str, Any] | None = None,
) -> None:
    if job.status in FINAL_JOB_STATUSES:
        return
    now = _now_iso()
    job.status = status
    job.updated_at = now
    job.completed_at = now
    job.exit_code = exit_code
    if error is not None:
        job.error = str(redact_secrets(error))
    if result is not None:
        clean_result = redact_secrets(result)
        job.result = clean_result if isinstance(clean_result, dict) else None


def _request_job_cancellation(job: BridgeJob, reason: str) -> dict[str, Any]:
    clean_reason = str(redact_secrets(reason or "cancelled_by_user"))
    now = _now_iso()
    if job.status == "cancelled":
        return {
            "status": "cancelled",
            "state": "cancelled",
            "already_terminal": True,
            "job": _job_summary(job),
        }
    if job.status in {"completed", "failed"}:
        return {
            "status": job.status,
            "state": job.status,
            "already_terminal": True,
            "job": _job_summary(job),
        }
    if not job.cancellable:
        return {
            "status": "non_cancellable",
            "state": job.status,
            "job": _job_summary(job),
        }
    job.cancellation_event.set()
    job.cancellation_reason = clean_reason
    job.cancellation_requested_at = job.cancellation_requested_at or now
    if job.status != "cancellation_requested":
        job.status = "cancellation_requested"
    job.updated_at = now
    return {
        "status": "cancellation_requested",
        "state": "cancellation_requested",
        "job": _job_summary(job),
    }


def _check_job_cancelled(job: BridgeJob, reason: str | None = None) -> None:
    if job.cancellation_event.is_set():
        raise BridgeCancellationError(reason or job.cancellation_reason or "cancelled_by_user")


def _call_accepts_keyword(callable_obj: Callable[..., Any], keyword: str) -> bool:
    try:
        sig = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return False
    for parameter in sig.parameters.values():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if (
            parameter.kind
            in {
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            }
            and parameter.name == keyword
        ):
            return True
    return False


def _task_relation_param(
    session: Any, params: dict[str, Any], message: str, *, request_id: RequestId
) -> str | None:
    if "task_relation" not in params:
        return None
    relation = params["task_relation"]
    if type(relation) is not str or relation != "new_task":
        raise ProtocolError(
            "invalid_field", "task_relation must be new_task when present.", request_id=request_id
        )
    agent = getattr(session, "agent_session", session)
    try:
        # A generic **kwargs sink is not evidence of an implemented consumer.
        parameter = inspect.signature(agent.run_turn).parameters.get("task_relation")
        if parameter is None or parameter.kind not in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            raise ValueError("This session runtime does not support task_relation")
        new_task_instruction(agent, message, relation)
    except (AttributeError, ValueError, TypeError) as exc:
        raise ProtocolError("task_relation_unsupported", str(exc), request_id=request_id) from exc
    return relation


def _run_agent_turn_with_optional_cancellation(
    agent_session: Any,
    message: str,
    *,
    image_paths: list[str] | None = None,
    ephemeral_user_messages: list[str] | None = None,
    cancellation_token: BridgeCancellationToken,
    task_relation: str | None = None,
) -> Any:
    run_turn = agent_session.run_turn
    kwargs: dict[str, Any] = {}
    if task_relation is not None:
        _task_relation_param(
            agent_session, {"task_relation": task_relation}, message, request_id=None
        )
        kwargs["task_relation"] = task_relation
    if image_paths is not None:
        kwargs["image_paths"] = image_paths
    if ephemeral_user_messages:
        if not _call_accepts_keyword(run_turn, "ephemeral_user_messages"):
            raise RuntimeError(
                "This session runtime does not support IDE context; the prompt was not run."
            )
        kwargs["ephemeral_user_messages"] = ephemeral_user_messages
    if _call_accepts_keyword(run_turn, "cancellation_token"):
        kwargs["cancellation_token"] = cancellation_token
    with owl_provider_retry_scope(getattr(agent_session, "owl_turn_updates", False)):
        return run_turn(message, **kwargs)


def _list_of_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list | tuple):
        return [str(item) for item in value if str(item)]
    return []


def _bounded_int(
    value: Any,
    *,
    default: int,
    upper: int,
    request_id: RequestId,
) -> int:
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as e:
        raise ProtocolError(
            "invalid_field", "Numeric fields must be integers.", request_id=request_id
        ) from e
    return max(1, min(parsed, upper))


def _optional_int(value: Any, *, request_id: RequestId) -> int | None:
    if value is None or value == "":
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError) as e:
        raise ProtocolError(
            "invalid_field", "Numeric fields must be integers.", request_id=request_id
        ) from e
    if parsed < 0:
        raise ProtocolError(
            "invalid_field", "Sequence numbers must be non-negative.", request_id=request_id
        )
    return parsed


def _validate_session_id(session_id: str, *, request_id: RequestId) -> None:
    if not session_id or len(session_id) > SESSION_ID_MAX_LENGTH:
        raise ProtocolError(
            "invalid_session_id", "session_id length is invalid.", request_id=request_id
        )
    if SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise ProtocolError(
            "invalid_session_id",
            "session_id contains unsupported characters.",
            request_id=request_id,
        )


def _run_start_session_id(workspace_root: Path, idempotency_key: str) -> str:
    """Return an opaque stable queue scope for a new-run acceptance request."""

    workspace_identity = os.path.normcase(os.fspath(workspace_root.resolve()))
    digest = hashlib.sha256(
        f"alysis-ide-run-start-v1\0{workspace_identity}\0{idempotency_key}".encode()
    ).hexdigest()
    return f"ide-start-{digest[:48]}"


def _host_capabilities_param(
    params: dict[str, Any],
    *,
    request_id: RequestId,
) -> frozenset[str]:
    raw = params.get("host_capabilities")
    if raw is None:
        return frozenset()
    if not isinstance(raw, dict):
        raise ProtocolError(
            "invalid_host_capabilities",
            "host_capabilities must be an object.",
            request_id=request_id,
        )
    if type(raw.get("approval_protocol", 0)) is not int or raw.get("approval_protocol", 0) not in (
        0,
        1,
    ):
        raise ProtocolError(
            "invalid_host_capabilities",
            "Unsupported host approval protocol.",
            request_id=request_id,
        )
    if set(raw) - {"protocol_version", "actions", "approval_protocol"}:
        raise ProtocolError(
            "invalid_host_capabilities",
            "host_capabilities contains unsupported fields.",
            request_id=request_id,
        )
    if raw.get("protocol_version") != HOST_ACTION_PROTOCOL_VERSION:
        raise ProtocolError(
            "unsupported_host_action_protocol",
            f"host_capabilities.protocol_version must be {HOST_ACTION_PROTOCOL_VERSION}.",
            request_id=request_id,
        )
    actions = raw.get("actions")
    if not isinstance(actions, list) or len(actions) > len(HOST_ACTIONS):
        raise ProtocolError(
            "invalid_host_capabilities",
            "host_capabilities.actions must be a bounded array.",
            request_id=request_id,
        )
    if any(not isinstance(action, str) or not action.strip() for action in actions):
        raise ProtocolError(
            "invalid_host_capabilities",
            "host_capabilities.actions must contain non-empty strings.",
            request_id=request_id,
        )
    normalized = [str(action).strip() for action in actions]
    if len(normalized) != len(set(normalized)):
        raise ProtocolError(
            "invalid_host_capabilities",
            "host_capabilities.actions must not contain duplicates.",
            request_id=request_id,
        )
    unsupported = sorted(set(normalized) - HOST_ACTION_SET)
    if unsupported:
        raise ProtocolError(
            "unsupported_host_action",
            "host_capabilities.actions includes an unsupported action.",
            request_id=request_id,
        )
    return frozenset(normalized)


def _connector_catalog_tool(
    session: BridgeSession, arguments: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    catalog = next(
        (c for c in session.connector_mcp if c["plugin_id"] == arguments["plugin_id"]), None
    )
    if catalog is None:
        raise HostActionError("custom_plugin_inactive", "Custom plugin was not negotiated.")
    assert_connector_current(session.root, catalog)
    tool = next((t for t in catalog["tools"] if t["name"] == arguments["name"]), None)
    if tool is None or (session.mode == "readonly" and not tool["readOnly"]):
        raise HostActionError(
            "custom_tool_unavailable", "This custom plugin tool is not enabled for this session."
        )
    check_connector_call(catalog, arguments)
    return catalog, tool


def _host_capability_fingerprint(
    *,
    root: Path,
    workspace_trusted: bool,
    actions: frozenset[str],
    host_mcp: dict[str, Any] | None = None,
    google_mcp: list[dict[str, Any]] | None = None,
    connector_mcp: list[dict[str, Any]] | None = None,
    github_repository_policy: github_policy.RepositoryPolicy | None = None,
) -> str:
    payload = {
        "protocol_version": HOST_ACTION_PROTOCOL_VERSION,
        "workspace_root": os.path.normcase(os.fspath(root.resolve())),
        "workspace_trusted": bool(workspace_trusted),
        "actions": sorted(actions),
    }
    if host_mcp is not None:
        payload["host_mcp"] = host_mcp
    if google_mcp:
        payload["google_mcp"] = google_mcp
    if connector_mcp:
        payload["connector_mcp"] = connector_mcp
    if github_repository_policy is not None:
        payload["github_repository_policy"] = github_repository_policy.payload()
    encoded = json.dumps(
        payload,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _host_actions_session_payload(
    session: BridgeSession,
    *,
    request_timeout_seconds: float,
) -> dict[str, Any]:
    return {
        "protocol_version": HOST_ACTION_PROTOCOL_VERSION,
        "actions": sorted(session.host_actions),
        "workspace_trusted": session.workspace_trusted,
        "workspace_fence": session.workspace_fence,
        "capability_fingerprint": session.host_capability_fingerprint,
        "request_event": "host_action_requested",
        "cancellation_event": "host_action_cancelled",
        "session_closed_event": "session_closed",
        "response_method": "host.action.respond",
        "request_timeout_seconds": request_timeout_seconds,
        "approval_protocol": session.host_approval_protocol,
        "max_argument_bytes": HOST_ACTION_MAX_ARGUMENT_BYTES,
        "max_result_bytes": HOST_ACTION_MAX_RESULT_BYTES,
    }


def _validate_host_action_id(host_action_id: str, *, request_id: RequestId) -> None:
    if not re.fullmatch(r"ha_[a-f0-9]{32}", host_action_id):
        raise ProtocolError(
            "invalid_host_action_id",
            "host_action_id is invalid.",
            request_id=request_id,
        )


def _validate_workspace_fence(workspace_fence: str, *, request_id: RequestId) -> None:
    if not re.fullmatch(r"wf_[a-f0-9]{32}", workspace_fence):
        raise ProtocolError(
            "invalid_host_action_workspace_fence",
            "workspace_fence is invalid.",
            request_id=request_id,
        )


def _validate_host_capability_fingerprint(
    capability_fingerprint: str,
    *,
    request_id: RequestId,
) -> None:
    if not re.fullmatch(r"[a-f0-9]{64}", capability_fingerprint):
        raise ProtocolError(
            "invalid_host_action_capability_fingerprint",
            "capability_fingerprint is invalid.",
            request_id=request_id,
        )


def _bounded_host_action_reason(reason: Any) -> str:
    return str(redact_secrets(str(reason or "cancelled_by_user")))[:256]


def _run_start_request_fingerprint(
    *,
    workspace_root: Path,
    params: dict[str, Any],
) -> str:
    """Hash the semantic initial-run payload without storing its contents."""

    normalized = dict(params)
    normalized.pop("workspace", None)
    normalized.pop("session_id", None)
    normalized.pop("idempotency_key", None)
    instruction = normalized.pop("instruction", None)
    if "message" not in normalized and instruction is not None:
        normalized["message"] = instruction
    payload = {
        "workspace": os.path.normcase(os.fspath(workspace_root.resolve())),
        "request": normalized,
    }
    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError):
        # Protocol requests are JSON, so reaching this branch indicates an
        # internal caller supplied a non-JSON value. Keep the failure generic.
        raise ProtocolError("invalid_request", "run.start payload is not valid JSON.") from None
    return hashlib.sha256(encoded).hexdigest()


def _job_summary(job: BridgeJob) -> dict[str, Any]:
    error = str(redact_secrets(job.error)) if job.error else None
    return {
        "job_id": job.job_id,
        "session_id": job.session_id,
        "kind": job.kind,
        "status": job.status,
        "state": job.status,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "updated_at": job.updated_at,
        "completed_at": job.completed_at,
        "cancellable": bool(job.cancellable and job.status in {"queued", "running"}),
        "cancellation_reason": job.cancellation_reason,
        "cancellation_requested_at": job.cancellation_requested_at,
        "last_error": error,
        "exit_code": job.exit_code,
        "error": error,
        "plan_id": job.plan_id,
        "result": redact_secrets(job.result) if job.result is not None else None,
        "event_count": job.event_count,
        "dropped_event_count": job.dropped_event_count,
        "idle_seconds": (
            max(0.0, time.monotonic() - job.progressed_at)
            if job.progressed_at is not None
            else None
        ),
    }


def _session_summary(session: BridgeSession) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "workspace_root": os.fspath(session.root),
        "mode": session.mode,
        "closed": session.closed,
        "active_job": _job_summary(session.active_job) if session.active_job is not None else None,
        "last_job": _job_summary(session.last_job) if session.last_job is not None else None,
    }


def _json_clone(payload: dict[str, Any]) -> dict[str, Any]:
    import json

    return json.loads(json.dumps(payload, ensure_ascii=True))


def run_stdio_bridge(*, role: str = "runtime") -> int:
    # The alysis-ide-bridge entry point skips cli.py: give restore points the engine's own
    # Git on Windows computers without one, as cli.py does (windows_toolchain).
    try:
        from ..windows_toolchain import add_bundled_git_to_path

        add_bundled_git_to_path()
    except Exception:  # pragma: no cover - defensive: never fail bridge start on this
        pass
    # stdout is the protocol transport. Agent/provider integrations are allowed to
    # print diagnostics, but a single stray print would otherwise corrupt the JSONL
    # stream and strand every pending extension request. Capture the protocol streams
    # first, then route incidental process-wide stdout to stderr for the lifetime of
    # this dedicated bridge process. StdioBridge reads and writes through the captured
    # handles, which no child process can inherit.
    protocol_stdin, protocol_stdout = claim_protocol_streams()
    # The bridge entry point does not import cli.py. Use only the existing
    # integrity-checked bundled Git when the host has no Git on PATH.
    try:
        from ..windows_toolchain import add_bundled_git_to_path

        add_bundled_git_to_path()
    except Exception:  # pragma: no cover - optional tool discovery cannot abort chat
        pass
    bridge = StdioBridge(
        stdin=protocol_stdin,
        stdout=protocol_stdout,
        **({"role": role} if role != "runtime" else {}),
    )
    if os.name == "nt":
        # The app may have ended the engine before this one in the middle of a command.
        from ..windows_mxc_reservations import take_back_after_ended_engines

        threading.Thread(
            target=take_back_after_ended_engines, name="alysis-reservations", daemon=True
        ).start()
    # Backstop for a hard-killed extension host: stdin EOF is the normal exit path,
    # this guarantees the interpreter cannot outlive its parent when that path stalls.
    start_parent_watchdog(
        grace_seconds=DEFAULT_SHUTDOWN_TIMEOUT_SECONDS + PARENT_EXIT_GRACE_SECONDS,
        on_parent_exit=lambda pid: _close_orphaned_bridge(bridge, pid),
    )
    with redirect_stdout(sys.stderr):
        return bridge.run()


def _close_orphaned_bridge(bridge: StdioBridge, parent_pid: int) -> None:
    print(
        f"IDE extension host (pid {parent_pid}) exited; shutting the bridge down",
        file=sys.stderr,
    )
    bridge.close()
