from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
import warnings
from _thread import LockType
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import __version__
from ..agent import _patchable
from ..atomic_io import atomic_write_json
from ..background_runner import (
    DisabledBackgroundRunner,
    LazyBackgroundShellRunner,
    build_background_shell_runner_from_settings,
)
from ..branding import env_get
from ..budget_policy import (
    BUDGET_STOP_EXIT_CODE,
    STOP_REASON_RUN_BUDGET_EXHAUSTED,
    is_budget_cancellation,
    resolve_budget_grace_seconds,
)
from ..build_identity import load_build_info
from ..cancellation import (
    CooperativeCancellationError,
    EventCancellationToken,
    InteractiveCancellationToken,
)
from ..chat_messaging_runtime import attach_chat_messaging, serialized_chat_turn
from ..cloud_connections import BoundConnections
from ..command_text import command_text
from ..compaction.call_policy import compaction_provider_call
from ..compaction.conversation_compactor import ConversationCompactor
from ..compaction.settings import resolve_compaction_settings
from ..compaction.spans import (
    UNFINISHED_REPLY_CUT_OFF,
    UNFINISHED_REPLY_KEY,
    UNFINISHED_REPLY_STOPPED,
)
from ..compaction.tool_output_offload import ToolOutputOffloader
from ..config import (
    AppConfig,
    ConfigError,
    get_api_key,
    resolve_api_key,
    resolve_crash_diagnostic_log_path,
    resolve_llm_enable_thinking,
    resolve_llm_reasoning_effort,
    resolve_llm_timeout,
    resolve_llm_timeout_s,
    resolve_prompt_cache_key,
    resolve_prompt_cache_retention,
    resolve_role_temperature,
)
from ..crash_diagnostics import (
    CrashDiagnosticLogger,
    build_crash_diagnostic_logger,
    build_error_event_fields,
)
from ..custom_tools import (
    CustomToolSessionState,
    build_custom_tool_session_state,
)
from ..durable_service_manager import DurableServiceManager
from ..edit_discipline import EditDisciplineState
from ..error_text import sanitize_error_text_for_output
from ..execution_deadline import (
    MINIMUM_FORCED_SUMMARY_SECONDS,
    DeadlineExhausted,
    ExecutionDeadline,
    temporarily_clamp_client_timeout,
)
from ..extensions.activation import (
    ActivationDecision,
    WorkspaceTrustPromptFn,
    WorkspaceTrustPromptRequest,
)
from ..extensions.plugin_skills import PluginSkill, active_plugin_skills
from ..failure_category import FailureCategory, classify_failure_category
from ..git_safe import build_git_cmd, build_git_process_env
from ..hidden_words import forget_in_conversation as forget_hidden_words
from ..hooks import (
    HOOK_AUDIT_ARTIFACT_PARTS,
    HookDispatcher,
    HookDispatchResult,
    ResolvedHookConfig,
    hooks_trust_command,
    load_resolved_hooks_config,
)
from ..host_actions import HostActionHandler
from ..internal_artifacts import (
    ArtifactVisibility,
    mark_message_internal,
    summary_input_messages,
)
from ..llm.base import (
    ChatClient,
    count_input_tokens_if_supported,
    effective_tools_for_client,
)
from ..llm.cache_policy import build_prompt_cache_namespace, derive_prompt_cache_stream_key
from ..llm.error_metadata import reply_was_withheld
from ..llm.factory import _resolve_base_url, make_llm_client
from ..llm.metadata import (
    PROVIDER_METADATA_KEY,
    assistant_message_from_response,
    endpoint_descriptor,
)
from ..llm.openai_compat import OpenAICompatClient as _OpenAICompatClient
from ..llm.output_limit import measured_request_input, planned_output_limit
from ..llm.protocols import OPENAI_COMPAT_PROTOCOL, get_provider_protocol_capabilities
from ..llm.provider_limits import provider_retry_snapshot_values
from ..llm.types import InputTokenCount, UsageConfidence, UsageSource
from ..mcp import github_repository_policy as github_policy
from ..mcp.config import load_resolved_mcp_config, with_host_servers
from ..mcp.manager import McpManager, create_mcp_manager
from ..memory_evidence import strip_memory_metadata
from ..model_metadata_policy import ActiveModelRef, evaluate_active_model_metadata_policy
from ..model_registry import ModelRegistry, resolve_model_provider_key
from ..model_router import ROLE_CODING, ROLE_COMPACTOR, resolve_model_for_role
from ..personas import (
    PersonaSwitchState,
    load_custom_personas,
    normalize_persona,
    persona_modes_enabled,
)
from ..process_reaping import (
    ProcessGroupRegistry,
    ReapAction,
    ReapEvent,
    _process_reaping_enabled,
    ask_tracked_groups_to_stop,
    reap_tracked_groups,
    resolve_reap_decision,
    survivor_payloads,
)
from ..profile_presets import find_preset_for_profile
from ..profiles import get_active_profile, resolve_effective_base_url
from ..provider_telemetry import (
    ProviderCallTelemetryRecorder,
    base_url_host,
    provider_telemetry_operation,
    provider_telemetry_record_count,
    set_provider_telemetry_sink,
)
from ..provider_url import is_loopback_endpoint
from ..provider_usage import capture_provider_usage
from ..repo_scan import scan_workspace as scan_workspace
from ..request_estimation import (
    estimate_request_token_breakdown,
    estimate_request_tokens,
    estimate_tool_schema_tokens,
    request_contains_media,
    request_message_signatures,
    tool_schema_signature,
)
from ..run_outcome import (
    TaskOutcome,
    check_note_line,
    outcome_note_payload,
    task_outcome_notice,
    task_outcome_record,
)
from ..run_provenance import (
    CONFIG_SNAPSHOT_EVENT,
    config_snapshot_payload,
    resolve_sampling_settings,
    set_active_sampling_settings,
)
from ..runtime_context_features import resolve_runtime_context_features
from ..runtime_kind import RuntimeKind, resolve_session_runtime_kind
from ..sandbox_runner import (
    DisabledShellRunner,
    LazyShellRunner,
    build_shell_runner,
    build_shell_runner_from_settings,
    with_closed_stdin,
)
from ..sandbox_settings import (
    ShellSandboxSettings,
    cfg_for_permission_mode,
    permission_mode_of,
    resolve_shell_sandbox_settings,
)
from ..session_store import (
    SessionStore,
    SessionStoreUnavailableError,
    make_session_id,
    resolve_sessions_dir,
)
from ..skills import (
    ConventionDocument,
    SkillBundle,
    SkillCatalogEntry,
    build_skill_advertise_block,
    offer_skills_for_tools,
)
from ..step_budget import StepBudgetRuntime, normalize_step_budget_policy
from ..subagents import SubagentDefinition, unavailable_builtin_subagents
from ..surface import ApprovalRequest, NoopSurface, StatusEvent
from ..surface.base import Surface
from ..terminal_manager import TerminalManager
from ..token_budget import input_window
from ..tools.artifacts import document_room_bytes
from ..tools.availability import ToolAvailabilitySnapshot
from ..tools.availability import (
    tool_availability_snapshot as copy_tool_availability_snapshot,
)
from ..tools.registry import iter_builtin_tool_metadata
from ..usage_tracker import (
    ContextLeft,
    RequestContextMeasurement,
    UsageSummary,
    build_usage_record,
    compute_context_left,
    usage_context_from_client_response,
)
from ..verify_gate import (
    ResolvedVerifyCommands,
    is_authoritative_verify_command_selection,
    verification_selection_payload,
)
from ..workspace_binding import WorkspaceBinding
from ..workspace_provisioning import (
    ProvisioningAction,
    ShellCommandRunner,
    ShellProbeResult,
    _workspace_provisioning_enabled,
    detect_declared_test_runner,
    probe_runner_importable,
    provision_test_runner,
    provisioning_already_attempted,
    resolve_provisioning_decision,
)
from .approval_review import ApprovalReviewer
from .cache_keepalive import (
    CacheKeepaliveRequest,
    ParentCacheKeepalive,
    cache_keepalive_unsupported_reason,
)
from .empty_response_stall import EmptyResponseStallTracker
from .errors import SessionWorkdirError
from .finish_evidence import FinishEvidence
from .llm_calls import (
    TOOL_CONTEXT_MESSAGE_KEY,
    _main_agent_chat,
    _rewrite_final_summary_for_language,
)
from .printed_secrets import KeyFiles
from .prompt_context import (
    _build_plugin_activation_index,
    _component_plugin_allowed,
    _merge_dropped_counts,
    _normalize_workspace_relpath,
    _PluginActivationIndex,
    _repo_summary_data,
    _resolve_requested_workdir_within_workspace,
    _session_verify_command_selection,
    _subagent_context_message,
    _workspace_binding_context_message,
    _workspace_relpath_for_path,
    _WorkspaceGroundingDescriptor,
    approvals_can_be_answered,
    describe_session_shell,
    prepare_session_prompt_context,
    resolve_session_active_workdir_path,
    resolve_session_active_workdir_relpath,
    resolve_workdir_relpath_within_workspace,
    set_session_active_workdir,
)
from .read_ledger import SessionReadLedger
from .task_relation import new_task_instruction
from .tools_assembly import (
    ToolDef,
    ToolDispatchGuard,
    _custom_tools_write_scope_restricted,
    _filter_custom_tool_session_state_for_plugins,
    _filter_mcp_config_for_plugins,
    build_tools,
    builtin_tool_def,
    skill_read_runner,
)
from .turn import (
    _FORCED_FINAL_SUMMARY_SYSTEM_PROMPT_TEMPLATE,
    _looks_like_unexecuted_tool_call_markup,
)
from .turn import run_turn as _run_turn
from .turn.events import (
    _emit_assistant_message_events,
    _emit_message_end_event,
    _legacy_message_tool_events_required,
)

if TYPE_CHECKING:
    from ..ide.managed_browser import ManagedBrowserService
    from ..mcp.models import ResolvedMcpServer
    from .reply_check import OwlWorkerReview
from .office_originals import OfficeOriginals
from .plan_wiring import new_plan_wiring, plan_bind, plan_outcome_fields
from .steering import SteerInbox
from .stricter_permissions import StricterPermissions
from .subagent_execution import ChildScheduler, SubagentCoordinator

OpenAICompatClient = _OpenAICompatClient
_DEFAULT_CREATE_MCP_MANAGER = create_mcp_manager


def _build_workspace_trust_prompt(
    *,
    surface: Surface,
    non_interactive: bool,
) -> WorkspaceTrustPromptFn | None:
    if non_interactive or env_get("ALYSIS_CI") == "1":
        return None

    def prompt(request: WorkspaceTrustPromptRequest) -> bool:
        preview = (
            f"Workspace: {request.repo_root}\n"
            f"Overrides SHA-256: {request.overrides_sha256}\n"
            f"Project enables: {', '.join(request.plugins_added) or '-'}\n"
            f"Project disables: {', '.join(request.plugins_removed) or '-'}"
        )
        decision = surface.request_approval(
            ApprovalRequest(
                kind="workspace_trust",
                reason="This project turns plugins on or off for you",
                preview=preview,
                files=[request.repo_root],
                metadata=request.model_dump(mode="json"),
            )
        )
        return bool(decision.allow)

    return prompt


def _hook_plugin_id(
    hook_id: str | None, index: _PluginActivationIndex, *, in_workspace: bool
) -> str | None:
    raw = str(hook_id or "").strip()
    if "." not in raw:
        return None
    return index.plugin_for_slug(raw.split(".", 1)[0], in_workspace=in_workspace)


def _filter_hooks_config_for_plugins(
    *,
    config: ResolvedHookConfig,
    activation_decision: ActivationDecision,
    index: _PluginActivationIndex,
) -> tuple[ResolvedHookConfig, Counter[str]]:
    dropped_counts: Counter[str] = Counter()
    groups_by_event: dict[str, tuple[Any, ...]] = {}
    for event_name, groups in config.groups_by_event.items():
        kept_groups = []
        for group in groups:
            kept_hooks = tuple(
                hook
                for hook in group.hooks
                if _component_plugin_allowed(
                    _hook_plugin_id(hook.id, index, in_workspace=group.source_scope != "user"),
                    activation_decision,
                    dropped_counts,
                )
            )
            if kept_hooks:
                kept_groups.append(replace(group, hooks=kept_hooks))
        groups_by_event[event_name] = tuple(kept_groups)
    return (
        ResolvedHookConfig(
            groups_by_event=groups_by_event,
            loaded_paths=config.loaded_paths,
            untrusted_project_paths=config.untrusted_project_paths,
        ),
        dropped_counts,
    )


def _make_session_llm_client(
    *,
    cfg: AppConfig,
    api_key: str,
    model: str,
    timeout_s: float | None,
    temperature: float,
    prompt_cache_key: str | None,
    prompt_cache_retention: str | None,
    prompt_cache_namespace: str | None,
    enable_thinking: bool | None,
    reasoning_effort: str | None,
    session_id: str | None,
) -> ChatClient:
    openai_client_cls = _patchable("OpenAICompatClient", OpenAICompatClient)
    if openai_client_cls is _OpenAICompatClient:
        return make_llm_client(
            cfg=cfg,
            api_key=api_key,
            model=model,
            timeout_s=timeout_s,
            temperature=temperature,
            prompt_cache_key=prompt_cache_key,
            prompt_cache_retention=prompt_cache_retention,
            prompt_cache_namespace=prompt_cache_namespace,
            enable_thinking=enable_thinking,
            reasoning_effort=reasoning_effort,
            session_id=session_id,
        )

    profile = get_active_profile(cfg)
    return openai_client_cls(
        base_url=_resolve_base_url(cfg=cfg, profile=profile),
        api_key=api_key,
        model=model,
        timeout_s=60.0 if timeout_s is None else timeout_s,
        temperature=temperature,
        prompt_cache_key=prompt_cache_key,
        prompt_cache_retention=prompt_cache_retention,
        enable_thinking=enable_thinking,
        reasoning_effort=reasoning_effort,
        extra_headers=profile.extra_headers,
    )


def _git_branch(root: Path) -> str:
    try:
        proc = subprocess.run(
            build_git_cmd(root, ["rev-parse", "--abbrev-ref", "HEAD"]),
            check=False,
            capture_output=True,
            env=build_git_process_env(),
            **command_text(),
        )
    except OSError:
        return "-"
    if proc.returncode != 0:
        return "-"
    branch = proc.stdout.strip()
    return branch or "-"


def _git_is_dirty(root: Path) -> bool:
    # Status can rewrite the index, which runs the project's hooks.
    try:
        proc = subprocess.run(
            build_git_cmd(root, ["status", "--porcelain"]),
            check=False,
            capture_output=True,
            env=build_git_process_env(),
            **command_text(),
        )
    except OSError:
        return False
    if proc.returncode != 0:
        return False
    return bool(proc.stdout.strip())


def _surface_needs_startup_git_status(surface: Surface) -> bool:
    if isinstance(surface, NoopSurface):
        return False
    # RichSurface stores this flag internally; when hidden, skip expensive startup git probes.
    show_status_line = getattr(surface, "_show_status_line", None)
    if isinstance(show_status_line, bool):
        return show_status_line
    return True


def _meaningful_surface_warning_handler(surface: Surface | object) -> Callable[[str], None] | None:
    surface_cls = getattr(surface, "__class__", None)
    handler = getattr(surface, "emit_warning", None)
    if callable(handler):
        cls_handler = getattr(surface_cls, "emit_warning", None)
        if cls_handler is not getattr(NoopSurface, "emit_warning", None):
            return handler
    return _meaningful_surface_legacy_warning_handler(surface)


def _meaningful_surface_legacy_warning_handler(
    surface: Surface | object,
) -> Callable[[str], None] | None:
    surface_cls = getattr(surface, "__class__", None)
    handler = getattr(surface, "on_warning", None)
    if not callable(handler):
        return None
    cls_handler = getattr(surface_cls, "on_warning", None)
    if cls_handler is getattr(NoopSurface, "on_warning", None):
        return None
    return handler


def _repo_summary(root: Path) -> str:
    return _repo_summary_data(root).text


def _disable_unsupported_native_streaming(
    *,
    cfg: AppConfig,
) -> tuple[AppConfig, str | None]:
    if not bool(getattr(cfg, "stream", False)):
        return cfg, None
    profile = get_active_profile(cfg)
    protocol = str(profile.protocol or OPENAI_COMPAT_PROTOCOL).strip()
    if protocol == OPENAI_COMPAT_PROTOCOL:
        return cfg, None
    base_url = _resolve_base_url(cfg=cfg, profile=profile)
    provider_key = resolve_model_provider_key(
        cfg=cfg,
        model_name=cfg.model,
        base_url=base_url,
        profile_name=profile.name,
    )
    capabilities = get_provider_protocol_capabilities(
        provider_key=provider_key,
        protocol=protocol,
    )
    # Unknown provider capabilities must not disable streaming: assume it works
    # and rely on the per-step stream-unsupported fallback in the turn loop to
    # downgrade at runtime if the provider rejects it.
    streaming_supported = capabilities.supports_streaming if capabilities is not None else True
    if streaming_supported:
        return cfg, None
    warning = (
        f"Streaming requested but profile {profile.name!r} uses protocol={protocol!r}, "
        "which does not support streaming yet in Alysis Code; streaming is disabled for this run."
    )
    return cfg.model_copy(update={"stream": False}, deep=True), warning


class ForcedFinalSummaryTerminationKind(StrEnum):
    STEP_BUDGET_EXHAUSTED = "step_budget_exhausted"
    COMPLETION_GATE_STAGNATION = "completion_gate_stagnation"
    EXECUTION_GUARD_STAGNATION = "execution_guard_stagnation"
    DEADLINE_EXHAUSTED = "deadline_exhausted"
    OTHER = "other"


def _normalize_forced_summary_termination_kind(
    value: str | ForcedFinalSummaryTerminationKind,
) -> ForcedFinalSummaryTerminationKind:
    if isinstance(value, ForcedFinalSummaryTerminationKind):
        return value
    normalized = str(value or "").strip().lower()
    for item in ForcedFinalSummaryTerminationKind:
        if normalized == item.value:
            return item
    return ForcedFinalSummaryTerminationKind.OTHER


def _add_event_diagnostics(
    payload: dict[str, Any],
    diagnostics: dict[str, Any] | None,
) -> dict[str, Any]:
    if not diagnostics:
        return payload
    for key, value in diagnostics.items():
        payload.setdefault(key, value)
    return payload


@dataclass
class AgentSession:
    cfg: AppConfig
    root: Path
    mode: str
    yes: bool
    stream: bool
    routing_mode: str
    max_steps: int | None
    console: Any | None
    surface: Surface
    store: SessionStore
    client: ChatClient
    model_registry: ModelRegistry
    usage_summary: UsageSummary
    usage_role: str
    tool_output_offloader: ToolOutputOffloader | None
    conversation_compactor: ConversationCompactor | None
    tool_output_offload_enabled: bool
    conversation_summarization_enabled: bool
    compaction_profile: str
    tools: dict[str, ToolDef]
    tool_list: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    # The connection, and the tools in front of its conversation since the first request there
    # (agent/prompt_reuse.py).
    front_tools: tuple[str, frozenset[str]] | None = field(default=None, init=False, repr=False)
    # A depth-0 TUI turn may finish on a complete captured-duplicate lifecycle
    # transition.  The TUI consumes this once at its post-turn boundary to
    # replace stale model-visible history with one allowlisted state capsule.
    _pending_subagent_history_rollover: dict[str, Any] | None = field(
        default=None,
        init=False,
        repr=False,
    )
    # First persistent-history index owned by the active ``run_turn``. A turn
    # may later receive hook/steer user-role messages, so scanning backward for
    # the last user role is not a reliable activity boundary.
    _active_turn_message_start_index: int | None = field(default=None, init=False, repr=False)
    # Build-time optional-tool state is session-owned. Each turn takes a
    # detached copy so concurrent child builds and later permission rebuilds
    # cannot rewrite the authority of an in-flight turn.
    tool_availability_snapshot: ToolAvailabilitySnapshot = field(default_factory=dict)
    eager_tool_schema_budget_tokens: int | None = None
    eager_builtin_tool_names: frozenset[str] = frozenset()
    compact_owl_catalog: bool = False
    has_exclusive_tool_surface: bool = False
    tool_dispatch_guard: ToolDispatchGuard | None = field(default=None, repr=False)
    _cache_efficiency_summary_recorded: bool = field(
        default=False,
        init=False,
        repr=False,
    )
    # Machine-readable reason this run stopped, set by whichever path
    # terminates the turn. Read by close() so the run_finished crash event
    # carries it, which is how a harness tells a budget stop from a crash.
    stop_reason: str | None = field(default=None, init=False, repr=False)
    _finish_evidence: FinishEvidence | None = field(default=None, init=False, repr=False)
    last_turn_outcome: dict[str, Any] = field(default_factory=dict, init=False)
    _turn_execution_state: Any = field(default=None, init=False, repr=False)
    # The response streaming to the person: the history's length when it began, and its text.
    _shown_reply: tuple[int, list[str]] | None = field(default=None, init=False, repr=False)
    # The latest workspace snapshot a shell or verify command left, as (root, snapshot).
    # The turn takes it right after the tool, for the finish evidence.
    post_command_snapshots: dict[str, Any] = field(default_factory=dict, repr=False)
    _anytime_checkpoints: Any = field(default=None, init=False, repr=False)
    office_originals: OfficeOriginals | None = field(default=None, repr=False)
    _task_evidence_state: Any = field(default=None, init=False, repr=False)
    _acknowledged_checkpoint: dict[str, Any] | None = field(default=None, init=False, repr=False)
    # Managed hosts supply the actual task separately from their generated context pack.
    acceptance_instruction: str | None = field(default=None, init=False, repr=False)
    startup_messages: list[dict[str, Any]] = field(default_factory=list)
    # A resumed child gets a fresh log, while continuing its own provider
    # conversation. This identity is never inherited from a parent or sibling.
    provider_session_id: str | None = None
    prompt_guidance_profile: str | None = None
    project_folders: list[str] = field(default_factory=list, init=False, repr=False)
    # What the person's own request permits inside the owl's own computer, for the turn running
    # now (person_request.py); the host vouches for it per prompt and it never outlives the turn.
    own_computer_grant: Any = field(default=None, init=False, repr=False)
    # The person's request, on the owl's turn running now, that it set itself up ({"folder",
    # "apps", "chief"}), as its host says per prompt; None on any other turn. Like the call below,
    # it never outlives the turn.
    owl_setup_request: dict[str, Any] | None = field(default=None, init=False, repr=False)
    # The live voice call the owl's turn running now is on ({"room": bool}), as its host says per
    # prompt; None when there is none. Like the grant above, it never outlives the turn.
    owl_call: dict[str, Any] | None = field(default=None, init=False, repr=False)
    # Whether the person runs the owl's turn running now at Full access, as its host says per
    # prompt. Like the call above, it never outlives the turn.
    owl_full_access: bool = field(default=False, init=False, repr=False)
    memory_scope: dict[str, Any] | None = field(default=None, init=False, repr=False)
    memory_managed_externally: bool = field(default=False, init=False, repr=False)
    # The host asks for each answer to be checked against what its turn did before it is final
    # (agent/reply_check.py); `alysis acp` sets it from session/new.
    reply_check_enabled: bool = field(default=False, init=False, repr=False)
    owl_turn_updates: bool = field(default=False, init=False, repr=False)
    owl_chat_messages: bool = field(default=False, init=False, repr=False)
    owl_link_notice: threading.Event | None = field(default=None, init=False, repr=False)
    # Why the ACP host could show nothing of an answer, or None (acp/owl_turn.py).
    owl_answer_held_back: Callable[[str], str | None] | None = field(
        default=None, init=False, repr=False
    )
    # Whether an answer ends a routine's run as quiet before anything was looked at in it, asked
    # once a run (acp/owl_turn.py).
    owl_quiet_unlooked: Callable[[str], bool] | None = field(default=None, init=False, repr=False)
    # What the person wants to be asked about in every approval mode, for a host that keeps their
    # rules (acp/owl_permission_rules.py): a check of one request, and the rules in their own words
    # that the reviewer of "Approve for me" reads with every action.
    person_asks_first: Callable[[ApprovalRequest], bool] | None = field(
        default=None, init=False, repr=False
    )
    person_ask_rules: list[dict[str, str]] | None = field(default=None, init=False, repr=False)
    # Whether a routine's run may take this step to read a file of its owl's own chats without a
    # card (acp/owl_routine_folders.py). None in every other turn.
    owl_routine_reads: Callable[[ApprovalRequest], bool | str] | None = field(
        default=None, init=False, repr=False
    )
    owl_request_source: dict[str, str] | None = field(default=None, init=False, repr=False)
    # What a host added to the next turn's message (ide.host_context), set by the bridge for
    # that turn only. The turn keeps it in the conversation where it was sent.
    kept_turn_context: Any = field(default=None, init=False, repr=False)
    # The rest of what the host added to that message, when it asked for it after the
    # conversation (ide.host_context): sent at the end of each request of the turn, never kept.
    turn_context_after: str | None = field(default=None, init=False, repr=False)
    owl_worker_review: OwlWorkerReview | None = field(default=None, init=False, repr=False)
    # False when the host runs the session's commands elsewhere (on a computer it supplies): the
    # session offers no tools that run programs on this computer, and its children neither.
    local_commands: bool = True
    runtime_kind: RuntimeKind = RuntimeKind.INTERACTIVE_CHAT
    prompt_cache_stream_key: str | None = None
    mcp_manager: McpManager | None = None
    terminal_manager: TerminalManager | None = None
    # What the files with keys held that a command in the background names, by its process.
    key_files_of_processes: dict[str, KeyFiles] = field(
        default_factory=dict, init=False, repr=False
    )
    durable_service_manager: DurableServiceManager | None = None
    edit_discipline: EditDisciplineState | None = None
    managed_browser_service: ManagedBrowserService | None = None
    managed_browser_owner_id: str | None = None
    managed_browser_cancel_check: Callable[[], bool] | None = None
    # Deprecated compatibility field; skill choice uses the main agent.
    router_client: Any | None = None
    api_key: str = ""
    api_key_source: str = "missing"
    shell_runner: Any | None = None
    # The shell shell_run uses, as <environment_context> names it ("cmd.exe (host)",
    # "sh (bwrap sandbox)", ...). Set with the runner; both change only when a mode switch
    # changes where commands run (see prepare_session_execution).
    shell_environment: str | None = None
    # What the session's own runners were built from. None when the host supplied the runner
    # or the session never runs commands on this computer.
    command_sandbox_settings: ShellSandboxSettings | None = None
    no_log: bool = False
    non_interactive: bool = False
    one_shot_execution: bool = False
    # Persona mode (code|architect|ask|debug). A convention layered on the
    # execution-mode gate, never an enforcement layer; "code" is the no-op
    # persona. See docs/personas.md.
    persona: str = "code"
    # The user's chosen execution mode remembered while a narrowing persona
    # (architect/ask) is active, so switching back to code/debug restores it.
    # None when the active persona narrows nothing. An explicit /permissions <exec>
    # always wins and clears the restore point (and restores the write scope).
    persona_restore_mode: str | None = None
    # The user's base allow_write_globs snapshotted alongside
    # persona_restore_mode (may legitimately be None = unrestricted; the
    # restore-active signal is persona_restore_mode itself).
    persona_restore_write_globs: list[str] | None = None
    # Active persona scope, enforced independently from the user's base
    # allow_write_globs. A path must satisfy both scopes when both exist.
    persona_allow_write_globs: list[str] | None = None
    # Coordination cell for the switch_mode tool (interactive chat only; None
    # everywhere else, which also keeps the tool unregistered).
    persona_switch_state: PersonaSwitchState | None = None
    # Persona clients are keyed by the resolved client configuration that can
    # vary by role. Model-only caching would reuse the wrong temperature when
    # two roles intentionally share a model.
    persona_client_cache: dict[tuple[str, float], Any] | None = None
    persona_client_key: tuple[str, float] | None = None
    # Custom personas loaded from .alysis_personas / <user-config>/personas
    # (interactive chat only; builtins always win on name collisions).
    persona_registry: dict[str, Any] | None = None
    persona_registry_warnings: tuple[str, ...] = ()
    enable_chat_turn_step_budget: bool = False
    chat_turn_fixed_override: int | None = None
    verification_enabled: bool = True
    effective_verification_commands: list[str] = field(default_factory=list)
    authoritative_verification_commands: list[str] | None = None
    verification_selection_source: str = ""
    verification_selection_reason: str = ""
    verification_contract_type: str = ""
    verification_authoritative: bool = False
    verification_best_effort: bool = False
    deny_write_prefixes: list[str] | None = None
    allow_write_globs: list[str] | None = None
    session_log_dir_override: Path | None = None
    skills_enabled: bool = True
    skills_auto_invoke: bool = True
    skill_registry: dict[str, SkillBundle] | None = None
    skills_ordered: tuple[SkillBundle, ...] = ()
    skill_discovery_issues: tuple[Any, ...] = ()
    skill_catalog_entries: tuple[SkillCatalogEntry, ...] = ()
    plugin_skills: tuple[PluginSkill, ...] = ()
    repo_conventions: tuple[ConventionDocument, ...] = ()
    subagents_enabled: bool = False
    enforce_explicit_subagent_requests: bool = True
    subagent_depth: int = 0
    # The host's default task output folder for this session (session.create's
    # task_output_directory). None leaves it to ALYSIS_DESKTOP_TASK_OUTPUT_DIRECTORY.
    host_task_output_directory: str | None = None
    subagent_registry: dict[str, SubagentDefinition] | None = None
    subagent_coordinator: SubagentCoordinator | None = None
    # Compatibility alias for callers that still use the scheduler name.
    child_scheduler: ChildScheduler | None = None
    pending_permissions_mode: str | None = None
    # A stricter choice that the running turn still has to take over (agent/stricter_permissions).
    stricter_permissions: StricterPermissions | None = None
    steer_inbox: SteerInbox = field(default_factory=SteerInbox)
    child_repetition_signal: Callable[[dict[str, Any]], bool] | None = None
    read_ledger: SessionReadLedger | None = None
    artifact_output_access: Callable[[str, bool], bool] | None = None
    step_system_message_provider: Callable[[], list[str]] | None = None
    step_system_message_delivery_observer: Callable[[int], None] | None = None
    step_budget_runtime: StepBudgetRuntime | None = None
    planner_workspace_context: dict[str, Any] | None = None
    workspace_grounding: _WorkspaceGroundingDescriptor | None = None
    focus_dir: Path | None = None
    focus_relpath: str = "."
    workspace_kind: str = "plain_dir"
    binding_requested_path: str | None = None
    binding_source: str | None = None
    binding_risk_level: str | None = None
    binding_created_path: bool | None = None
    active_workdir_relpath: str = "."
    session_source: str = "startup"
    session_source_metadata: dict[str, Any] = field(default_factory=dict)
    evidence_parent_session_id: str | None = None
    pinned_prefix_len: int = 0
    # Compatibility fallback for sessions without a retained startup message
    # snapshot. Normal sessions calculate the current baseline in context_left.
    startup_context_baseline_tokens: int = 0
    request_context_measurement: RequestContextMeasurement | None = None
    last_provider_usage: dict[str, Any] | None = None
    workspace_touched_paths: set[str] = field(default_factory=set)
    workspace_writes_allowed: bool | None = None
    custom_tool_session_state: CustomToolSessionState | None = None
    hook_dispatcher: HookDispatcher | None = None
    # An attempt is not proof of hook effects or successful resource cleanup.
    _session_end_attempted: bool = field(default=False, init=False, repr=False, compare=False)
    _session_end_attempt_lock: LockType = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )
    execution_deadline: ExecutionDeadline | None = None
    cache_keepalive: ParentCacheKeepalive | None = None
    crash_diagnostics: CrashDiagnosticLogger | None = None
    crash_diagnostic_log_path: str | None = None
    process_group_registry: ProcessGroupRegistry | None = None
    # Empty-response handling is budgeted per session, not per turn: two failed
    # recovery cycles mean the endpoint is not answering, and re-spending the
    # budget every turn would reintroduce the unbounded retrying this bounds.
    empty_response_stall_tracker: EmptyResponseStallTracker | None = None
    # Answers action approvals in "Approve for me" (auto) mode; kept across tool rebuilds
    # (mode and model switches) and shared with subagents.
    approval_reviewer: ApprovalReviewer | None = None
    # What this session was given for its tools when it was created (the host's actions, its
    # connected apps and plugins, GitHub and Google, how it finds its skills): a rebuild of the
    # tools (a mode or model switch) builds them from the same, so no switch takes one away.
    host_tool_inputs: dict[str, Any] = field(default_factory=dict)

    def workspace_write_contract_allows_writes(self) -> bool:
        """Return the effective write capability after role/tool filtering."""
        writes_allowed = self.workspace_writes_allowed
        if writes_allowed is None:
            writes_allowed = str(self.mode or "").strip().lower() != "readonly"
        return writes_allowed

    def initial_outstanding_action(self) -> str:
        """Describe the first unmet outcome allowed by this session's contract."""
        if self.workspace_write_contract_allows_writes():
            return "edit a relevant path"
        return "deliver the requested analysis or report"

    def __post_init__(self) -> None:
        self._bind_provider_retry_observer(self.client)
        if self.subagent_coordinator is None and self.child_scheduler is None:
            # Compatibility for callers that construct AgentSession directly
            # from a build_tools result rather than through create_session.
            subagent_tool = self.tools.get("subagent_run")
            launcher = getattr(getattr(subagent_tool, "run", None), "__self__", None)
            self.subagent_coordinator = getattr(launcher, "subagent_coordinator", None)
        if self.subagent_coordinator is not None:
            self.child_scheduler = self.subagent_coordinator.scheduler
            self.subagent_coordinator.set_parent_steer_inbox(self.steer_inbox)
        elif self.child_scheduler is not None:
            self.child_scheduler.set_parent_steer_inbox(self.steer_inbox)
        if self.cache_keepalive is None and self.subagent_depth == 0:
            cache_config = self.cfg.cache
            unsupported_reason = cache_keepalive_unsupported_reason(self.client)
            self.cache_keepalive = ParentCacheKeepalive(
                enabled=cache_config.keepalive_enabled,
                idle_threshold_s=cache_config.keepalive_idle_threshold_s,
                send_ping=self._send_cache_keepalive,
                on_disabled=self._on_cache_keepalive_disabled,
                on_unsupported=self._on_cache_keepalive_unsupported,
                unsupported_reason=unsupported_reason,
                deadline=self.execution_deadline,
            )

    def arm_subagent_history_rollover(self, capsule: dict[str, Any]) -> bool:
        """Durably arm one TUI-only model-history rollover.

        Other interactive hosts and nested/one-shot runtimes keep the existing
        terminalization behavior.  The durable event is written before the
        in-memory latch so a crash cannot resurrect the stale pre-boundary
        transcript during session resume.
        """

        if (
            self.runtime_kind != RuntimeKind.INTERACTIVE_CHAT
            or self.subagent_depth != 0
            or not bool(getattr(self, "_alysis_tui_interactive", False))
        ):
            return False
        extra_fields = getattr(self.cfg, "extra_fields", {})
        if (
            isinstance(extra_fields, dict)
            and extra_fields.get("native_subagent_history_rollover_enabled") is False
        ):
            # The controlled history A/B keeps its original manual-clear
            # treatment; production TUI sessions default to native rollover.
            return False
        capsule_copy = copy.deepcopy(capsule)
        if not isinstance(capsule_copy, dict):
            raise ValueError("invalid subagent lifecycle capsule")
        from .turn.subagent_progress import validate_subagent_lifecycle_capsule

        validate_subagent_lifecycle_capsule(capsule_copy)
        canonical = json.dumps(
            capsule_copy,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
        capsule_sha256 = hashlib.sha256(
            canonical.encode("utf-8", errors="surrogatepass")
        ).hexdigest()
        pending = {
            "capsule": capsule_copy,
            "capsule_sha256": capsule_sha256,
        }
        existing = self._pending_subagent_history_rollover
        if existing is not None:
            if existing == pending:
                return True
            raise RuntimeError("a different subagent history rollover is already pending")
        previous_result = capsule_copy["previous_result"]
        self.store.append(
            "subagent_history_rollover_armed",
            {
                "trigger": "captured_duplicate_subagent_result",
                "capsule_sha256": capsule_sha256,
                "run_id": str(previous_result.get("run_id") or ""),
                "canonical_run_id": str(previous_result.get("canonical_run_id") or ""),
                "capsule": capsule_copy,
            },
        )
        self._pending_subagent_history_rollover = pending
        return True

    def pending_subagent_history_rollover(self) -> dict[str, Any] | None:
        pending = self._pending_subagent_history_rollover
        return copy.deepcopy(pending) if pending is not None else None

    def acknowledge_subagent_history_rollover(self, *, capsule_sha256: str) -> bool:
        pending = self._pending_subagent_history_rollover
        if pending is None or pending.get("capsule_sha256") != str(capsule_sha256 or ""):
            return False
        self._pending_subagent_history_rollover = None
        return True

    def _bind_provider_retry_observer(self, client: Any) -> None:
        if client is None:
            return

        def _record_retry(payload: dict[str, object]) -> None:
            safe_payload = {
                "provider": str(payload.get("provider") or "unknown"),
                "attempt": max(1, int(payload.get("attempt") or 1)),
                "reason": str(payload.get("reason") or "provider_retry"),
                "elapsed_ms": max(0, int(payload.get("elapsed_ms") or 0)),
            }
            if "delay_ms" in payload:
                safe_payload["delay_ms"] = max(0, int(payload["delay_ms"] or 0))
            if payload.get("failure_phase") in {"connection_setup", "provider_request"}:
                safe_payload["failure_phase"] = str(payload["failure_phase"])
            if payload.get("no_network") is True:
                safe_payload["no_network"] = True
            if payload.get("request_limit") in {"at_once", "minute"}:
                # The hosted account's own limit: the turn waits for the person's other tasks.
                safe_payload["request_limit"] = str(payload["request_limit"])
            self.store.append("llm_call_retry", safe_payload)
            owl_retry = getattr(self.surface, "emit_owl_model_retry", None)
            if getattr(self, "owl_turn_updates", False) and callable(owl_retry):
                if safe_payload["reason"] == "provider_throttled":
                    owl_retry(payload.get("request_limit"), safe_payload.get("delay_ms", 0) / 1000)
            set_activity = getattr(self.surface, "set_model_retry_activity", None)
            if callable(set_activity):
                set_activity(safe_payload["attempt"])

        try:
            client._provider_retry_event_observer = _record_retry
        except Exception:  # noqa: BLE001 - diagnostics must not break a provider.
            pass

    def _reap_tracked_process_groups(self, *, event: ReapEvent) -> None:
        """Terminate or report the process groups this session's runner started.

        Runs on every turn exit path (success, honest-unverified, error,
        cancellation) and again at session close. Only groups the runner itself
        created and recorded are ever signalled; nothing is discovered by name
        or by scanning the process table.
        """
        registry = self.process_group_registry
        if registry is None:
            return
        try:
            decision = resolve_reap_decision(
                runtime_kind=self.runtime_kind,
                event=event,
                enabled=_process_reaping_enabled(self.cfg),
            )
            if decision.action is ReapAction.SKIP:
                return
            if decision.action is ReapAction.REPORT:
                survivors = survivor_payloads(registry)
                if survivors:
                    self.store.append(
                        "process_survivors",
                        {
                            "event": str(event),
                            "runtime_kind": self.runtime_kind.value,
                            "reason": decision.reason,
                            "count": len(survivors),
                            "groups": list(survivors),
                        },
                    )
                return
            for outcome in reap_tracked_groups(registry):
                self.store.append(
                    "process_reaped",
                    {
                        "event": str(event),
                        "runtime_kind": self.runtime_kind.value,
                        "reason": decision.reason,
                        **outcome.payload(),
                    },
                )
        except Exception as exc:  # noqa: BLE001 - hygiene must never break the turn
            try:
                self.store.append(
                    "warning",
                    {"warning": "process_reaping_failed", "error": str(exc)},
                )
            except Exception:  # noqa: BLE001 - best-effort diagnostic
                pass

    def ask_processes_to_stop(self) -> None:
        """Tell everything this session started to stop, before waiting for any of it.

        A host gives the engine about a second to close. A command that takes longer to end
        must not be the reason that a later one never hears that it should.
        """
        if self.terminal_manager is not None:
            self.terminal_manager.ask_all_to_stop()
        if _process_reaping_enabled(self.cfg):
            ask_tracked_groups_to_stop(self.process_group_registry)

    def close(self, *, reason: str = "session_close") -> None:
        self.ask_processes_to_stop()
        chat_endpoint = getattr(self, "chat_endpoint", None)
        if chat_endpoint is not None:
            chat_endpoint.close()
        self._reap_tracked_process_groups(event=ReapEvent.SESSION_CLOSE)
        if self.cache_keepalive is not None:
            self.cache_keepalive.close()
        provider_clients = [self.client]
        if self.conversation_compactor is not None:
            provider_clients.append(getattr(self.conversation_compactor, "compactor_client", None))
        for provider_client in provider_clients:
            close_connections = getattr(provider_client, "close_http_connections", None)
            if callable(close_connections):
                try:
                    close_connections()
                except Exception:  # noqa: BLE001 - session teardown must continue
                    self._hook_warning(
                        "Provider connection cleanup failed.",
                        code="provider_connection_cleanup_failed",
                    )
        coordinator = self.subagent_coordinator or self.child_scheduler
        defer_store_close = isinstance(coordinator, SubagentCoordinator)
        if coordinator is not None:
            try:
                if isinstance(coordinator, SubagentCoordinator):
                    # Session close owns cancellation but must not hang forever
                    # on a provider call or child runtime that ignores it.
                    coordinator.shutdown(
                        cancel_pending=True,
                        wait_for_running=False,
                    )
                else:
                    coordinator.shutdown(cancel_pending=True)
            except Exception as exc:  # noqa: BLE001 - session teardown must continue
                self._hook_warning(
                    f"Child scheduler shutdown failed: {exc}",
                    code="child_scheduler_shutdown_failed",
                )
        if self.subagent_depth == 0:
            # Release the process-wide telemetry sink registered for this top-level run.
            set_provider_telemetry_sink(None)
        if self.terminal_manager is not None:
            try:
                self.terminal_manager.shutdown_all()
            except Exception as exc:  # noqa: BLE001
                # Session teardown must continue even if terminal shutdown hits an unexpected bug.
                self._hook_warning(
                    f"Terminal manager shutdown failed: {exc}",
                    code="terminal_shutdown_failed",
                )
        if self.durable_service_manager is not None:
            try:
                active_services = self.durable_service_manager.list_active()
            except Exception as exc:  # noqa: BLE001
                self._hook_warning(
                    f"Durable service status check failed during close: {exc}",
                    code="durable_service_status_failed",
                )
            else:
                if active_services:
                    self.store.append(
                        "durable_services_left_active",
                        {
                            "count": len(active_services),
                            "services": active_services,
                        },
                    )
        if not self._cache_efficiency_summary_recorded:
            cache_summary = self.usage_summary.cache_efficiency_summary()
            if int(cache_summary.get("reported_calls") or 0) > 0:
                self.store.append("cache_efficiency_summary", cache_summary)
            self._cache_efficiency_summary_recorded = True
        try:
            # Words the person's host hid leave every copy still holding them: those of a turn
            # that was stopped, and those that were in use until now.
            if not forget_hidden_words(self):
                self.store.append(
                    "warning",
                    {
                        "warning": "hidden_words_left",
                        "message": "A stored copy still holds words that were hidden.",
                    },
                )
            if self.crash_diagnostics is not None:
                run_finished_payload: dict[str, Any] = {
                    "status": reason,
                    "runtime_kind": self.runtime_kind.value,
                    "deadline": (
                        self.execution_deadline.telemetry_snapshot()
                        if self.execution_deadline is not None
                        else None
                    ),
                }
                if self.stop_reason:
                    # Only present when a path actually claimed a reason, so an
                    # ordinary run's event is byte-identical to before.
                    run_finished_payload["stop_reason"] = self.stop_reason
                run_finished_payload["task_outcome"] = dict(self.last_turn_outcome)
                self.crash_diagnostics.event(
                    "run_finished",
                    run_finished_payload,
                    durable=True,
                )
            with self._session_end_attempt_lock:
                attempt_session_end = not self._session_end_attempted
                self._session_end_attempted = True
            # Hooks can re-enter close or have effects before raising/timeout.
            # Consume the attempt before context/dispatch; never hold this lock
            # over hook execution, and never clear it on a later cleanup error.
            if attempt_session_end:
                cwd, active_workdir_relpath = self._hook_runtime_context()
                self._safe_dispatch_hooks(
                    lambda: self.hook_dispatcher.fire_session_end(
                        cwd=cwd,
                        active_workdir_relpath=active_workdir_relpath,
                        payload={
                            "reason": reason,
                            "mode": self.mode,
                            "runtime_kind": self.runtime_kind.value,
                            "session_source": self.session_source,
                            "session_source_metadata": copy.deepcopy(self.session_source_metadata),
                            "workspace_root": os.fspath(self.root),
                            "focus_dir": os.fspath(self.focus_dir or self.root),
                            "focus_relpath": self.focus_relpath,
                            "active_workdir": os.fspath(cwd),
                            "active_workdir_relpath": active_workdir_relpath,
                            "workspace_kind": self.workspace_kind,
                            "usage_role": self.usage_role,
                            "message_count": len(self.messages),
                            "pinned_prefix_len": self.pinned_prefix_len,
                            "subagent_depth": self.subagent_depth,
                            "skills_enabled": self.skills_enabled,
                            "subagents_enabled": self.subagents_enabled,
                        },
                    )
                )
            if self.mcp_manager is not None:
                self.mcp_manager.close()
        finally:
            if defer_store_close and isinstance(coordinator, SubagentCoordinator):
                # A nonblocking coordinator shutdown may still be unwinding a
                # provider stream or isolated workspace. Keep the durable store
                # open until those owned workers have emitted their terminal
                # lifecycle and the workspace provider has closed.
                try:
                    coordinator.run_after_shutdown_cleanup(self.store.close)
                except Exception:  # noqa: BLE001 - never leak the store handle
                    self.store.close()
            else:
                self.store.close()

    def _hook_warning(self, message: str, *, code: str = "hook_warning") -> None:
        clean = str(message or "").strip()
        if not clean:
            return
        self.store.append("warning", {"warning": code, "message": clean})
        surface_on_warning = _meaningful_surface_warning_handler(self.surface)
        if callable(surface_on_warning):
            surface_on_warning(clean)
        else:
            warnings.warn(clean, stacklevel=2)

    def _safe_dispatch_hooks(
        self,
        dispatcher_call: Callable[[], HookDispatchResult],
    ) -> HookDispatchResult:
        if self.hook_dispatcher is None:
            return HookDispatchResult()
        try:
            result = dispatcher_call()
        except Exception as exc:  # noqa: BLE001
            self._hook_warning(
                f"Lifecycle hook dispatch failed: {exc}",
                code="hook_dispatch_failed",
            )
            return HookDispatchResult()
        for notice in result.system_notices:
            self._hook_notice(notice)
        return result

    def _hook_notice(self, message: str) -> None:
        clean = str(message or "").strip()
        if not clean:
            return
        self.store.append("hook_notice", {"message": clean})
        handler = getattr(self.surface, "on_notice", None)
        if callable(handler):
            handler(clean)
            return
        fallback = _meaningful_surface_legacy_warning_handler(self.surface)
        if callable(fallback):
            fallback(clean)

    def _hook_runtime_context(self) -> tuple[Path, str]:
        return (
            resolve_session_active_workdir_path(self),
            resolve_session_active_workdir_relpath(self),
        )

    def _append_hook_messages(
        self,
        *,
        event_name: str,
        system_messages: Iterable[str] = (),
        user_messages: Iterable[str] = (),
        pinned: bool = False,
    ) -> int:
        appended_count = 0
        for role, messages in (("system", system_messages), ("user", user_messages)):
            for raw_message in messages:
                text = str(raw_message or "").strip()
                if not text:
                    continue
                message: dict[str, Any] = {"role": role, "content": text}
                if role == "user":
                    # A hook's line, not the user's words: it is neither the
                    # request being worked on nor something the user said.
                    message[TOOL_CONTEXT_MESSAGE_KEY] = True
                self.messages.append(message)
                appended_count += 1
                self.store.append(
                    "hook_message_added",
                    {
                        "event_name": event_name,
                        "role": role,
                        "chars": len(text),
                        "pinned": pinned,
                    },
                )
        if pinned and appended_count > 0:
            self.pinned_prefix_len += appended_count
        return appended_count

    def model_window(self) -> int:
        """The tokens one request may hold now, with the account's limits for this model."""
        return input_window(self.model_registry.get(self.client.model))

    def context_left(self) -> ContextLeft:
        compaction_settings = resolve_compaction_settings(self.cfg)
        effective_tool_list = effective_tools_for_client(self.client, self.tool_list)
        startup_baseline_tokens = self.startup_context_baseline_tokens
        if self.startup_messages:
            # Tool support can change after the provider rejects a tool-bearing
            # request. Keep the dynamic HUD baseline aligned with what the
            # client's current transport state will actually send.
            startup_baseline_tokens = estimate_request_token_breakdown(
                messages=self.startup_messages,
                tool_list=effective_tool_list,
                pinned_prefix_len=self.pinned_prefix_len,
            ).total_tokens
        usage_context = usage_context_from_client_response(
            client=self.client,
            response=None,
            operation="main_llm",
        )
        request_measurement = self.request_context_measurement
        if request_measurement is not None and not request_measurement.matches_route(
            requested_model=self.client.model,
            provider_key=usage_context.get("provider_key"),
            protocol=usage_context.get("protocol"),
            base_url_host=usage_context.get("base_url_host"),
        ):
            request_measurement = None
        calibration = self.usage_summary.recent_calibration_snapshot(
            requested_model=self.client.model,
            provider_key=usage_context.get("provider_key"),
            protocol=usage_context.get("protocol"),
            base_url_host=usage_context.get("base_url_host"),
            operation="main_llm",
            request_mode=(request_measurement.request_mode if request_measurement else None),
            cache_strategy=(request_measurement.cache_strategy if request_measurement else None),
            limit=20,
        )
        estimate_multiplier = calibration.get("prompt_estimate_error_ratio_p90")
        return compute_context_left(
            messages=self.messages,
            model_name=self.client.model,
            registry=self.model_registry,
            tool_list=effective_tool_list,
            pinned_prefix_len=self.pinned_prefix_len,
            safety_margin_tokens=compaction_settings.safety_margin_tokens,
            requested_output_tokens=planned_output_limit(
                self.client, self.client.model, stream=getattr(self, "stream", True)
            ),
            startup_baseline_tokens=startup_baseline_tokens,
            prompt_estimate_multiplier=(
                float(estimate_multiplier) if isinstance(estimate_multiplier, int | float) else None
            ),
            request_measurement=request_measurement,
        )

    def refresh_compactor_calibration_filters(self) -> None:
        compactor = self.conversation_compactor
        if isinstance(compactor, ConversationCompactor):
            compactor.update_request_measurement(self.request_context_measurement)
        client_updater = getattr(compactor, "update_main_client", None)
        if callable(client_updater):
            client_updater(self.client, stream=self.stream)
        updater = getattr(compactor, "update_calibration_filters", None)
        if not callable(updater):
            return
        updater(
            usage_context_from_client_response(
                client=self.client,
                response=None,
                operation="main_llm",
            )
        )

    def measured_request_tokens(
        self,
        request_messages: list[dict[str, Any]],
        tool_list: list[dict[str, Any]] | None,
    ) -> int | None:
        """The size compaction goes by, for a request with this chat's messages. None: not known."""
        measure = getattr(self.conversation_compactor, "measured_request_tokens", None)
        if not callable(measure):
            return None
        return measure(
            messages=self.messages,
            request_messages=request_messages,
            tool_list=tool_list,
            main_model=self.client.model,
        )

    def invalidate_request_context(self, *, reason: str) -> None:
        if self.request_context_measurement is None:
            return
        self.request_context_measurement = None
        self.store.append(
            "request_context_invalidated",
            {"reason": str(reason or "request_shape_changed")},
        )

    @staticmethod
    def _normalize_visible_assistant_text(text: str) -> str:
        return str(text or "").strip()

    def _keep_assistant_draft(
        self,
        *,
        text: str,
        message: dict[str, Any],
        prior_visible_text: str = "",
        streamed_text_emitted: bool = False,
    ) -> str:
        """Record an answer the turn goes on past (a check, a nudge or a subagent's report comes
        next). When its text already streamed to the person, close that message, so the next
        response starts a message of its own instead of writing on after it. A draft that never
        streamed stays unshown: the turn's final answer is what the person sees. Returns the
        text now visible."""
        if streamed_text_emitted:
            return self._emit_assistant_message_if_changed(
                text=text,
                prior_visible_text=prior_visible_text,
                extra_payload={"message": message},
                streamed_text_emitted=True,
            )
        self.store.append("assistant_message", {"content": text, "message": message})
        return prior_visible_text

    def _emit_assistant_message_if_changed(
        self,
        *,
        text: str,
        prior_visible_text: str = "",
        extra_payload: dict[str, Any] | None = None,
        streamed_text_emitted: bool = False,
        ends_turn: bool = False,
    ) -> str:
        normalized_text = self._normalize_visible_assistant_text(text)
        if not normalized_text:
            if extra_payload:
                payload = {"content": text}
                payload.update(extra_payload)
                self.store.append("assistant_message", payload)
            return self._normalize_visible_assistant_text(prior_visible_text)
        if normalized_text == self._normalize_visible_assistant_text(prior_visible_text):
            if extra_payload:
                payload = {"content": text}
                payload.update(extra_payload)
                self.store.append("assistant_message", payload)
            # A repeated response can already have delivered its own deltas. Close
            # that response before the next one starts writing to the live buffer,
            # on a surface that still takes the legacy done as well, so it can drop
            # the repeat.
            if streamed_text_emitted:
                _emit_assistant_message_events(self.surface, text, streamed_text_emitted=True)
                if _legacy_message_tool_events_required(self.surface):
                    self.surface.on_assistant_message_done(text)
            elif ends_turn and (self.owl_turn_updates or self.reply_check_enabled):
                # This host holds a reply until the turn ends on it. A later look at it may have
                # shown thinking, which sets a held reply aside, so it is given again.
                _emit_message_end_event(self.surface, text)
            return normalized_text
        payload = {"content": text}
        if extra_payload:
            payload.update(extra_payload)
        self.store.append("assistant_message", payload)
        _emit_assistant_message_events(
            self.surface,
            text,
            streamed_text_emitted=streamed_text_emitted,
        )
        if _legacy_message_tool_events_required(self.surface):
            self.surface.on_assistant_message_done(text)
        return normalized_text

    def _record_llm_usage(
        self,
        *,
        client: Any,
        response: Any,
        messages: list[dict[str, Any]],
        tool_list: list[dict[str, Any]] | None,
        operation: str,
        role_override: str | None = None,
    ) -> Any | None:
        """Record one provider call without allowing telemetry to break the turn."""
        if response is None:
            return None
        try:
            tool_list = effective_tools_for_client(client, tool_list)
            usage = getattr(response, "usage", None)
            provider_reading = None
            if operation in {"main_llm", "context_overflow_retry", "forced_final_summary_llm"}:
                provider_reading = capture_provider_usage(usage, client=client)
                if provider_reading is not None:
                    self.last_provider_usage = provider_reading
            prompt_tokens = getattr(usage, "prompt_tokens", None) if usage else None
            usage_context = usage_context_from_client_response(
                client=client,
                response=response,
                operation=operation,
            )
            prompt_token_source = str(
                usage_context.get("api_usage_source_detail") or UsageSource.PROVIDER_RESPONSE.value
            )
            prompt_token_confidence = str(
                usage_context.get("api_usage_confidence") or UsageConfidence.REPORTED.value
            )
            if prompt_tokens is None:
                try:
                    counted_input = count_input_tokens_if_supported(
                        client=client,
                        messages=list(messages or []),
                        tools=tool_list,
                    )
                except Exception as exc:  # noqa: BLE001 -- fallback must not break a turn
                    self.store.append(
                        "warning",
                        {
                            "warning": "provider_input_token_count_failed",
                            "operation": operation,
                            "error": str(exc),
                        },
                    )
                else:
                    if counted_input is not None:
                        prompt_tokens = counted_input.input_tokens
                        usage_context["api_usage_source_detail"] = counted_input.source.value
                        usage_context["api_usage_confidence"] = counted_input.confidence.value
                        usage_context["api_prompt_tokens_authoritative"] = (
                            counted_input.confidence.value == "authoritative"
                        )
                        prompt_token_source = counted_input.source.value
                        prompt_token_confidence = counted_input.confidence.value
            response_tool_calls = [
                {
                    "id": getattr(tool_call, "id", ""),
                    "name": getattr(tool_call, "name", ""),
                    "arguments": getattr(tool_call, "arguments", {}),
                }
                for tool_call in (getattr(response, "tool_calls", None) or [])
            ]
            usage_record = build_usage_record(
                role=role_override or self.usage_role,
                requested_model=getattr(client, "model", None) or self.client.model,
                response_model=getattr(response, "response_model", None),
                messages=list(messages or []),
                response_content=str(getattr(response, "content", "") or ""),
                response_tool_calls=response_tool_calls,
                api_prompt_tokens=prompt_tokens,
                api_completion_tokens=(
                    getattr(usage, "completion_tokens", None) if usage else None
                ),
                api_total_tokens=(getattr(usage, "total_tokens", None) if usage else None),
                api_usage=usage,
                api_cached_prompt_tokens=(
                    getattr(usage, "cached_prompt_tokens", None) if usage else None
                ),
                tool_list=tool_list,
                pinned_prefix_len=self.pinned_prefix_len,
                registry=self.model_registry,
                **usage_context,
            )
            self.usage_summary.add_record(usage_record)
            if operation in {"main_llm", "context_overflow_retry"}:
                self.request_context_measurement = None
            initial = (provider_reading or {}).get("initial_prompt_tokens")
            if operation in {"main_llm", "context_overflow_retry"} and (
                usage_record.input_tokens_scope == "request" or initial is not None
            ):
                if prompt_tokens is None or usage_record.prompt_tokens != prompt_tokens:
                    prompt_token_source = UsageSource.LOCAL_ESTIMATE.value
                    prompt_token_confidence = UsageConfidence.ESTIMATED.value
                measurement_tools = tool_list
                request_plan = usage_record.request_plan or {}
                try:
                    planned_tool_count = int(request_plan.get("tool_count"))
                except (TypeError, ValueError):
                    planned_tool_count = -1
                if planned_tool_count == 0:
                    measurement_tools = None
                persistent = self.messages
                generated = 0
                session_tools = None
                if initial is not None:
                    # The turn appends this response after recording usage. Anchor
                    # growth after it, so its visible text isn't counted again.
                    generated = provider_reading["output_tokens"]
                    persistent = [*persistent, assistant_message_from_response(response)]
                    session_tools = tool_schema_signature(
                        effective_tools_for_client(client, self.tool_list)
                    )
                self.request_context_measurement = RequestContextMeasurement(
                    input_tokens=initial
                    if initial is not None
                    else max(0, usage_record.prompt_tokens),
                    generated_tokens=generated,
                    anchor_estimate_tokens=estimate_request_tokens(
                        list(messages or []),
                        measurement_tools,
                    ),
                    persistent_anchor_estimate_tokens=estimate_request_tokens(
                        persistent,
                        measurement_tools,
                    ),
                    source=prompt_token_source,
                    confidence=prompt_token_confidence,
                    requested_model=usage_record.requested_model,
                    provider_key=usage_record.provider_key,
                    protocol=usage_record.protocol,
                    base_url_host=usage_record.base_url_host,
                    operation=usage_record.operation,
                    request_mode=usage_record.request_mode,
                    cache_strategy=usage_record.cache_strategy,
                    request_message_signatures=request_message_signatures(list(messages or [])),
                    persistent_message_signatures=RequestContextMeasurement.history_signatures(
                        persistent, len(persistent) - 1 if generated else None
                    ),
                    tool_schema_signature=tool_schema_signature(measurement_tools),
                    tool_schema_tokens=estimate_tool_schema_tokens(measurement_tools),
                    session_tool_schema_signature=session_tools,
                    request_has_media=usage_record.request_has_media,
                    persistent_has_media=request_contains_media(persistent),
                )
            payload = usage_record.to_payload()
            if provider_reading is not None:
                payload["provider_context"] = provider_reading
            self.store.append("llm_usage", payload)
            return usage_record
        except Exception as exc:  # noqa: BLE001 -- accounting cannot break the agent turn
            self.store.append(
                "warning",
                {
                    "warning": "llm_usage_record_failed",
                    "operation": operation,
                    "error": str(exc),
                },
            )
            return None

    def _send_cache_keepalive(
        self,
        request: CacheKeepaliveRequest,
        stop_event: Any,
    ) -> bool:
        """Replay the exact parent prefix and discard the bounded response."""
        tools = effective_tools_for_client(self.client, request.tools)
        tool_choice = (
            copy.deepcopy(request.tool_choice)
            if tools is not None and request.tool_choice is not None
            else None
        )
        telemetry_count_before = provider_telemetry_record_count()
        try:
            with provider_telemetry_operation("cache_keepalive"):
                response = _main_agent_chat(
                    client=self.client,
                    messages=copy.deepcopy(request.messages),
                    tools=copy.deepcopy(tools),
                    stream=False,
                    on_text_delta=None,
                    temperature=0.0,
                    max_tokens=16,
                    cancellation_token=EventCancellationToken(stop_event),
                    tool_choice=tool_choice,
                )
        except Exception as exc:  # noqa: BLE001 - affinity is best-effort only
            if provider_telemetry_record_count() == telemetry_count_before:
                ProviderCallTelemetryRecorder(
                    provider_key=getattr(self.client, "provider_key", None),
                    protocol=str(getattr(self.client, "protocol", "unknown") or "unknown"),
                    model=str(getattr(self.client, "model", "") or "unknown"),
                    base_url=str(getattr(self.client, "base_url", "") or ""),
                    stream=False,
                    tools=tools,
                    operation="cache_keepalive",
                ).record_error(exc)
            self.store.append(
                "cache_keepalive",
                {
                    "status": "failed",
                    "error_class": type(exc).__name__,
                    "error": sanitize_error_text_for_output(exc),
                    "request": {
                        "message_count": len(request.messages),
                        "tool_count": len(tools or []),
                        "stream": False,
                        "temperature": 0.0,
                        "max_tokens": 16,
                        "tool_choice_present": tool_choice is not None,
                    },
                },
            )
            return False
        usage_record = self._record_llm_usage(
            client=self.client,
            response=response,
            messages=request.messages,
            tool_list=tools,
            operation="cache_keepalive",
            role_override=f"{self.usage_role}:cache_keepalive",
        )
        self.store.append(
            "cache_keepalive",
            {
                "status": "completed",
                "request": {
                    "message_count": len(request.messages),
                    "tool_count": len(tools or []),
                    "stream": False,
                    "temperature": 0.0,
                    "max_tokens": 16,
                    "tool_choice_present": tool_choice is not None,
                },
                "usage": usage_record.to_payload() if usage_record is not None else None,
            },
        )
        return True

    def _on_cache_keepalive_disabled(self, consecutive_failures: int) -> None:
        self.store.append(
            "warning",
            {
                "warning": "cache_keepalive_disabled_after_failures",
                "consecutive_failures": consecutive_failures,
                "message": (
                    "Cache keepalive disabled for this session after repeated failures; "
                    "child execution continues unchanged."
                ),
            },
        )

    def _on_cache_keepalive_unsupported(self, reason: str) -> None:
        self.store.append(
            "warning",
            {
                "warning": "keepalive_unsupported_transport",
                "reason": reason,
                "message": (
                    "Cache keepalive is disabled because this transport does not replay the "
                    "parent's active prompt-cache stream."
                ),
            },
        )

    def _emit_final_assistant_text(
        self,
        *,
        final_text: str,
        assistant_response: Any | None = None,
        language: str = "",
        script: str = "",
        explicit_language_override: bool = False,
        prior_visible_text: str = "",
        streamed_text_emitted: bool = False,
        final_event_payload: dict[str, Any] | None = None,
        internal_fallback: bool = False,
        internal_fallback_kind: str = "",
        allow_language_rewrite: bool = True,
        finalization_notes: tuple[str, ...] = (),
        check_notes: Sequence[dict[str, Any]] = (),
    ) -> str:
        emitted_text = str(final_text or "").strip()
        rewrite_payload = None
        # Owls receive their language preference before composing the answer.
        # A rewrite here would change the reviewed draft after the check.
        if allow_language_rewrite and not self.owl_turn_updates:
            emitted_text, rewrite_payload = _rewrite_final_summary_for_language(
                client=self.client,
                final_text=emitted_text,
                language=language,
                script=script,
                explicit_language_override=explicit_language_override,
                record_usage=lambda **kw: self._record_llm_usage(client=self.client, **kw),
            )
        if rewrite_payload is not None:
            self.store.append("final_summary_rewrite", rewrite_payload)
        # Host verdicts and artifact identity are appended after any model
        # translation, so a rewrite cannot alter them or trigger an extra call.
        host_notes: list[dict[str, Any]] = []
        shown_by_host = getattr(self.surface, "host_shows_outcome_notes", frozenset())
        host_may_show = bool(emitted_text) and self.owl_turn_updates is not True
        if (final_event_payload or {}).get("verification_notice") is True:
            outcome = final_event_payload["task_outcome"]
            notice = task_outcome_notice(
                outcome, owl=self.owl_turn_updates is True, beside=check_notes
            )
            final_event_payload = {**final_event_payload, "verification_notice": bool(notice)}
            if (
                notice
                and self.owl_turn_updates is True
                and self.owl_link_notice is not None
                and outcome.get("outcome") == TaskOutcome.COMPLETED_UNVERIFIED
                and outcome.get("problems") == ["connector_links_unverified"]
            ):
                self.owl_link_notice.set()
            elif notice and not (
                self.owl_turn_updates and emitted_text.rstrip().endswith(notice.strip())
            ):
                notes = outcome_note_payload(outcome, beside=check_notes)
                if host_may_show and all(note["note"] in shown_by_host for note in notes):
                    # The host says it in the person's language, below this reply.
                    host_notes = notes
                else:
                    emitted_text += notice
        # Each of these stands on its own, so a host that knows only some gets those as data.
        by_host = [note for note in check_notes if host_may_show and note["note"] in shown_by_host]
        host_notes = [*host_notes, *by_host]
        if lines := [check_note_line(note) for note in check_notes if note not in by_host]:
            emitted_text += "\n\n" + " ".join(lines)
        # Keep the verdict in the main reply, before secondary host footers.
        # These notes are host-owned and must not pass through model rewriting.
        emitted_text += "".join(finalization_notes)
        # Only the report of a turn that was cut short points to it: work that ended is in place.
        checkpoint = getattr(self._anytime_checkpoints, "best", None) if internal_fallback else None
        contract = getattr(self._turn_execution_state, "acceptance_contract", None)
        if (
            checkpoint
            and checkpoint.get("task_id") == getattr(self._task_evidence_state, "task_id", "")
            and contract is not None
            and checkpoint.get("acceptance_revision", "") == contract.acceptance_revision
        ):
            checkpoint_path = checkpoint["archive_path"]
            if checkpoint_path not in emitted_text:
                emitted_text += f"\n\nThe last version that passed its checks is saved in [this archive](<{checkpoint_path}>)."
        # Every completed reply is a turn boundary. Previously only replies with
        # provider metadata entered live history, leaving ordinary text replies
        # visible in the UI but absent from the next provider request.
        assistant_message = {"role": "assistant", "content": emitted_text}
        if assistant_response is not None:
            assistant_message = assistant_message_from_response(
                assistant_response,
                content=emitted_text,
            )
        history_message = assistant_message
        if internal_fallback:
            # Keep the complete user-visible report in durable history for audit
            # and resume rendering.  Provider requests project this marked
            # message to a neutral terminal boundary instead of replaying its
            # imperative recovery prose into a later turn.
            history_message = mark_message_internal(
                {"role": "assistant", "content": emitted_text},
                kind=internal_fallback_kind or "forced_final_summary_fallback",
            )
        extra_payload: dict[str, Any] | None = None
        if internal_fallback or PROVIDER_METADATA_KEY in history_message:
            extra_payload = {"message": history_message}
        if internal_fallback:
            extra_payload = {
                **(extra_payload or {}),
                "internal_fallback": True,
                "artifact_visibility": ArtifactVisibility.INTERNAL.value,
            }
            if internal_fallback_kind:
                extra_payload["internal_fallback_kind"] = internal_fallback_kind
        if host_notes:
            extra_payload = {**(extra_payload or {}), "outcome_notes": host_notes}
        if internal_fallback and self.subagent_depth > 0:
            # A nested run's locally generated stop report is internal state. The
            # nested surface forwards assistant messages up to the parent's panel,
            # so emitting it here would render the dump to the user even though the
            # tool result never carries it. Record it; do not show it.
            self.store.append(
                "assistant_message",
                {"content": emitted_text, **(extra_payload or {})},
            )
        else:
            self._emit_assistant_message_if_changed(
                text=emitted_text,
                prior_visible_text=prior_visible_text,
                extra_payload=extra_payload,
                streamed_text_emitted=streamed_text_emitted,
                ends_turn=True,
            )
        if history_message is not None:
            self.messages.append(history_message)
        final_payload: dict[str, Any] = {"content": emitted_text}
        if host_notes:
            final_payload["outcome_notes"] = host_notes
        if internal_fallback:
            # A locally generated stop report, not a model answer. Recorded as a
            # fact here so the subagent boundary can refuse to hand it to a parent
            # as a deliverable, without inspecting the text.
            final_payload["internal_fallback"] = True
            final_payload["artifact_visibility"] = ArtifactVisibility.INTERNAL.value
            if internal_fallback_kind:
                final_payload["internal_fallback_kind"] = internal_fallback_kind
        self.store.append(
            "final",
            _add_event_diagnostics(final_payload, final_event_payload),
        )
        return emitted_text

    def _forced_final_summary_activity_snapshot(self) -> dict[str, Any]:
        tool_calls_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
        read_paths: list[str] = []
        listed_paths: list[str] = []
        edited_paths: list[str] = []
        verification_commands: list[str] = []
        shell_commands: list[str] = []
        other_actions: list[str] = []
        failed_actions: list[str] = []

        def _append_unique(items: list[str], value: str) -> None:
            clean = str(value or "").strip()
            if clean and clean not in items:
                items.append(clean)

        def _path_arg(args: dict[str, Any]) -> str:
            for key in ("path", "root_path", "file", "target", "target_path"):
                value = args.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return ""

        def _command_arg(args: dict[str, Any]) -> str:
            for key in ("command", "cmd"):
                value = args.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return ""

        start_index = self._active_turn_message_start_index
        if isinstance(start_index, int) and 0 <= start_index <= len(self.messages):
            turn_messages = self.messages[start_index:]
        else:
            # Direct unit callers and legacy sessions may not have the explicit
            # boundary.  Fall back to the most recent user-role boundary; live
            # ``run_turn`` calls always take the explicit path above.
            turn_messages = self.messages
            for index in range(len(self.messages) - 1, -1, -1):
                if str(self.messages[index].get("role") or "") == "user":
                    turn_messages = self.messages[index + 1 :]
                    break

        for message in turn_messages:
            role = str(message.get("role") or "")
            if role == "assistant":
                for raw_call in message.get("tool_calls") or []:
                    if not isinstance(raw_call, dict):
                        continue
                    call_id = str(raw_call.get("id") or "").strip()
                    function = raw_call.get("function")
                    if not call_id or not isinstance(function, dict):
                        continue
                    name = str(function.get("name") or "").strip()
                    raw_args = function.get("arguments")
                    args: dict[str, Any] = {}
                    if isinstance(raw_args, str) and raw_args.strip():
                        try:
                            parsed_args = json.loads(raw_args)
                        except Exception:  # noqa: BLE001
                            parsed_args = None
                        if isinstance(parsed_args, dict):
                            args = parsed_args
                    if name:
                        tool_calls_by_id[call_id] = (name, args)
                continue
            if role != "tool":
                continue
            call_id = str(message.get("tool_call_id") or "").strip()
            name, args = tool_calls_by_id.get(call_id, ("", {}))
            if not name:
                continue
            content = message.get("content")
            result: Any = None
            if isinstance(content, str) and content.strip():
                try:
                    result = json.loads(content)
                except Exception:  # noqa: BLE001
                    result = None
            failed = isinstance(result, dict) and "error" in result
            path = _path_arg(args)
            command = _command_arg(args)
            if failed:
                label = f"{name} {path}".strip() if path else name
                _append_unique(failed_actions, label)
                continue
            if name == "fs_read" and path:
                _append_unique(read_paths, path)
            elif name == "fs_list" and path:
                _append_unique(listed_paths, path)
            elif name in {"fs_write", "fs_edit", "apply_patch"} and path:
                _append_unique(edited_paths, path)
            elif name == "subagent_apply" and isinstance(result, dict):
                applied_paths = result.get("applied_paths")
                if isinstance(applied_paths, list) and applied_paths:
                    for applied_path in applied_paths:
                        if isinstance(applied_path, str):
                            _append_unique(edited_paths, applied_path)
                else:
                    _append_unique(other_actions, name)
            elif name in {"shell", "shell_command", "shell_run", "verify_run"} and command:
                if name == "verify_run":
                    _append_unique(verification_commands, command)
                else:
                    _append_unique(shell_commands, command)
            else:
                label = f"{name} {path}".strip() if path else name
                _append_unique(other_actions, label)

        return {
            "read_paths": read_paths,
            "listed_paths": listed_paths,
            "edited_paths": edited_paths,
            "verification_commands": verification_commands,
            "shell_commands": shell_commands,
            "other_actions": other_actions,
            "failed_actions": failed_actions,
        }

    def _forced_final_summary_fallback_text(
        self,
        *,
        termination_cause: str,
        termination_kind: str = "step_budget_exhausted",
        max_steps: int | None,
        fallback_reason: str,
        latest_assistant_text: str = "",
        implementation_workflow_active: bool | None = None,
    ) -> str:
        snapshot = self._forced_final_summary_activity_snapshot()

        def _join_limited(items: list[str], *, limit: int = 8) -> str:
            visible = items[:limit]
            text = ", ".join(visible)
            remaining = len(items) - len(visible)
            if remaining > 0:
                text += f", and {remaining} more"
            return text

        completed: list[str] = []
        read_paths = snapshot["read_paths"]
        listed_paths = snapshot["listed_paths"]
        edited_paths = snapshot["edited_paths"]
        verification_commands = snapshot["verification_commands"]
        shell_commands = snapshot["shell_commands"]
        other_actions = snapshot["other_actions"]
        failed_actions = snapshot["failed_actions"]

        if read_paths:
            completed.append(f"- Read files: {_join_limited(read_paths)}.")
        if listed_paths:
            completed.append(f"- Listed directories: {_join_limited(listed_paths)}.")
        if edited_paths:
            completed.append(f"- Edited files: {_join_limited(edited_paths)}.")
        if verification_commands:
            completed.append(
                f"- Ran verification: {_join_limited(verification_commands, limit=4)}."
            )
        if shell_commands:
            completed.append(f"- Ran shell commands: {_join_limited(shell_commands, limit=4)}.")
        if other_actions:
            completed.append(f"- Ran tools: {_join_limited(other_actions)}.")
        latest = str(latest_assistant_text or "").strip()
        if latest:
            latest = " ".join(latest.split())
            if len(latest) > 180:
                latest = latest[:177].rstrip() + "..."
            completed.append(f"- Last assistant progress note: {latest}")
        if not completed:
            completed.append(
                "- No durable repository change was completed before the turn stopped."
            )

        remaining = [
            "- Continue from the recorded tool results instead of restarting from scratch.",
        ]
        writes_allowed = self.workspace_write_contract_allows_writes()
        # Permissions are a capability ceiling, not evidence that the user asked
        # for implementation. Nested implementers have a typed write contract;
        # top-level interactive turns need either explicit controller authority
        # or an observed edit before local fallback prose may claim there is an
        # implementation/verification workflow to finish.
        if self.subagent_depth > 0:
            # A nested child's profile is a typed effect contract, so it is
            # stronger evidence than the root controller's interactive intent.
            implementation_active = bool(writes_allowed)
        elif implementation_workflow_active is None:
            implementation_active = bool(writes_allowed and edited_paths)
        else:
            implementation_active = bool(
                writes_allowed and (implementation_workflow_active or edited_paths)
            )
        if not edited_paths and implementation_active:
            remaining.append(
                "- Implementation has not started yet; identify the smallest safe fix first."
            )
        elif not edited_paths:
            if self.subagent_depth > 0 and not writes_allowed:
                remaining.append("- Deliver the requested analysis or report.")
            else:
                remaining.append("- Complete the requested result from the recorded evidence.")
        if edited_paths and not verification_commands:
            remaining.append("- Run focused verification for the edited files before finalizing.")
        if failed_actions:
            remaining.append(
                f"- Resolve failed tool calls: {_join_limited(failed_actions, limit=5)}."
            )
        if implementation_active:
            remaining.append("- Finish the requested implementation or report a concrete blocker.")
        else:
            remaining.append("- Complete the requested result or report a concrete blocker.")

        kind = _normalize_forced_summary_termination_kind(termination_kind)
        if kind == ForcedFinalSummaryTerminationKind.STEP_BUDGET_EXHAUSTED:
            if max_steps is None:
                stop_risk = "- The turn stopped before completion."
            else:
                stop_risk = f"- The turn exhausted its {max_steps}-step limit before completion."
        elif kind == ForcedFinalSummaryTerminationKind.COMPLETION_GATE_STAGNATION:
            stop_risk = (
                "- Execution stopped after repeated invalid finalization attempts without "
                "new implementation or verification progress."
            )
        elif kind == ForcedFinalSummaryTerminationKind.EXECUTION_GUARD_STAGNATION:
            stop_risk = (
                "- Execution stopped after a runtime guard observed repeated no-progress behavior."
            )
        elif kind == ForcedFinalSummaryTerminationKind.DEADLINE_EXHAUSTED:
            stop_risk = "- The run deadline was exhausted before the turn could finish."
        else:
            stop_risk = "- The turn stopped before completion for the reported reason."
        risks = [
            stop_risk,
            "- This fallback was generated from runtime state before the turn terminated.",
        ]
        if not verification_commands and implementation_active:
            risks.append("- No verification result was recorded in this turn.")

        return (
            f"The turn stopped before it could finish ({termination_cause}).\n\n"
            "Completed work:\n" + "\n".join(completed) + "\n\n"
            "Remaining work:\n" + "\n".join(remaining) + "\n\n"
            "Known issues or risks:\n" + "\n".join(risks)
        )

    def _emit_forced_final_summary_before_termination(
        self,
        *,
        reason: str,
        termination_cause: str,
        termination_kind: str = "step_budget_exhausted",
        max_steps: int | None,
        language: str = "",
        script: str = "",
        explicit_language_override: bool = False,
        latest_assistant_text: str = "",
        allow_llm_summary: bool = True,
        local_summary_override: str = "",
        implementation_workflow_active: bool | None = None,
        final_event_payload: dict[str, Any] | None = None,
    ) -> str:
        normalized_termination_kind = _normalize_forced_summary_termination_kind(
            termination_kind
        ).value
        # Internal artifacts (a previous turn's locally generated stop report) are
        # excluded here by marker, so a summary can never be built by re-narrating
        # one. Marker-based, never a scan of the text.
        # This request does not pass through the memory layer's last boundary, so
        # the fields that layer keeps on messages for the host are taken off here.
        request_messages = strip_memory_metadata(summary_input_messages(self.messages))
        latest_assistant_text = str(latest_assistant_text or "").strip()
        if latest_assistant_text:
            request_messages.append({"role": "assistant", "content": latest_assistant_text})
        request_messages.append(
            {
                "role": "system",
                "content": _FORCED_FINAL_SUMMARY_SYSTEM_PROMPT_TEMPLATE.format(
                    termination_cause=termination_cause
                ),
            }
        )
        self.store.append(
            "forced_final_summary_requested",
            {
                "reason": reason,
                "termination_cause": termination_cause,
                "termination_kind": normalized_termination_kind,
                "max_steps": max_steps,
            },
        )

        final_text = ""
        fallback_reason: str | None = None
        fallback_error: str | None = None
        resp = None
        deadline = self.execution_deadline
        if not allow_llm_summary or (
            deadline is not None and not deadline.can_start(MINIMUM_FORCED_SUMMARY_SECONDS)
        ):
            fallback_reason = "local_summary_due_to_deadline"
        else:
            try:
                with (
                    temporarily_clamp_client_timeout(
                        self.client,
                        deadline,
                        operation="forced_final_summary_llm",
                    ),
                    measured_request_input(
                        self.client, lambda: self.measured_request_tokens(request_messages, None)
                    ),
                ):
                    resp = _main_agent_chat(
                        client=self.client,
                        messages=request_messages,
                        tools=None,
                        stream=False,
                        on_text_delta=None,
                    )
            except DeadlineExhausted:
                fallback_reason = "local_summary_due_to_deadline"
            except Exception as exc:  # noqa: BLE001
                fallback_reason = "finalization_error"
                fallback_error = str(exc)
            else:
                self._record_llm_usage(
                    client=self.client,
                    response=resp,
                    messages=request_messages,
                    tool_list=None,
                    operation="forced_final_summary_llm",
                )
                final_text = str(resp.content or "").strip()
                if resp.tool_calls:
                    fallback_reason = "tool_call_response"
                elif not final_text:
                    fallback_reason = "blank_response"
                elif _looks_like_unexecuted_tool_call_markup(final_text):
                    fallback_reason = "tool_call_markup_response"

        if fallback_reason is not None:
            # A caller that already built a factual account of what it salvaged
            # supplies it here, so the local summary reports real state instead
            # of the generic termination notice.
            final_text = str(local_summary_override or "").strip()
            if not final_text:
                final_text = self._forced_final_summary_fallback_text(
                    termination_cause=termination_cause,
                    termination_kind=normalized_termination_kind,
                    max_steps=max_steps,
                    fallback_reason=fallback_reason,
                    latest_assistant_text=latest_assistant_text,
                    implementation_workflow_active=implementation_workflow_active,
                )
            fallback_payload: dict[str, Any] = {
                "reason": reason,
                "termination_cause": termination_cause,
                "termination_kind": normalized_termination_kind,
                "max_steps": max_steps,
                "fallback_reason": fallback_reason,
            }
            if fallback_error:
                fallback_payload["error"] = fallback_error
            _add_event_diagnostics(fallback_payload, final_event_payload)
            self.store.append("forced_final_summary_fallback", fallback_payload)

        emitted_text = self._emit_final_assistant_text(
            final_text=final_text,
            assistant_response=resp if fallback_reason is None else None,
            internal_fallback=fallback_reason is not None,
            internal_fallback_kind=normalized_termination_kind,
            allow_language_rewrite=allow_llm_summary,
            language=language,
            script=script,
            explicit_language_override=explicit_language_override,
            # Thread the turn's last-shown answer so the change-dedup can suppress a
            # forced summary that merely repeats it (otherwise prior_visible_text
            # defaults to "" and on_assistant_message_done always re-fires).
            prior_visible_text=latest_assistant_text,
            final_event_payload=final_event_payload,
        )
        if fallback_reason is None:
            completed_payload = {
                "reason": reason,
                "termination_cause": termination_cause,
                "termination_kind": normalized_termination_kind,
                "max_steps": max_steps,
                "content_length": len(emitted_text),
            }
            _add_event_diagnostics(completed_payload, final_event_payload)
            self.store.append("forced_final_summary_completed", completed_payload)
        return emitted_text

    def _record_task_outcome(
        self,
        *,
        exit_code: int | None,
        reason: str,
        terminal: bool = True,
        provider_diagnostic: str | None = None,
        open_points: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        state = self._turn_execution_state
        task_id = getattr(self._task_evidence_state, "task_id", "")
        state_payload = state.as_payload() if state is not None else None
        baseline = self._task_evidence_state
        if state_payload is None and baseline is not None and baseline.task_id == task_id:
            # Early provider/deadline exits still refer to the current task's
            # cumulative generation, without reusing any previous turn's proof.
            state_payload = {
                "verification_relevant_edit_generation": baseline.verification_relevant_edit_generation,
                "touched_repo_paths": sorted(baseline.touched_repo_paths),
            }
        record = task_outcome_record(
            exit_code=exit_code,
            reason=reason,
            task_id=task_id,
            state=state_payload,
            terminal=terminal,
        )
        if provider_diagnostic and record["outcome"] == "provider_failure":
            record["provider_diagnostic"] = provider_diagnostic
        if open_points is None and self.last_turn_outcome.get("outcome") == record["outcome"]:
            # The turn's end records the outcome once more; what is open stays named.
            open_points = {
                name: self.last_turn_outcome[name]
                for name in ("not_shown", "change_untested")
                if name in self.last_turn_outcome
            }
        record.update(open_points or {})
        record["session_id"] = self.store.session_id
        record["runtime_kind"] = self.runtime_kind.value
        checkpoint = getattr(self._anytime_checkpoints, "best", None)
        if (
            checkpoint
            and checkpoint.get("task_id") == record["task_id"]
            and checkpoint.get("acceptance_revision", "") == record["acceptance_revision"]
        ):
            record["best_verified_checkpoint"] = dict(checkpoint)
        record.update(plan_outcome_fields(self) if terminal else {})
        claims = getattr(self, "owl_answer_claims_result", None)
        if terminal and isinstance(claims, bool):
            # Whether an owl's answer after an opening note, with no step since, says the turn
            # produced a result (agent/owl_outcome_check.py answer_claims_result).
            record["answer_claims_result"] = claims
        if terminal and getattr(self, "owl_undone_steps_told", False) is True:
            # An owl's answer was read against the steps of this turn that did not happen, and
            # claims none of them (agent/owl_outcome_check.py check_outcome_claims).
            record["undone_steps_told"] = True
        if terminal and getattr(self, "owl_lists_settled", False) is True:
            # Each list its own tools refused was worked out since, or the answer claims nothing
            # from it.
            record["lists_settled"] = True
        if terminal and getattr(self, "owl_unseen_steps_unclaimed", False) is True:
            # An owl's answer says nothing of what its last steps on its own computer led to,
            # which it didn't look at (agent/owl_outcome_check.py).
            record["unseen_steps_unclaimed"] = True
        if record == self.last_turn_outcome:
            return record
        self.last_turn_outcome = record
        # Diagnostics are independent sinks. A failed session log must not
        # suppress the explicitly requested host artifact or mask a provider error.
        try:
            self.store.append("turn_outcome", record)
        except Exception:
            pass
        if self.store.artifact_persistence_enabled:
            try:
                atomic_write_json(self.store.path.with_suffix(".outcome.json"), record)
            except OSError:
                pass
        host_output = env_get("ALYSIS_TASK_OUTCOME_PATH")
        if host_output and self.subagent_depth == 0 and self.one_shot_execution:
            atomic_write_json(Path(host_output).expanduser().resolve(), record)
        return record

    def _append_finish_evidence(self, recorder, started, failure, cleanup_failures):
        terminal = self.last_turn_outcome
        finish = (
            {
                "status": "completed"
                if terminal["reason"] in {"completed", "chat_only_completed"}
                else terminal["outcome"],
                "reason": terminal["reason"],
            }
            if terminal.get("terminal")
            else {"status": "unknown"}
        )
        if failure is not None or cleanup_failures:
            error = failure if failure is not None else cleanup_failures[-1]
            if not terminal.get("terminal"):
                finish["status"] = "exception"
            finish["exception_type"] = type(error).__name__
        state = self._turn_execution_state
        running_unknown = False
        try:
            processes = (
                [p for p in self.terminal_manager.list() if p.status == "running"]
                if self.terminal_manager
                else []
            )
            registry = getattr(self.child_scheduler, "registry", None)
            children = registry.snapshot() if registry is not None else {}
        except Exception:
            logging.getLogger(__name__).warning("Finish evidence process observations unavailable")
            processes, children = [], {}
            running_unknown = True
        touched = getattr(state, "turn_touched_repo_paths", set())
        record = recorder.close(
            finish=finish,
            touched_paths=touched,
            created_paths=getattr(state, "agent_created_paths", set()) & touched,
            artifact_checks=getattr(state, "artifact_check_observations", ()),
            processes=[p.process_id for p in processes],
            process_started_alive=running_unknown
            or any(p.started_at_wall >= started for p in processes),
            child_runs=[
                k
                for k, v in children.items()
                if v.state in {"running", "spawned", "queued", "waiting"}
            ],
        )
        self.store.append("finish_evidence", record)

    @serialized_chat_turn
    def run_turn(
        self,
        instruction: str,
        *,
        image_paths: list[str] | None = None,
        routing_mode_override: str | None = None,
        ephemeral_system_messages: list[str] | tuple[str, ...] | None = None,
        ephemeral_user_messages: list[str] | tuple[str, ...] | None = None,
        cancellation_token: Any | None = None,
        chat_only: bool = False,
        task_relation: str | None = None,
    ) -> int:
        new_task_instruction(self, instruction, task_relation, chat_only=chat_only)

        self._turn_execution_state = None
        self._shown_reply = None
        self.stop_reason = None
        finish_started = time.time()
        self._finish_evidence = FinishEvidence(self.root) if self.subagent_depth == 0 else None
        self.last_turn_outcome = {}
        self._record_task_outcome(exit_code=None, reason="turn_started", terminal=False)
        turn_thread_id = threading.get_ident()
        turn_interrupted = False
        cancellation_request_lock = threading.Lock()
        cancellation_request_recorded = False

        def _record_cancellation_requested() -> None:
            """Persist the user boundary before provider/child unwind begins."""

            nonlocal cancellation_request_recorded
            with cancellation_request_lock:
                if cancellation_request_recorded:
                    return
                cancellation_request_recorded = True
                # Keep persistence inside the one-shot lock. The token's event
                # becomes visible before callbacks run, so the turn worker can
                # otherwise reach its finally block and record turn_interrupted
                # while this callback is still waiting to append.
                try:
                    self.store.append(
                        "cancellation_requested",
                        {
                            "reason": "cancelled_by_user",
                            "trigger": "interactive_token",
                            "runtime_kind": str(
                                getattr(self.runtime_kind, "value", self.runtime_kind)
                            ),
                        },
                    )
                except Exception:
                    pass

        def _record_turn_interrupted(
            *,
            trigger: str,
            cancellation_already_requested: bool,
            cancellation_requested: bool,
        ) -> None:
            nonlocal turn_interrupted
            if cancellation_requested and isinstance(
                cancellation_token, InteractiveCancellationToken
            ):
                # The token event is published before its callbacks. Establish
                # the durable request event here too, so a polling/cooperative
                # provider cannot race terminal interruption ahead of it.
                _record_cancellation_requested()
            if turn_interrupted:
                return
            turn_interrupted = True
            try:
                self.store.append(
                    "turn_interrupted",
                    {
                        "reason": "cancelled_by_user",
                        "trigger": trigger,
                        "cancellation_already_requested": cancellation_already_requested,
                        "cancellation_requested": cancellation_requested,
                        "runtime_kind": str(getattr(self.runtime_kind, "value", self.runtime_kind)),
                    },
                )
            except Exception:
                pass

        cancellation_unsubscribe: Callable[[], None] | None = None
        cancellation_request_clear: Callable[[], None] | None = None
        record_cancellation_request: Callable[[], None] | None = None
        if isinstance(cancellation_token, InteractiveCancellationToken):
            record_cancellation_request = _record_cancellation_requested
            set_request_callback = getattr(cancellation_token, "set_request_callback", None)
            clear_request_callback = getattr(cancellation_token, "clear_request_callback", None)
            if callable(set_request_callback):
                set_request_callback(_record_cancellation_requested)
                if callable(clear_request_callback):
                    cancellation_request_clear = clear_request_callback
            else:
                subscribe = getattr(cancellation_token, "subscribe", None)
                if callable(subscribe):
                    cancellation_unsubscribe = subscribe(_record_cancellation_requested)

        self._turn_owner_thread_id = turn_thread_id
        self._bind_provider_retry_observer(self.client)
        result: int | None = None

        def _execute_turn() -> int:
            interrupted = False
            try:
                return _run_turn(
                    self,
                    instruction,
                    image_paths=image_paths,
                    routing_mode_override=routing_mode_override,
                    ephemeral_system_messages=ephemeral_system_messages,
                    ephemeral_user_messages=ephemeral_user_messages,
                    cancellation_token=cancellation_token,
                    record_cancellation_request=record_cancellation_request,
                    chat_only=chat_only,
                    **({"task_relation": task_relation} if task_relation is not None else {}),
                )
            except KeyboardInterrupt:
                interrupted = True
                self._record_task_outcome(exit_code=130, reason="cancelled_by_user")
                # Interactive Esc/Ctrl-C uses KeyboardInterrupt for its established
                # caller control flow, but first publish cooperative cancellation so
                # the finally block can stop every accepted child through the
                # coordinator. This token belongs to one turn only; later messages
                # receive a fresh token from their interactive host.
                was_cancelled = bool(
                    cancellation_token is not None
                    and getattr(cancellation_token, "is_cancelled", False)
                )
                cancel = getattr(cancellation_token, "cancel", None)
                if not was_cancelled and callable(cancel):
                    try:
                        cancel()
                    except Exception:
                        pass
                cancellation_requested = bool(
                    cancellation_token is not None
                    and getattr(cancellation_token, "is_cancelled", False)
                )
                _record_turn_interrupted(
                    trigger="cancellation_token" if was_cancelled else "keyboard_interrupt",
                    cancellation_already_requested=was_cancelled,
                    cancellation_requested=cancellation_requested,
                )
                raise
            except CooperativeCancellationError as exc:
                interrupted = True
                # The budget watchdog cancels through the same cooperative channel a
                # user does, so the two are told apart by reason. A budget stop is a
                # normal outcome and is finalized cleanly. Interactive cancellation
                # retains KeyboardInterrupt as the host boundary; every other
                # cooperative stop falls through to terminal-failure handling.
                if (
                    isinstance(cancellation_token, InteractiveCancellationToken)
                    and cancellation_token.is_cancelled
                ):
                    raise KeyboardInterrupt(str(exc)) from None
                if not is_budget_cancellation(exc):
                    self._record_task_outcome(exit_code=130, reason="cancelled")
                    self._emit_terminal_error(exc)
                    raise
                # The budget's own summary ends this turn, not the reply it cut off.
                self._shown_reply = None
                return self._finalize_run_budget_stop()
            except Exception as exc:
                # Single authoritative terminal-failure boundary: every caller (one-shot
                # run, interactive chat, subagents) routes turns through
                # here, so one durable, redacted record makes a crashed build
                # reconstructable from artifacts alone. Re-raise unchanged afterwards.
                if (
                    isinstance(cancellation_token, InteractiveCancellationToken)
                    and cancellation_token.is_cancelled
                ):
                    raise KeyboardInterrupt from None
                category = classify_failure_category(exc)
                self._record_task_outcome(
                    exit_code=1,
                    reason="provider_failure"
                    if category
                    in {
                        FailureCategory.PROVIDER_UNAVAILABLE,
                        FailureCategory.PROVIDER_THROTTLED,
                        FailureCategory.PROVIDER_ERROR,
                    }
                    else "terminal_error",
                )
                if reply_was_withheld(exc):
                    # Sent again, a declined reply can make the provider decline what follows.
                    self._shown_reply = None
                else:
                    self._keep_unfinished_reply(UNFINISHED_REPLY_CUT_OFF)
                self._emit_terminal_error(exc)
                raise
            finally:
                # Same reasoning as the boundary above: this is the only per-turn point
                # that sees normal returns, exceptions, and cancellation, so turn-level
                # process hygiene belongs here rather than in the loop's success path.
                for tool in self.tools.values():
                    visual_delivery = getattr(tool, "visual_delivery", None)
                    if visual_delivery is not None:
                        visual_delivery.clear_visual_messages()
                try:
                    cancellation_requested = bool(
                        cancellation_token is not None
                        and getattr(cancellation_token, "is_cancelled", False)
                    )
                    if interrupted or cancellation_requested:
                        from ..mcp.cancellation import complete_interrupted_mcp_batch

                        receipts = complete_interrupted_mcp_batch(
                            self.messages,
                            mcp_tool_names={
                                name
                                for name, tool in self.tools.items()
                                if (getattr(tool, "metadata", None) or {}).get("tool_type") == "mcp"
                            },
                        )
                        for receipt in receipts:
                            try:
                                self.store.append("tool_result", receipt)
                            except Exception:
                                # Preserve the stop and usable in-memory history even
                                # if the diagnostic store cannot write its receipt.
                                pass
                        self._keep_unfinished_reply(UNFINISHED_REPLY_STOPPED)
                    if (
                        isinstance(cancellation_token, InteractiveCancellationToken)
                        and cancellation_requested
                    ):
                        self._record_task_outcome(exit_code=130, reason="cancelled_by_user")
                        # TUI cancellation is cooperative: it can unwind as a normal
                        # return or as a provider-specific error rather than a direct
                        # KeyboardInterrupt. The token is the durable authority in
                        # every case, while the helper keeps the event one-per-turn.
                        _record_turn_interrupted(
                            trigger="cancellation_token",
                            cancellation_already_requested=True,
                            cancellation_requested=True,
                        )
                    if (
                        (turn_interrupted or cancellation_requested)
                        and self.child_scheduler is not None
                        and getattr(self, "_turn_owner_thread_id", None) == turn_thread_id
                    ):
                        wait_timeout_s = (
                            resolve_budget_grace_seconds()
                            if (
                                self.execution_deadline is not None
                                and self.execution_deadline.is_exhausted()
                            )
                            else None
                        )
                        cancel_parent_turn = getattr(
                            self.child_scheduler,
                            "cancel_parent_turn",
                            None,
                        )
                        if cancellation_token is not None and callable(cancel_parent_turn):
                            cancellation = cancel_parent_turn(
                                parent_cancellation_token=cancellation_token,
                                wait_for_running=True,
                                wait_timeout_s=wait_timeout_s,
                            )
                            pending_run_ids = list(cancellation.get("parent_scoped_run_ids") or [])
                            cancellation_wait_started = bool(
                                cancellation.get("cancellation_wait_started")
                            )
                        elif not isinstance(
                            cancellation_token,
                            InteractiveCancellationToken,
                        ):
                            # Compatibility for scheduler implementations without
                            # turn-token ownership. Interactive tokens must never use
                            # this session-wide fallback because it could catch work
                            # accepted by a later turn.
                            pending_run_ids = self.child_scheduler.pending_run_ids()
                            cancellation_wait_started = bool(pending_run_ids)
                            if pending_run_ids:
                                self.child_scheduler.cancel(
                                    run_id=pending_run_ids,
                                    wait_for_running=True,
                                    wait_timeout_s=wait_timeout_s,
                                )
                        else:
                            pending_run_ids = []
                            cancellation_wait_started = False
                        if pending_run_ids and cancellation_wait_started:
                            self.store.append(
                                "subagent_turn_end_enforcement",
                                {
                                    "policy": str(self.cfg.subagent_orchestration.turn_end_policy),
                                    "action": "parent_cancel",
                                    "run_ids": pending_run_ids,
                                },
                            )
                finally:
                    try:
                        if cancellation_request_clear is not None:
                            cancellation_request_clear()
                        if cancellation_unsubscribe is not None:
                            cancellation_unsubscribe()
                    finally:
                        try:
                            self._reap_tracked_process_groups(event=ReapEvent.TURN_FINALIZATION)
                        finally:
                            if getattr(self, "_turn_owner_thread_id", None) == turn_thread_id:
                                self._turn_owner_thread_id = None

        try:
            result = _execute_turn()
        finally:
            cleanup_failures: list[BaseException] = []
            try:
                self._release_turn_owner_thread(turn_thread_id)
            except BaseException as cleanup_exc:
                cleanup_failures.append(cleanup_exc)

            recorder = self._finish_evidence
            self._finish_evidence = None
            if recorder is not None:
                try:
                    self._append_finish_evidence(
                        recorder,
                        finish_started,
                        sys.exception() if result is None else None,
                        cleanup_failures,
                    )
                except Exception:
                    logging.getLogger(__name__).warning("Could not record finish evidence")
            if cleanup_failures:
                raise cleanup_failures[-1]

        if result is None:
            raise AssertionError("run_turn completed without a result")
        return result

    def _forget_recorded_reply(self) -> None:
        """Before the next request: a shown reply that is in the history needs no keeping.

        Shortening the chat replaces its messages, after which it couldn't be found there."""
        if self._shown_reply is not None and any(
            message.get("role") == "assistant" for message in self.messages[self._shown_reply[0] :]
        ):
            self._shown_reply = None

    def _keep_unfinished_reply(self, ending: str) -> None:
        """Keep the part of a reply the person saw before they stopped it or it failed.

        It stays on their screen and they may ask about it or go on from it ("continue",
        "shorter"), so the next turn and a resumed chat need it as much as a finished reply. It is
        marked with its ``ending``. A reply already in the history stays as it is.
        """
        shown, self._shown_reply = self._shown_reply, None
        if shown is None:
            return
        history_length, parts = shown
        text = "".join(parts)
        if not text.strip() or any(
            message.get("role") == "assistant" for message in self.messages[history_length:]
        ):
            return
        message = {"role": "assistant", "content": text, UNFINISHED_REPLY_KEY: ending}
        self.messages.append(message)
        try:
            self.store.append(
                "assistant_message", {"content": text, "message": message, "incomplete": True}
            )
        except Exception:
            # The turn must end as it does even when the log cannot take the record.
            logging.getLogger(__name__).warning("Could not record the unfinished reply")

    def _release_turn_owner_thread(self, turn_thread_id: int) -> None:
        if getattr(self, "_turn_owner_thread_id", None) == turn_thread_id:
            self._turn_owner_thread_id = None

    def _finalize_run_budget_stop(self) -> int:
        """Finalize a watchdog-cancelled run as a clean budget stop.

        This is the backstop, not the common path. The turn engine's
        ``_deadline_exhausted_result`` handles a budget stop the run noticed
        itself and is richer, because it can still salvage workspace state.
        This runs only when the run was blocked somewhere no cooperative
        checkpoint could reach and had to be cancelled from outside: record the
        same markers, emit the same local (never model-generated) summary, and
        exit zero, because running out of time is an outcome and not a crash.
        """
        self.stop_reason = STOP_REASON_RUN_BUDGET_EXHAUSTED
        self._record_task_outcome(exit_code=BUDGET_STOP_EXIT_CODE, reason="deadline_exhausted")
        payload: dict[str, Any] = {
            "operation": "budget_watchdog",
            "stop_reason": STOP_REASON_RUN_BUDGET_EXHAUSTED,
            "deadline_exhausted": True,
            "deadline": (
                self.execution_deadline.telemetry_snapshot()
                if self.execution_deadline is not None
                else None
            ),
        }
        self.store.append("deadline_exhausted", payload)
        if self.crash_diagnostics is not None:
            self.crash_diagnostics.event("deadline_exhausted", payload, durable=True)
        try:
            self._emit_forced_final_summary_before_termination(
                reason="deadline_exhausted",
                termination_cause="the run deadline is exhausted",
                termination_kind="deadline_exhausted",
                max_steps=None,
                # No LLM call: the budget is already gone, and this PR adds no
                # model-visible traffic on the stop path.
                allow_llm_summary=False,
                final_event_payload={
                    "degraded": False,
                    "degraded_reason": STOP_REASON_RUN_BUDGET_EXHAUSTED,
                    "stop_reason": STOP_REASON_RUN_BUDGET_EXHAUSTED,
                },
            )
        except Exception as exc:  # noqa: BLE001 - a clean stop must stay clean
            self.store.append(
                "warning",
                {"warning": "budget_stop_summary_failed", "error": str(exc)},
            )
        return BUDGET_STOP_EXIT_CODE

    def _emit_terminal_error(
        self,
        error: BaseException,
        *,
        operation: str = "run_turn",
    ) -> None:
        """Record one redacted, joinable terminal-failure record for ``error``.

        Written to the per-run store (default-on; suppressed only by ``--no-log``) and,
        when the opt-in crash-diagnostic log is enabled, as the durable ``terminal_error``
        event. Never raises — a diagnostic failure here must not mask the user's error.
        """
        try:
            fields = build_error_event_fields(error, operation=operation)
        except BaseException:  # noqa: BLE001 - diagnostics must never mask the real failure
            fields = {"error_type": type(error).__name__, "operation": operation}
        try:
            self.store.append("terminal_error", dict(fields))
        except BaseException:  # noqa: BLE001 - best-effort durable record
            pass
        if self.crash_diagnostics is not None:
            try:
                self.crash_diagnostics.event(
                    "terminal_error",
                    dict(fields),
                    durable=True,
                )
            except BaseException:  # noqa: BLE001 - best-effort diagnostic event
                pass


def _shell_command_probe(*, shell_runner: Any, root: Path) -> ShellCommandRunner:
    """Adapt the session's shell runner to the provisioning probe interface.

    Everything provisioning does goes through here, so it inherits the session's
    sandbox, PATH, and environment -- the same ones the agent's own test command
    will resolve. A disabled or unbuildable runner yields "could not run", which
    the decision reads as unknown rather than as a missing package.
    """

    def _run(command: str, timeout_s: float) -> ShellProbeResult:
        if shell_runner is None:
            return ShellProbeResult(exit_code=None, stderr="shell execution is unavailable")
        try:
            completed = shell_runner.run(
                root=root,
                cwd=root,
                cmd=command,
                timeout_s=int(timeout_s),
            )
        except Exception as exc:  # noqa: BLE001 - readonly mode, sandbox failure, timeout
            return ShellProbeResult(exit_code=None, stderr=str(exc))
        return ShellProbeResult(
            exit_code=int(getattr(completed, "returncode", 1) or 0),
            stderr=str(getattr(completed, "stderr", "") or ""),
        )

    return _run


def _pre_provision_declared_test_runner(
    *,
    store: SessionStore,
    root: Path,
    cfg: AppConfig,
    runtime_kind: RuntimeKind,
    subagent_depth: int,
    shell_runner: Any,
) -> None:
    """Close a declared-but-missing test runner gap once, during warmup.

    A top-level autonomous run installs the runner the repo's own config
    declares; an interactive run only records that the gap exists so the agent
    or the user can decide. Never raises: startup must survive a broken package
    index, a disabled shell, or an unreachable sandbox.
    """
    try:
        enabled = _workspace_provisioning_enabled(cfg)
        declared = detect_declared_test_runner(root) if enabled else None
        importable: bool | None = None
        if declared is not None:
            importable = probe_runner_importable(
                declared.package,
                run_command=_shell_command_probe(shell_runner=shell_runner, root=root),
            )
        decision = resolve_provisioning_decision(
            declared=declared,
            importable=importable,
            runtime_kind=runtime_kind,
            enabled=enabled,
            subagent_depth=subagent_depth,
            already_attempted=(
                provisioning_already_attempted(declared.package) if declared is not None else False
            ),
        )
        if decision.action is ProvisioningAction.SKIP:
            return
        if decision.action is ProvisioningAction.REPORT_GAP:
            store.append(
                "env_gap_detected",
                {
                    "package": decision.package,
                    "trigger_config_file": decision.trigger_config_file,
                    "runtime_kind": runtime_kind.value,
                    "reason": decision.reason,
                },
            )
            return
        outcome = provision_test_runner(
            decision,
            run_command=_shell_command_probe(shell_runner=shell_runner, root=root),
        )
        if outcome is None:
            # Another session in this process claimed the one attempt; nothing
            # happened here, so nothing is reported here.
            return
        store.append(
            "env_provisioned",
            {**outcome.payload(), "runtime_kind": runtime_kind.value},
        )
    except Exception as exc:  # noqa: BLE001 - provisioning must never break startup
        try:
            store.append(
                "warning",
                {"warning": "workspace_provisioning_failed", "error": str(exc)},
            )
        except Exception:  # noqa: BLE001 - best-effort diagnostic
            pass


def _command_runners(
    *,
    cfg: AppConfig,
    settings: ShellSandboxSettings,
    root: Path,
    mode: str,
    store: Any,
    process_group_registry: ProcessGroupRegistry | None,
) -> tuple[Any, Any]:
    """The foreground and background runners a session in ``mode`` runs commands with."""

    if mode == "readonly":
        return (
            DisabledShellRunner(reason="shell_run is disabled in readonly mode."),
            DisabledBackgroundRunner(
                reason="Background shell tools are disabled in readonly mode."
            ),
        )

    def _sandbox_warning_callback(message: str) -> None:
        store.append("sandbox_warning", {"message": message})

    def _with_process_group_registry(built_runner: Any) -> Any:
        # Attach the session's registry to whichever runner the (possibly patched)
        # builder produced. Backends that cannot be reaped by process group simply do
        # not declare the field and are left untouched.
        if not dataclasses.is_dataclass(built_runner):
            return built_runner
        field_names = {f.name for f in dataclasses.fields(built_runner)}
        if "process_group_registry" not in field_names:
            return built_runner
        return dataclasses.replace(built_runner, process_group_registry=process_group_registry)

    def _load_shell_runner_from_resolved_settings() -> Any:
        # stdin is closed for every foreground command, not just verification:
        # nobody is watching the terminal, so a tool that stops to ask a
        # question (ssh-keygen's "Overwrite (y/n)?", apt's config prompts) would
        # otherwise hold the pipe open until the hard kill.
        patched_build_shell_runner = _patchable("build_shell_runner", build_shell_runner)
        if patched_build_shell_runner is not build_shell_runner:
            return with_closed_stdin(
                _with_process_group_registry(
                    patched_build_shell_runner(
                        cfg=cfg,
                        root=root,
                        warning_callback=_sandbox_warning_callback,
                    )
                )
            )
        return with_closed_stdin(
            _with_process_group_registry(
                _patchable(
                    "build_shell_runner_from_settings",
                    build_shell_runner_from_settings,
                )(
                    settings,
                    root,
                    warning_callback=_sandbox_warning_callback,
                )
            )
        )

    return (
        LazyShellRunner(_load_shell_runner_from_resolved_settings, settings=settings),
        LazyBackgroundShellRunner(
            lambda: _patchable(
                "build_background_shell_runner_from_settings",
                build_background_shell_runner_from_settings,
            )(
                settings,
                root,
                warning_callback=_sandbox_warning_callback,
            ),
            settings=settings,
        ),
    )


@dataclass(frozen=True)
class SessionExecution:
    """Where a session runs commands, prepared for a mode but not yet in use.

    Preparing and using are separate so that a mode switch is all or nothing: the tools are
    built against this, and the session adopts both or keeps what it had.
    """

    cfg: Any
    shell_runner: Any
    background_runner: Any
    shell_environment: str | None
    settings: ShellSandboxSettings | None
    replaces_runners: bool

    def adopt(self, session: Any) -> None:
        if self.cfg is not getattr(session, "cfg", None):
            session.cfg = self.cfg
        if not self.replaces_runners:
            return
        session.shell_runner = self.shell_runner
        session.shell_environment = self.shell_environment
        session.command_sandbox_settings = self.settings
        if session.terminal_manager is not None:
            session.terminal_manager.use_runner(self.background_runner, self.settings)
        if session.durable_service_manager is not None:
            session.durable_service_manager.settings = self.settings


def prepare_session_execution(session: Any, mode: str) -> SessionExecution:
    """Where ``session`` would run commands in ``mode``.

    The sandbox follows the mode when the session's configuration says it does
    (``cfg_for_permission_mode``). Otherwise the settings captured at creation stay, and only
    entering or leaving read-only mode changes the runners: a session created read-only has
    none that can run a command, and would refuse every command in its next mode too.
    """

    cfg = getattr(session, "cfg", None)
    current = SessionExecution(
        cfg=cfg,
        shell_runner=getattr(session, "shell_runner", None),
        background_runner=None,
        shell_environment=getattr(session, "shell_environment", None),
        settings=getattr(session, "command_sandbox_settings", None),
        replaces_runners=False,
    )
    if current.settings is None:
        # The host supplied the runner, or the session never runs commands here.
        return current
    settings = current.settings
    if permission_mode_of(cfg) is not None:
        cfg = cfg_for_permission_mode(cfg, mode)
        settings = resolve_shell_sandbox_settings(cfg)
    disabled = mode == "readonly"
    if (
        settings == current.settings
        and isinstance(current.shell_runner, DisabledShellRunner) == disabled
    ):
        return dataclasses.replace(current, cfg=cfg)
    runner, background_runner = _command_runners(
        cfg=cfg,
        settings=settings,
        root=session.root,
        mode=mode,
        store=session.store,
        process_group_registry=getattr(session, "process_group_registry", None),
    )
    return SessionExecution(
        cfg=cfg,
        shell_runner=runner,
        background_runner=background_runner,
        shell_environment=describe_session_shell(settings, shell_disabled=disabled),
        settings=settings,
        replaces_runners=True,
    )


def create_session(
    *,
    cfg: AppConfig,
    root: Path,
    mode: str,
    yes: bool,
    max_steps: int | None,
    no_log: bool,
    chat_messaging_owner_handle: Any | None = None,
    chat_messaging_defer_start: bool = False,
    api_key_override: str | None = None,
    client_override: ChatClient | None = None,
    compactor_client_override: ChatClient | None = None,
    shell_runner_override: Any | None = None,
    tools_override: dict[str, ToolDef] | None = None,
    eager_tool_schema_budget_tokens: int | None = None,
    eager_builtin_tool_names: frozenset[str] = frozenset(),
    compact_owl_catalog: bool = False,
    hooks_enabled: bool = True,
    console: Any | None = None,
    deny_write_prefixes: list[str] | None = None,
    allow_write_globs: list[str] | None = None,
    persona_allow_write_globs: list[str] | None = None,
    non_interactive: bool = False,
    one_shot_execution: bool = False,
    enable_chat_turn_step_budget: bool = False,
    chat_turn_fixed_override: int | None = None,
    session_log_dir_override: Path | None = None,
    session_id_override: str | None = None,
    prompt_cache_parent_session_id: str | None = None,
    provider_session_id: str | None = None,
    surface: Surface | None = None,
    usage_role: str = "main",
    product: str | None = None,
    trusted_system_prompt_override: str | None = None,
    trusted_system_prompt_append: str | None = None,
    untrusted_prompt_prelude: str | None = None,
    enable_compaction: bool = True,
    enable_tool_output_offload: bool | None = None,
    enable_conversation_summarization: bool | None = None,
    compaction_profile: str = "chat",
    verification_enabled: bool = True,
    authoritative_verification_commands: list[str] | None = None,
    verify_cmd: list[str] | None = None,
    subagents_enabled: bool | None = None,
    helper_subagents_enabled: bool = False,
    enforce_explicit_subagent_requests: bool = True,
    subagent_depth: int = 0,
    subagent_registry: dict[str, SubagentDefinition] | None = None,
    workspace_binding: WorkspaceBinding | None = None,
    active_workdir_relpath_override: str | None = None,
    runtime_kind: RuntimeKind | str | None = None,
    mcp_manager: McpManager | None = None,
    host_mcp_servers: Sequence[ResolvedMcpServer] = (),
    local_commands: bool = True,
    session_source: str = "startup",
    session_source_metadata: dict[str, Any] | None = None,
    execution_deadline: ExecutionDeadline | None = None,
    crash_diagnostic_log_path: str | Path | None = None,
    crash_diagnostic_logger: CrashDiagnosticLogger | None = None,
    tool_dispatch_guard: ToolDispatchGuard | None = None,
    managed_browser_service: ManagedBrowserService | None = None,
    managed_browser_owner_id: str | None = None,
    managed_browser_cancel_check: Callable[[], bool] | None = None,
    host_action_handler: HostActionHandler | None = None,
    host_action_capabilities: Collection[str] | None = None,
    host_mcp: dict[str, Any] | None = None,
    github_repository_policy: github_policy.RepositoryPolicy | None = None,
    github_repository_policy_required: bool = False,
    google_mcp: list[dict[str, Any]] | None = None,
    connector_mcp: list[dict[str, Any]] | None = None,
    readonly_child_web_tool_names: Collection[str] | None = None,
    child_managed_browser_tool_names: Collection[str] | None = None,
    managed_session_persistence: Any | None = None,
    approval_reviewer: ApprovalReviewer | None = None,
    cloud_connections: BoundConnections | None = None,
) -> AgentSession:
    # Trusted embedding hosts may supply an exclusive capability surface. This
    # never supplements it with repository, shell, plugin or discovery tools.
    if tools_override is not None:
        if (
            cloud_connections is not None
            or host_mcp
            or google_mcp
            or subagents_enabled
            or helper_subagents_enabled
        ):
            raise ConfigError("An exclusive host tool surface cannot mix execution authorities")
        if any(name != tool.name for name, tool in tools_override.items()):
            raise ConfigError("Host tool names must match their registration")
    # Verification runs the project's commands on this computer.
    verification_enabled = bool(verification_enabled and local_commands)
    surface = surface or NoopSurface()
    resolved_runtime_kind = resolve_session_runtime_kind(
        runtime_kind=runtime_kind,
        one_shot_execution=one_shot_execution,
        subagent_depth=subagent_depth,
    )
    parent_steer_inbox = SteerInbox()
    workspace_trust_prompt = _build_workspace_trust_prompt(
        surface=surface,
        non_interactive=non_interactive,
    )
    # Plugins M2b: skills of the host plugins bound in this session, from their verified
    # descriptors.
    plugin_skills = (
        active_plugin_skills(
            root, host_mcp=host_mcp, google_mcp=google_mcp, connector_mcp=connector_mcp
        )
        if (host_mcp is not None or google_mcp or connector_mcp)
        and trusted_system_prompt_override is None
        else ()
    )
    if (
        github_repository_policy_required
        and (github_repository_policy is None or github_repository_policy.mode == "allow_list")
        and trusted_system_prompt_override is None
    ):
        policy_guidance = (
            "GitHub plugin repository access is limited to the negotiated repository policy. "
            "Use only the GitHub tools and definitions actually offered for this session. "
            "If those tools are unavailable or a repository/route is refused, explain the limitation. "
            "Do not bypass the GitHub plugin policy with shell commands, direct MCP, native "
            "fallbacks, other connectors or the human repository picker. A person's write approval "
            "does not override the repository policy."
        )
        trusted_system_prompt_append = "\n\n".join(
            part for part in (trusted_system_prompt_append, policy_guidance) if part
        )
    prompt_context = prepare_session_prompt_context(
        cfg=cfg,
        root=root,
        mode=mode,
        yes=yes,
        deny_write_prefixes=deny_write_prefixes,
        allow_write_globs=allow_write_globs,
        persona_allow_write_globs=persona_allow_write_globs,
        non_interactive=non_interactive,
        approvals_reach_someone=approvals_can_be_answered(
            non_interactive=non_interactive, surface=surface
        ),
        product=product,
        one_shot_execution=one_shot_execution,
        verification_enabled=verification_enabled,
        authoritative_verification_commands=authoritative_verification_commands,
        verify_cmd=verify_cmd,
        trusted_system_prompt_override=trusted_system_prompt_override,
        trusted_system_prompt_append=trusted_system_prompt_append,
        untrusted_prompt_prelude=untrusted_prompt_prelude,
        subagents_enabled=subagents_enabled,
        subagent_depth=subagent_depth,
        local_commands=local_commands,
        subagent_registry=subagent_registry,
        workspace_binding=workspace_binding,
        workspace_trust_prompt=workspace_trust_prompt,
        plugin_skills=plugin_skills,
    )
    root = prompt_context.root
    workspace_context = prompt_context.workspace_context
    binding_requested_path = prompt_context.binding_requested_path
    binding_source = prompt_context.binding_source
    binding_risk_level = prompt_context.binding_risk_level
    binding_created_path = prompt_context.binding_created_path
    authoritative_verify_commands = prompt_context.authoritative_verify_commands
    session_cfg = prompt_context.session_cfg
    session_cfg.step_budget_policy = normalize_step_budget_policy(session_cfg.step_budget_policy)
    session_cfg, native_streaming_warning_message = _disable_unsupported_native_streaming(
        cfg=session_cfg
    )
    normalized_session_source = str(session_source or "startup").strip().lower() or "startup"
    if normalized_session_source not in {"startup", "resume", "fork"}:
        raise ConfigError("session_source must be one of: startup, resume, fork.")
    if session_source_metadata is not None and not isinstance(session_source_metadata, dict):
        raise ConfigError("session_source_metadata must be an object.")
    normalized_session_source_metadata = (
        copy.deepcopy(session_source_metadata) if session_source_metadata is not None else {}
    )
    if active_workdir_relpath_override is None:
        initial_active_workdir_relpath = _normalize_workspace_relpath(
            workspace_context.focus_relpath
        )
    else:
        initial_active_workdir_relpath = _normalize_workspace_relpath(
            active_workdir_relpath_override
        )
    initial_active_workdir = resolve_workdir_relpath_within_workspace(
        workspace_root=workspace_context.workspace_root,
        relpath=initial_active_workdir_relpath,
    )
    if not initial_active_workdir.exists():
        raise SessionWorkdirError(f"Directory does not exist: {initial_active_workdir}")
    if not initial_active_workdir.is_dir():
        raise SessionWorkdirError(f"Path is not a directory: {initial_active_workdir}")

    active_profile = get_active_profile(session_cfg)
    if client_override is not None:
        if api_key_override is not None:
            raise ConfigError("Use either a host client or a provider key, not both.")
        api_key, api_key_source = "", "host-client"
    elif api_key_override is None:
        if active_profile.auth_provider:
            api_key = ""
            api_key_source = f"provider-auth:{active_profile.auth_provider}"
        else:
            api_key_resolution = resolve_api_key(session_cfg)
            if api_key_resolution.key is None:
                # Local runtimes accept an unkeyed request. Keep the configured route and
                # let its client report reachability, rather than requiring a dummy key.
                if is_loopback_endpoint(
                    resolve_effective_base_url(cfg=session_cfg, profile=active_profile)
                ):
                    api_key = ""
                else:
                    api_key = get_api_key(session_cfg)
                api_key_source = "missing"
            else:
                api_key = api_key_resolution.key
                api_key_source = api_key_resolution.source
    else:
        api_key = api_key_override.strip()
        if not api_key:
            raise ConfigError("API key is empty.")
        api_key_source = "override"
    coding_temperature = resolve_role_temperature(session_cfg, role="coding")
    review_temperature = resolve_role_temperature(session_cfg, role="review")
    planner_temperature = resolve_role_temperature(session_cfg, role="planner")
    conflict_review_temperature = resolve_role_temperature(session_cfg, role="conflict_review")
    compactor_temperature = resolve_role_temperature(session_cfg, role="compactor")
    chat_temperature = resolve_role_temperature(session_cfg, role="chat")
    llm_timeout_s = resolve_llm_timeout_s(session_cfg)
    llm_enable_thinking = resolve_llm_enable_thinking(session_cfg)
    llm_reasoning_effort = resolve_llm_reasoning_effort(session_cfg)
    active_profile_name = active_profile.name
    active_profile_base_url = resolve_effective_base_url(
        cfg=session_cfg,
        profile=active_profile,
    )
    cache_affinity_preset = find_preset_for_profile(active_profile)
    # The ChatGPT subscription route sends only a hashed digest of this key
    # (provider_auth/openai_codex.py), so it also gets session-scoped affinity,
    # including in Manual cache mode.
    subscription_cache_affinity = (
        str(active_profile.auth_provider or "").strip().lower() == "openai-codex"
    )
    session_scoped_cache_affinity = subscription_cache_affinity or (
        cache_affinity_preset is not None
        and str(cache_affinity_preset.provider_key or "").strip().lower() == "moonshot"
    )

    def _prompt_cache_namespace(role: str) -> str | None:
        return build_prompt_cache_namespace(
            workspace_root=workspace_context.workspace_root,
            role=role,
            profile_name=active_profile_name,
            session_id=provider_session_id if session_scoped_cache_affinity else None,
        )

    registry = ModelRegistry(cfg=session_cfg, api_key=api_key)
    # Deprecated no-op: recorded for observability and the (ignored)
    # AgentSession.routing_mode field; nothing consults it.
    routing_mode = str(getattr(session_cfg, "routing_mode", "auto") or "auto")
    resolved_subagents_enabled = prompt_context.resolved_subagents_enabled
    resolved_skills_enabled = prompt_context.resolved_skills_enabled
    skills_auto_invoke = prompt_context.skills_auto_invoke
    activation_decision = prompt_context.activation_decision
    plugin_activation_index = _build_plugin_activation_index(root)
    plugin_activation_dropped_counts: Counter[str] = Counter(
        prompt_context.plugin_activation_dropped_counts
    )
    discovered_skills = prompt_context.discovered_skills
    repo_conventions = prompt_context.repo_conventions
    effective_one_shot_execution = prompt_context.effective_one_shot_execution
    resolved_subagent_registry = prompt_context.resolved_subagent_registry
    step_budget_runtime = StepBudgetRuntime()

    session_id = session_id_override.strip() if session_id_override else make_session_id()
    if not session_id:
        session_id = make_session_id()
    provider_session_id = str(provider_session_id or "").strip() or session_id
    prompt_cache_stream_key = resolve_prompt_cache_key(session_cfg)
    if prompt_cache_stream_key is None and session_cfg.cache.prompt_cache_key_enabled:
        prompt_cache_stream_key = derive_prompt_cache_stream_key(
            session_id=provider_session_id,
            parent_session_id=prompt_cache_parent_session_id,
            # A protected session never exposes its raw id as a routing hint,
            # even if a later model switch leaves the subscription route.
            digest_only=False,
        )
    if host_mcp_servers and mcp_manager is not None:
        # A supplied manager already fixes the session's servers; adding to it would be ignored.
        raise ConfigError("Host MCP servers cannot be added to a supplied MCP manager.")
    if mcp_manager is None:
        create_mcp_manager_fn = _patchable("create_mcp_manager", create_mcp_manager)
        if create_mcp_manager_fn is not _DEFAULT_CREATE_MCP_MANAGER:
            mcp_manager = create_mcp_manager_fn(
                workspace_root=workspace_context.workspace_root,
                runtime_kind=resolved_runtime_kind,
                session_id=session_id,
            )
        else:
            resolved_mcp_config = load_resolved_mcp_config(
                workspace_root=workspace_context.workspace_root
            )
            resolved_mcp_config, mcp_dropped_counts = _filter_mcp_config_for_plugins(
                config=resolved_mcp_config,
                activation_decision=activation_decision,
            )
            plugin_activation_dropped_counts.update(mcp_dropped_counts)
            # Servers the host supplied for this session only (an ACP client's own tools), after
            # the person's configured servers and their plugin filtering.
            resolved_mcp_config = with_host_servers(resolved_mcp_config, host_mcp_servers)
            mcp_manager = McpManager(
                resolved_config=resolved_mcp_config,
                workspace_root=workspace_context.workspace_root,
                runtime_kind=resolved_runtime_kind,
                session_id=session_id,
            )
    compaction_settings = resolve_compaction_settings(session_cfg)
    runtime_context_features = resolve_runtime_context_features(
        settings=compaction_settings,
        enable_compaction=enable_compaction,
        enable_tool_output_offload=enable_tool_output_offload,
        enable_conversation_summarization=enable_conversation_summarization,
        logging_enabled=not no_log,
        explicit_session_artifact_root=session_log_dir_override is not None,
    )
    compaction_enabled = runtime_context_features.any_enabled
    tool_output_offload_enabled = runtime_context_features.tool_output_offload_enabled
    conversation_summarization_enabled = runtime_context_features.conversation_summarization_enabled
    compactor_model_name: str | None = None
    if conversation_summarization_enabled:
        compactor_model_name = (
            compactor_client_override.model
            if compactor_client_override
            else resolve_model_for_role(
                cfg=session_cfg,
                role=ROLE_COMPACTOR,
                plan=None,
            )
        )
    active_model_refs = [ActiveModelRef(role=ROLE_CODING, model_name=session_cfg.model)]
    if compactor_model_name:
        active_model_refs.append(
            ActiveModelRef(role=ROLE_COMPACTOR, model_name=compactor_model_name)
        )
    model_metadata_policy_result = evaluate_active_model_metadata_policy(
        cfg=session_cfg,
        registry=registry,
        active_models=active_model_refs,
    )
    client = client_override or _make_session_llm_client(
        cfg=session_cfg,
        api_key=api_key,
        model=session_cfg.model,
        timeout_s=llm_timeout_s,
        temperature=coding_temperature,
        prompt_cache_key=prompt_cache_stream_key,
        prompt_cache_retention=resolve_prompt_cache_retention(session_cfg),
        prompt_cache_namespace=_prompt_cache_namespace(ROLE_CODING),
        enable_thinking=llm_enable_thinking,
        reasoning_effort=llm_reasoning_effort,
        session_id=provider_session_id,
    )
    sessions_dir = (
        session_log_dir_override
        if session_log_dir_override is not None
        else resolve_sessions_dir(session_cfg)
    )
    try:
        store = SessionStore(
            enabled=not no_log,
            artifact_persistence_enabled=(not no_log or session_log_dir_override is not None),
            sessions_dir=sessions_dir,
            session_id=session_id,
            cwd=str(initial_active_workdir),
            repo_root=str(root),
            workspace_root=str(workspace_context.workspace_root),
            focus_dir=str(workspace_context.focus_path),
            git_root=(
                str(workspace_context.git_root) if workspace_context.git_root is not None else None
            ),
            workspace_kind=workspace_context.workspace_kind,
            binding_source=binding_source,
            binding_requested_path=binding_requested_path,
            binding_risk_level=binding_risk_level,
            binding_created_path=binding_created_path,
            runtime_kind=resolved_runtime_kind.value,
            active_workdir=str(initial_active_workdir),
            active_workdir_relpath=initial_active_workdir_relpath,
            managed_session_persistence=managed_session_persistence,
        )
    except SessionStoreUnavailableError as exc:
        # A durable session log was requested and cannot be provided. Refuse
        # to start rather than run an unlogged session that would look like
        # a deliberate ``--no-log`` one; the operator chooses explicitly.
        raise ConfigError(
            f"Session log unavailable: {exc}. Fix the sessions directory "
            f"({sessions_dir}) or pass --no-log to run without a durable session log."
        ) from exc
    resolved_crash_diagnostic_log_path = resolve_crash_diagnostic_log_path(
        session_cfg,
        cli_diagnostic_log_path=crash_diagnostic_log_path,
    )
    crash_diagnostics = crash_diagnostic_logger or build_crash_diagnostic_logger(
        path=resolved_crash_diagnostic_log_path,
        run_id=session_id,
        session_id=session_id,
        runtime_kind=resolved_runtime_kind.value,
    )
    crash_diagnostics.event(
        "run_started",
        {
            "runtime_kind": resolved_runtime_kind.value,
            "model": session_cfg.model,
            "max_steps": max_steps,
            "session_source": normalized_session_source,
            "deadline": (
                execution_deadline.telemetry_snapshot() if execution_deadline is not None else None
            ),
        },
        durable=True,
    )
    surface_on_warning = _meaningful_surface_warning_handler(surface)

    def _emit_hook_warning(message: str) -> None:
        clean = str(message or "").strip()
        if not clean:
            return
        store.append("warning", {"warning": "hook_warning", "message": clean})
        if callable(surface_on_warning):
            surface_on_warning(clean)
        else:
            warnings.warn(clean, stacklevel=2)

    active_workdir_state: dict[str, Any] = {
        "relpath": initial_active_workdir_relpath,
        "session": None,
    }

    def _model_window() -> int:
        # The account's limits and another model arrive after the session is made.
        session_obj = active_workdir_state.get("session")
        if session_obj is not None:
            return session_obj.model_window()
        return input_window(registry.get(session_cfg.model))

    tool_output_offloader: ToolOutputOffloader | None = None
    if tool_output_offload_enabled:
        tool_output_offloader = ToolOutputOffloader(
            artifact_layout=store.session_artifact_layout,
            workspace_root=root,
            threshold_chars=compaction_settings.tool_output_offload_threshold_chars,
            preview_chars=compaction_settings.tool_output_preview_chars,
            workspace_artifacts_enabled=True,
            document_room=lambda: document_room_bytes(_model_window()),
        )
    system_prompt = prompt_context.system_prompt
    system_prompt_sha256 = hashlib.sha256(
        system_prompt.encode("utf-8", errors="surrogatepass")
    ).hexdigest()
    effective_deny_write_prefixes = prompt_context.effective_deny_write_prefixes
    effective_allow_write_globs = prompt_context.effective_allow_write_globs
    effective_verification_selection = prompt_context.effective_verification_selection
    effective_verification_commands = prompt_context.effective_verification_commands
    recommended_verification_commands = prompt_context.recommended_verification_commands
    verification_selection_metadata = verification_selection_payload(
        effective_verification_selection,
        authoritative=is_authoritative_verify_command_selection(effective_verification_selection),
    )

    usage_summary = UsageSummary()
    custom_tool_session_state = build_custom_tool_session_state(
        workspace_root=root,
        custom_tools_enabled=bool(getattr(session_cfg, "custom_tools_enabled", True)),
        mode=mode,
        runtime_kind=resolved_runtime_kind,
        built_in_tool_names={spec.name.casefold() for spec in iter_builtin_tool_metadata()},
        write_scope_restricted=_custom_tools_write_scope_restricted(
            mode=mode,
            deny_write_prefixes=deny_write_prefixes,
            allow_write_globs=allow_write_globs,
            persona_allow_write_globs=persona_allow_write_globs,
        ),
    )
    (
        custom_tool_session_state,
        custom_tool_dropped_counts,
    ) = _filter_custom_tool_session_state_for_plugins(
        state=custom_tool_session_state,
        activation_decision=activation_decision,
        index=plugin_activation_index,
    )
    plugin_activation_dropped_counts.update(custom_tool_dropped_counts)
    if activation_decision.project_overrides_problem and subagent_depth == 0:
        warning_message = (
            f"Ignoring the plugin settings of this project: "
            f"{activation_decision.project_overrides_problem}"
        )
        store.append(
            "warning",
            {"warning": "project_plugin_overrides_unreadable", "message": warning_message},
        )
        if callable(surface_on_warning):
            surface_on_warning(warning_message)
        else:
            warnings.warn(warning_message, stacklevel=2)
    if activation_decision.untrusted_project_plugin_ids:
        ids = ", ".join(sorted(activation_decision.untrusted_project_plugin_ids))
        warning_message = f"Ignoring untrusted project plugin overrides: {ids}"
        store.append(
            "workspace_trust_untrusted_overrides",
            {"plugin_ids": sorted(activation_decision.untrusted_project_plugin_ids)},
        )
        if callable(surface_on_warning):
            surface_on_warning(warning_message)
        else:
            warnings.warn(warning_message, stacklevel=2)

    if native_streaming_warning_message:
        store.append(
            "warning",
            {
                "warning": "native_streaming_disabled",
                "message": native_streaming_warning_message,
            },
        )
        if callable(surface_on_warning):
            surface_on_warning(native_streaming_warning_message)
        else:
            warnings.warn(native_streaming_warning_message, stacklevel=2)

    for verification_warning_message in prompt_context.verification_selection_warnings:
        store.append(
            "warning",
            {
                "warning": "verification_selection_degraded",
                "message": verification_warning_message,
                **verification_selection_metadata,
            },
        )
        if callable(surface_on_warning):
            surface_on_warning(verification_warning_message)
        else:
            warnings.warn(verification_warning_message, stacklevel=2)

    # An entry of an MCP file that can't be applied costs only itself, so the person has to hear
    # about it. A subagent shares its parent's servers and would only say it again.
    if subagent_depth == 0:
        mcp_config = getattr(mcp_manager, "resolved_config", None)
        for problem in getattr(mcp_config, "problems", ()):
            store.append(
                "warning",
                {"warning": "mcp_config_entry_not_applied", "message": problem.message},
            )
            if callable(surface_on_warning):
                surface_on_warning(problem.message)
            else:
                warnings.warn(problem.message, stacklevel=2)

    # Determinism controls and the effective-configuration snapshot, both
    # resolved before the first provider call so nothing is recorded against a
    # configuration that was not yet in force.
    #
    # Only the top-level session does this. A subagent shares the process, so
    # it shares the installed sampling settings; re-resolving per subagent
    # would just rewrite the same values, and re-snapshotting would bury the
    # run's one authoritative config record under near-duplicates.
    if subagent_depth == 0:
        sampling_settings = resolve_sampling_settings(
            config_values=cfg.model_dump(),
        )
        set_active_sampling_settings(sampling_settings)
        for sampling_warning in sampling_settings.warnings:
            # An invalid sampling value is ignored rather than fatal (a typo in
            # a benchmark harness must not abort a campaign), so it has to be
            # visible in the log or it is indistinguishable from never having
            # been set at all.
            store.append(
                "warning",
                {
                    "warning": "sampling_setting_ignored",
                    "message": sampling_warning.message(),
                    **sampling_warning.payload(),
                },
            )
        resolved_llm_timeout = resolve_llm_timeout(cfg)
        store.append(
            CONFIG_SNAPSHOT_EVENT,
            config_snapshot_payload(
                config_values=cfg.model_dump(),
                version=__version__,
                build_info=load_build_info().telemetry_payload(),
                sampling=sampling_settings,
                # What the session will enforce, not what the config file says:
                # ``config.llm_timeout_s`` above is the raw field (its default
                # when unset), while an ALYSIS_LLM_TIMEOUT_S override governs
                # the actual requests. Recording only the former misdiagnosed
                # a full 89-task campaign as having dropped the operator's
                # timeout. Values here go through the same resolvers the
                # session itself uses, paired with the source that won.
                effective_values={
                    "llm_timeout_s": resolved_llm_timeout.seconds,
                    "llm_timeout_source": resolved_llm_timeout.source,
                    **provider_retry_snapshot_values(session_cfg),
                    "prompt_guidance_profile": prompt_context.prompt_guidance_profile,
                    # Transport and reasoning settings as the main client uses them.
                    "stream": bool(session_cfg.stream),
                    "llm_enable_thinking": llm_enable_thinking,
                    "llm_enable_thinking_explicit": llm_enable_thinking is not None,
                    # The main agent request never sends an output cap, so the
                    # provider's documented default applies.
                    "max_output_tokens": None,
                    "max_output_tokens_source": "not_sent",
                    "base_url_host": base_url_host(
                        getattr(client, "base_url", None) or active_profile_base_url
                    ),
                    "reasoning_trace_adapter": getattr(client, "reasoning_trace_adapter", None),
                    # concat or cumulative; None for a client without the setting.
                    "stream_assembly": getattr(client, "stream_assembly", None),
                    "subagents_enabled": resolved_subagents_enabled,
                    "subagent_parallel_nonwriting_shared": bool(
                        session_cfg.subagent_orchestration.parallel_nonwriting_shared
                    ),
                },
            ),
        )

    store.append(
        "session_start",
        {
            "session_source": normalized_session_source,
            "session_source_metadata": normalized_session_source_metadata,
            "mode": mode,
            "runtime_kind": resolved_runtime_kind.value,
            "max_steps": max_steps,
            "step_budget_policy": session_cfg.step_budget_policy,
            "subagent_max_steps": session_cfg.subagent_max_steps,
            "model": session_cfg.model,
            "prompt_guidance_profile": prompt_context.prompt_guidance_profile,
            "base_url_descriptor": endpoint_descriptor(session_cfg.base_url),
            "profile_name": active_profile.name,
            "protocol": active_profile.protocol,
            "provider_base_url_descriptor": endpoint_descriptor(active_profile_base_url),
            "auth_provider": active_profile.auth_provider,
            "reasoning_trace_adapter": active_profile.reasoning_trace_adapter,
            "api_key_source": api_key_source,
            "temperature": session_cfg.temperature,
            "coding_temperature": coding_temperature,
            "review_temperature": review_temperature,
            "planner_temperature": planner_temperature,
            "conflict_review_temperature": conflict_review_temperature,
            "compactor_temperature": compactor_temperature,
            "chat_temperature": chat_temperature,
            "llm_enable_thinking": llm_enable_thinking,
            "llm_reasoning_effort": llm_reasoning_effort,
            "stream": session_cfg.stream,
            "routing_mode": routing_mode,
            "subagents_enabled": resolved_subagents_enabled,
            "skills_enabled": resolved_skills_enabled,
            "skills_auto_invoke": skills_auto_invoke,
            "custom_tools_enabled": bool(getattr(session_cfg, "custom_tools_enabled", True)),
            "custom_tool_count": len(custom_tool_session_state.discovery.effective_tools),
            "custom_tool_issue_count": len(custom_tool_session_state.discovery.issues),
            "discovered_skill_count": len(discovered_skills.ordered),
            "repo_convention_count": len(repo_conventions),
            "skill_discovery_issues": [
                {
                    "source_path": issue.source_path.as_posix(),
                    "message": issue.message,
                }
                for issue in discovered_skills.issues
            ],
            "subagent_depth": subagent_depth,
            "subagent_count": len(resolved_subagent_registry),
            "root": str(root),
            "workspace_root": str(workspace_context.workspace_root),
            "focus_dir": str(workspace_context.focus_path),
            "focus_relpath": workspace_context.focus_relpath,
            "active_workdir": str(initial_active_workdir),
            "active_workdir_relpath": initial_active_workdir_relpath,
            "workspace_kind": workspace_context.workspace_kind,
            "git_root": (
                str(workspace_context.git_root) if workspace_context.git_root is not None else None
            ),
            "has_head_commit": workspace_context.has_head_commit,
            "current_branch": workspace_context.current_branch,
            "binding_requested_path": binding_requested_path,
            "binding_source": binding_source,
            "binding_risk_level": binding_risk_level,
            "binding_created_path": binding_created_path,
            "usage_role": usage_role,
            "yes": yes,
            "non_interactive": non_interactive,
            "one_shot_execution": effective_one_shot_execution,
            "enable_chat_turn_step_budget": enable_chat_turn_step_budget,
            "workspace_grounding": prompt_context.workspace_grounding.to_payload(),
            "chat_turn_fixed_override": chat_turn_fixed_override,
            "verification_enabled": verification_enabled,
            "effective_verification_commands": effective_verification_commands,
            **verification_selection_metadata,
            "model_metadata_policy": model_metadata_policy_result.policy,
            "model_metadata_diagnostics": [
                diagnostic.as_payload() for diagnostic in model_metadata_policy_result.diagnostics
            ],
            "deny_write_prefixes": effective_deny_write_prefixes,
            "allow_write_globs": effective_allow_write_globs,
            "recommended_verification_commands": recommended_verification_commands,
            "authoritative_verification_commands": authoritative_verify_commands,
            "system_prompt_sha256": system_prompt_sha256,
            "requested_enable_compaction": runtime_context_features.requested_enable_compaction,
            "requested_tool_output_offload": (
                runtime_context_features.requested_tool_output_offload
            ),
            "requested_conversation_summarization": (
                runtime_context_features.requested_conversation_summarization
            ),
            "logging_enabled": runtime_context_features.logging_enabled,
            "explicit_session_artifact_root": (
                runtime_context_features.explicit_session_artifact_root
            ),
            "tool_output_offload_artifact_persistence_available": (
                runtime_context_features.tool_output_offload_artifact_persistence_available
            ),
            "compaction_enabled": compaction_enabled,
            "compaction_settings_enabled": runtime_context_features.settings_enabled,
            "tool_output_offload_enabled": tool_output_offload_enabled,
            "compaction_settings_offload_tool_outputs": (
                runtime_context_features.settings_offload_tool_outputs
            ),
            "tool_output_offload_threshold_chars": (
                compaction_settings.tool_output_offload_threshold_chars
            ),
            "tool_output_preview_chars": compaction_settings.tool_output_preview_chars,
            "conversation_summarization_enabled": conversation_summarization_enabled,
            "compaction_profile": compaction_profile,
            "compaction_settings_summarize_conversation": (
                runtime_context_features.settings_summarize_conversation
            ),
            "compaction_recent_user_turns_to_keep": (compaction_settings.recent_user_turns_to_keep),
            "compaction_trigger_ratio": compaction_settings.trigger_ratio,
            "compaction_target_ratio": compaction_settings.target_ratio,
            "compaction_max_chunk_messages": compaction_settings.max_chunk_messages,
            "compaction_safety_margin_tokens": compaction_settings.safety_margin_tokens,
            "compactor_model": compactor_model_name,
            "mcp": mcp_manager.startup_metadata(),
        },
    )

    if callable(surface_on_warning):
        for warning_message in model_metadata_policy_result.warning_messages:
            surface_on_warning(warning_message)
    else:
        for warning_message in model_metadata_policy_result.warning_messages:
            warnings.warn(warning_message, stacklevel=2)

    if conversation_summarization_enabled and compactor_model_name == session_cfg.model:
        store.append(
            "warning",
            {
                "warning": "compactor_model_equals_main_model",
                "model": session_cfg.model,
            },
        )
    for issue in discovered_skills.issues:
        store.append(
            "warning",
            {
                "warning": "skill_discovery_issue",
                "source_path": issue.source_path.as_posix(),
                "message": issue.message,
            },
        )
    for issue in custom_tool_session_state.discovery.issues:
        store.append(
            "warning",
            {
                "warning": "custom_tool_discovery_issue",
                "source_scope": issue.source_scope,
                "source_path": issue.source_path.as_posix(),
                "tool_name": issue.tool_name,
                "code": issue.code,
                "message": issue.message,
            },
        )

    resolved_sandbox_settings = resolve_shell_sandbox_settings(session_cfg)
    process_group_registry = ProcessGroupRegistry()
    if shell_runner_override is not None and mode != "readonly":
        # A trusted host owns both execution and cancellation; do not silently
        # create an unscoped background runner beside its foreground backend.
        runner: Any = with_closed_stdin(shell_runner_override)
        bg_runner: Any = DisabledBackgroundRunner(
            reason="Background commands are unavailable in this host workspace."
        )
    else:
        runner, bg_runner = _command_runners(
            cfg=session_cfg,
            settings=resolved_sandbox_settings,
            root=root,
            mode=mode,
            store=store,
            process_group_registry=process_group_registry,
        )

    # Warmup: close a declared-but-missing test-runner gap before the model
    # discovers it by failing a test run. Placed here because it must go through
    # the session's own shell runner -- the environment the agent's commands
    # resolve, and the one the operator's sandbox policy governs.
    if tools_override is None:
        _pre_provision_declared_test_runner(
            store=store,
            root=workspace_context.workspace_root,
            cfg=session_cfg,
            runtime_kind=resolved_runtime_kind,
            subagent_depth=subagent_depth,
            shell_runner=runner,
        )

    terminal_manager = TerminalManager(
        runner=bg_runner,
        settings=resolved_sandbox_settings,
    )
    # Session-scoped, and shared between the tool layer
    # (which scores overwrites) and the turn controller (which counts repeated
    # failures and reports scratch files) so both halves see one run's history.
    edit_discipline_state = EditDisciplineState()
    durable_service_manager = DurableServiceManager(
        root=root,
        state_dir=store.sessions_dir / "durable_services",
        settings=resolved_sandbox_settings,
        session_id=session_id,
    )

    try:

        def _get_active_workdir_relpath() -> str:
            session_obj = active_workdir_state.get("session")
            if session_obj is not None:
                return resolve_session_active_workdir_relpath(session_obj)
            return _normalize_workspace_relpath(active_workdir_state.get("relpath"))

        def _set_active_workdir(raw_path: str, source: str) -> dict[str, Any]:
            session_obj = active_workdir_state.get("session")
            if session_obj is None:
                workspace_root = workspace_context.workspace_root.resolve()
                current_relpath = _normalize_workspace_relpath(active_workdir_state.get("relpath"))
                current_path = resolve_workdir_relpath_within_workspace(
                    workspace_root=workspace_root,
                    relpath=current_relpath,
                )
                next_path = _resolve_requested_workdir_within_workspace(
                    workspace_root=workspace_root,
                    current_workdir=current_path,
                    requested_path=raw_path,
                )
                next_relpath = _workspace_relpath_for_path(
                    workspace_root=workspace_root,
                    path=next_path,
                )
                changed = next_relpath != current_relpath
                active_workdir_state["relpath"] = next_relpath
                store.update_active_workdir(
                    cwd=os.fspath(next_path),
                    active_workdir_relpath=next_relpath,
                )
                payload = {
                    "source": source,
                    "workspace_root": os.fspath(workspace_root),
                    "focus_dir": os.fspath(workspace_context.focus_path),
                    "focus_relpath": workspace_context.focus_relpath,
                    "previous_active_workdir": os.fspath(current_path),
                    "previous_active_workdir_relpath": current_relpath,
                    "active_workdir": os.fspath(next_path),
                    "active_workdir_relpath": next_relpath,
                    "changed": changed,
                }
                if payload["changed"]:
                    store.append("session_workdir_changed", payload)
                return payload
            return set_session_active_workdir(session_obj, raw_path, source=source)

        def _get_verify_command_selection() -> ResolvedVerifyCommands | None:
            session_obj = active_workdir_state.get("session")
            if session_obj is not None:
                return _session_verify_command_selection(session_obj)
            return prompt_context.effective_verification_selection

        persona_switch_state = (
            PersonaSwitchState()
            if (
                resolved_runtime_kind == RuntimeKind.INTERACTIVE_CHAT
                and not non_interactive
                and persona_modes_enabled(session_cfg)
            )
            else None
        )
        persona_registry: dict[str, Any] | None = None
        persona_registry_warnings: tuple[str, ...] = ()
        if persona_switch_state is not None:
            try:
                loaded_personas, persona_registry_warnings = load_custom_personas(root)
                persona_registry = loaded_personas or None
            except Exception:  # noqa: BLE001 - custom personas must not break startup
                persona_registry = None
                persona_registry_warnings = ()
        completion_gate_tools_enabled = bool(
            subagent_depth == 0
            and (
                effective_one_shot_execution
                or (
                    resolved_runtime_kind == RuntimeKind.INTERACTIVE_CHAT
                    and enable_chat_turn_step_budget
                )
            )
        )
        subagent_coordinator_holder: dict[str, SubagentCoordinator] = {}
        child_scheduler_holder: dict[str, ChildScheduler] = {}
        # Protected host tools bypass ordinary repository tool assembly and own
        # an empty availability snapshot, isolated from the global registry.
        tool_availability_holder: dict[str, ToolAvailabilitySnapshot] = {"snapshot": {}}
        read_ledger_holder: dict[str, SessionReadLedger] = {}
        artifact_output_access_holder: dict[str, Callable[[str, bool], bool]] = {}
        session_approval_reviewer = approval_reviewer or ApprovalReviewer()

        def _capture_subagent_coordinator(coordinator: SubagentCoordinator) -> None:
            subagent_coordinator_holder["coordinator"] = coordinator

        def _capture_child_scheduler(scheduler: ChildScheduler) -> None:
            child_scheduler_holder["scheduler"] = scheduler

        def _capture_tool_availability(snapshot: ToolAvailabilitySnapshot) -> None:
            tool_availability_holder["snapshot"] = copy_tool_availability_snapshot(snapshot)

        def _capture_read_ledger(ledger: SessionReadLedger) -> None:
            read_ledger_holder["ledger"] = ledger

        def _capture_artifact_output_access(access: Callable[[str, bool], bool]) -> None:
            artifact_output_access_holder["access"] = access

        def _requested_outside_files() -> list[str]:
            state = getattr(active_workdir_state.get("session"), "_turn_execution_state", None)
            contract = getattr(state, "acceptance_contract", None)
            return contract.outside_files() if contract is not None else []

        post_command_snapshot_holder: dict[str, Any] = {}
        office_originals = OfficeOriginals()

        def _capture_post_command_snapshot(root: Path, snapshot: dict[str, str]) -> None:
            post_command_snapshot_holder["latest"] = (root, snapshot)

        # The session's tools, once every one is in place (see offered_skills below).
        session_tool_names_holder: dict[str, frozenset[str]] = {}

        def _capture_mode_withheld_tool_names(names: frozenset[str]) -> None:
            session_tool_names_holder["mode_withheld"] = names

        built_session: list[AgentSession] = []

        def _skill_offered(skill: SkillBundle) -> bool:
            names = session_tool_names_holder.get("all")
            # An app connected during the chat brings its tools with a rebuild of the session's.
            return names is None or skill.usable_with(
                names.union(*(session.tools for session in built_session))
            )

        def build_session_tools(**kwargs):
            if tools_override is not None:
                return dict(tools_override)
            return build_tools(**kwargs)

        tools = build_session_tools(
            root=root,
            console=console,
            surface=surface,
            persona_switch_state=persona_switch_state,
            store=store,
            process_group_registry=process_group_registry,
            mode=mode,
            yes=yes,
            cfg=session_cfg,
            api_key=api_key,
            max_steps=max_steps,
            no_log=no_log,
            usage_role=usage_role,
            usage_summary=usage_summary,
            model_registry=registry,
            model_window=_model_window,
            deny_write_prefixes=deny_write_prefixes,
            allow_write_globs=allow_write_globs,
            persona_allow_write_globs=persona_allow_write_globs,
            non_interactive=non_interactive,
            shell_runner=runner,
            shell_environment=prompt_context.shell_environment,
            terminal_manager=terminal_manager,
            durable_service_manager=durable_service_manager,
            edit_discipline=edit_discipline_state,
            managed_browser_service=managed_browser_service,
            managed_browser_owner_id=managed_browser_owner_id,
            managed_browser_cancel_check=managed_browser_cancel_check,
            verification_enabled=verification_enabled,
            authoritative_verification_commands=authoritative_verify_commands,
            effective_verification_commands=effective_verification_commands,
            verify_command_selection=prompt_context.effective_verification_selection,
            get_verify_command_selection=_get_verify_command_selection,
            one_shot_execution=effective_one_shot_execution,
            completion_gate_tools_enabled=completion_gate_tools_enabled,
            skills_enabled=resolved_skills_enabled,
            skill_registry=discovered_skills.skills,
            skill_offered=_skill_offered,
            current_skills=prompt_context.current_skills,
            plugin_skills=prompt_context.plugin_skills,
            subagents_enabled=resolved_subagents_enabled,
            helper_subagents_enabled=helper_subagents_enabled,
            subagent_depth=subagent_depth,
            subagent_registry=resolved_subagent_registry,
            session_log_dir_override=session_log_dir_override,
            step_budget_runtime=step_budget_runtime,
            emit_web_search_runtime_diagnostics=(subagent_depth == 0),
            runtime_kind=resolved_runtime_kind,
            mcp_manager=mcp_manager,
            custom_tool_session_state=custom_tool_session_state,
            get_active_workdir_relpath=_get_active_workdir_relpath,
            set_active_workdir_callback=_set_active_workdir,
            create_session_factory=create_session,
            prompt_cache_parent_session_id=(prompt_cache_parent_session_id or session_id),
            execution_deadline=execution_deadline,
            crash_diagnostic_log_path=resolved_crash_diagnostic_log_path,
            crash_diagnostics=crash_diagnostics,
            tool_dispatch_guard=tool_dispatch_guard,
            host_action_handler=host_action_handler,
            host_action_capabilities=host_action_capabilities,
            host_mcp=host_mcp,
            github_repository_policy=github_repository_policy,
            github_repository_policy_required=github_repository_policy_required,
            google_mcp=google_mcp,
            connector_mcp=connector_mcp,
            subagent_coordinator_sink=_capture_subagent_coordinator,
            child_scheduler_sink=_capture_child_scheduler,
            tool_availability_sink=_capture_tool_availability,
            mode_withheld_tool_names_sink=_capture_mode_withheld_tool_names,
            parent_steer_inbox=parent_steer_inbox,
            read_ledger_sink=_capture_read_ledger,
            artifact_output_access_sink=_capture_artifact_output_access,
            requested_outside_files=_requested_outside_files,
            post_command_snapshot_sink=_capture_post_command_snapshot,
            office_originals=office_originals,
            readonly_child_web_tool_names=readonly_child_web_tool_names,
            child_managed_browser_tool_names=child_managed_browser_tool_names,
            approval_reviewer=session_approval_reviewer,
            local_commands=local_commands,
        )
        if cloud_connections is not None:
            connected_tools = cloud_connections.tools()
            if set(connected_tools) & set(tools):
                raise ConfigError("Cloud and host connection tools cannot share the same names.")
            tools.update(connected_tools)
        plan_wiring = new_plan_wiring(
            cfg=session_cfg,
            record=store.append,
            subagent_depth=subagent_depth,
            runtime_kind=resolved_runtime_kind,
            host_supplies_tools=tools_override is not None,
        )
        tools.update(plan_wiring.tool_defs() if plan_wiring is not None else {})
        if mcp_manager is not None and mcp_manager.resolved_config.has_any_config:
            store.append("mcp_catalog_snapshot", mcp_manager.catalog_snapshot_metadata())
        from .tool_discovery import discovery_scope, install_session_tool_discovery, model_visible

        mcp_up_front: list[dict[str, Any]] = []
        tool_discovery_installed = tools_override is None
        if tool_discovery_installed:
            mcp_up_front = install_session_tool_discovery(
                tools,
                client=client,
                cfg=session_cfg,
                model_registry=registry,
                eager_schema_budget_tokens=eager_tool_schema_budget_tokens,
                eager_builtin_tool_names=eager_builtin_tool_names,
                compact_owl_catalog=compact_owl_catalog,
                scope=discovery_scope(client, mode=mode, yes=yes),
            )
            if mcp_up_front:
                store.append("mcp_up_front", {"servers": mcp_up_front})
        # A skill that declares the tools it uses is offered only when this session has every
        # one of them. A tool the permission mode holds back for now (Plan) still counts: the
        # person can switch modes within this session, and its skill list stays the same.
        session_tool_names_holder["all"] = frozenset(tools) | session_tool_names_holder.get(
            "mode_withheld", frozenset()
        )
        offered_skills = (
            offer_skills_for_tools(discovered_skills, session_tool_names_holder["all"])
            if resolved_skills_enabled
            else discovered_skills
        )
        if (
            tools_override is not None
            and resolved_skills_enabled
            and (offered_skills.skills or prompt_context.plugin_skills)
        ):
            # An exclusive host surface gets no repository tools; a host that turns skills on
            # gets the one read-only tool that reads them.
            if "skill_read" in tools:
                raise ConfigError("A host tool surface with skills on cannot supply skill_read.")
            tools["skill_read"] = builtin_tool_def(
                "skill_read",
                run=skill_read_runner(
                    root=root,
                    skill_registry=offered_skills.skills,
                    plugin_skills=prompt_context.plugin_skills,
                    skill_offered=_skill_offered,
                    current_skills=prompt_context.current_skills,
                ),
            )
        tool_list = [tool.as_openai_tool() for tool in tools.values() if model_visible(tool)]
        messages: list[dict[str, Any]] = list(prompt_context.messages)
        if active_workdir_relpath_override is not None:
            binding_context = _workspace_binding_context_message(
                workspace_root=workspace_context.workspace_root,
                focus_dir=workspace_context.focus_path,
                focus_relpath=workspace_context.focus_relpath,
                workspace_kind=workspace_context.workspace_kind,
                active_workdir=initial_active_workdir,
                active_workdir_relpath=initial_active_workdir_relpath,
                binding_requested_path=binding_requested_path,
                binding_source=binding_source,
                binding_risk_level=binding_risk_level,
                binding_created_path=binding_created_path,
            )
            for index, message in enumerate(messages):
                if str(message.get("role") or "") != "user":
                    continue
                if (
                    not str(message.get("content") or "")
                    .lstrip()
                    .startswith("<workspace_binding_context>")
                ):
                    continue
                messages[index] = {**message, "content": binding_context}
                break
        pinned_prefix_len = prompt_context.pinned_prefix_len
        if offered_skills is not discovered_skills or (
            compact_owl_catalog and resolved_skills_enabled and offered_skills.ordered
        ):
            # The skill list names only the skills this session offers.
            listed = build_skill_advertise_block(
                skills=discovered_skills.ordered, skills_auto_invoke=skills_auto_invoke
            )
            offered_list = build_skill_advertise_block(
                skills=offered_skills.ordered,
                skills_auto_invoke=skills_auto_invoke,
                compact_shared_source=compact_owl_catalog,
            )
            for index, message in enumerate(messages):
                if message.get("role") != "user" or message.get("content") != listed:
                    continue
                if offered_list:
                    messages[index] = {**message, "content": offered_list}
                else:
                    del messages[index]
                    pinned_prefix_len -= 1
                break
        from ..mcp.untrusted_content import server_instructions_context

        host_guidance = server_instructions_context(
            {
                catalog["server_id"]: catalog["instructions"]
                for catalog in ([host_mcp] if host_mcp else []) + (google_mcp or [])
                if isinstance(catalog.get("instructions"), str)
            }
        )
        if host_guidance:
            messages.insert(pinned_prefix_len, {"role": "user", "content": host_guidance})
            pinned_prefix_len += 1
        if mcp_manager is not None:
            instructions_builder = getattr(mcp_manager, "server_instructions_context", None)
            instructions_context = (
                instructions_builder() if callable(instructions_builder) else None
            )
            if instructions_context:
                messages.insert(
                    pinned_prefix_len, {"role": "user", "content": instructions_context}
                )
                pinned_prefix_len += 1
        from .task_notes import task_notes_context, task_notes_enabled

        # An owl has its own memory, and its files are the person's to see.
        if not compact_owl_catalog and task_notes_enabled(
            runtime_kind=resolved_runtime_kind,
            subagent_depth=subagent_depth,
        ):
            # Protect the notebook entry point through within-turn compaction.
            # Its contents stay on disk and are read on demand with normal tools.
            messages.insert(
                pinned_prefix_len,
                {"role": "user", "content": task_notes_context(session_id)},
            )
            pinned_prefix_len += 1
        if resolved_subagents_enabled and subagent_depth == 0:
            effective_subagent_context = _subagent_context_message(
                subagent_registry=resolved_subagent_registry,
                unavailable_subagents=unavailable_builtin_subagents(
                    registry=resolved_subagent_registry,
                    cfg=session_cfg,
                    available_tool_names=set(tools),
                ),
                max_background_children=(
                    session_cfg.subagent_orchestration.max_background_children
                ),
            )
            replaced_subagent_context = False
            for message_index, message in enumerate(messages):
                if str(message.get("role") or "") == "user" and "<subagent_context>" in str(
                    message.get("content") or ""
                ):
                    if effective_subagent_context is not None:
                        messages[message_index] = {
                            **message,
                            "content": effective_subagent_context,
                        }
                    replaced_subagent_context = True
                    break
            if effective_subagent_context is not None and not replaced_subagent_context:
                insert_at = next(
                    (
                        index
                        for index, message in enumerate(messages)
                        if "<environment_context>" in str(message.get("content") or "")
                    ),
                    len(messages),
                )
                messages.insert(
                    insert_at,
                    {"role": "user", "content": effective_subagent_context},
                )
                pinned_prefix_len += 1
        hooks_config = (
            ResolvedHookConfig(
                groups_by_event={},
                loaded_paths=(),
                untrusted_project_paths=(),
            )
            if not hooks_enabled
            else load_resolved_hooks_config(workspace_context.workspace_root)
        )
        hooks_config, hook_dropped_counts = _filter_hooks_config_for_plugins(
            config=hooks_config,
            activation_decision=activation_decision,
            index=plugin_activation_index,
        )
        plugin_activation_dropped_counts.update(hook_dropped_counts)
        dropped_counts_payload = _merge_dropped_counts(plugin_activation_dropped_counts)
        if dropped_counts_payload:
            store.append(
                "plugin_activation_filter",
                {
                    "enabled_plugin_ids": sorted(activation_decision.enabled_plugin_ids),
                    "dropped_component_counts": dropped_counts_payload,
                },
            )
        hook_dispatcher: HookDispatcher | None = None
        if hooks_config.untrusted_project_paths:
            untrusted_paths = [os.fspath(path) for path in hooks_config.untrusted_project_paths]
            store.append("hook_config_untrusted", {"paths": untrusted_paths})
            for untrusted_path in hooks_config.untrusted_project_paths:
                command = hooks_trust_command(
                    workspace_root=workspace_context.workspace_root, config_path=untrusted_path
                )
                _emit_hook_warning(
                    f"Ignoring untrusted project hooks config: {os.fspath(untrusted_path)}. "
                    f"Check the commands in it, then run `{command}` to allow it."
                )
        if hooks_config.has_any_hooks:
            hook_audit_artifact = (
                store.runtime_artifact_path(*HOOK_AUDIT_ARTIFACT_PARTS) if store.enabled else None
            )
            hook_dispatcher = HookDispatcher(
                config=hooks_config,
                workspace_root=workspace_context.workspace_root,
                repo_root=root,
                session_id=session_id,
                mode=mode,
                runtime_kind=resolved_runtime_kind.value,
                warning_callback=_emit_hook_warning,
                log_callback=store.append,
                audit_callback=(
                    (
                        lambda payload: store.append_artifact_jsonl(
                            *HOOK_AUDIT_ARTIFACT_PARTS, payload=payload
                        )
                    )
                    if store.enabled
                    else None
                ),
            )
            store.append(
                "hook_config_loaded",
                {
                    "loaded_paths": [os.fspath(path) for path in hooks_config.loaded_paths],
                    "events": {
                        event_name: len(groups)
                        for event_name, groups in hooks_config.groups_by_event.items()
                    },
                    "hook_audit_artifact": os.fspath(hook_audit_artifact)
                    if hook_audit_artifact is not None
                    else None,
                },
            )
            try:
                session_start_hook_result = hook_dispatcher.fire_session_start(
                    cwd=initial_active_workdir,
                    active_workdir_relpath=initial_active_workdir_relpath,
                    session_source=normalized_session_source,
                    payload={
                        "session_source": normalized_session_source,
                        "session_source_metadata": copy.deepcopy(
                            normalized_session_source_metadata
                        ),
                        "mode": mode,
                        "runtime_kind": resolved_runtime_kind.value,
                        "workspace_root": os.fspath(workspace_context.workspace_root),
                        "focus_dir": os.fspath(workspace_context.focus_path),
                        "focus_relpath": workspace_context.focus_relpath,
                        "active_workdir": os.fspath(initial_active_workdir),
                        "active_workdir_relpath": initial_active_workdir_relpath,
                        "workspace_kind": workspace_context.workspace_kind,
                        "current_branch": workspace_context.current_branch,
                        "max_steps": max_steps,
                        "non_interactive": non_interactive,
                        "one_shot_execution": effective_one_shot_execution,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                _emit_hook_warning(f"Lifecycle hook dispatch failed: {exc}")
                session_start_hook_result = HookDispatchResult()
            for notice in session_start_hook_result.system_notices:
                _emit_hook_warning(notice)
            if session_start_hook_result.blocked:
                blocked_reason = session_start_hook_result.reason or "session start blocked by hook"
                raise ConfigError(f"Session blocked by hook: {blocked_reason}")
            for hook_message in session_start_hook_result.additional_system_messages:
                messages.append({"role": "system", "content": hook_message})
                pinned_prefix_len += 1
                store.append(
                    "hook_message_added",
                    {
                        "event_name": "SessionStart",
                        "role": "system",
                        "chars": len(hook_message),
                        "pinned": True,
                    },
                )
            for hook_message in session_start_hook_result.additional_user_messages:
                messages.append({"role": "user", "content": hook_message})
                pinned_prefix_len += 1
                store.append(
                    "hook_message_added",
                    {
                        "event_name": "SessionStart",
                        "role": "user",
                        "chars": len(hook_message),
                        "pinned": True,
                    },
                )

        startup_messages = copy.deepcopy(messages)

        conversation_compactor: ConversationCompactor | None = None
        if conversation_summarization_enabled and compactor_model_name:
            compactor_client = compactor_client_override or _make_session_llm_client(
                cfg=session_cfg,
                api_key=api_key,
                model=compactor_model_name,
                timeout_s=llm_timeout_s,
                temperature=compactor_temperature,
                prompt_cache_key=prompt_cache_stream_key,
                prompt_cache_retention=resolve_prompt_cache_retention(session_cfg),
                prompt_cache_namespace=_prompt_cache_namespace(ROLE_COMPACTOR),
                enable_thinking=llm_enable_thinking,
                reasoning_effort=llm_reasoning_effort,
                session_id=provider_session_id,
            )

            def count_compaction_input(
                messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None
            ) -> InputTokenCount | None:
                # A profile switch or a plan refresh can replace the original client.
                active = session.client
                return count_input_tokens_if_supported(
                    client=active,
                    messages=messages,
                    tools=effective_tools_for_client(active, tools),
                    request_context=lambda: compaction_provider_call(active),
                )

            conversation_compactor = ConversationCompactor(
                root=root,
                artifact_layout=store.session_artifact_layout,
                store=store,
                settings=compaction_settings,
                compactor_client=compactor_client,
                main_client=client,
                model_registry=registry,
                usage_summary=usage_summary,
                usage_role=usage_role,
                pinned_prefix_len=pinned_prefix_len,
                profile=("execution" if compaction_profile == "execution" else "chat"),
                input_token_counter=count_compaction_input,
                calibration_filters=usage_context_from_client_response(
                    client=client,
                    response=None,
                    operation="main_llm",
                ),
            )

        if _surface_needs_startup_git_status(surface):
            git_branch = _patchable("_git_branch", _git_branch)
            git_is_dirty = _patchable("_git_is_dirty", _git_is_dirty)
            startup_branch = git_branch(root)
            startup_dirty = git_is_dirty(root)
        else:
            startup_branch = "-"
            startup_dirty = False

        surface.on_status_update(
            StatusEvent(
                mode=mode,
                model=session_cfg.model,
                workspace=os.fspath(root),
                session_id=session_id,
                branch=startup_branch,
                dirty=startup_dirty,
                stream=session_cfg.stream,
                task="-",
            )
        )

        session = AgentSession(
            cfg=session_cfg,
            root=root,
            mode=mode,
            persona=(
                normalize_persona(getattr(session_cfg, "default_persona", "code"), persona_registry)
                if persona_modes_enabled(session_cfg)
                else "code"
            ),
            persona_switch_state=persona_switch_state,
            persona_registry=persona_registry,
            persona_registry_warnings=persona_registry_warnings,
            yes=yes,
            stream=session_cfg.stream,
            routing_mode=routing_mode,
            max_steps=max_steps,
            api_key=api_key,
            api_key_source=api_key_source,
            no_log=no_log,
            non_interactive=non_interactive,
            one_shot_execution=effective_one_shot_execution,
            enable_chat_turn_step_budget=enable_chat_turn_step_budget,
            chat_turn_fixed_override=chat_turn_fixed_override,
            verification_enabled=verification_enabled,
            local_commands=local_commands,
            effective_verification_commands=list(effective_verification_commands),
            authoritative_verification_commands=(
                list(authoritative_verify_commands)
                if authoritative_verify_commands is not None
                else None
            ),
            verification_selection_source=str(
                verification_selection_metadata.get("verification_selection_source") or ""
            ),
            verification_selection_reason=str(
                verification_selection_metadata.get("verification_selection_reason") or ""
            ),
            verification_contract_type=str(
                verification_selection_metadata.get("verification_contract_type") or ""
            ),
            verification_authoritative=bool(
                verification_selection_metadata.get("verification_authoritative", False)
            ),
            verification_best_effort=bool(
                verification_selection_metadata.get("verification_best_effort", False)
            ),
            deny_write_prefixes=(
                list(deny_write_prefixes) if deny_write_prefixes is not None else None
            ),
            allow_write_globs=(list(allow_write_globs) if allow_write_globs is not None else None),
            persona_allow_write_globs=(
                list(persona_allow_write_globs) if persona_allow_write_globs is not None else None
            ),
            session_log_dir_override=session_log_dir_override,
            skills_enabled=resolved_skills_enabled,
            skills_auto_invoke=skills_auto_invoke,
            skill_registry=dict(offered_skills.skills),
            skills_ordered=tuple(offered_skills.ordered),
            skill_discovery_issues=tuple(discovered_skills.issues),
            skill_catalog_entries=tuple(prompt_context.skill_catalog_entries),
            plugin_skills=prompt_context.plugin_skills,
            repo_conventions=tuple(repo_conventions),
            console=console,
            surface=surface,
            store=store,
            client=client,
            persona_client_cache={(session_cfg.model, coding_temperature): client},
            persona_client_key=(session_cfg.model, coding_temperature),
            model_registry=registry,
            usage_summary=usage_summary,
            usage_role=usage_role,
            tool_output_offloader=tool_output_offloader,
            conversation_compactor=conversation_compactor,
            tool_output_offload_enabled=tool_output_offload_enabled,
            conversation_summarization_enabled=conversation_summarization_enabled,
            compaction_profile=compaction_profile,
            tools=tools,
            tool_list=tool_list,
            messages=messages,
            tool_availability_snapshot=tool_availability_holder["snapshot"],
            eager_tool_schema_budget_tokens=(
                eager_tool_schema_budget_tokens if tools_override is None else None
            ),
            eager_builtin_tool_names=eager_builtin_tool_names,
            compact_owl_catalog=compact_owl_catalog,
            has_exclusive_tool_surface=tools_override is not None,
            tool_dispatch_guard=tool_dispatch_guard,
            startup_messages=startup_messages,
            provider_session_id=provider_session_id,
            prompt_guidance_profile=prompt_context.prompt_guidance_profile,
            runtime_kind=resolved_runtime_kind,
            prompt_cache_stream_key=prompt_cache_stream_key,
            mcp_manager=mcp_manager,
            terminal_manager=terminal_manager,
            durable_service_manager=durable_service_manager,
            edit_discipline=edit_discipline_state,
            subagents_enabled=resolved_subagents_enabled,
            enforce_explicit_subagent_requests=bool(enforce_explicit_subagent_requests),
            subagent_depth=subagent_depth,
            subagent_registry=resolved_subagent_registry,
            subagent_coordinator=subagent_coordinator_holder.get("coordinator"),
            child_scheduler=child_scheduler_holder.get("scheduler"),
            steer_inbox=parent_steer_inbox,
            read_ledger=read_ledger_holder.get("ledger"),
            artifact_output_access=artifact_output_access_holder.get("access"),
            post_command_snapshots=post_command_snapshot_holder,
            office_originals=office_originals,
            shell_runner=runner,
            shell_environment=prompt_context.shell_environment,
            command_sandbox_settings=(
                resolved_sandbox_settings if shell_runner_override is None else None
            ),
            step_budget_runtime=step_budget_runtime,
            planner_workspace_context=prompt_context.planner_workspace_context,
            workspace_grounding=prompt_context.workspace_grounding,
            focus_dir=workspace_context.focus_path,
            focus_relpath=workspace_context.focus_relpath,
            workspace_kind=workspace_context.workspace_kind,
            binding_requested_path=binding_requested_path,
            binding_source=binding_source,
            binding_risk_level=binding_risk_level,
            binding_created_path=binding_created_path,
            active_workdir_relpath=initial_active_workdir_relpath,
            session_source=normalized_session_source,
            session_source_metadata=copy.deepcopy(normalized_session_source_metadata),
            pinned_prefix_len=pinned_prefix_len,
            custom_tool_session_state=custom_tool_session_state,
            hook_dispatcher=hook_dispatcher,
            execution_deadline=execution_deadline,
            crash_diagnostics=crash_diagnostics,
            crash_diagnostic_log_path=resolved_crash_diagnostic_log_path,
            process_group_registry=process_group_registry,
            approval_reviewer=session_approval_reviewer,
            host_tool_inputs={
                "host_action_handler": host_action_handler,
                "host_action_capabilities": host_action_capabilities,
                "host_mcp": host_mcp,
                "github_repository_policy": github_repository_policy,
                "github_repository_policy_required": github_repository_policy_required,
                "google_mcp": google_mcp,
                "connector_mcp": connector_mcp,
                "plugin_skills": prompt_context.plugin_skills,
                "skill_offered": _skill_offered,
                "current_skills": prompt_context.current_skills,
                "completion_gate_tools_enabled": completion_gate_tools_enabled,
            },
        )
        built_session.append(session)
        # Which host-mounted servers went with every request and which wait behind tool_search.
        session.mcp_up_front = mcp_up_front
        plan_bind(session, plan_wiring)
        # A rebuild of the session's tools (a mode or model switch) installs discovery again.
        session.tool_discovery_installed = tool_discovery_installed
        # A subagent's reviewer is already bound to the parent conversation; bind() keeps it.
        session_approval_reviewer.bind(session)
        if conversation_compactor is not None:
            from ..local_memory import read_source_context

            # Resolve scope at each read, including manual compaction after a
            # resume or settings change. Externally managed workers stay gated.
            conversation_compactor.memory_source_reader = lambda **args: read_source_context(
                session, **args
            )
        if subagent_depth == 0 and store.enabled:
            # Persist the process's provider/web-search telemetry to the run's artifact
            # dir so retry/throttle/latency history survives exit. Only the top-level
            # session registers the sink; nested subagent/candidate calls in the same
            # process flow into it. Released on close().
            set_provider_telemetry_sink(
                store.runtime_artifact_path("diagnostics", "provider_telemetry.jsonl")
            )
        attach_chat_messaging(
            session,
            owner_handle=chat_messaging_owner_handle,
            defer_start=chat_messaging_defer_start,
        )
        active_workdir_state["session"] = session
        return session
    except Exception:
        try:
            terminal_manager.shutdown_all()
        except Exception as exc:  # noqa: BLE001
            # Startup failure cleanup is best-effort; still close MCP/store below.
            store.append(
                "warning",
                {
                    "warning": "terminal_shutdown_failed",
                    "message": f"Terminal manager shutdown failed: {exc}",
                },
            )
        try:
            if mcp_manager is not None:
                mcp_manager.close()
        finally:
            store.close()
        raise
