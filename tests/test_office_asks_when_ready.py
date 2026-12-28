"""The person is asked about a changed Office file once it is made, not about each failed try."""

from __future__ import annotations

import hashlib
import json

import pytest
from docx import Document
from openpyxl import load_workbook

from alysis_code.office.operations import run_operation


@pytest.fixture
def contract(tmp_path):
    document = Document()
    document.add_paragraph("Η μίσθωση είναι 1.240 € τον μήνα.")
    document.save(tmp_path / "Μισθωτήριο.docx")
    return tmp_path


def _call(folder, spec, guard, output="νέο.docx", **more):
    source = folder / "Μισθωτήριο.docx"
    spec = {"expected_source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()} | spec
    arguments = {"action": "edit", "source": source.name, "spec": json.dumps(spec)}
    return run_operation(
        folder, arguments | {"output": output} | more, read_guard=str, write_guard=guard
    )


GOOD = {
    "locator": "paragraph:1",
    "expected_text_sha256": hashlib.sha256(
        "Η μίσθωση είναι 1.240 € τον μήνα.".encode()
    ).hexdigest(),
    "find": "1.240 €",
    "replace": "1.250 €",
}


@pytest.mark.parametrize(
    "spec",
    [
        {"edits": [{"op": "replace", "target": "1.240 €", "replacement": "1.250 €"}]},
        {"edits": [{**GOOD, "find": "1.310 €"}]},
        {"edits": [GOOD], "expected_source_sha256": "0" * 64},
    ],
    ids=["unknown-fields", "words-not-there", "older-version"],
)
def test_a_change_that_cannot_be_made_asks_nobody(contract, spec):
    asked = []
    with pytest.raises(ValueError):
        _call(contract, spec, asked.append)
    assert not asked
    assert [path.name for path in contract.iterdir()] == ["Μισθωτήριο.docx"]


def test_the_question_comes_before_the_file_and_leaves_no_copy_meanwhile(contract):
    there = []

    def guard(path):
        there.append((path, sorted(entry.name for entry in contract.iterdir())))

    _call(contract, {"edits": [GOOD]}, guard)
    assert there == [("νέο.docx", ["Μισθωτήριο.docx"])]
    text = Document(contract / "νέο.docx").paragraphs[0].text
    assert text == "Η μίσθωση είναι 1.250 € τον μήνα."


def test_a_no_writes_nothing(contract):
    def guard(_path):
        raise PermissionError("No")

    with pytest.raises(PermissionError):
        _call(contract, {"edits": [GOOD]}, guard)
    assert [path.name for path in contract.iterdir()] == ["Μισθωτήριο.docx"]


@pytest.mark.parametrize("output", ["νέο.docx", "Μισθωτήριο.docx"], ids=["copy", "in-place"])
def test_a_file_the_person_changed_while_the_question_stood_stays(contract, output):
    def guard(_path):
        document = Document(contract / "Μισθωτήριο.docx")
        document.add_paragraph("Δικό μου")
        document.save(contract / "Μισθωτήριο.docx")

    with pytest.raises(ValueError, match="changed"):
        _call(contract, {"edits": [GOOD]}, guard, output=output)
    assert [p.text for p in Document(contract / "Μισθωτήριο.docx").paragraphs][-1] == "Δικό μου"
    assert not (contract / "νέο.docx").exists()


def test_a_new_workbook_is_asked_about_once_its_request_is_right(tmp_path):
    asked = []

    def create(spec):
        arguments = {"action": "create", "format": "xlsx", "output": "έξοδα.xlsx"}
        return run_operation(
            tmp_path,
            arguments | {"spec": json.dumps(spec)},
            read_guard=str,
            write_guard=asked.append,
        )

    with pytest.raises(ValueError):
        create({"sheets": [{"title": "Έξοδα"}]})
    assert not asked
    create({"sheets": [{"name": "Έξοδα", "rows": [["Ενοίκιο", 650]]}]})
    assert asked == ["έξοδα.xlsx"]
    assert load_workbook(tmp_path / "έξοδα.xlsx")["Έξοδα"]["B1"].value == 650
