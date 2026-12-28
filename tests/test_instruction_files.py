"""Which text of the project's instruction files and skills reaches the model."""

from __future__ import annotations

from pathlib import Path

import pytest

from alysis_code.skills.conventions import load_repo_conventions, render_repo_conventions_context
from alysis_code.skills.validation import validate_skill_bundle

_ENCODINGS = ["utf-8", "utf-8-sig", "utf-16"]


def _render(root: Path, max_chars: int = 24_000) -> str:
    return (
        render_repo_conventions_context(
            documents=load_repo_conventions(focus_path=root, workspace_root=root),
            max_chars=max_chars,
        )
        or ""
    )


def test_a_large_file_keeps_its_start_and_the_other_files_stay_whole(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text(
        "RULE-ONE\n" + "x" * 60 + "\n" * 2 + "filler line\n" * 5_000 + "RULE-LAST\n",
        encoding="utf-8",
    )
    (tmp_path / "CLAUDE.md").write_text("SECOND-FILE-START\nSECOND-FILE-END\n", encoding="utf-8")

    text = _render(tmp_path)

    assert len(text) <= 24_000
    assert len(text) > 20_000
    assert "RULE-ONE" in text
    assert "RULE-LAST" not in text
    assert "only the start of" in text
    assert "SECOND-FILE-START\nSECOND-FILE-END" in text
    assert text.endswith("</repo_conventions>\n")


@pytest.mark.parametrize("encoding", _ENCODINGS)
def test_instructions_are_read_in_the_encodings_editors_save(tmp_path: Path, encoding: str) -> None:
    (tmp_path / "AGENTS.md").write_text("Γράψε τεστ.\n", encoding=encoding)

    text = _render(tmp_path)

    assert "Γράψε τεστ." in text
    assert "\ufeff" not in text
    assert "\x00" not in text


def test_a_name_that_links_to_the_other_file_is_not_repeated(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("ONLY-ONCE\n", encoding="utf-8")
    try:
        (tmp_path / "CLAUDE.md").symlink_to("AGENTS.md")
    except OSError:
        pytest.skip("links are not available here")

    assert _render(tmp_path).count("ONLY-ONCE") == 1


def _skill(tmp_path: Path, frontmatter: str, encoding: str = "utf-8") -> Path:
    bundle = tmp_path / "demo"
    bundle.mkdir()
    (bundle / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n\nΚείμενο.\n", encoding=encoding)
    return bundle


@pytest.mark.parametrize("encoding", _ENCODINGS)
def test_a_skill_is_read_in_the_encodings_editors_save(tmp_path: Path, encoding: str) -> None:
    result = validate_skill_bundle(_skill(tmp_path, "name: demo\ndescription: Δοκιμή", encoding))

    assert result.valid, result.issues
    assert result.description == "Δοκιμή"
    assert "Κείμενο." in result.instructions


@pytest.mark.parametrize(
    "description",
    ["Use when: the person asks for a release", "[WIP] Make a release", "Say `x: y` first"],
)
def test_a_description_that_needs_quotes_in_yaml_is_taken_as_text(
    tmp_path: Path, description: str
) -> None:
    result = validate_skill_bundle(
        _skill(tmp_path, f"name: demo\ndescription: {description}\nargument-hint: [file] [mode]")
    )

    assert result.valid, result.issues
    assert result.description == description


@pytest.mark.parametrize("frontmatter", ["name: demo\ndescription: |\n x\n\ty", "name: [\n- {"])
def test_other_broken_front_matter_is_still_reported(tmp_path: Path, frontmatter: str) -> None:
    result = validate_skill_bundle(_skill(tmp_path, frontmatter))

    assert not result.valid
    assert any(issue.severity == "error" for issue in result.issues)
