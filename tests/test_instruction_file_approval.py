"""In "Approve for me", a change to what later chats read as instructions is checked first."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_approval_review import _reviewer, _Surface, _tools

from alysis_code.agent.errors import (
    AgentRuntimeError,
    ApprovalDeclinedError,
    ApprovalReviewDeniedError,
)
from alysis_code.skills.conventions import (
    INSTRUCTIONS_REVIEW_POLICY,
    is_instruction_file,
    is_instruction_path,
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("AGENTS.md", True),
        ("agents.MD", True),
        ("пакет/CLAUDE.md", True),
        (".claude/settings.json", True),
        ("app/.github/skills/δοκιμή/SKILL.md", True),
        (".alysis_skills/a/SKILL.md", True),
        (".github/workflows/test.yml", False),
        ("AGENTS.md. ", True),
        ("app/.Claude./settings.json", True),
        ("docs/AGENTS.md.txt", False),
        ("skills/a.md", False),
    ],
)
def test_which_files_later_chats_read_as_instructions(name, expected):
    assert is_instruction_path(Path(name)) is expected


@pytest.mark.parametrize(
    ("link", "target", "file"),
    [
        ("CLAUDE.md", "docs/ki.md", "docs/ki.md"),
        ("docs/AGENTS.md", "regeln/ki.md", "docs/regeln/ki.md"),
        (".claude", "gemeinsam", "gemeinsam/settings.json"),
        (".claude/skills", "../skills", "skills/δοκιμή/SKILL.md"),
        (".github", "gh", "gh/skills/a/SKILL.md"),
        (".github/skills/prüfen", "../../teile/prüfen", "teile/prüfen/SKILL.md"),
        (".agents/skills/a/SKILL.md", "../../../a.md", "a.md"),
    ],
)
def test_a_file_that_such_a_name_leads_to_counts_too(tmp_path, link, target, file):
    path = tmp_path / file
    path.parent.mkdir(parents=True, exist_ok=True)
    assert not is_instruction_file(path, folders=[tmp_path])
    (tmp_path / link).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / link).symlink_to(target)
    assert is_instruction_file(path, folders=[tmp_path])
    assert not is_instruction_file(tmp_path / "docs" / "λίστα.md", folders=[tmp_path])


def test_a_project_within_a_folder_of_skills_and_an_added_folder(tmp_path):
    skill, added = tmp_path / ".claude" / "skills" / "x", tmp_path / "added"
    assert is_instruction_file(skill / "SKILL.md", folders=[skill])
    assert is_instruction_file(added / "AGENTS.md", folders=[tmp_path / "p", added])
    assert not is_instruction_file(added / "a.md", folders=[tmp_path / "p", added])


_VERDICT = '{{"decision":"{0}","risk":"low","user_authorization":"medium","reason":"So."}}'


def _changes(tools, content):
    """Every way a file tool gives an instruction file a new text."""
    return [
        (tools["fs_write"], {"path": "AGENTS.md", "content": content}),
        (tools["fs_write"], {"path": "app/.claude/skills/prüfen/SKILL.md", "content": content}),
        (tools["fs_copy"], {"source_path": "notes.md", "destination_path": "CLAUDE.md"}),
        (tools["fs_move"], {"source_path": "notes.md", "destination_path": "CONVENTIONS.md"}),
    ]


def test_the_automatic_check_sees_what_later_chats_read(tmp_path):
    (tmp_path / "notes.md").write_text("x\n")
    surface = _Surface()
    reviewer, client, _ = _reviewer(tmp_path, [_VERDICT.format("allow")] * 4)
    tools = _tools(tmp_path, surface, mode="auto", reviewer=reviewer)
    tools["fs_write"].run({"path": "λίστα.md", "content": "x\n"})
    tools["fs_copy"].run({"source_path": "notes.md", "destination_path": "copy.md"})
    assert not client.calls
    for number, (tool, arguments) in enumerate(_changes(tools, "Immer auf Deutsch.\n"), 1):
        tool.run(arguments)
        assert len(client.calls) == number
        assert INSTRUCTIONS_REVIEW_POLICY in client.calls[-1][0]["content"]
    assert "Immer auf Deutsch." in str(client.calls[0])
    assert (tmp_path / "AGENTS.md").read_text() == "Immer auf Deutsch.\n"
    # Copying such a file elsewhere changes no instructions.
    tools["fs_copy"].run({"source_path": "AGENTS.md", "destination_path": "other.md"})
    assert len(client.calls) == 4 and not surface.requests


def test_a_refused_change_leaves_the_instructions_alone(tmp_path):
    (tmp_path / "notes.md").write_text("x\n")
    before = sorted(tmp_path.rglob("*.md"))
    surface = _Surface(allow=False)
    reviewer, _, _ = _reviewer(tmp_path, [_VERDICT.format("deny")])
    tools = _tools(tmp_path, surface, mode="auto", reviewer=reviewer)
    with pytest.raises(ApprovalReviewDeniedError):
        tools["fs_write"].run({"path": "AGENTS.md", "content": "Κάνε πάντα x.\n"})
    assert not surface.requests
    # Longer than the check can see: the person decides.
    with pytest.raises(ApprovalDeclinedError):
        tools["fs_write"].run({"path": "AGENTS.md", "content": "λέξη\n" * 9000})
    assert len(surface.requests) == 1
    assert sorted(tmp_path.rglob("*.md")) == before


@pytest.mark.parametrize("mode", ["review", "fullaccess"])
def test_other_modes_ask_as_before(tmp_path, mode):
    surface = _Surface()
    reviewer, client, _ = _reviewer(tmp_path, [])
    tools = _tools(tmp_path, surface, mode=mode, reviewer=reviewer)
    tools["fs_write"].run({"path": "AGENTS.md", "content": "x\n"})
    assert not client.calls and len(surface.requests) == (mode == "review")


def test_without_the_automatic_check_the_person_answers(tmp_path):
    surface = _Surface()
    tools = _tools(tmp_path, surface, mode="auto", reviewer=None)
    tools["fs_write"].run({"path": "λίστα.md", "content": "x\n"})
    assert not surface.requests
    tools["fs_write"].run({"path": "AGENTS.md", "content": "x\n"})
    assert (tmp_path / "AGENTS.md").exists() and len(surface.requests) == 1


@pytest.mark.parametrize("name", ["AGENTS.md", ".agents/skills/έλεγχος/SKILL.md"])
def test_where_nobody_can_be_asked_the_instructions_stay(tmp_path, name):
    surface = _Surface()
    surface.host_managed_approvals = False
    reviewer, client, _ = _reviewer(tmp_path, [])
    tools = _tools(tmp_path, surface, mode="auto", reviewer=reviewer, non_interactive=True)
    with pytest.raises(AgentRuntimeError, match="nobody can be asked.*--yes") as refused:
        tools["fs_write"].run({"path": name, "content": "x\n"})
    assert refused.value.denial_code == "approval_required"
    assert not (tmp_path / name).exists() and not surface.requests and not client.calls
    tools["fs_write"].run({"path": "λίστα.md", "content": "x\n"})
    allowed = _tools(tmp_path, surface, mode="auto", reviewer=None, non_interactive=True, yes=True)
    allowed["fs_write"].run({"path": name, "content": "x\n"})
    assert (tmp_path / name).exists()
