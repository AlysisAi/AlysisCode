"""Saving an existing Word, Excel or PowerPoint file as a PDF keeps the look of the file."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook
from pptx import Presentation

from alysis_code.office import FORMATS, renderer_path, rendering
from tests.test_document_operations import tools_for

TEXT = {"docx": "Angebot für Müller", "xlsx": "Προσφορά Ιουνίου", "pptx": "Offre d'été"}


def office_file(folder: Path, format_name: str) -> Path:
    path = folder / f"Προσφορά 1.{format_name}"
    text = TEXT[format_name]
    if format_name == "docx":
        document = Document()
        document.add_heading(text)
        document.save(path)
    elif format_name == "xlsx":
        workbook = Workbook()
        workbook.active["A1"] = text
        workbook.save(path)
    else:
        deck = Presentation()
        deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = text
        deck.save(path)
    return path


@pytest.fixture
def converter(monkeypatch):
    """A stand-in for LibreOffice, which not every computer that runs the tests has."""
    from reportlab.pdfgen import canvas

    converted = []

    def convert(executable, source, destination, profile, **options):
        converted.append(source.read_bytes())
        page = canvas.Canvas(str(destination / (source.stem + ".pdf")))
        page.drawString(72, 720, "converted")
        page.save()

    monkeypatch.setattr(rendering, "renderer_path", lambda: Path("soffice"))
    monkeypatch.setattr(rendering, "_convert", convert)
    return converted


@pytest.mark.parametrize("format_name", list(FORMATS))
def test_the_file_itself_is_converted(tmp_path, converter, format_name):
    source = office_file(tmp_path, format_name)
    before = source.read_bytes()

    result = tools_for(tmp_path)["document_operation"].run(
        {"action": "create", "format": "pdf", "source": source.name, "output": "Για/αποστολή.pdf"}
    )

    assert converter == [before] and source.read_bytes() == before
    assert result["status"] == "created"
    assert Path(result["pdf"]) == Path("Για/αποστολή.pdf")
    assert result["editable_source"] == source.name
    assert result["source_sha256"] == hashlib.sha256(before).hexdigest()
    assert (tmp_path / result["pdf"]).read_bytes().startswith(b"%PDF")
    assert [(tmp_path / page["image"]).is_file() for page in result["pages"]] == [True]
    assert not list(tmp_path.glob(".alysis-*"))


@pytest.mark.skipif(renderer_path() is None, reason="LibreOffice is not installed")
@pytest.mark.parametrize("format_name", list(FORMATS))
def test_the_pdf_holds_what_the_file_shows(tmp_path, format_name):
    source = office_file(tmp_path, format_name)
    tool = tools_for(tmp_path)["document_operation"]
    tool.run({"action": "create", "format": "pdf", "source": source.name, "output": "out.pdf"})
    read = tool.run({"action": "inspect", "source": "out.pdf"})
    assert TEXT[format_name] in json.dumps(read, ensure_ascii=False)


def test_without_a_converter_nothing_is_written_and_the_reason_is_given(tmp_path, monkeypatch):
    monkeypatch.setattr(rendering, "renderer_path", lambda: None)
    source = office_file(tmp_path, "docx")
    with pytest.raises(ValueError, match="LibreOffice"):
        tools_for(tmp_path)["document_operation"].run(
            {"action": "create", "format": "pdf", "source": source.name, "output": "out.pdf"}
        )
    assert not (tmp_path / "out.pdf").exists()


def test_an_existing_pdf_is_never_replaced(tmp_path, converter):
    source = office_file(tmp_path, "docx")
    (tmp_path / "out.pdf").write_bytes(b"earlier")
    with pytest.raises(ValueError, match="left as it is"):
        tools_for(tmp_path)["document_operation"].run(
            {"action": "create", "format": "pdf", "source": source.name, "output": "out.pdf"}
        )
    assert (tmp_path / "out.pdf").read_bytes() == b"earlier" and not converter


@pytest.mark.parametrize(
    "change, reason",
    [({"output": "out.docx"}, ".pdf"), ({"title": "Τίτλος"}, "title")],
)
def test_a_call_that_does_not_fit_is_refused(tmp_path, converter, change, reason):
    source = office_file(tmp_path, "docx")
    call = {"action": "create", "format": "pdf", "source": source.name, "output": "out.pdf"}
    with pytest.raises(ValueError, match=reason):
        tools_for(tmp_path)["document_operation"].run(call | change)
    assert not converter and not (tmp_path / "out.pdf").exists()


@pytest.mark.parametrize("found, state", [("soffice", "configured"), (None, "unavailable")])
def test_the_guide_names_the_way_and_whether_it_works_here(tmp_path, monkeypatch, found, state):
    monkeypatch.setattr("alysis_code.office.renderer_path", lambda: found and Path(found))
    guide = tools_for(tmp_path)["document_operation"].run({"action": "describe", "format": "pdf"})
    way = guide["guide"]["from_office_file"]
    assert way["state"] == state
    assert way["example"]["source"].endswith(".docx")
