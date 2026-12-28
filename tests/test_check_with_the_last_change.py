"""A document can bring its own check along, so that the check takes no further model call."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from test_document_operations import Surface, tools_for
from test_visual_delivery_authority import _image_parts, _RecordingGuard, _session

from alysis_code.agent.errors import AgentRuntimeError, ApprovalDeclinedError
from alysis_code.agent.verification import TurnExecutionState, _record_tool_effect
from alysis_code.office import office_capability_status
from alysis_code.surface.types import ApprovalDecision, StandingApproval

needs_renderer = pytest.mark.skipif(
    office_capability_status()["preview"]["state"] != "configured", reason="needs LibreOffice"
)
WORD = {"blocks": [{"kind": "paragraph", "text": "Έκθεση για τον Μάρτιο"}]}


def create(tool, output="αναφορά.docx", **more):
    return tool.run(
        {
            "action": "create",
            "format": "docx",
            "spec": json.dumps(WORD),
            "output": output,
            "path_base": "workspace_root",
            **more,
        }
    )


def markdown_to_pdf(tool, folder, **more):
    (folder / "brief.md").write_text("# Übersicht\n\nZwei Seiten Text.\n", encoding="utf-8")
    return tool.run(
        {
            "action": "create",
            "format": "pdf",
            "source": "brief.md",
            "output": "brief.pdf",
            "path_base": "workspace_root",
            **more,
        }
    )


def statuses(report):
    return {item["id"]: item["status"] for item in report["items"]}


def test_without_the_wish_nothing_is_checked_or_drawn(tmp_path):
    tools = tools_for(tmp_path)

    for more in ({}, {"check": False}):
        result = create(tools["document_operation"], f"{len(more)}.docx", **more)

        assert "check" not in result
        assert "artifact_check" in result["next"]
    assert not (tmp_path / "Task reviews").exists()


@needs_renderer
def test_a_new_document_and_a_change_come_with_what_artifact_check_says(tmp_path):
    tools = tools_for(tmp_path)
    tool = tools["document_operation"]

    made = create(tool, check=True)
    [first] = tool.run({"action": "inspect", "source": "αναφορά.docx"})["content"]["paragraphs"]
    changed = tool.run(
        {
            "action": "edit",
            "source": "αναφορά.docx",
            "output": "νέα.docx",
            "spec": json.dumps(
                {
                    "expected_source_sha256": made["sha256"],
                    "edits": [
                        {
                            "locator": first["locator"],
                            "expected_text_sha256": first["text_sha256"],
                            "text": "Έκθεση για τον Απρίλιο",
                        }
                    ],
                }
            ),
            "check": True,
        }
    )

    for result, status in ((made, "created"), (changed, "edited")):
        alone = tools["artifact_check"].run({"path": result["output"]})
        assert result["status"] == status
        assert statuses(result["check"]) == statuses(alone)
        assert result["check"]["documentSha256"] == alone["documentSha256"]
        assert len(result["check_pages"]["pages"]) == len(alone["preview"]["pages"])
        assert "Call artifact_check" not in result["next"]


@pytest.mark.parametrize("sees", [True, False])
def test_the_page_pictures_follow_for_a_model_that_sees(tmp_path, sees):
    session = _session(tmp_path, guard=_RecordingGuard(), mode="auto")
    overrides = session.cfg.extra_fields["model_metadata_overrides"]["models"]
    overrides["visual-fixture"]["supports_vision"] = sees
    try:
        tool = session.tools["document_operation"]
        result = markdown_to_pdf(tool, tmp_path, check=True)
        message = tool.visual_delivery.take_visual_message(result.get("visual_delivery_id"))
    finally:
        session.close()

    assert bool(result.get("pagesShown")) == sees
    assert len(_image_parts([message] if message else [])) == (1 if sees else 0)


def test_a_pdf_is_checked_too_and_its_report_is_kept_for_the_app(tmp_path):
    tools = tools_for(tmp_path)

    made = markdown_to_pdf(tools["document_operation"], tmp_path, check=True)

    assert statuses(made["check"]) == {"structure": "passed", "render": "passed"}
    assert all((tmp_path / page["image"]).is_file() for page in made["check_pages"]["pages"])
    reports = tools["artifact_check"].metadata["artifact_reports"]
    assert [report["path"] for report in reports] == ["brief.pdf"]


def test_one_question_names_the_file_and_its_pictures_before_anything_is_saved(tmp_path):
    class Asked(Surface):
        def request_approval(self, request):
            assert not (tmp_path / "αναφορά.docx").exists()
            return super().request_approval(request)

    surface = Asked()
    create(tools_for(tmp_path, surface=surface, mode="review")["document_operation"], check=True)

    [request] = surface.requests
    assert request.files[0] == "αναφορά.docx"
    assert "verification files for αναφορά.docx: Task reviews/" in request.preview
    # What is written lies in the folder that was named.
    assert all(
        path.is_relative_to(tmp_path / request.files[1])
        for path in (tmp_path / "Task reviews").rglob("*")
        if path.is_file()
    )


@pytest.mark.parametrize("own_check", [False, True])
def test_page_pictures_do_not_go_into_the_persons_commits(tmp_path, own_check):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    tools = tools_for(tmp_path)
    markdown_to_pdf(tools["document_operation"], tmp_path, **({"check": True} if own_check else {}))
    if not own_check:
        tools["artifact_check"].run({"path": "brief.pdf"})
    assert list((tmp_path / "Task reviews").rglob("*.png"))

    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    staged = subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=tmp_path, check=True, capture_output=True
    )
    assert staged.stdout.decode().split() == ["brief.md", "brief.pdf"]


@needs_renderer
def test_page_pictures_of_a_word_file_do_not_either(tmp_path):
    create(tools_for(tmp_path)["document_operation"], check=True)
    [rules] = (tmp_path / "Task reviews").rglob(".gitignore")
    assert rules.read_text() == "*\n" and rules.parent.parent == tmp_path / "Task reviews"


def test_a_no_leaves_neither_the_file_nor_pictures(tmp_path):
    tools = tools_for(tmp_path, surface=Surface(allow=False), mode="review")

    with pytest.raises(ApprovalDeclinedError):
        create(tools["document_operation"], check=True)

    assert not list(tmp_path.rglob("*.docx"))
    assert not (tmp_path / "Task reviews").exists()


class WithRules(Surface):
    """The person's rules for paths, read like the app's: an exact or a leading path."""

    def __init__(self, **rules):
        super().__init__()
        self.rules = rules

    def standing_approval(self, request):
        for outcome, start in self.rules.items():
            if any(path.startswith(start) for path in request.files):
                return StandingApproval(outcome, "a rule")
        return None

    def request_approval(self, request):
        if self.standing_approval(request) is not None:
            return ApprovalDecision(allow=True)  # Like the app, without showing a card.
        return super().request_approval(request)


def test_a_yes_for_the_document_alone_does_not_cover_its_pictures(tmp_path):
    surface = WithRules(allow="αναφορά")
    create(tools_for(tmp_path, surface=surface, mode="review")["document_operation"], check=True)

    [request] = surface.requests
    [folder] = request.files
    assert folder.startswith("Task reviews/")
    assert request.metadata["source_artifact"] == "αναφορά.docx"


def test_a_yes_for_the_pictures_alone_does_not_cover_the_document(tmp_path):
    surface = WithRules(allow="Task reviews/")
    create(tools_for(tmp_path, surface=surface, mode="review")["document_operation"], check=True)

    assert [request.files for request in surface.requests] == [["αναφορά.docx"]]


@pytest.mark.parametrize("start", ["αναφορά", "Task reviews/"])
def test_a_rule_against_either_still_stops_both(tmp_path, start):
    surface = WithRules(deny=start)
    tools = tools_for(tmp_path, surface=surface, mode="review")

    with pytest.raises(AgentRuntimeError, match="permission rules"):
        create(tools["document_operation"], check=True)

    assert not (tmp_path / "αναφορά.docx").exists()
    assert not (tmp_path / "Task reviews").exists()


def test_the_next_version_asks_about_the_same_two_places(tmp_path):
    # So an "always" given for this card holds for exactly them.
    surface = Surface()
    tool = tools_for(tmp_path, surface=surface, mode="review")["document_operation"]
    for _ in range(2):
        create(tool, check=True)
    create(tool, "andere.docx", check=True)

    first, second, other = (request.files for request in surface.requests)
    assert first == second
    assert set(first).isdisjoint(other)


def test_a_check_that_fails_does_not_hide_the_saved_file(tmp_path, monkeypatch):
    def fails(*_args, **_options):
        raise OSError("No space left on device")

    monkeypatch.setattr("alysis_code.artifact_checks.ArtifactChecks.check", fails)
    result = create(tools_for(tmp_path)["document_operation"], check=True)

    assert (tmp_path / result["output"]).is_file()
    assert result["status"] == "created"
    assert result["check"] == {"status": "not_done", "reason": "No space left on device"}
    assert "artifact_check" in result["next"]


def test_a_wish_that_is_not_yes_or_no_is_refused_before_anything_is_written(tmp_path):
    with pytest.raises(ValueError, match="true or false"):
        create(tools_for(tmp_path)["document_operation"], check="later")
    assert not list(tmp_path.glob("*.docx"))


def test_a_look_at_a_document_takes_the_wish_without_a_check(tmp_path):
    tool = tools_for(tmp_path)["document_operation"]
    create(tool)

    assert "check" not in tool.run({"action": "read", "source": "αναφορά.docx", "check": True})
    assert not (tmp_path / "Task reviews").exists()


def test_a_read_only_session_is_not_offered_the_check(tmp_path):
    tool = tools_for(tmp_path, mode="readonly")["document_operation"]
    assert "check" not in tool.parameters["properties"]


def test_a_sensitive_document_keeps_no_report(tmp_path):
    (tmp_path / ".ssh").mkdir()
    tools = tools_for(tmp_path, surface=Surface())

    result = create(tools["document_operation"], ".ssh/σημειώσεις.docx", check=True)

    assert result["_alysis_output_policy"]["persist"] == "redact"
    assert tools["artifact_check"].metadata.get("artifact_reports", []) == []


def test_the_turn_records_both_the_change_and_its_check(tmp_path):
    result = create(tools_for(tmp_path)["document_operation"], check=True)
    state = TurnExecutionState(execution_requested=True)

    _record_tool_effect(
        state=state,
        root=Path(tmp_path),
        tool_name="document_operation",
        arguments={"action": "create", "output": "αναφορά.docx"},
        status="done",
        result=result,
        known_verification_commands=[],
    )

    assert "αναφορά.docx" in state.turn_touched_repo_paths
    [observed] = state.artifact_check_observations
    assert observed["path"] == "αναφορά.docx"
    assert observed["documentSha256"] == result["check"]["documentSha256"]
