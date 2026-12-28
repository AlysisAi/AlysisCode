"""Documents and pictures are found by a name typed with plain spaces, quotes or dashes."""

from __future__ import annotations

import hashlib
import json
import os
import unicodedata

import pytest
from docx import Document
from PIL import Image
from pptx import Presentation

from tests.test_document_operations import tools_for

NAMES = [
    ("Liste d’achats.docx", "Liste d'achats.docx"),
    ("Report 10.00.00\u202fAM.docx", "Report 10.00.00 AM.docx"),
    ("Τιμές 2020–2021.docx", "Τιμές 2020-2021.docx"),
    (unicodedata.normalize("NFD", "Für “Zoë”.docx"), 'Für "Zoë".docx'),
]
if os.name == "nt":
    NAMES.pop()  # Windows takes no straight double quotes in a name.


def _word(path, text="Παλιό"):
    document = Document()
    document.add_paragraph(text)
    document.save(path)


def _change(path):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    edits = [{"find": "Παλιό", "replace": "Νέο"}]
    return json.dumps({"expected_source_sha256": digest, "edits": edits})


def _texts(folder):
    return {path.name: Document(path).paragraphs[0].text for path in folder.glob("*.docx")}


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "Bilder\u00a01"
    folder.mkdir()
    return folder


@pytest.mark.parametrize(("stored", "asked"), NAMES)
def test_a_document_is_read_and_changed_in_place(tmp_path, folder, stored, asked):
    _word(folder / stored)
    tool, path = tools_for(tmp_path)["document_operation"], f"Bilder 1/{asked}"
    assert "Παλιό" in json.dumps(tool.run({"action": "read", "source": path}), ensure_ascii=False)
    spec = _change(folder / stored)
    tool.run({"action": "edit", "source": path, "spec": spec, "output": path})
    assert _texts(folder) == {stored: "Νέο"}


@pytest.mark.parametrize(("stored", "asked"), NAMES[:3])
def test_a_new_name_is_not_taken_for_one_it_resembles(tmp_path, folder, stored, asked):
    _word(folder / stored, "Άλλο")
    _word(folder / "a.docx")
    tool = tools_for(tmp_path)["document_operation"]
    spec = _change(folder / "a.docx")
    tool.run(
        {
            "action": "edit",
            "source": "Bilder 1/a.docx",
            "spec": spec,
            "output": f"Bilder 1/{asked}",
        }
    )
    assert _texts(folder) == {stored: "Άλλο", "a.docx": "Παλιό", asked: "Νέο"}


def test_two_names_that_fit_are_not_guessed(tmp_path):
    for name in ("d’été.docx", "d‘été.docx"):
        _word(tmp_path / name)
    tool = tools_for(tmp_path)["document_operation"]
    with pytest.raises(Exception, match="There is no"):
        tool.run({"action": "read", "source": "d'été.docx"})


@pytest.mark.parametrize("kind", ["docx", "pptx"])
def test_a_picture_with_such_a_name_goes_into_a_new_file(tmp_path, folder, kind):
    Image.new("RGB", (40, 30), "red").save(folder / "Screenshot 10.00.00\u202fAM.png")
    path = "Bilder 1/Screenshot 10.00.00 AM.png"
    if kind == "docx":
        spec = {"blocks": [{"kind": "image", "path": path}]}
    else:
        box = {"x": 1, "y": 1, "width": 2, "height": 2}
        spec = {"slides": [{"elements": [{"type": "image", "path": path, **box}]}]}
    tools_for(tmp_path)["document_operation"].run(
        {"action": "create", "spec": json.dumps(spec), "output": f"new.{kind}", "format": kind}
    )
    if kind == "docx":
        assert len(Document(tmp_path / "new.docx").inline_shapes) == 1
    else:
        [shape] = Presentation(tmp_path / "new.pptx").slides[0].shapes
        assert shape.image.content_type == "image/png"
