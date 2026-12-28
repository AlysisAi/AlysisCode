"""Files with macros and documents that record their changes are edited, and keep both."""

from __future__ import annotations

import io
import json
import zipfile
from argparse import Namespace
from pathlib import Path

import openpyxl
import pytest
from docx import Document
from docx.oxml.ns import qn
from lxml import etree
from pptx import Presentation

from alysis_code.office import office_format, renderer_path
from alysis_code.office.__main__ import run
from alysis_code.office.losses import contents, lost
from alysis_code.office.macros import has_macros, without_macros

needs_office = pytest.mark.skipif(renderer_path() is None, reason="needs LibreOffice")
MAIN = {
    "docm": (
        "word/document.xml",
        "openxmlformats-officedocument.wordprocessingml.document.main",
        "ms-word.document.macroEnabled.main",
    ),
    "xlsm": (
        "xl/workbook.xml",
        "openxmlformats-officedocument.spreadsheetml.sheet.main",
        "ms-excel.sheet.macroEnabled.main",
    ),
    "pptm": (
        "ppt/presentation.xml",
        "openxmlformats-officedocument.presentationml.presentation.main",
        "ms-powerpoint.presentation.macroEnabled.main",
    ),
}


def _with_macros(data: bytes, extension: str) -> bytes:
    main, plain, macro = MAIN[extension]
    folder, name = main.split("/")
    stream = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as old, zipfile.ZipFile(stream, "w") as new:
        for item in old.namelist():
            part = old.read(item)
            if item == "[Content_Types].xml":
                part = part.replace(plain.encode(), macro.encode()).replace(
                    b"</Types>",
                    b'<Default Extension="bin" ContentType="application/vnd.ms-office.vbaProject"/>'
                    b"</Types>",
                )
            elif item == f"{folder}/_rels/{name}.rels":
                part = part.replace(
                    b"</Relationships>",
                    b'<Relationship Id="rIdMacro" Type="http://schemas.microsoft.com/office/2006/'
                    b'relationships/vbaProject" Target="vbaProject.bin"/></Relationships>',
                )
            new.writestr(item, part)
        new.writestr(f"{folder}/vbaProject.bin", b"the person's own program")
    return stream.getvalue()


def _file(folder: Path, extension: str) -> Path:
    stream = io.BytesIO()
    if extension == "docm":
        document = Document()
        document.add_paragraph("Miete 450 Euro")
        document.save(stream)
    elif extension == "xlsm":
        book = openpyxl.Workbook()
        book.active.append(["Miete", 450])
        book.active.append(["Jahr", "=B1*12"])
        book.save(stream)
    else:
        deck = Presentation()
        deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = "Miete 450 Euro"
        deck.save(stream)
    path = folder / f"Μίσθωση.{extension}"
    path.write_bytes(_with_macros(stream.getvalue(), extension))
    return path


def _call(root: Path, command: str, **options):
    return run(Namespace(workspace=str(root), command=command, **options))


def _edit(root: Path, source: Path, changes: dict, output: str) -> dict:
    spec = {**changes, "expected_source_sha256": _inspect(root, source)["source_sha256"]}
    return _call(root, "edit", source=source.name, spec=json.dumps(spec), output=output)


def _inspect(root: Path, source: Path) -> dict:
    return _call(root, "inspect", source=source.name)


def _change(root: Path, source: Path) -> dict:
    content = _inspect(root, source)["content"]
    if source.suffix == ".xlsm":
        sheet = openpyxl.load_workbook(source).sheetnames[0]
        return {"changes": [{"sheet": sheet, "cell": "B1", "value": 480}]}
    if source.suffix == ".pptm":
        shape = content["slides"][0]["shapes"][0]
        place = {"slide": 1, "shape_id": shape["shape_id"]}
        return {
            "edits": [
                {**place, "expected_text_sha256": shape["text_sha256"], "text": "Miete 480 Euro"}
            ]
        }
    record = next(item for item in content["paragraphs"] if "450" in item["text"])
    place = {"locator": record["locator"], "expected_text_sha256": record["text_sha256"]}
    return {"edits": [{**place, "find": "450", "replace": "480"}]}


@pytest.mark.parametrize("extension", ["docm", "xlsm", "pptm"])
def test_an_edit_keeps_the_macros_and_every_other_part(tmp_path, extension):
    source = _file(tmp_path, extension)
    result = _edit(tmp_path, source, _change(tmp_path, source), f"Neu.{extension}")
    assert result["status"] == "edited"
    before, after = source.read_bytes(), (tmp_path / f"Neu.{extension}").read_bytes()
    of = {"docm": "word", "xlsm": "excel", "pptm": "powerpoint"}[extension]
    assert lost(contents(before, of), contents(after, of), of) == []
    with zipfile.ZipFile(io.BytesIO(before)) as old, zipfile.ZipFile(io.BytesIO(after)) as new:
        changed = {name for name in new.namelist() if old.read(name) != new.read(name)}
        assert set(old.namelist()) == set(new.namelist())
        assert old.testzip() is None and new.testzip() is None
    assert changed <= {MAIN[extension][0], "xl/worksheets/sheet1.xml", "ppt/slides/slide1.xml"}


@pytest.mark.parametrize("extension", ["docm", "xlsm", "pptm"])
def test_an_edit_keeps_the_kind_of_file(tmp_path, extension):
    source = _file(tmp_path, extension)
    with pytest.raises(ValueError, match=rf"document format: \.{extension}"):
        _edit(tmp_path, source, {"edits": []}, f"Neu.{office_format(source)}")


@pytest.mark.parametrize("extension", ["docm", "xlsm", "pptm"])
def test_a_converter_gets_the_file_without_its_macros(tmp_path, extension):
    data = _file(tmp_path, extension).read_bytes()
    plain = without_macros(data)
    with zipfile.ZipFile(io.BytesIO(plain)) as archive:
        assert not has_macros(archive.namelist())
        everything = b"".join(archive.read(name) for name in archive.namelist())
    assert b"vbaProject.bin" not in everything and b"macroEnabled" not in everything
    assert without_macros(plain) is plain


@needs_office
def test_a_workbook_with_macros_is_calculated_and_keeps_them(tmp_path):
    source = _file(tmp_path, "xlsm")
    result = _edit(tmp_path, source, _change(tmp_path, source), "Neu.xlsm")
    assert result["calculation"]["state"] == "passed"
    book = openpyxl.load_workbook(tmp_path / "Neu.xlsm", data_only=True)
    assert book.active["B2"].value == 5760
    with zipfile.ZipFile(tmp_path / "Neu.xlsm") as archive:
        assert archive.read("xl/vbaProject.bin") == b"the person's own program"


# --- documents that record their changes ---------------------------------------


def _contract(folder: Path, *, recording: bool) -> Path:
    document = Document()
    document.add_paragraph("Η πληρωμή γίνεται σε 30 ημέρες.")
    other = document.add_paragraph("Notice: ")
    other._p.append(_marked("del", "three", "delText"))
    other._p.append(_marked("ins", "six", "t"))
    other.add_run(" months.")
    table = document.add_table(rows=2, cols=2)
    for cell, text in zip((c for row in table.rows for c in row.cells), "ABCD", strict=True):
        cell.text = text
    if recording:
        document.settings.element.insert(0, etree.Element(qn("w:trackRevisions")))
    path = folder / "Contract.docx"
    document.save(path)
    return path


def _marked(kind: str, text: str, holder: str):
    mark = etree.Element(
        qn(f"w:{kind}"), {qn("w:id"): "7" if kind == "del" else "8", qn("w:author"): "Mira"}
    )
    node = etree.SubElement(etree.SubElement(mark, qn("w:r")), qn(f"w:{holder}"))
    node.text = text
    return mark


def _body(path: Path):
    with zipfile.ZipFile(path) as archive:
        return etree.fromstring(archive.read("word/document.xml"))


def _marks(root, kind: str, author: str) -> list[str]:
    return [
        "".join(node.text for node in mark.iter(qn("w:t"), qn("w:delText")))
        for mark in root.iter(qn(f"w:{kind}"))
        if mark.get(qn("w:author")) == author and mark.getparent().tag != qn("w:rPr")
    ]


def _texts(path: Path) -> list[str]:
    return [item["text"] for item in _inspect(path.parent, path)["content"]["paragraphs"]]


def _word(source: Path, *edits: dict) -> Path:
    found = {
        item["locator"]: item["text_sha256"]
        for item in _inspect(source.parent, source)["content"]["paragraphs"]
    }
    spec = [
        {
            **edit,
            "expected_text_sha256": found[
                next(
                    edit[key]
                    for key in (
                        "locator",
                        "insert_after",
                        "remove",
                        "remove_row",
                        "insert_row_after",
                    )
                    if key in edit
                )
            ],
        }
        for edit in edits
    ]
    _edit(source.parent, source, {"edits": spec}, "Neu.docx")
    return source.parent / "Neu.docx"


def test_someone_elses_open_changes_dont_lock_the_document(tmp_path):
    source = _contract(tmp_path, recording=False)
    new = _word(
        source,
        {"locator": "paragraph:1", "find": "30", "replace": "45"},
        {"locator": "paragraph:2", "find": "months", "replace": "weeks"},
    )
    assert _texts(new)[:2] == ["Η πληρωμή γίνεται σε 45 ημέρες.", "Notice: six weeks."]
    root = _body(new)
    assert _marks(root, "del", "Mira") == ["three"] and _marks(root, "ins", "Mira") == ["six"]
    # Track Changes is off in this document, so nothing of Alysis's is recorded.
    assert not _marks(root, "ins", "Alysis") and not _marks(root, "del", "Alysis")


def test_where_changes_are_recorded_the_edit_is_recorded_too(tmp_path):
    source = _contract(tmp_path, recording=True)
    new = _word(
        source,
        {"locator": "paragraph:1", "find": "30", "replace": "45"},
        {"locator": "paragraph:2", "find": "x", "replace": "XX", "format": {"bold": True}},
    )
    assert _texts(new)[:2] == ["Η πληρωμή γίνεται σε 45 ημέρες.", "Notice: siXX months."]
    root = _body(new)
    assert _marks(root, "del", "Alysis") == ["30", "x"]
    assert _marks(root, "ins", "Alysis") == ["45", "XX"]
    assert _marks(root, "del", "Mira") == ["three"]
    # The other person's addition stays theirs, and no addition stands inside another.
    assert not root.xpath("//w:ins//w:ins", namespaces={"w": root.nsmap["w"]})
    numbers = [m.get(qn("w:id")) for m in root.iter(qn("w:ins"), qn("w:del"), qn("w:rPrChange"))]
    assert len(set(numbers)) == len(numbers)


def test_paragraphs_rows_and_looks_are_recorded_as_well(tmp_path):
    source = _contract(tmp_path, recording=True)
    new = _word(
        source,
        {"insert_after": "paragraph:2", "text": "Neuer Absatz"},
        {"remove": "paragraph:1"},
        {"locator": "paragraph:3", "format": {"italic": True, "align": "center"}},
        {"insert_row_after": "paragraph:5", "cells": ["E", "F"]},
        {"remove_row": "paragraph:5"},
    )
    root = _body(new)
    assert _texts(new) == ["", "Notice: six months.", "Neuer Absatz", "A", "B", "", "", "E", "F"]
    assert _marks(root, "del", "Alysis")[0] == "Η πληρωμή γίνεται σε 30 ημέρες."
    assert "Neuer Absatz" in _marks(root, "ins", "Alysis")
    rows = root.findall(f".//{qn('w:tr')}")
    assert [
        [mark.tag.rpartition("}")[2] for mark in row.iterfind(f"{qn('w:trPr')}/*")] for row in rows
    ] == [[], ["del"], ["ins"]]
    assert len(list(root.iter(qn("w:rPrChange")))) == 1
    assert len(list(root.iter(qn("w:pPrChange")))) == 1


def test_a_copied_look_is_nobodys_open_change(tmp_path):
    source = _contract(tmp_path, recording=False)
    root_before = len(list(_body(source).iter(qn("w:ins"))))
    new = _word(source, {"insert_after": "paragraph:2", "text": ["Eins", "Zwei"]})
    assert len(list(_body(new).iter(qn("w:ins")))) == root_before
    assert _texts(new)[2:4] == ["Eins", "Zwei"]


def test_removing_a_paragraph_with_an_open_change_needs_the_persons_word(tmp_path):
    source = _contract(tmp_path, recording=False)
    with pytest.raises(ValueError, match="tracked change"):
        _word(source, {"remove": "paragraph:2"})
    assert "Notice: six months." not in _texts(
        _word(source, {"remove": "paragraph:2", "with_contents": True})
    )


def test_only_the_words_that_change_are_written_and_recorded(tmp_path):
    document = Document()
    paragraph = document.add_paragraph()
    paragraph.add_run("Σύνολο:").bold = True
    paragraph.add_run(" 450 ευρώ")
    note = etree.SubElement(paragraph.add_run()._r, qn("w:footnoteReference"))
    note.set(qn("w:id"), "2")
    paragraph.add_run(" τον μήνα, με ")
    paragraph.add_run("έκπτωση").italic = True
    document.settings.element.insert(0, etree.Element(qn("w:trackRevisions")))
    source = tmp_path / "Vertrag.docx"
    document.save(source)
    # The whole paragraph is given anew, as models like to do, across a note and other looks.
    new = _word(
        source,
        {"locator": "paragraph:1", "text": "Σύνολο: 480 ευρώ τον μήνα, με μεγάλη έκπτωση"},
    )
    root = _body(new)
    assert _marks(root, "del", "Alysis") == ["450", "με "]
    assert _marks(root, "ins", "Alysis") == ["480", "με μεγάλη "]
