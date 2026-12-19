from __future__ import annotations

from typing import Any

from ..tools.errors import ToolError


class AgentRuntimeError(ToolError):
    pass


class ApprovalDeclinedError(AgentRuntimeError):
    """A person declined an approval, or nobody answered it in time (``status="expired"``).

    Either way the turn stops: trying another route, or asking again from a helper, only puts
    the same question to a person who said no or is not there.
    """

    def __init__(
        self,
        approval_kind: str,
        *,
        message: str | None = None,
        status: str = "declined",
        result_payload: dict[str, Any] | None = None,
    ) -> None:
        self.approval_kind = str(approval_kind or "approval").strip() or "approval"
        self.status = "expired" if status == "expired" else "declined"
        default_message = (
            f"Nobody answered the {self.approval_kind} approval in time"
            if self.status == "expired"
            else f"User declined: {self.approval_kind}"
        )
        super().__init__(
            message or default_message,
            result_payload=result_payload,
            denial_code="approval_expired" if self.status == "expired" else "approval_denied",
        )


class ApprovalReviewDeniedError(AgentRuntimeError):
    """The approval reviewer ("Approve for me") declined an action.

    Unlike :class:`ApprovalDeclinedError` (a person said no, so the turn stops), this is an
    ordinary tool error: the agent reads the reviewer's reason and can take another route.
    """

    def __init__(self, approval_kind: str, *, reason: str, risk: str = "") -> None:
        self.approval_kind = str(approval_kind or "approval").strip() or "approval"
        self.reason = str(reason or "").strip()
        message = (
            f"Blocked by the approval reviewer: {self.reason or 'no reason given'} "
            "Do not try to reach the same result another way; choose a safer approach, or "
            "explain what you need and let the user decide."
        )
        super().__init__(
            message,
            denial_code="approval_review_denied",
            result_payload={
                "error": message,
                "error_code": "approval_review_denied",
                "dispatch_state": "not_dispatched",
                "approval_kind": self.approval_kind,
                "reviewer_reason": self.reason,
                "risk": str(risk or ""),
                "recoverable": True,
            },
        )


class SessionWorkdirError(AgentRuntimeError):
    pass
