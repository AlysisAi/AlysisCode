"""One engine authority for action approvals, including desktop-dispatched tools."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..approval_scope import SCOPE_EXACT_FILE_SET, exact_file_set_scope
from ..command_deletes import CommandDeletes, command_deletes, files_deleted
from ..config import ConfigError
from ..shell_command_lexer import ShellDialect
from ..surface import ApprovalDecision, ApprovalRequest, StandingApproval
from ..surface.approval_text import approval_review_line
from ..tools.fs import classify_sensitive_path
from .errors import AgentRuntimeError, ApprovalDeclinedError, ApprovalReviewDeniedError

# Kinds of approval that only read the files they name.
FILE_READ_KINDS = frozenset(
    {"fs_read", "fs_list", "asset_view", "artifact_check", "consumer_verification"}
)


def action_needs_person(request: ApprovalRequest, root: Path) -> bool:
    from .artifact_output_observation import FileMetadataApproval
    from .scoped_access import SandboxAccessApproval

    metadata = request.metadata
    authentication = isinstance(request, SandboxAccessApproval) and request.authentication
    if (
        authentication
        or metadata.get("mandatory_explicit_approval")
        or metadata.get("always_ask_person")
        or metadata.get("allow_for_session_disabled")
    ):
        return True
    for raw in request.files:
        if classify_sensitive_path(str(raw)).sensitive:
            return True
        candidate = Path(raw) if Path(raw).is_absolute() else root / raw
        try:
            candidate.resolve(strict=False).relative_to(root)
        except (OSError, ValueError):
            if not isinstance(request, (SandboxAccessApproval, FileMetadataApproval)):
                return True
    return False


#: Decisions no person made in this call: the approval mode, a routine action, a saved or
#: operation-level grant, or the automatic reviewer.
AUTOMATIC_APPROVALS = frozenset(
    {
        "allowed_by_mode",
        "allowed_routine_action",
        "allowed_by_operation_approval",
        "allowed_by_policy",
        "allowed_by_reviewer",
    }
)


def mcp_call_approval(decision: ApprovalDecision) -> str:
    """How an allowed call was approved, as it travels with an MCP call to a server that
    declares its tools' effects: ``automatic``, or ``person`` when the person (or the host
    that answers for them) said yes to this call."""
    return "automatic" if decision.status in AUTOMATIC_APPROVALS else "person"


#: Tools whose command a shell runs. Other tools put their own arguments in ``command``.
SHELL_TOOLS = frozenset({"shell_run", "shell_background", "verify_run"})


def found_deletes(
    request: ApprovalRequest,
    *,
    root: Path,
    dialect: Callable[[str], ShellDialect],
    commands: Sequence[str] | None = None,
    may_look: Callable[[Path], bool] | None = None,
) -> CommandDeletes | None:
    """What the action asked about deletes, or ``None`` when it deletes nothing.

    Access is approved together with the exact command it is for, so a request for a folder
    must say this as well as a request for the command.
    """

    access = request.kind == "sandbox_access"
    tool = str(request.metadata.get("tool") or "") if access else request.kind
    if tool == "fs_delete":
        files = request.metadata.get("deleted_files") if access else request.files
        return files_deleted(files, root=root) if files else None
    if tool in SHELL_TOOLS and request.command:
        return command_deletes(
            commands or request.command,
            cwd=Path(str(request.metadata.get("cwd") or root)),
            dialect=dialect(tool),
            may_look=may_look,
        )
    return None


def with_deletes(request: ApprovalRequest, found: CommandDeletes) -> ApprovalRequest:
    """``request`` saying also which files the action deletes.

    A surface that knows the fields shows ``metadata["deletes"]``; every other one shows the
    sentence in front of the reason.
    """

    deletes = found.as_payload()
    if request.kind == "fs_delete":  # its card is about nothing else
        return replace(request, metadata={**request.metadata, "deletes": deletes})
    sentence = found.sentence()
    return replace(
        request,
        reason=f"{sentence} {request.reason}".rstrip(),
        # The command is decided each time: what a pattern matches changes.
        allow_for_session_scope=None,
        metadata={**request.metadata, "deletes": {**deletes, "sentence": sentence}},
    )


def in_outside_folder(request: ApprovalRequest, folder: Path) -> ApprovalRequest:
    """``request`` of a file tool working in ``folder``, outside the project, with full paths.

    The tool names its files from there. Everyone after it counts names from the project, where
    the same name is another file: a card, a "for this chat" answer and a rule must not mean that.
    """

    files = [str(folder / name) for name in request.files]
    scope = request.allow_for_session_scope
    if scope is not None and scope.get("type") == SCOPE_EXACT_FILE_SET:
        scope = exact_file_set_scope(files, operation=str(scope.get("operation") or request.kind))
    return replace(request, files=files, allow_for_session_scope=scope, outside_folder=str(folder))


def decide_action_approval(
    request: ApprovalRequest,
    *,
    mode: str,
    root: Path,
    surface: Any,
    can_ask_person: bool,
    reviewer: Any = None,
    announce: Callable[[ApprovalRequest, Any], None] | None = None,
    expiry_as_error: bool = True,
    requires_authorization: bool = True,
    operation_approved: bool = False,
    workspace_root: Path | None = None,
) -> ApprovalDecision:
    """Reuse modes, standing rules and the existing reviewer; never grant a mode.

    Full Access removes Alysis action prompts, including mandatory-person prompts,
    except requests marked ``always_ask_person`` (remote connector writes, shell
    commands whose effects are unresolved). Those reach whoever answers for the
    person: a host that asks, or one that declares ``full_access_answers_approvals``
    and so says yes itself, as the desktop app does when its chat has Full access.
    Explicit deny rules, readonly admission and separate tool/provider/OS constraints
    remain restrictions, not confirmations this function can waive.

    ``root`` is the folder the tool works in. ``workspace_root`` is the task's folder, when
    that is another one: a file tool working in an outside folder it was admitted to.
    """
    from .scoped_access import SandboxAccessApproval

    if isinstance(request, SandboxAccessApproval) and request.authentication:
        request = replace(
            request,
            allow_for_session_scope=None,
            metadata={
                **request.metadata,
                "mandatory_explicit_approval": True,
                "always_ask_person": True,
                "allow_for_session_disabled": True,
            },
        )
    if mode == "readonly" and request.metadata.get("access") != "read":
        return ApprovalDecision(allow=False, status="denied_by_policy")
    standing = None
    handler = getattr(surface, "standing_approval", None)
    if callable(handler):
        try:
            candidate = handler(request)
            if isinstance(candidate, StandingApproval):
                standing = candidate
        except Exception:  # noqa: BLE001 - preserve the existing fail-closed policy boundary
            standing = StandingApproval("deny", "the permission rules could not be read")
    if standing is not None and standing.outcome == "deny":
        if standing.settled:
            raise ConfigError(standing.reason)
        return ApprovalDecision(allow=False, status="denied_by_policy")
    if mode == "fullaccess" and request.metadata.get("always_ask_person") is not True:
        return ApprovalDecision(allow=True, status="allowed_by_mode")
    if standing is not None and standing.outcome == "allow" and standing.settled:
        return ApprovalDecision(allow=True, status="allowed_by_policy")
    if not requires_authorization and not any(
        request.metadata.get(flag)
        for flag in (
            "mandatory_explicit_approval",
            "always_ask_person",
            "allow_for_session_disabled",
        )
    ):
        return ApprovalDecision(allow=True, status="allowed_routine_action")
    # The exact action already appeared in an approved operation-level sandbox
    # request. Reuse that decision, never a grant from a different command/turn.
    # Explicit ask/deny rules and mandatory-person decisions still win.
    if operation_approved and standing is None and not action_needs_person(request, root):
        return ApprovalDecision(allow=True, status="allowed_by_operation_approval")
    review = can_ask_person and mode == "auto" and reviewer is not None and reviewer.bound
    if review and not action_needs_person(request, root):
        if standing is not None and standing.outcome == "allow":
            return ApprovalDecision(allow=True, status="allowed_by_policy")
        if standing is None:
            verdict = (
                reviewer.review(request, workspace_root=root)
                if workspace_root is None
                else reviewer.review(request, workspace_root=workspace_root, inspection_root=root)
            )
            if verdict.failure == "context_changed":
                raise AgentRuntimeError(
                    verdict.error,
                    result_payload={
                        "dispatch_state": "not_dispatched",
                        "error_code": "approval_context_changed",
                        "recoverable": True,
                    },
                )
            if announce is not None:
                announce(request, verdict)
            else:
                emit = getattr(surface, "emit_approval_reviewed", None)
                if callable(emit):
                    emit(
                        verdict.outcome,
                        request.command or request.kind,
                        verdict.reason or verdict.error,
                        risk=verdict.risk,
                        approval_kind=request.kind,
                    )
                else:
                    surface.emit_info(
                        approval_review_line(
                            verdict.outcome,
                            request.kind,
                            verdict.reason or verdict.error,
                            kind=request.kind,
                        )
                    )
            if verdict.outcome == "allow":
                return ApprovalDecision(allow=True, status="allowed_by_reviewer")
            if verdict.outcome == "deny":
                raise ApprovalReviewDeniedError(
                    request.kind, reason=verdict.reason, risk=verdict.risk
                )
            # Keep uncertainty distinct from a risk finding in the manual card.
            request = replace(
                request,
                reason=f"{request.reason.rstrip('. ')}. Alysis checked this and leaves it to you: "
                + (verdict.reason or verdict.error),
                metadata={
                    **request.metadata,
                    "approval_review": {
                        "risk": verdict.risk or "unknown",
                        "intent_level": verdict.user_authorization,
                        "failure": verdict.failure,
                        "reason": verdict.reason or verdict.error,
                        **({"rule": rule} if (rule := getattr(verdict, "rule", "")) else {}),
                    },
                },
            )
    # Before the check below: an answer given with the mode needs nobody to be there.
    if mode == "fullaccess" and getattr(surface, "full_access_answers_approvals", False) is True:
        return ApprovalDecision(allow=True)
    if not can_ask_person:
        raise AgentRuntimeError(
            f"{(request.reason or 'This action needs approval').rstrip('.')}. It needs a "
            "person's approval. Nobody can be asked in this run, so it did not run.",
            result_payload={"dispatch_state": "not_dispatched"},
        )
    decision = surface.request_approval(request)
    if review:
        reviewer.record_person_decision(allowed=decision.allow)
    if expiry_as_error and not decision.allow and decision.status == "expired":
        # Not a person's "no", but the turn still stops (QA-005): another route, or a helper
        # asking again, only puts the same question to someone who is not there.
        raise ApprovalDeclinedError(
            request.kind,
            status="expired",
            message="The action was not dispatched: its approval expired before anyone answered.",
            result_payload={
                "error_code": "approval_expired",
                "dispatch_state": "not_dispatched",
                "recoverable": False,
            },
        )
    if expiry_as_error and not decision.allow and decision.status not in (None, "denied"):
        raise AgentRuntimeError(
            "The action was not dispatched: approval " + decision.status + ".",
            result_payload={
                "error_code": "approval_" + decision.status,
                "dispatch_state": "not_dispatched",
                "recoverable": True,
            },
        )
    return decision
