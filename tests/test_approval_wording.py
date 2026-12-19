"""What a person reads about an approval in the terminal names no engine internals."""

from __future__ import annotations

import ast
import io
import re
from pathlib import Path

import pytest
from rich.console import Console

import alysis_code
from alysis_code.cli_impl.permission_modes import approval_reason_text
from alysis_code.cli_impl.tui.app import _render_approval_rows
from alysis_code.cli_impl.tui.surface import TuiSurface
from alysis_code.cli_impl.tui.transcript import TuiTranscript
from alysis_code.command_review_rules import github_write_reason
from alysis_code.surface.approval_text import (
    approval_review_line,
    approval_title,
    failure_detail,
)
from alysis_code.surface.rich_surface import RichSurface
from alysis_code.surface.types import ApprovalRequest, StatusEvent, ToolEndEvent

_ENGINE_NAME = re.compile(r"\b[a-z0-9]+(?:_[a-z0-9]+)+\b")
_JARGON = re.compile(
    r"unresolved|separate person|opaque|\beffects\b|mutation|payload|loopback", re.I
)
_GUARDS = {"guard_write", "guard_terminal_op", "guard_sensitive_files"}


def _agent_calls():
    for path in sorted((Path(alysis_code.__file__).parent / "agent").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                yield getattr(node.func, "id", getattr(node.func, "attr", "")), node


def _approval_kinds() -> set[str]:
    kinds: set[str] = set()
    for name, call in _agent_calls():
        values = [item.value for item in call.keywords if item.arg == "kind"]
        if name in _GUARDS:
            values = call.args[:1]
        elif not name.endswith("Approval") and name != "ApprovalRequest":
            continue
        kinds |= {v.value for v in values if isinstance(v, ast.Constant)}
    return kinds


def _approval_reasons() -> set[str]:
    """Every fixed piece of text the agent gives as the reason for a card."""

    found: set[str] = set()
    for name, call in _agent_calls():
        if name.endswith("Approval") or name == "ApprovalRequest":
            for item in call.keywords:
                if item.arg == "reason":
                    found |= {
                        node.value
                        for node in ast.walk(item.value)
                        if isinstance(node, ast.Constant) and isinstance(node.value, str)
                    }
    return found


def _card(request: ApprovalRequest, *, width: int = 160) -> str:
    rows = _render_approval_rows(request, width)
    return "\n".join("".join(text for _style, text in row).rstrip() for row in rows)


def _classic_card(request: ApprovalRequest) -> str:
    output = io.StringIO()
    surface = RichSurface(console=Console(file=output, width=200))
    surface._prompt_approval_choice = lambda: "n"  # type: ignore[method-assign]
    surface.request_approval(request)
    return output.getvalue()


def test_every_action_the_agent_asks_about_has_a_plain_title():
    kinds = _approval_kinds()
    assert {"sandbox_access", "mcp", "fs_delete", "verify_run"} <= kinds
    for kind in kinds | {"shell_run", "shell_background"}:
        assert approval_title(kind) != "Permission", kind
        assert not _ENGINE_NAME.search(approval_title(kind)), kind


def test_an_action_without_a_title_is_still_not_shown_by_its_engine_name():
    assert approval_title("some_new_tool") == "Permission"


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git config core.pager x",
        "gh pr create",
        "gh api -X POST /repos",
        "python3 αρχείο.py",
        "echo $(whoami)",
        "for i in 1 2; do rm x; done",
        "env -S 'python x'",
        "echo 'unclosed",
        "bash -c 'bash -c \"bash -c ls\"'",
    ],
)
@pytest.mark.parametrize("credentials", [False, True])
def test_a_command_is_explained_without_jargon(command, credentials):
    reason = github_write_reason(command, credential_access=credentials)
    assert reason
    assert not _JARGON.search(reason) and not _ENGINE_NAME.search(reason)


def test_the_agents_own_reasons_are_plain():
    reasons = _approval_reasons()
    assert reasons
    for reason in reasons:
        assert not _JARGON.search(reason) and not _ENGINE_NAME.search(reason), reason


@pytest.mark.parametrize("card", [_card, _classic_card])
def test_a_card_names_the_action_and_its_target(card):
    text = card(
        ApprovalRequest(
            kind="fs_edit",
            reason="review mode requires confirmation for write operations",
            preview="--- a/docs/σημειώσεις.md\n+++ b/docs/σημειώσεις.md\n@@ -1 +1 @@\n-a\n+b\n",
            files=["docs/σημειώσεις.md"],
        )
    )
    assert "Edit a file" in text and "docs/σημειώσεις.md" in text
    assert "Ask first asks before this." in text
    assert not _ENGINE_NAME.search(text)


@pytest.mark.parametrize("card", [_card, _classic_card])
def test_a_card_without_a_command_or_files_shows_what_was_asked(card):
    text = card(
        ApprovalRequest(
            kind="mcp",
            reason="This tool can act outside the sandbox.",
            preview="Run MCP tool\nserver: calendar\ntool: create-event",
        )
    )
    assert "Use a tool" in text
    assert "server: calendar" in text and "tool: create-event" in text


def test_a_new_file_and_several_files_are_named_as_such():
    created = "--- /dev/null\n+++ b/a.txt\n@@ -0,0 +1 @@\n+hi\n"
    assert approval_title("fs_write", files=["a.txt"], preview=created) == "Create a file"
    assert approval_title("fs_write", files=["a.txt"]) == "Edit a file"
    assert approval_title("fs_write", files=["a.txt", "b.txt"], preview=created) == "Edit files"
    assert approval_title("fs_delete", files=["a.txt"]) == "Delete a file"
    assert approval_title("fs_delete", files=["a.txt", "b.txt"]) == "Delete files"


def test_approved_access_does_not_read_as_an_approved_command():
    """The access and the command are two decisions; the command may still be asked about."""

    command = "touch ~/Desktop/notes.txt"
    access = approval_review_line("allow", command, kind="sandbox_access")
    assert access == f"Sandbox access approved for you: {command}"
    assert (
        approval_review_line("allow", command, kind="shell_run") == f"Approved for you: {command}"
    )

    transcript = TuiTranscript()
    TuiSurface(transcript).emit_approval_reviewed("allow", command, approval_kind="sandbox_access")
    output = io.StringIO()
    RichSurface(console=Console(file=output, width=200)).emit_approval_reviewed(
        "allow", command, approval_kind="sandbox_access"
    )
    assert access in transcript.entries[-1][1] and access in output.getvalue()


def test_a_review_without_a_command_names_the_action():
    assert (
        approval_review_line("ask_person", "fs_read", kind="fs_read") == "Asking you: Read a file"
    )


@pytest.mark.parametrize("tool", ["shell_run", "fs_edit", "task_artifacts"])
@pytest.mark.parametrize("declined", [True, False])
def test_a_step_that_did_not_run_is_shown_in_words(tool, declined):
    event = ToolEndEvent(
        tool_call_id="1",
        name=tool,
        status="failed",
        elapsed_ms=5,
        meta={"approval_declined": True, "error": f"User declined: {tool}"}
        if declined
        else {"error": "requirements_already_in_use"},
    )
    transcript = TuiTranscript()
    TuiSurface(transcript).on_tool_end(event)
    output = io.StringIO()
    RichSurface(console=Console(file=output, width=200)).on_tool_end(event)
    for text in (transcript.entries[-1][1], output.getvalue()):
        assert ("declined" if declined else "requirements already in use") in text
        assert not _ENGINE_NAME.search(text), text


def test_an_error_message_is_kept_as_written():
    message = "No such file: my_notes.txt"
    assert failure_detail(message) == message
    assert failure_detail(None) == ""


@pytest.mark.parametrize(
    ("reason", "shown"),
    [
        ("this changes something", "This changes something."),
        ("Is this one yours?", "Is this one yours?"),
        ("Αυτό αλλάζει κάτι", "Αυτό αλλάζει κάτι."),
        ("", ""),
        (None, ""),
    ],
)
def test_a_reason_reads_as_a_sentence(reason, shown):
    assert approval_reason_text(reason) == shown


def test_progress_lines_name_no_engine_internals():
    from alysis_code.agent.verification import _RUNTIME_MESSAGES

    lines = {key: text for key, text in _RUNTIME_MESSAGES.items() if key.startswith("phase_")}
    assert lines
    for key, text in lines.items():
        shown = text.format(count=1, names="Run Command") if "{count}" in text else text
        assert not _ENGINE_NAME.search(shown), key
        assert not re.search(r"nudg|stagnation|one-shot|non-final|completion gate", shown, re.I), (
            key
        )


def test_the_classic_header_uses_the_modes_name():
    output = io.StringIO()
    surface = RichSurface(console=Console(file=output, width=200), show_status_line=True)
    surface.on_status_update(
        StatusEvent(
            mode="auto",
            model="m",
            workspace="project",
            session_id="s",
            branch="main",
            dirty=True,
            stream=False,
        )
    )
    assert "Ask if risky" in output.getvalue() and "auto" not in output.getvalue()
