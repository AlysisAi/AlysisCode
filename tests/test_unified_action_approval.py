"""Provider-free checks of the production engine's common action authority."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from test_approval_review import _reviewer, _Surface, _tools

from alysis_code.agent.action_approval import decide_action_approval
from alysis_code.agent.errors import (
    AgentRuntimeError,
    ApprovalDeclinedError,
    ApprovalReviewDeniedError,
)
from alysis_code.mcp.manager import McpHostToolBinding
from alysis_code.surface import ApprovalDecision, ApprovalRequest, StandingApproval


@pytest.mark.parametrize("mode,asks", [("review", 1), ("auto", 1), ("fullaccess", 0)])
@pytest.mark.parametrize(
    "kind",
    ["shell_run", "fs_write", "mcp", "browser_click", "github.select_target"],
)
def test_modes_share_one_authority(tmp_path: Path, mode: str, asks: int, kind: str):
    surface = _Surface(allow=True)
    result = decide_action_approval(
        ApprovalRequest(kind, "fixture request", "exact fixture action"),
        mode=mode,
        root=tmp_path,
        surface=surface,
        can_ask_person=True,
    )
    assert result.allow
    assert len(surface.requests) == asks


def test_full_access_skips_mandatory_prompt_but_not_an_explicit_deny(tmp_path: Path):
    surface = _Surface(allow=False)
    request = ApprovalRequest(
        "shell_run", "fixture", "fixture", metadata={"mandatory_explicit_approval": True}
    )
    assert decide_action_approval(
        request, mode="fullaccess", root=tmp_path, surface=surface, can_ask_person=False
    ).allow
    surface.standing_approval = lambda _: StandingApproval("deny", "saved deny rule")
    assert not decide_action_approval(
        request, mode="fullaccess", root=tmp_path, surface=surface, can_ask_person=True
    ).allow
    assert surface.requests == []


@pytest.mark.parametrize("mode", ["auto", "fullaccess"])
@pytest.mark.parametrize(
    "host_action,preview,context",
    [
        ("mcp.google.call", "send a Google Chat message", None),
        # A verified plugin's write (alysis.notion) through the custom plugin channel.
        (
            "mcp.connector.call",
            "create a Notion page",
            {"connector": "Verified", "service": "Notion", "tool": "notion-create-pages"},
        ),
    ],
)
def test_remote_connector_writes_always_reach_a_person(
    tmp_path: Path, mode: str, host_action: str, preview: str, context: dict | None
):
    surface = _Surface(allow=False)
    request = ApprovalRequest(
        "mcp",
        "fixture",
        preview,
        metadata={
            "access": "write",
            "host_action": host_action,
            "mandatory_explicit_approval": True,
            "always_ask_person": True,
            **({"connector_context": context} if context else {}),
        },
    )
    decision = decide_action_approval(
        request,
        mode=mode,
        root=tmp_path,
        surface=surface,
        can_ask_person=True,
        reviewer=SimpleNamespace(
            bound=True,
            review=lambda *_a, **_k: pytest.fail("AI reviewer must not decide"),
            record_person_decision=lambda **_k: None,
        ),
    )
    assert not decision.allow
    assert surface.requests == [request]
    surface.standing_approval = lambda _: StandingApproval("allow", "saved allow rule")
    surface.requests.clear()
    assert not decide_action_approval(
        request, mode=mode, root=tmp_path, surface=surface, can_ask_person=True
    ).allow
    assert surface.requests == [request]


def test_expiry_is_not_a_human_denial_but_stops_the_turn_and_never_dispatches(tmp_path: Path):
    # QA-005: nobody answered, so the turn stops; it is reported as unanswered, not as a "no".
    surface = _Surface()
    surface.request_approval = lambda _: ApprovalDecision(False, status="expired")
    with pytest.raises(ApprovalDeclinedError) as caught:
        decide_action_approval(
            ApprovalRequest("mcp", "fixture", "fixture"),
            mode="review",
            root=tmp_path,
            surface=surface,
            can_ask_person=True,
        )
    assert caught.value.status == "expired"
    assert caught.value.approval_kind == "mcp"
    assert caught.value.result_payload == {
        "error_code": "approval_expired",
        "dispatch_state": "not_dispatched",
        "recoverable": False,
    }


@pytest.mark.parametrize(
    "mode,allow,calls,asks",
    [
        ("fullaccess", False, 1, 0),
        ("review", True, 1, 1),
        ("review", False, 0, 1),
        ("auto", True, 1, 1),
        ("readonly", True, 0, 0),
    ],
)
def test_generic_mcp_uses_engine_admission(
    tmp_path: Path, mode: str, allow: bool, calls: int, asks: int
):
    dispatched = []
    binding = McpHostToolBinding(
        "update",
        "mcp__fixture__update",
        "Fixture update",
        {"type": "object"},
        lambda args: dispatched.append(args) or {"ok": True},
    )
    manager = SimpleNamespace(tool_bindings=[binding])
    surface = _Surface(allow=allow)
    tools = _tools(tmp_path, surface, mode=mode, reviewer=None, mcp_manager=manager)
    if mode == "readonly":
        assert binding.tool_alias not in tools
    elif allow or mode == "fullaccess":
        assert tools[binding.tool_alias].run({"value": "synthetic"}) == {"ok": True}
    else:
        with pytest.raises(AgentRuntimeError):
            tools[binding.tool_alias].run({"value": "synthetic"})
    assert len(dispatched) == calls
    assert len(surface.requests) == asks


@pytest.mark.parametrize(
    "verdict,calls,asks", [("allow", 1, 0), ("deny", 0, 0), ("ask_person", 1, 1)]
)
def test_mcp_uses_bound_reviewer_and_redacts_only_the_approval_preview(
    tmp_path: Path, verdict: str, calls: int, asks: int
):
    dispatched = []
    binding = McpHostToolBinding(
        "update",
        "mcp__fixture__update",
        "Fixture update",
        {"type": "object"},
        lambda args: dispatched.append(args) or {"ok": True},
    )
    reviewer, client, store = _reviewer(tmp_path, [{"decision": verdict, "reason": "Fixture"}])
    surface = _Surface(allow=True)
    tools = _tools(
        tmp_path,
        surface,
        mode="auto",
        reviewer=reviewer,
        store=store,
        mcp_manager=SimpleNamespace(tool_bindings=[binding]),
    )
    arguments = {"value": "synthetic", "password": "fixture-sensitive-value"}
    if verdict == "deny":
        with pytest.raises(ApprovalReviewDeniedError) as caught:
            tools[binding.tool_alias].run(arguments)
        assert caught.value.result_payload["dispatch_state"] == "not_dispatched"
    else:
        tools[binding.tool_alias].run(arguments)
    assert len(dispatched) == calls
    assert len(surface.requests) == asks
    assert len(client.calls) == 1
    assert "fixture-sensitive-value" not in str(client.calls)
    assert all("fixture-sensitive-value" not in request.preview for request in surface.requests)
    if dispatched:
        assert dispatched == [arguments], (
            "The redacted preview must not alter exact tool arguments."
        )
