"""What an MCP tool declares for people travels with its approval prompt.

A server may give each tool a title (``title``, or ``annotations.title``) and a description,
and itself a name (``serverInfo.title``). The engine keeps them on the tool, puts them on the
approval request, and an ACP host gets them in ``_meta.alysis.tool`` of
``session/request_permission``, so it can say in plain words what the call does instead of
showing the tool's id. Nothing in them grants anything.
"""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from alysis_code.acp.updates import declared_tool, permission_tool_call
from alysis_code.agent_loop import build_tools
from alysis_code.config import AppConfig
from alysis_code.mcp.manager import (
    McpToolBinding,
    mcp_server_declared_title,
    mcp_tool_declared_description,
    mcp_tool_declared_title,
)
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_store import SessionStore
from alysis_code.surface import ApprovalDecision, ApprovalRequest, NoopSurface


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"name": "set_value", "title": "Fill in a field"}, "Fill in a field"),
        ({"name": "set_value", "annotations": {"title": "Συμπλήρωση πεδίου"}}, "Συμπλήρωση πεδίου"),
        # The tool's own title wins over its annotations' one.
        (
            {"name": "x", "title": "Créer une page", "annotations": {"title": "Other"}},
            "Créer une page",
        ),
        # Blank or wrong-typed titles are no title.
        ({"name": "x", "title": "   ", "annotations": {"title": 3}}, ""),
        ({"name": "x"}, ""),
        ("not a tool", ""),
    ],
)
def test_a_tool_s_declared_title(raw: Any, expected: str) -> None:
    assert mcp_tool_declared_title(raw) == expected


def test_a_tool_s_declared_description_is_its_first_paragraph_short_enough_for_a_card() -> None:
    raw = {"name": "create_issue", "description": "Opens an issue\n  in a repository.\n\nArgs: …"}
    assert mcp_tool_declared_description(raw) == "Opens an issue in a repository."
    long = {"name": "x", "description": "创建 " * 200}
    text = mcp_tool_declared_description(long)
    assert len(text) <= 280 and text.endswith("…")
    assert mcp_tool_declared_description({"name": "x"}) == ""


def test_a_server_s_declared_name() -> None:
    assert (
        mcp_server_declared_title(SimpleNamespace(server_info=lambda: {"title": "Notion"}))
        == "Notion"
    )
    assert (
        mcp_server_declared_title(SimpleNamespace(server_info=lambda: {"name": "notion-mcp"})) == ""
    )
    # A client that keeps no server info (a lease, a host tool) declares nothing.
    assert mcp_server_declared_title(object()) == ""


def test_the_permission_carries_what_the_tool_declares(tmp_path: Path) -> None:
    payload = {
        "approval_id": "a1",
        "approval_kind": "mcp_tool_run:computer/set_value",
        "command": "mcp__computer__set_value",
        "tool_call_id": "c1",
        "metadata": {
            "access": "write",
            "mcp_server": "computer",
            "mcp_tool": "set_value",
            "mcp_tool_title": "Fill in a field",
            "mcp_tool_description": "Sets the text of a field or the value of a control.",
            "mcp_server_title": "Κουκουβάγια: υπολογιστής",
            "destructive": False,
        },
    }
    call = permission_tool_call(payload, known=None, workspace=tmp_path)
    # The title stays the tool's full name: hosts find saved grants by it.
    assert call["title"] == "mcp__computer__set_value"
    assert call["_meta"] == {
        "alysis": {
            "tool": {
                "server": "computer",
                "name": "set_value",
                "title": "Fill in a field",
                "description": "Sets the text of a field or the value of a control.",
                "serverTitle": "Κουκουβάγια: υπολογιστής",
                "readOnly": False,
                "destructive": False,
            }
        }
    }


def test_a_tool_that_declares_nothing_is_still_named_and_judged() -> None:
    assert declared_tool(
        {"mcp_server": "github", "mcp_tool": "delete_repo", "destructive": True}
    ) == {
        "server": "github",
        "name": "delete_repo",
        "readOnly": False,
        "destructive": True,
    }
    assert declared_tool({"mcp_server_id": "docs", "mcp_tool_id": "search", "access": "read"}) == {
        "server": "docs",
        "name": "search",
        "readOnly": True,
        "destructive": False,
    }
    # Not an MCP call: nothing to declare.
    for metadata in (None, {}, {"mcp_server": "docs"}, {"mcp_tool": "search"}, "docs"):
        assert declared_tool(metadata) is None


class _Client:
    def call_tool(self, *, tool_name: str, arguments: dict[str, Any], **extra: Any) -> Any:
        return SimpleNamespace(
            is_error=False,
            content=[{"type": "text", "text": "done"}],
            content_summary="done",
            structured_content=None,
            extracted_text="done",
        )


class _Manager:
    def __init__(self, *bindings: McpToolBinding) -> None:
        self.tool_bindings = tuple(bindings)


class _Surface(NoopSurface):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list[ApprovalRequest] = []

    def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        return ApprovalDecision(allow=True)


def _tools(root: Path, binding: McpToolBinding, surface: Any) -> dict[str, Any]:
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
            session_id="mcp-declared-words",
            cwd=str(root),
            repo_root=str(root),
        ),
        mode="review",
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


def test_an_mcp_approval_request_carries_the_declared_words(tmp_path: Path) -> None:
    binding = McpToolBinding(
        server_id="notion",
        tool_name="create_page",
        tool_alias="mcp__notion__create_page",
        description="Creates a page (with the host's guidance for the model)",
        parameters={"type": "object", "properties": {"title": {"type": "string"}}},
        client=_Client(),
        declared_title="Créer une page",
        declared_description="Crée une page dans l'espace de travail.",
        server_title="Notion",
    )
    surface = _Surface()
    _tools(tmp_path, binding, surface)["mcp__notion__create_page"].run({"title": "Notes"})
    [request] = surface.requests
    assert request.metadata["mcp_tool_title"] == "Créer une page"
    assert request.metadata["mcp_tool_description"] == "Crée une page dans l'espace de travail."
    assert request.metadata["mcp_server_title"] == "Notion"
    # A tool that declares nothing adds no empty words.
    bare = McpToolBinding(
        server_id="docs",
        tool_name="create_page",
        tool_alias="mcp__docs__create_page",
        description="",
        parameters={"type": "object"},
        client=_Client(),
    )
    surface = _Surface()
    _tools(tmp_path / "bare", bare, surface)["mcp__docs__create_page"].run({})
    [request] = surface.requests
    assert not {"mcp_tool_title", "mcp_tool_description", "mcp_server_title"} & set(
        request.metadata
    )
