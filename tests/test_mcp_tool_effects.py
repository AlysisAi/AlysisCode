"""MCP tools that declare their approval effect (``_meta.alysis.effect``).

A host that bridges apps as MCP servers labels each tool by what a call does: ``read`` runs,
``own_change`` follows the approval mode, and ``asks`` needs a fresh decision on every call. A
declaration can only make a call stricter. Each call to such a tool says how it was approved
(``_meta.alysis.approval``), so the server can check it before it acts.
"""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from alysis_code.agent.action_approval import decide_action_approval, mcp_call_approval
from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.agent_loop import build_tools
from alysis_code.config import AppConfig
from alysis_code.mcp.manager import McpToolBinding, mcp_tool_declared_effect
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_store import SessionStore
from alysis_code.surface import ApprovalDecision, ApprovalRequest, NoopSurface


class _Client:
    """Records each call and the _meta it carried; a call without _meta passes none."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def call_tool(self, *, tool_name: str, arguments: dict[str, Any], **extra: Any) -> Any:
        self.calls.append({"tool": tool_name, "arguments": arguments, **extra})
        return SimpleNamespace(
            is_error=False,
            content=[{"type": "text", "text": "done"}],
            content_summary="done",
            structured_content=None,
            extracted_text="done",
        )


class _OldClient:
    """A client from before call _meta existed: it takes no extra keyword."""

    def __init__(self) -> None:
        self.called = False

    def call_tool(self, *, tool_name: str, arguments: dict[str, Any]) -> Any:
        self.called = True
        return SimpleNamespace(
            is_error=False,
            content=[],
            content_summary="",
            structured_content=None,
            extracted_text="",
        )


class _Manager:
    def __init__(self, *bindings: McpToolBinding) -> None:
        self.tool_bindings = tuple(bindings)


class _Surface(NoopSurface):
    def __init__(self, *, allow: bool = True) -> None:
        super().__init__()
        self.allow = allow
        self.requests: list[ApprovalRequest] = []

    def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        return ApprovalDecision(allow=self.allow)


def _binding(
    client: Any, *, effect: str | None, read_only: bool = False, server: str = "notion"
) -> McpToolBinding:
    return McpToolBinding(
        server_id=server,
        tool_name="create_page",
        tool_alias=f"mcp__{server}__create_page",
        description="Creates a page",
        parameters={"type": "object", "properties": {"title": {"type": "string"}}},
        client=client,
        read_only_hint=read_only,
        declared_effect=effect,  # type: ignore[arg-type]
    )


def _tools(root: Path, binding: McpToolBinding, *, mode: str, surface: Any) -> dict[str, Any]:
    git = root / ".git" / "refs" / "heads"
    git.mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "main").write_text("0" * 40 + "\n", encoding="utf-8")
    return build_tools(
        root=root,
        console=Console(file=io.StringIO()),
        surface=surface,
        store=SessionStore(
            enabled=True,
            sessions_dir=root / "sessions",
            session_id="mcp-effects",
            cwd=str(root),
            repo_root=str(root),
        ),
        mode=mode,
        yes=False,
        cfg=AppConfig(model="test-model", base_url="https://api.openai.com/v1"),
        api_key="key",
        non_interactive=False,
        deny_write_prefixes=None,
        allow_write_globs=None,
        verification_enabled=True,
        skills_enabled=False,
        subagents_enabled=False,
        subagent_depth=0,
        subagent_registry={},
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        mcp_manager=_Manager(binding),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("meta", "annotations", "expected"),
    [
        (None, None, None),
        ({"alysis": {"effect": "asks"}}, None, "asks"),
        ({"alysis": {"effect": "own_change"}}, None, "own_change"),
        ({"alysis": {"effect": "read"}}, {"readOnlyHint": True}, "read"),
        # A declared read counts only where the annotations agree that the tool only reads.
        ({"alysis": {"effect": "read"}}, None, None),
        ({"alysis": {"effect": "read"}}, {"readOnlyHint": True, "destructiveHint": True}, None),
        # A word the engine doesn't know, or the wrong type, is no declaration.
        ({"alysis": {"effect": "ASKS"}}, None, None),
        ({"alysis": {"effect": ["asks"]}}, None, None),
        ({"alysis": "asks"}, None, None),
        ({"other": {"effect": "asks"}}, None, None),
    ],
)
def test_a_tool_declares_its_effect_in_its_alysis_meta(
    meta: object, annotations: object, expected: str | None
) -> None:
    raw: dict[str, object] = {"name": "create_page", "inputSchema": {"type": "object"}}
    if meta is not None:
        raw["_meta"] = meta
    if annotations is not None:
        raw["annotations"] = annotations
    assert mcp_tool_declared_effect(raw) == expected


def test_a_tool_that_asks_needs_a_person_for_every_call(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface(allow=True)
    tools = _tools(tmp_path, _binding(client, effect="asks"), mode="review", surface=surface)

    tools["mcp__notion__create_page"].run({"title": "Σημειώσεις συνάντησης"})

    [request] = surface.requests
    assert request.metadata["always_ask_person"] is True
    assert request.metadata["mandatory_explicit_approval"] is True
    assert request.metadata["connector_effect"] == "asks"
    # No "allow for this chat": the next call asks again.
    assert request.allow_for_session_scope is None
    [call] = client.calls
    assert call["arguments"] == {"title": "Σημειώσεις συνάντησης"}
    assert call["meta"] == {"alysis": {"approval": "person"}}


def test_a_declared_ask_is_never_answered_by_the_reviewer_or_a_saved_rule(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface(allow=True)
    tools = _tools(tmp_path, _binding(client, effect="asks"), mode="review", surface=surface)
    tools["mcp__notion__create_page"].run({"title": "x"})
    [request] = surface.requests

    class _Reviewer:
        bound = True

        def review(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("an ask-every-call request never goes to the reviewer")

        def record_person_decision(self, *, allowed: bool) -> None:
            return None

    class _AllowingRules(_Surface):
        def standing_approval(self, _request: ApprovalRequest) -> Any:
            return None

    rules = _AllowingRules(allow=False)
    decision = decide_action_approval(
        request,
        mode="auto",
        root=tmp_path,
        surface=rules,
        can_ask_person=True,
        reviewer=_Reviewer(),
    )
    assert decision.allow is False
    assert rules.requests == [request]


def test_a_declined_ask_never_reaches_the_server(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface(allow=False)
    tools = _tools(tmp_path, _binding(client, effect="asks"), mode="review", surface=surface)

    with pytest.raises(AgentRuntimeError, match="not approved") as caught:
        tools["mcp__notion__create_page"].run({"title": "x"})

    assert client.calls == []
    assert caught.value.result_payload["dispatch_state"] == "not_dispatched"


def test_a_change_in_the_persons_own_account_follows_the_approval_mode(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface(allow=True)
    tools = _tools(tmp_path, _binding(client, effect="own_change"), mode="review", surface=surface)

    tools["mcp__notion__create_page"].run({"title": "x"})

    [request] = surface.requests
    assert request.metadata["connector_effect"] == "own_change"
    assert "always_ask_person" not in request.metadata
    assert client.calls[0]["meta"] == {"alysis": {"approval": "person"}}


def test_a_declared_read_runs_without_asking_and_says_so(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface(allow=False)
    tools = _tools(
        tmp_path, _binding(client, effect="read", read_only=True), mode="review", surface=surface
    )

    tools["mcp__notion__create_page"].run({})

    assert surface.requests == []
    assert client.calls[0]["meta"] == {"alysis": {"approval": "automatic"}}


def test_a_server_that_declares_no_effects_gets_calls_as_before(tmp_path: Path) -> None:
    client, surface = _OldClient(), _Surface(allow=True)
    tools = _tools(tmp_path, _binding(client, effect=None), mode="review", surface=surface)

    tools["mcp__notion__create_page"].run({})

    assert client.called is True
    assert "connector_effect" not in surface.requests[0].metadata


def test_full_access_never_answers_a_declared_ask_by_itself(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface(allow=True)
    tools = _tools(tmp_path, _binding(client, effect="asks"), mode="fullaccess", surface=surface)

    tools["mcp__notion__create_page"].run({})

    assert len(surface.requests) == 1


@pytest.mark.parametrize(
    ("status", "receipt"),
    [
        ("allowed_by_reviewer", "automatic"),
        ("allowed_by_policy", "automatic"),
        ("allowed_by_mode", "automatic"),
        ("allowed_routine_action", "automatic"),
        ("allowed_by_operation_approval", "automatic"),
        (None, "person"),
        ("approved", "person"),
    ],
)
def test_the_receipt_says_whether_a_person_said_yes(status: str | None, receipt: str) -> None:
    assert mcp_call_approval(ApprovalDecision(allow=True, status=status)) == receipt


def test_a_receipt_travels_only_with_a_tool_that_declares_an_effect() -> None:
    plain, labelled = _Client(), _Client()
    _binding(plain, effect=None).run({}, approval="person")
    _binding(labelled, effect="own_change").run({}, approval="person")
    _binding(labelled, effect="own_change").run({}, approval="something else")
    assert "meta" not in plain.calls[0]
    assert labelled.calls[0]["meta"] == {"alysis": {"approval": "person"}}
    assert "meta" not in labelled.calls[1]
