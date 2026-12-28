"""After writing a document the model learns how it went, not its own text once more."""

import json

import pytest

from alysis_code.office import renderer_path
from alysis_code.office.operations import written_result
from alysis_code.tools.registry import get_builtin_tool_metadata
from tests.test_document_operations import tools_for


def shown(result):
    return json.dumps(result, ensure_ascii=False)


def orders(count, formula="=B{row}*C{row}"):
    rows = [["Προϊόν", "Τεμάχια", "Τιμή", "Αξία"]]
    rows += [
        ["Καρέκλα", 2, 45.5, {"formula": formula.format(row=row)}] for row in range(2, count + 2)
    ]
    total = {"formula": f"=SUM(Παραγγελίες!D2:D{count + 1})"}
    return {
        "sheets": [
            {"name": "Παραγγελίες", "header_row": True, "rows": rows},
            {"name": "Σύνολα", "rows": [["Σύνολο", total]]},
        ]
    }


def create(tool, spec, output, format_name="xlsx"):
    return tool.run(
        {
            "action": "create",
            "format": format_name,
            "spec": json.dumps(spec, ensure_ascii=False),
            "output": output,
        }
    )


@pytest.mark.skipif(renderer_path() is None, reason="needs LibreOffice to calculate")
def test_a_long_workbooks_result_says_whether_its_formulas_work(tmp_path):
    tool = tools_for(tmp_path)["document_operation"]
    result = create(tool, orders(200), "Πωλήσεις.xlsx")
    assert len(shown(result)) < 6_000  # Whole for the model at any setting it is likely to have.
    calculation = result["calculation"]
    assert (calculation["state"], calculation["error_count"]) == ("passed", 0)
    assert float(calculation["results"]["Σύνολα"]["B1"]) == 200 * 91
    assert "more_results" in calculation
    assert [(sheet["name"], sheet["rows"]) for sheet in result["sheets"]] == [
        ("Παραγγελίες", 201),
        ("Σύνολα", 1),
    ]
    assert "content" not in result


@pytest.mark.skipif(renderer_path() is None, reason="needs LibreOffice to calculate")
def test_formulas_that_fail_are_named(tmp_path):
    tool = tools_for(tmp_path)["document_operation"]
    result = create(tool, orders(3, formula="=B{row}/0"), "Λάθος.xlsx")
    assert result["calculation"]["state"] == "failed"
    assert result["calculation"]["errors"]


@pytest.mark.skipif(renderer_path() is None, reason="needs LibreOffice to calculate")
def test_a_recalculation_tells_its_results_once(tmp_path):
    tool = tools_for(tmp_path)["document_operation"]
    create(tool, orders(5), "Πωλήσεις.xlsx")
    result = tool.run(
        {"action": "recalculate", "source": "Πωλήσεις.xlsx", "output": "Πωλήσεις.xlsx"}
    )
    assert float(result["calculation"]["results"]["Σύνολα"]["B1"]) == 455
    assert "details" not in result and shown(result).count('"results"') == 1


@pytest.mark.parametrize("format_name", ["docx", "pptx"])
def test_a_written_document_is_not_read_out_again(tmp_path, format_name):
    tool = tools_for(tmp_path)["document_operation"]
    line = "Ένα κείμενο που το έγραψε το μοντέλο."
    if format_name == "docx":
        spec = {"blocks": [{"kind": "paragraph", "text": line}] * 200}
    else:
        spec = tool.run({"action": "describe", "format": "pptx"})["example"]
    result = create(tool, spec, f"Αναφορά.{format_name}", format_name)
    assert result["status"] == "created" and result["sha256"]
    assert line not in shown(result) and len(shown(result)) < 6_000
    # What a later edit needs comes from an inspection, as before.
    assert tool.run({"action": "inspect", "source": f"Αναφορά.{format_name}"})["content"]


def test_what_the_check_noticed_stays_and_an_unknown_result_is_left_alone():
    noticed = {"count": 1, "examples": [{"sheet": "Τιμές", "cell": "A1"}]}
    result = {
        "status": "created",
        "format": "xlsx",
        "output": "a.xlsx",
        "sha256": "0",
        "source_sha256": None,
        "details": {},
        "content": {"heading_fit": noticed, "header_contrast": {"count": 0}, "sheets": []},
        "next": "Check it.",
    }
    assert written_result(result) == {
        "status": "created",
        "format": "xlsx",
        "output": "a.xlsx",
        "sha256": "0",
        "heading_fit": noticed,
        "next": "Check it.",
    }
    read = {"status": "inspected", "format": "pdf", "pages": []}
    assert written_result(read) is read


def test_what_is_ready_here_and_every_guide_reach_the_model_whole(tmp_path):
    tools = tools_for(tmp_path)

    def fits(name, result):
        return len(shown(result)) <= get_builtin_tool_metadata(name).whole_result_max_chars

    assert fits("capability_status", tools["capability_status"].run({}))
    for format_name in ("docx", "xlsx", "pptx", "pdf"):
        guide = tools["document_operation"].run({"action": "describe", "format": format_name})
        assert fits("document_operation", guide), format_name
