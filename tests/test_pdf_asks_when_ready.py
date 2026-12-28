"""The person is asked about a PDF or an extracted file once it is ready, not about failed tries."""

from __future__ import annotations

import json
import zipfile

import pytest

pytest.importorskip("pypdf")

from docx import Document
from openpyxl import Workbook
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from alysis_code.office.operations import run_operation
from alysis_code.office.rendering import renderer_path

needs_renderer = pytest.mark.skipif(renderer_path() is None, reason="needs LibreOffice")


@pytest.fixture
def folder(tmp_path):
    canvas = Canvas(str(tmp_path / "Mietvertrag.pdf"))
    for row in range(8):
        canvas.drawString(72, 760 - 20 * row, f"{row + 1:02}.03.2026")
        canvas.drawString(300, 760 - 20 * row, "1.240,00")
    canvas.save()
    (tmp_path / "σχέδιο.md").write_text("# Σχέδιο\n\nΓεια σας.", encoding="utf-8")
    letter = Document()
    letter.add_paragraph("Guten Tag")
    letter.save(tmp_path / "Brief.docx")
    return tmp_path


def call(folder, guard, **arguments):
    if "spec" in arguments:
        arguments["spec"] = json.dumps(arguments["spec"])
    return run_operation(folder, arguments, read_guard=str, write_guard=guard)


def names(folder):
    return sorted(path.name for path in folder.iterdir())


EDIT = {
    "action": "edit",
    "source": "Mietvertrag.pdf",
    "spec": {"edits": [{"stamp": "ΑΝΤΙΓΡΑΦΟ"}]},
    "output": "νέο.pdf",
}
JOIN = {
    "action": "create",
    "format": "pdf",
    "sources": [{"path": "Mietvertrag.pdf"}],
    "output": "νέο.pdf",
}
WRITE = {"action": "create", "format": "pdf", "source": "σχέδιο.md", "output": "νέο.pdf"}
CONVERT = {"action": "create", "format": "pdf", "source": "Brief.docx", "output": "νέο.pdf"}
TO_EXCEL = {
    "action": "create",
    "format": "xlsx",
    "source": "Mietvertrag.pdf",
    "output": "νέο.xlsx",
}
WAYS = [
    pytest.param(EDIT, id="change"),
    pytest.param(JOIN, id="join"),
    pytest.param(WRITE, id="write"),
    pytest.param(CONVERT, id="convert", marks=needs_renderer),
    pytest.param(TO_EXCEL, id="to-excel"),
]


@pytest.mark.parametrize("request_", WAYS)
def test_the_question_comes_when_the_file_is_ready_and_no_copy_lies_there(folder, request_):
    before, asked = names(folder), []

    def guard(path):
        assert names(folder) == before
        asked.append(path)

    result = call(folder, guard, **request_)
    assert asked[0] == request_["output"]
    assert all(path.startswith("Task reviews/") for path in asked[1:])
    assert (folder / request_["output"]).stat().st_size
    for page in result.get("pages", ()):
        assert (folder / page["image"]).is_file()
    assert not [name for name in names(folder) if name.startswith(".")]


@pytest.mark.parametrize("request_", WAYS)
def test_a_no_leaves_nothing(folder, request_):
    before = names(folder)

    def guard(_path):
        raise PermissionError("No")

    with pytest.raises(PermissionError):
        call(folder, guard, **request_)
    assert names(folder) == before


@pytest.mark.parametrize("request_", WAYS)
def test_a_file_changed_while_the_question_stood_is_not_used_in_its_old_state(folder, request_):
    source = folder / (request_.get("source") or request_["sources"][0]["path"])
    before = names(folder)

    def guard(_path):
        source.write_bytes(source.read_bytes() + b"\n")

    with pytest.raises(ValueError, match="changed meanwhile"):
        call(folder, guard, **request_)
    assert names(folder) == before


@pytest.mark.parametrize(
    "request_",
    [
        {**EDIT, "spec": {"edits": [{"paint": "red"}]}},
        {**EDIT, "spec": {"edits": [{"write": "Anna", "page": 1, "after": "Όνομα:"}]}},
        {**EDIT, "spec": {"edits": [{"keep": "7"}]}},
        {**JOIN, "sources": [{"path": "Mietvertrag.pdf", "pages": "4"}]},
        {**TO_EXCEL, "pages": "9"},
    ],
    ids=["unknown-edit", "words-not-there", "no-such-page", "join-no-such-page", "excel-no-page"],
)
def test_a_request_that_cannot_be_met_asks_nobody(folder, request_):
    asked, before = [], names(folder)
    with pytest.raises(ValueError):
        call(folder, asked.append, **request_)
    assert not asked
    assert names(folder) == before


def test_a_pdf_changed_in_place_keeps_what_the_person_did_meanwhile(folder):
    source = folder / "Mietvertrag.pdf"

    def guard(_path):
        canvas = Canvas(str(source))
        canvas.drawString(72, 700, "Mine")
        canvas.save()

    with pytest.raises(ValueError, match="changed meanwhile"):
        call(folder, guard, **{**EDIT, "output": "Mietvertrag.pdf"})
    assert "Mine" in PdfReader(source).pages[0].extract_text()


@pytest.mark.parametrize(
    ("wrong", "right"),
    [
        (
            {"action": "inspect", "source": "Έξοδα.xlsx", "cells": "Φύλλο!A1:B2"},
            {"cells": "Έξοδα!A1:B2"},
        ),
        ({"action": "extract", "source": "all.zip", "inside": "missing.csv"}, {"inside": "a.csv"}),
    ],
    ids=["cells-as-csv", "file-out-of-an-archive"],
)
def test_other_files_are_asked_about_once_what_they_hold_is_found(folder, wrong, right):
    book = Workbook()
    book.active.title = "Έξοδα"
    book.active.append(["Ενοίκιο", 650])
    book.save(folder / "Έξοδα.xlsx")
    with zipfile.ZipFile(folder / "all.zip", "w") as archive:
        archive.writestr("a.csv", "1,2\n")
    asked = []
    with pytest.raises(ValueError):
        call(folder, asked.append, **wrong, output="new.csv")
    assert not asked and not (folder / "new.csv").exists()

    def refused(_path):
        raise PermissionError("No")

    with pytest.raises(PermissionError):
        call(folder, refused, **{**wrong, **right}, output="new.csv")
    assert not (folder / "new.csv").exists()
    call(folder, asked.append, **{**wrong, **right}, output="new.csv")
    assert asked == ["new.csv"]
    assert (folder / "new.csv").read_text(encoding="utf-8").strip()
