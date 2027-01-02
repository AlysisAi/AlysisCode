from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from PIL import Image

from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.agent_loop import build_tools
from alysis_code.config import AppConfig
from alysis_code.office import FORMATS
from alysis_code.office.__main__ import _adapter
from alysis_code.session_store import SessionStore
from alysis_code.surface import ApprovalDecision, NoopSurface
from tests.test_bots_documents import compound_file


class Surface(NoopSurface):
    host_managed_approvals = True

    def __init__(self, allow=True):
        self.requests = []
        self.allow = allow

    def request_approval(self, request):
        self.requests.append(request)
        return ApprovalDecision(allow=self.allow)


def tools_for(root, **options):
    store = SessionStore(
        enabled=False,
        sessions_dir=root / "sessions",
        session_id="documents",
        cwd=str(root),
        repo_root=str(root),
    )
    return build_tools(
        root=root,
        console=None,
        surface=options.pop("surface", NoopSurface()),
        store=store,
        mode=options.pop("mode", "auto"),
        yes=True,
        cfg=AppConfig(model="test-model"),
        non_interactive=True,
        **options,
    )


@pytest.mark.parametrize("format_name", list(FORMATS))
def test_native_operation_creates_and_inspects_without_a_shell(tmp_path, format_name):
    tools = tools_for(tmp_path)
    tool = tools["document_operation"]
    description = tool.run({"action": "describe", "format": format_name})
    if format_name != "xlsx":
        assert set(description) == {
            "format",
            "guide",
            "on_this_computer",
            "example",
            "edit_call",
            "edit_example",
            "edit_guidance",
            *(["to_turn_a_pdf_into_one"] if format_name == "docx" else []),
        }
    spec = description["example"]
    (tmp_path / "request.json").write_text(json.dumps(spec))
    result = tool.run(
        {
            "action": "create",
            "format": format_name,
            "spec": "request.json",
            "output": f"result.{format_name}",
        }
    )
    assert result["status"] == "created"
    assert result["sha256"]
    inspected = tool.run({"action": "inspect", "source": f"result.{format_name}"})
    assert inspected["source_sha256"] == result["sha256"]
    (tmp_path / f"result.{format_name}").write_bytes(b"changed by the person")
    with pytest.raises(ValueError, match="left as it is"):
        tool.run(
            {
                "action": "create",
                "format": format_name,
                "spec": "request.json",
                "output": f"result.{format_name}",
            }
        )
    assert tools["capability_status"].run({})["office"]["tool"] == "document_operation"


def test_native_pdf_creation_uses_local_markdown_and_keeps_source(tmp_path):
    source = "# Έκθεση\n\nRevenue EUR 31,700. Contribution excludes overhead.\n"
    (tmp_path / "draft.md").write_text(source, encoding="utf-8")
    tool = tools_for(tmp_path)["document_operation"]
    description = tool.run({"action": "describe", "format": "pdf"})
    assert set(description) == {"format", "guide", "example", "edit"}
    assert "spec" not in description["example"]
    result = tool.run(description["example"])
    assert result["status"] == "created"
    assert result["page_count"] == 1
    assert (tmp_path / result["pages"][0]["image"]).is_file()
    assert (tmp_path / "draft.md").read_text(encoding="utf-8") == source


def test_native_document_capabilities_do_not_advertise_a_host_interpreter_to_container_tools(
    tmp_path, monkeypatch
):
    tools = tools_for(tmp_path)
    monkeypatch.setattr(sys, "executable", "/host-only/engine-python")
    capabilities = tools["capability_status"].run({})
    pdf_guide = tools["document_operation"].run({"action": "describe", "format": "pdf"})
    assert "/host-only/engine-python" not in json.dumps(
        [capabilities["pdf"], capabilities["office"], pdf_guide]
    )
    assert capabilities["office"]["preview"]["tool_example"]["tool"] == "artifact_check"
    assert capabilities["office"]["calculation"]["tool_example"]["tool"] == "document_operation"
    # The standalone CLI still describes its own interpreter correctly.
    from alysis_code.office import office_capability_status

    assert "/host-only/engine-python" in office_capability_status()["command"]


def test_readonly_reads_documents_and_can_not_write_them(tmp_path):
    _long_pdf(tmp_path / "Σύμβαση.pdf", 3, scans=(2,))
    (tmp_path / "draft.md").write_text("# Draft\n")
    (tmp_path / "request.json").write_text(json.dumps(_adapter("docx").GUIDE["create"]))
    before = sorted(tmp_path.rglob("*"))
    tools = tools_for(tmp_path, mode="readonly")
    assert "artifact_check" not in tools
    tool = tools["document_operation"]
    assert tool.parameters["properties"]["action"]["enum"] == ["describe", "read", "inspect"]
    assert "output" not in tool.parameters["properties"]
    read = tool.run({"action": "inspect", "source": "Σύμβαση.pdf"})
    assert "Σελίδα 3, άρθρο 39:" in read["pages"][2]["content"] and read["look_at"] == [2]
    for call in (
        {"format": "pdf", "source": "draft.md", "output": "draft.pdf"},
        {"format": "docx", "spec": "request.json", "output": "report.docx"},
    ):
        with pytest.raises(AgentRuntimeError, match="permission rules"):
            tool.run({"action": "create", **call})
    assert sorted(tmp_path.rglob("*")) == before


def test_native_mutation_respects_write_scope(tmp_path):
    tool = tools_for(tmp_path, deny_write_prefixes=["protected/"])["document_operation"]
    (tmp_path / "request.json").write_text(json.dumps(_adapter("docx").GUIDE["create"]))
    with pytest.raises(AgentRuntimeError, match="protected path"):
        tool.run(
            {
                "action": "create",
                "format": "docx",
                "spec": "request.json",
                "output": "protected/report.docx",
            }
        )
    assert not (tmp_path / "protected").exists()


@pytest.mark.parametrize(
    "options",
    [
        {"deny_write_prefixes": ["Task reviews/"]},
        {"allow_write_globs": ["outputs/**"]},
    ],
)
def test_native_pdf_and_artifact_previews_respect_write_scope(tmp_path, options):
    from reportlab.pdfgen import canvas

    pdf = canvas.Canvas(str(tmp_path / "input.pdf"))
    pdf.drawString(72, 720, "Original source")
    pdf.save()
    original = (tmp_path / "input.pdf").read_bytes()
    (tmp_path / "draft.md").write_text("# New document\n\nReviewable content.\n")
    tools = tools_for(tmp_path, **options)
    with pytest.raises(AgentRuntimeError, match="Blocked write"):
        tools["artifact_check"].run({"path": "input.pdf"})
    with pytest.raises(AgentRuntimeError, match="Blocked write"):
        tools["document_operation"].run(
            {
                "action": "create",
                "format": "pdf",
                "source": "draft.md",
                "output": "outputs/report.pdf",
            }
        )
    assert (tmp_path / "input.pdf").read_bytes() == original
    assert not (tmp_path / "Task reviews").exists()
    assert not (tmp_path / "outputs/report.pdf").exists()


def test_native_operation_requires_review_approval_before_publishing(tmp_path):
    surface = Surface(allow=False)
    tool = tools_for(tmp_path, surface=surface, mode="review")["document_operation"]
    (tmp_path / "request.json").write_text(json.dumps(_adapter("docx").GUIDE["create"]))
    with pytest.raises(AgentRuntimeError):
        tool.run(
            {"action": "create", "format": "docx", "spec": "request.json", "output": "report.docx"}
        )
    assert any(r.files == ["report.docx"] for r in surface.requests)
    assert not (tmp_path / "report.docx").exists()


def test_artifact_preview_requires_review_approval_before_writing(tmp_path):
    from reportlab.pdfgen import canvas

    pdf = canvas.Canvas(str(tmp_path / "input.pdf"))
    pdf.drawString(72, 720, "Original source")
    pdf.save()
    original = (tmp_path / "input.pdf").read_bytes()
    surface = Surface(allow=False)
    tool = tools_for(tmp_path, surface=surface, mode="review")["artifact_check"]
    with pytest.raises(AgentRuntimeError):
        tool.run({"path": "input.pdf"})
    assert len(surface.requests) == 1
    assert surface.requests[0].files[0].replace("\\", "/").startswith("Task reviews/")
    # QA-009: the approval says which document the files check, not only the random folder.
    assert surface.requests[0].metadata == {
        "new_files": True,
        "purpose": "verification_files",
        "source_artifact": "input.pdf",
    }
    assert surface.requests[0].preview.startswith("Create verification files for input.pdf: ")
    assert (tmp_path / "input.pdf").read_bytes() == original
    assert not (tmp_path / "Task reviews").exists()


def test_a_pdf_asks_once_for_itself_and_the_pictures_of_its_pages(tmp_path):
    # QA-009: the page previews go to a folder with a random name; the approval names the PDF.
    (tmp_path / "draft.md").write_text("# New document\n\nReviewable content.\n")
    surface = Surface(allow=False)
    tool = tools_for(tmp_path, surface=surface, mode="review")["document_operation"]
    with pytest.raises(AgentRuntimeError):
        tool.run(
            {"action": "create", "format": "pdf", "source": "draft.md", "output": "report.pdf"}
        )
    [request] = surface.requests
    assert request.files[0] == "report.pdf"
    assert request.files[1].startswith("Task reviews/")
    assert "Create verification files for report.pdf" in request.preview
    assert request.metadata == {
        "new_files": True,
        "purpose": "document_with_verification_files",
        "source_artifact": "report.pdf",
        "new_document": True,
    }
    assert not (tmp_path / "report.pdf").exists()
    assert not (tmp_path / "Task reviews").exists()


def test_reading_a_scan_asks_nothing_and_leaves_no_pictures_behind(tmp_path):
    # A scan has no text. Its pages are looked at with asset_view, which saves nothing.
    Image.new("RGB", (200, 300), "gray").save(tmp_path / "λογαριασμός.pdf")
    surface = Surface(allow=False)
    tool = tools_for(tmp_path, surface=surface, mode="review")["document_operation"]
    assert tool.run({"action": "inspect", "source": "λογαριασμός.pdf"})["look_at"] == [1]
    assert surface.requests == []
    assert [path.name for path in tmp_path.iterdir()] == ["λογαριασμός.pdf"]


def test_native_operation_rejects_source_symlinks_and_outside_output(tmp_path):
    document = Document()
    document.add_paragraph("original")
    document.save(tmp_path / "source.docx")
    (tmp_path / "alias.docx").symlink_to(tmp_path / "source.docx")
    tool = tools_for(tmp_path)["document_operation"]
    with pytest.raises(ValueError, match="symbolic"):
        tool.run({"action": "inspect", "source": "alias.docx"})
    with pytest.raises((ValueError, AgentRuntimeError)):
        tool.run(
            {
                "action": "create",
                "format": "docx",
                "spec": "request.json",
                "output": "../outside.docx",
            }
        )


def test_native_slides_recheck_sensitive_embedded_image_access(tmp_path):
    (tmp_path / ".ssh").mkdir()
    Image.new("RGB", (10, 10), "red").save(tmp_path / ".ssh" / "picture.png")
    (tmp_path / "request.json").write_text(
        json.dumps(
            {
                "slides": [
                    {
                        "elements": [
                            {
                                "type": "image",
                                "path": ".ssh/picture.png",
                                "x": 1,
                                "y": 1,
                                "width": 2,
                                "height": 2,
                            }
                        ]
                    }
                ]
            }
        )
    )
    surface = Surface(allow=False)
    tool = tools_for(tmp_path, surface=surface)["document_operation"]
    with pytest.raises(AgentRuntimeError):
        tool.run(
            {"action": "create", "format": "pptx", "spec": "request.json", "output": "report.pptx"}
        )
    assert any(r.files == [str(Path(".ssh/picture.png"))] for r in surface.requests)
    assert not (tmp_path / "report.pptx").exists()


def test_native_document_mutations_are_tracked_but_inspection_is_not(tmp_path):
    from alysis_code.agent.verification import TurnExecutionState, _record_tool_effect

    state = TurnExecutionState(execution_requested=True)
    for result in [
        {"status": "inspected", "source": "original.docx"},
        {"format": "docx", "guide": {}},
    ]:
        _record_tool_effect(
            root=tmp_path,
            state=state,
            tool_name="document_operation",
            arguments={},
            status="success",
            result=result,
            known_verification_commands=[],
        )
    assert not state.touched_repo_paths
    result = {"status": "created", "output": "Work outputs/report.docx"}
    _record_tool_effect(
        root=tmp_path,
        state=state,
        tool_name="document_operation",
        arguments={},
        status="success",
        result=result,
        known_verification_commands=[],
    )
    assert state.touched_repo_paths == {"Work outputs/report.docx"}
    assert "document_operation" in state.material_edit_tools
    assert not state.accepted_verification_evidence


def test_xlsx_native_create_points_missing_spec_to_json_path(tmp_path):
    tool = tools_for(tmp_path)["document_operation"]
    with pytest.raises(ValueError, match=r"Required fields: spec\. .*path of a JSON file"):
        tool.run(
            {
                "action": "create",
                "format": "xlsx",
                "source": "request.json",
                "output": "report.xlsx",
            }
        )


def test_xlsx_description_preview_has_executable_create_and_spec(tmp_path):
    from alysis_code.compaction.settings import CompactionSettings
    from alysis_code.compaction.tool_output_offload import ToolOutputOffloader
    from alysis_code.session_artifacts import SessionArtifactLayout

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tool = tools_for(workspace)["document_operation"]
    description = tool.run({"action": "describe", "format": "xlsx"})
    settings = CompactionSettings()
    content_json = json.dumps(description, ensure_ascii=False, separators=(",", ":"))
    outcome = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(tmp_path / "host"),
        workspace_root=workspace,
        threshold_chars=settings.tool_output_offload_threshold_chars,
        preview_chars=settings.tool_output_preview_chars,
    ).maybe_offload(
        tool_name="document_operation",
        tool_call_id="doc",
        step=1,
        result=description,
        content_json=content_json,
    )
    assert outcome.offloaded
    message = json.loads(outcome.content_for_message)
    preview = message["preview"]
    # A model need not expand the full guide to see the invocation or one accepted spec.
    keys = ("create_call", "spec_contract", "example")
    for key in keys:
        encoded = json.dumps({key: description[key]}, ensure_ascii=False, separators=(",", ":"))
        assert encoded[1:-1] in preview
    assert message["artifact_read"] == {"handle": message["artifact_handle"]}
    assert "chart" in description["guide"]
    call = description["create_call"]
    assert set(call) == {"action", "format", "spec", "output"}
    spec = description["example"]
    (workspace / call["spec"]).write_text(json.dumps(spec))
    assert tool.run(call)["status"] == "created"
    assert (workspace / call["output"]).is_file()


def _document_preview(tmp_path, result):
    from alysis_code.compaction.settings import CompactionSettings
    from alysis_code.compaction.tool_output_offload import ToolOutputOffloader
    from alysis_code.session_artifacts import SessionArtifactLayout

    settings = CompactionSettings()
    content_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    outcome = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(tmp_path / "host"),
        workspace_root=tmp_path,
        threshold_chars=settings.tool_output_preview_chars,
        preview_chars=settings.tool_output_preview_chars,
    ).maybe_offload(
        tool_name="document_operation",
        tool_call_id="doc",
        step=1,
        result=result,
        content_json=content_json,
    )
    assert outcome.offloaded
    return json.loads(outcome.content_for_message)["preview"]


@pytest.mark.parametrize("format_name", list(FORMATS))
def test_offloaded_describe_exposes_valid_native_edit_recipe(tmp_path, format_name):
    result = tools_for(tmp_path)["document_operation"].run(
        {"action": "describe", "format": format_name}
    )
    preview = _document_preview(tmp_path, result)
    for key in ("edit_call", "edit_example"):
        assert (
            json.dumps({key: result[key]}, ensure_ascii=False, separators=(",", ":"))[1:-1]
            in preview
        )
    assert result["edit_call"] == {
        "action": "edit",
        "source": f"original.{format_name}",
        "spec": "edit_example as JSON text",
        "output": f"original.{format_name}",
    }
    assert "expected_source_sha256" in result["edit_example"]
    if format_name != "xlsx":
        assert result["edit_example"] == result["guide"]["edit"]


def test_pdf_describe_does_not_advertise_an_edit_command(tmp_path):
    result = tools_for(tmp_path)["document_operation"].run({"action": "describe", "format": "pdf"})
    assert "edit_call" not in result and "edit_example" not in result


@pytest.mark.parametrize("empty_protection_marker", [True, False])
def test_offloaded_xlsx_inspect_exposes_eligibility_without_contents(
    tmp_path, empty_protection_marker
):
    from openpyxl import Workbook

    workbook = Workbook()
    if not empty_protection_marker:
        workbook.security = None
    sheet = workbook.active
    for _ in range(35):
        sheet.append(["fixture data, not guidance", 2, "=B1+1"])
    filename = tmp_path / "report.xlsx"
    workbook.save(filename)
    result = tools_for(tmp_path)["document_operation"].run(
        {"action": "inspect", "source": filename.name}
    )
    preview = _document_preview(tmp_path, result)
    assert result["content"]["editable"] is True
    brief = result["edit_feasibility"]
    assert brief["editable"] is True
    assert brief["edit"]["spec"]["expected_source_sha256"] == result["source_sha256"]
    assert "fixture data" not in json.dumps(brief)
    assert json.dumps({"edit_feasibility": brief}, separators=(",", ":"))[1:-1] in preview
    if empty_protection_marker:
        # Its cells can be edited in place, so nothing says that the file can't be edited.
        assert brief["scope"] == "cells"
        assert "edit_blockers" not in result["content"]


@pytest.mark.parametrize("format_name", ["docx", "xlsx", "pptx"])
def test_the_guide_for_editing_a_file_reaches_the_model_whole(tmp_path, format_name):
    from alysis_code.compaction.settings import CompactionSettings

    tool = tools_for(tmp_path)["document_operation"]
    guide = tool.run({"action": "describe", "format": format_name, "source": f"a.{format_name}"})
    text = json.dumps(guide, ensure_ascii=False, separators=(",", ":"))
    assert len(text) < CompactionSettings().tool_output_offload_threshold_chars
    assert guide["guide"]["edit"] and "create" not in guide["guide"]


def test_an_edit_without_the_version_it_is_for_says_what_is_missing(tmp_path):
    from openpyxl import Workbook

    Workbook().save(tmp_path / "Έξοδα.xlsx")
    (tmp_path / "edit.json").write_text(
        json.dumps({"changes": [{"sheet": "Sheet", "cell": "A1", "value": 1}]})
    )
    arguments = {"action": "edit", "source": "Έξοδα.xlsx", "spec": "edit.json", "output": "b.xlsx"}
    with pytest.raises(ValueError, match="needs expected_source_sha256: copy source_sha256"):
        tools_for(tmp_path)["document_operation"].run(arguments)


@pytest.mark.parametrize(
    "format_name,scope", [("docx", "per paragraph"), ("pptx", "per shape or table cell")]
)
def test_native_inspect_exposes_scope_not_global_editability(tmp_path, format_name, scope):
    tool = tools_for(tmp_path)["document_operation"]
    description = tool.run({"action": "describe", "format": format_name})
    (tmp_path / "request.json").write_text(json.dumps(description["example"]))
    output = f"result.{format_name}"
    tool.run({"action": "create", "format": format_name, "spec": "request.json", "output": output})
    result = tool.run({"action": "inspect", "source": output})
    assert result["edit_feasibility"]["scope"] == scope
    assert "editable" not in result["edit_feasibility"]
    preview = _document_preview(tmp_path, result)
    assert '"edit_feasibility"' in preview
    assert f'"scope":"{scope}"' in preview


@pytest.mark.parametrize("format_name", ["docx", "xlsx", "pptx"])
def test_inspecting_a_file_is_enough_to_change_it(tmp_path, format_name):
    tool = tools_for(tmp_path)["document_operation"]
    example = tool.run({"action": "describe", "format": format_name})["example"]
    source = f"Έξοδα.{format_name}"
    tool.run(
        {"action": "create", "format": format_name, "spec": json.dumps(example), "output": source}
    )
    result = tool.run({"action": "inspect", "source": source})
    recipe = result["edit_feasibility"]["edit"]
    preview = _document_preview(tmp_path, result)
    assert json.dumps(recipe, ensure_ascii=False, separators=(",", ":")) in preview
    assert recipe["spec"]["expected_source_sha256"] == result["source_sha256"]
    # What isn't in the recipe is one call away, and the recipe says so.
    assert "describe with this source" in recipe["call"]


def _long_pdf(path, pages, *, scans=()):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen.canvas import Canvas

    import alysis_code.documents as document_tools

    fonts = Path(document_tools.__file__).parent / "fonts"
    pdfmetrics.registerFont(TTFont("LongPdf", str(fonts / "LiberationSans-Regular.ttf")))
    canvas = Canvas(str(path))
    for number in range(1, pages + 1):
        if number in scans:
            canvas.rect(100, 100, 300, 300, fill=1)
        else:
            canvas.setFont("LongPdf", 9)
            for line in range(40):
                canvas.drawString(
                    40, 800 - 18 * line, f"Σελίδα {number}, άρθρο {line}: clause text"
                )
        canvas.showPage()
    canvas.save()


def test_a_long_pdf_is_read_in_parts_without_losing_a_page(tmp_path):
    _long_pdf(tmp_path / "Σύμβαση.pdf", 137)
    tool = tools_for(tmp_path)["document_operation"]
    call = {"action": "inspect", "source": "Σύμβαση.pdf"}
    seen = []
    result = tool.run(call)
    assert result["page_count"] == 137 and result["first_page"] == 1
    while True:
        for page in result["pages"]:
            assert f"Σελίδα {page['page']}, άρθρο 0:" in page["content"]
            assert f"Σελίδα {page['page']}, άρθρο 39:" in page["content"]
            assert page["truncated"] is False
            seen.append(page["page"])
        if "next_pages" not in result:
            break
        result = tool.run({**call, "pages": result["next_pages"]})
    assert seen == list(range(1, 138))
    assert [page["page"] for page in tool.run({**call, "pages": "120"})["pages"]] == [120]


def test_inspect_names_the_scanned_pages_to_look_at_and_writes_nothing(tmp_path):
    _long_pdf(tmp_path / "scan.pdf", 90, scans=range(1, 90))
    tool = tools_for(tmp_path)["document_operation"]
    result = tool.run({"action": "inspect", "source": "scan.pdf", "pages": "75-90"})
    assert result["look_at"] == list(range(75, 90))
    assert "no_text" not in result["pages"][-1] and result["pages"][0]["no_text"] is True
    assert result["pages"][0]["content"] == ""
    assert [path.name for path in tmp_path.iterdir()] == ["scan.pdf"]


def test_a_scan_with_a_stamp_of_text_is_a_picture_and_a_text_with_a_picture_is_not(tmp_path):
    from PIL import Image
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen.canvas import Canvas

    photo = ImageReader(Image.new("RGB", (60, 80), "gray"))
    canvas = Canvas(str(tmp_path / "mixed.pdf"), pagesize=(595, 842))
    canvas.drawImage(photo, 0, 0, 595, 842)
    canvas.drawString(40, 20, "Scanned with an app")
    canvas.showPage()
    canvas.drawImage(photo, 40, 40, 100, 100)  # a logo on a short page
    canvas.drawString(40, 700, "Thank you")
    canvas.showPage()
    canvas.drawImage(photo, 0, 0, 595, 842)  # a scan whose text was recognised
    for line in range(20):
        canvas.drawString(40, 800 - 20 * line, f"Recognised line {line} of the contract")
    canvas.save()
    tool = tools_for(tmp_path)["document_operation"]
    result = tool.run({"action": "inspect", "source": "mixed.pdf"})
    assert result["look_at"] == [1]
    assert result["pages"][0]["mostly_picture"] is True and "no_text" not in result["pages"][0]
    found = tool.run({"action": "inspect", "source": "mixed.pdf", "find": "thank"})
    assert found["found_on_pages"] == [2] and found["pages_without_text"] == 1


def test_a_crowded_pdf_page_is_read_whole(tmp_path):
    from reportlab.pdfgen.canvas import Canvas

    canvas = Canvas(str(tmp_path / "wide.pdf"), pagesize=(4000, 3000))
    for line in range(290):
        canvas.drawString(20, 2980 - 10 * line, f"row {line}: " + "value " * 12)
    canvas.save()
    page = tools_for(tmp_path)["document_operation"].run(
        {"action": "inspect", "source": "wide.pdf"}
    )["pages"][0]
    assert "row 289:" in page["content"] and page["truncated"] is False


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"pages": "3-9"}, "has 2 pages, so it has no page 3"),
        ({"pages": "0"}, "1-based"),
        ({"pages": "last"}, "one page or a range"),
        ({"action": "edit", "output": "b.pdf"}, "Required fields: spec"),
        ({"source": "locked.pdf"}, "protected with a password"),
        ({"source": "cut.pdf"}, "damaged or incomplete"),
    ],
)
def test_a_pdf_that_cannot_be_read_as_asked_says_why(tmp_path, changes, message):
    from reportlab.pdfgen.canvas import Canvas

    _long_pdf(tmp_path / "two.pdf", 2)
    (tmp_path / "cut.pdf").write_bytes((tmp_path / "two.pdf").read_bytes()[:300])
    canvas = Canvas(str(tmp_path / "locked.pdf"), encrypt="κωδικός")
    canvas.drawString(50, 700, "text")
    canvas.save()
    with pytest.raises((ValueError, AgentRuntimeError), match=message):
        tools_for(tmp_path)["document_operation"].run(
            {"action": "inspect", "source": "two.pdf", **changes}
        )


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        ("μισθοί.xlsx", compound_file("EncryptionInfo", "EncryptedPackage"), "with a password"),
        ("παλιό.docx", compound_file("WordDocument"), "an older or password-protected Office file"),
        ("σάρωση.docx", b"%PDF-1.7 text", "is a PDF document, not the Office format"),
        ("notes.docx", "Απλό κείμενο".encode(), "is plain text, not the Office format"),
        ("half.pptx", b"PK\x03\x04" + b"x" * 400, "damaged or incomplete"),
        ("empty.docx", b"", "is empty"),
    ],
    ids=["protected", "older", "pdf", "text", "damaged", "empty"],
)
def test_a_file_that_is_not_the_office_file_it_says_is_explained(tmp_path, name, data, message):
    (tmp_path / name).write_bytes(data)
    with pytest.raises(ValueError, match=message):
        tools_for(tmp_path)["document_operation"].run({"action": "inspect", "source": name})


def test_a_part_that_is_too_large_is_not_called_encrypted(tmp_path):
    with zipfile.ZipFile(tmp_path / "επιστολή.docx", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", bytes(21 * 2**20))
    with pytest.raises(ValueError, match="document.xml is 21 MB") as refusal:
        tools_for(tmp_path)["document_operation"].run(
            {"action": "inspect", "source": "επιστολή.docx"}
        )
    assert "ncrypted" not in str(refusal.value)


@pytest.mark.parametrize("words", ["Put 66 into B2", "Βάλε 66 στο κελί B2. " * 40])
@pytest.mark.parametrize("name", ["prices.xlsx", "letter.docx", "deck.pptx", "scan.pdf"])
def test_a_request_in_plain_words_is_told_the_form_not_taken_for_a_file(tmp_path, name, words):
    (tmp_path / name).write_bytes(b"x")
    tool = tools_for(tmp_path)["document_operation"]
    call = {"source": name, "format": Path(name).suffix[1:], "spec": words}
    with pytest.raises(ValueError, match="neither JSON nor a file.*describe"):
        tool.run({**call, "action": "edit", "output": "new" + Path(name).suffix})
    assert "edit" in json.dumps(tool.run({**call, "action": "describe"}))
    with pytest.raises(ValueError, match="stay inside the workspace"):
        tool.run({**call, "action": "edit", "output": "new" + name, "spec": "../x.json"})


def test_a_change_takes_its_spec_as_text_and_leaves_no_file_behind(tmp_path):
    surface = Surface()
    workbook = Workbook()
    workbook.active.append(["Δωμάτιο", "Τιμή"])
    workbook.active.append([1, 60])
    workbook.save(tmp_path / "Τιμές.xlsx")
    tool = tools_for(tmp_path, surface=surface, mode="review")["document_operation"]
    digest = tool.run({"action": "inspect", "source": "Τιμές.xlsx"})["source_sha256"]
    change = {"sheet": "Sheet", "cell": "B2", "value": 66}
    call = {"action": "edit", "source": "Τιμές.xlsx", "output": "Νέες τιμές.xlsx"}
    spec = json.dumps({"expected_source_sha256": digest, "changes": [change]}, ensure_ascii=False)
    tool.run({**call, "spec": f"\n{spec}"})
    assert load_workbook(tmp_path / "Νέες τιμές.xlsx").active["B2"].value == 66
    assert sorted(path.name for path in tmp_path.glob("*.*")) == ["Νέες τιμές.xlsx", "Τιμές.xlsx"]
    assert [request.files for request in surface.requests] == [["Νέες τιμές.xlsx"]]
    with pytest.raises(ValueError, match="duplicate keys"):
        tool.run({**call, "output": "b.xlsx", "spec": '{"changes": [], "changes": []}'})
    with pytest.raises(ValueError, match=r"text ends\. There changes is not closed yet"):
        tool.run({**call, "output": "b.xlsx", "spec": '{"changes": ['})


@pytest.mark.parametrize(
    ("text", "said"),
    [
        (  # One closing brace too few, noticed only at the next change.
            '{"changes": [{"add_sheet": {"name": "Größe {1", "rows": [["a\\"]"]]}, {"sheet": "x"}]}',
            ["""before '{"sheet": "x"}]}'""", "There changes[0] is not closed yet."],
        ),
        ('{"cells": {"B2": 1, "B3" 2}}', ["after '", "before '2}}'", "There cells is not"]),
        ('{"rows": [[1, 2], [3, "έ\x00"]]}', ["Invalid control character after", "rows[1] is"]),
        ('{"changes": []}]', ["Extra data after '{\"changes\": []}', before ']'."]),
    ],
)
def test_a_broken_request_says_where_it_breaks(text, said):
    from alysis_code.office.__main__ import _parsed_spec

    with pytest.raises(ValueError) as refusal:
        _parsed_spec(text.encode())
    message = str(refusal.value)
    assert all(part in message for part in said), message


@pytest.mark.parametrize(
    ("words", "matched", "found"),
    [
        ("καυτιον", "nothing", []),
        ("ΚΑΥΣΙΜΑ", "without accents", ["paragraph:4"]),
        ("Καύσιμα", "as written", ["paragraph:4"]),
        ("οδηγός καύσιμα", "all words, not together", ["paragraph:4"]),
        ("βενζίνη, καύσιμα", "one of the listed words", ["paragraph:4"]),
        ("燃料、καύσιμα", "one of the listed words", ["paragraph:4"]),
        ("βενζίνη,καύσιμα,€", "one of the listed words", ["paragraph:4"]),
        ("βενζίνη;καύσιμα", "one of the listed words", ["paragraph:4"]),
        ("βενζίνη|καύσιμα", "one of the listed words", ["paragraph:4"]),
        ("2024,2025", "one of the listed words", ["paragraph:4"]),
        ("185,50|1,240.00", "nothing", []),
        ("1.240,50", "nothing", []),
    ],
)
def test_words_are_found_in_a_word_file_with_the_paragraphs_beside_them(
    tmp_path, words, matched, found
):
    from docx import Document

    document = Document()
    for text in (
        "Όροι",
        "Άρθρο 1",
        "Γενικά.",
        "Τα καύσιμα του 2025, 50 λίτρα, πληρώνει ο οδηγός.",
        "Άρθρο 2",
        "Τέλος.",
    ):
        document.add_paragraph(text)
    document.save(tmp_path / "όροι.docx")
    tool = tools_for(tmp_path)["document_operation"]
    content = tool.run({"action": "inspect", "source": "όροι.docx", "find": words})["content"]
    assert (content["matched"], content["found_in"]) == (matched, found)
    # The heading before a match is its own paragraph, and an edit needs the locators.
    assert [item["locator"] for item in content["paragraphs"]] == (
        ["paragraph:3", "paragraph:4", "paragraph:5"] if found else []
    )
    assert content["paragraph_count"] == 6


def test_a_long_word_file_says_first_how_to_look_for_one_point(tmp_path):
    from docx import Document

    tool = tools_for(tmp_path)["document_operation"]
    for name, times in (("short.docx", 1), ("long.docx", 60)):
        document = Document()
        for number in range(times):
            document.add_paragraph(f"{number}. " + "Οι δύο πλευρές τηρούν τους όρους. " * 4)
        document.save(tmp_path / name)
    long = tool.run({"action": "inspect", "source": "long.docx"})
    assert next(iter(long)) == "reading"
    assert "60 paragraphs" in long["reading"]
    assert "reading" not in tool.run({"action": "inspect", "source": "short.docx"})
    assert "reading" not in tool.run({"action": "inspect", "source": "long.docx", "find": "όρους"})


def test_a_file_that_is_not_there_is_answered_with_the_names_that_are(tmp_path):
    from docx import Document

    tools = tools_for(tmp_path)
    folder = tmp_path / ".alysis_files" / "d4f17f36"
    folder.mkdir(parents=True)
    Document().save(folder / "Κανονισμός πολυκατοικίας (τ.docx")
    for number in range(12):
        (folder / f"notes {number}.txt").write_text("α", encoding="utf-8")
    wanted = ".alysis_files/d4f17f36/Κανονισμός πολυκατοικίας (τελική έκδοση).docx"
    with pytest.raises(ValueError) as refused:
        tools["document_operation"].run({"action": "inspect", "source": wanted})
    said = str(refused.value)
    assert "It holds: 'Κανονισμός πολυκατοικίας (τ.docx'" in said and "and 5 more" in said
    with pytest.raises(ValueError, match="no folder it could be in"):
        tools["document_operation"].run({"action": "inspect", "source": "Αρχείο/α.docx"})
