"""Office's Strict Open XML saves: owls read them, Work says which copy to make."""

import io
import re
import zipfile

import docx
import openpyxl
import pptx
import pytest

from alysis_code.bots import documents
from tests.test_bots_documents import read
from tests.test_document_operations import tools_for


def strict(data: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(out, "w") as target:
        for name in source.namelist():
            part = source.read(name)
            if name.endswith((".xml", ".rels")):
                part = re.sub(
                    rb"http://schemas\.openxmlformats\.org/"
                    rb"(officeDocument|wordprocessingml|spreadsheetml|presentationml|drawingml)/2006/",
                    rb"http://purl.oclc.org/ooxml/\1/",
                    part,
                )
            target.writestr(name, part)
    return out.getvalue()


def _saved(document) -> bytes:
    out = io.BytesIO()
    document.save(out)
    return strict(out.getvalue())


@pytest.fixture(params=["docx", "xlsx", "pptx"])
def file(request):
    text = "Μισθοδοσία 給与"
    if request.param == "docx":
        document = docx.Document()
        document.add_paragraph(text)
    elif request.param == "xlsx":
        document = openpyxl.Workbook()
        document.active.append([text, 12.5])
    else:
        document = pptx.Presentation()
        slide = document.slides.add_slide(document.slide_layouts[5])
        slide.shapes.title.text = text
    return f"αρχείο.{request.param}", _saved(document), text


def test_owls_read_a_strict_file(file):
    name, data, text = file
    assert documents.office_kind(data) == name.rpartition(".")[2]
    assert text in read(name, data)["content"]


def test_work_says_which_copy_can_be_read(tmp_path, file):
    name, data, _ = file
    (tmp_path / name).write_bytes(data)
    with pytest.raises(ValueError, match="Strict Open XML"):
        tools_for(tmp_path)["document_operation"].run({"action": "inspect", "source": name})
