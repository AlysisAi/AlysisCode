"""Adding, removing and moving parts of existing Word, Excel and PowerPoint files."""

from __future__ import annotations

import hashlib
import io
import re
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree
from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.table import Table
from PIL import Image
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches

from alysis_code.office import edit_review, package_parts, sheets, slides, word


def _texts(path: Path) -> list[list[str]]:
    return [
        [shape.text_frame.text for shape in slide.shapes if shape.has_text_frame]
        for slide in Presentation(str(path)).slides
    ]


def _deck(path: Path, titles: list[str], order: list[int] | None = None) -> dict:
    deck = Presentation()
    for title in titles:
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = title
        slide.placeholders[1].text = f"κείμενο {title}"
    if order:
        ids = deck.slides._sldIdLst
        entries = list(ids)
        for index in order:
            ids.append(entries[index])
    deck.save(str(path))
    return slides.inspect(path)


def _edit(path: Path, edits: list[dict], output: str = "new.pptx") -> dict:
    spec = {
        "expected_source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "edits": edits,
    }
    return slides.edit(path, spec, path.with_name(output), path.parent)


def test_an_edit_reaches_its_own_slide_in_a_deck_whose_slides_were_moved(tmp_path: Path) -> None:
    source = tmp_path / "deck.pptx"
    before = _deck(source, ["Α", "第二", "C"], order=[2, 0, 1])
    title = before["slides"][0]["shapes"][0]
    assert title["text"] == "C"
    _edit(
        source,
        [
            {
                "slide": 1,
                "shape_id": title["shape_id"],
                "expected_text_sha256": title["text_sha256"],
                "text": "Changed",
            }
        ],
    )
    assert _texts(tmp_path / "new.pptx") == [
        ["Changed", "κείμενο C"],
        ["Α", "κείμενο Α"],
        ["第二", "κείμενο 第二"],
    ]


@pytest.mark.parametrize("order", [None, [2, 0, 1]])
def test_slides_are_added_moved_and_removed_by_their_inspected_numbers(tmp_path, order) -> None:
    source = tmp_path / "deck.pptx"
    before = _deck(source, ["A", "B", "Γ"], order=order)
    names = [slide["shapes"][0]["text"] for slide in before["slides"]]
    ids = [shape["shape_id"] for shape in before["slides"][1]["shapes"]]
    result = _edit(
        source,
        [
            {
                "add_slide": {
                    "after": 2,
                    "copy_of": 2,
                    "texts": [
                        {"shape_id": ids[0], "text": "Κίνδυνοι"},
                        {"shape_id": ids[1], "text": ["Καθυστερήσεις", "Ισοτιμία"]},
                    ],
                }
            },
            {"add_slide": {"after": 2, "texts": [{"shape_id": ids[0], "text": "風險"}]}},
            {"move_slide": {"slide": 3, "after": 0}},
            {"remove_slide": 1},
        ],
    )
    assert _texts(tmp_path / "new.pptx") == [
        [names[2], f"κείμενο {names[2]}"],
        [names[1], f"κείμενο {names[1]}"],
        ["Κίνδυνοι", "Καθυστερήσεις\nΙσοτιμία"],
        ["風險", f"κείμενο {names[1]}"],
    ]
    assert result["added_slides"][1]["kept_texts"] == [
        {"shape_id": ids[1], "text": f"κείμενο {names[1]}"}
    ]
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(tmp_path / "new.pptx") as new:
        assert len(new.namelist()) == len(set(new.namelist()))
        listed = new.read("[Content_Types].xml").decode()
        for name in new.namelist():
            if name.startswith("ppt/slides/slide"):
                assert f'"/{name}"' in listed
            elif name in old.namelist() and "presentation.xml" not in name and name[0] != "[":
                assert new.read(name) == old.read(name)


def test_a_slide_change_written_in_the_wrong_place_is_told_where_it_goes(tmp_path: Path) -> None:
    source = tmp_path / "deck.pptx"
    before = _deck(source, ["A", "Κίνδυνοι"])
    base = {"expected_source_sha256": before["source_sha256"]}
    change = {"after": 1}
    for spec, message in (
        ({**base, "edits": [], "add_slide": change}, "entries of the edits list"),
        ({**base, "slides": {"add_slide": change}}, "Allowed: edits, expected_source_sha256"),
        ({**base, "edits": [{"action": "add_slide", **change}]}, "without an action field"),
    ):
        with pytest.raises(ValueError, match=message):
            slides.edit(source, spec, tmp_path / "new.pptx", tmp_path)
    shown = slides.GUIDE["add_move_or_remove_slides"]["edits"]
    assert [next(iter(entry)) for entry in shown] == ["add_slide", "remove_slide", "move_slide"]


def _notes(path: Path) -> list[str | None]:
    return [
        slide.notes_slide.notes_text_frame.text if slide.has_notes_slide else None
        for slide in Presentation(str(path)).slides
    ]


def _parts(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as package:
        assert len(set(package.namelist())) == len(package.namelist())
        return {name: package.read(name) for name in package.namelist()}


def _check_links(path: Path) -> None:
    """Every part a deck points at is there, and has a content type of its own or by its ending."""
    parts = _parts(path)
    types = etree.fromstring(parts["[Content_Types].xml"])
    declared = [item.get("PartName") for item in types if item.get("PartName")]
    assert len(set(declared)) == len(declared)
    assert {name.lstrip("/") for name in declared} <= parts.keys()
    for name in (name for name in parts if name.endswith(".rels")):
        owner = name.replace("_rels/", "", 1)[: -len(".rels")]
        for link in etree.fromstring(parts[name]):
            if link.get("TargetMode") != "External":
                assert package_parts.target_part(owner, link.get("Target")) in parts


def test_a_new_deck_has_the_speaker_notes_it_was_given(tmp_path: Path) -> None:
    spec = {
        "slides": [
            {"title": "Αρχή", "speaker_notes": "Καλημέρα σε όλους.\nΔύο λόγια για εμάς."},
            {"title": "No notes"},
            {"title": "البداية", "speaker_notes": "مرحبا بكم"},
        ]
    }
    created = slides.create(spec, tmp_path / "deck.pptx", tmp_path)
    assert [slide.get("speaker_notes") for slide in created["slides"]] == [
        "Καλημέρα σε όλους.\nΔύο λόγια για εμάς.",
        None,
        "مرحبا بكم",
    ]
    _check_links(tmp_path / "deck.pptx")
    deck = Presentation(str(tmp_path / "deck.pptx"))
    paragraph = deck.slides[2].notes_slide.notes_text_frame.paragraphs[0]._p
    assert paragraph.pPr.get("rtl") == "1"
    masters = deck.part._element.findall(qn_p("notesMasterIdLst") + "/" + qn_p("notesMasterId"))
    assert len(masters) == 1


def qn_p(name: str) -> str:
    return "{http://schemas.openxmlformats.org/presentationml/2006/main}" + name


@pytest.mark.parametrize("order", [None, [2, 0, 1]])
def test_speaker_notes_are_added_changed_and_emptied(tmp_path: Path, order) -> None:
    path = tmp_path / "deck.pptx"
    _deck(path, ["Α", "Β", "Γ"], order)
    slides_before = {k: v for k, v in _parts(path).items() if k.startswith("ppt/slides/slide")}
    first = _edit(path, [{"slide": n, "speaker_notes": f"Σημείωση {n}"} for n in (1, 3)])
    path = tmp_path / "new.pptx"
    assert first["edited_slides"] == [1, 3]
    assert _notes(path) == ["Σημείωση 1", None, "Σημείωση 3"]
    _check_links(path)
    # The slides themselves stay byte for byte what they were.
    assert slides_before.items() <= _parts(path).items()

    _edit(
        path,
        [
            {"slide": 1, "speaker_notes": ""},
            {"slide": 2, "speaker_notes": "eins\nzwei"},
            {"slide": 3, "speaker_notes": "neu"},
        ],
        "again.pptx",
    )
    assert _notes(tmp_path / "again.pptx") == ["", "eins\nzwei", "neu"]
    _check_links(tmp_path / "again.pptx")
    assert sum("notesMasters/notesMaster" in name for name in _parts(tmp_path / "again.pptx")) == 1


def test_new_notes_keep_the_look_of_the_old_ones_and_the_deck_its_notes_master(tmp_path) -> None:
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Title"
    run = slide.notes_slide.notes_text_frame.paragraphs[0].add_run()
    run.text, run.font.bold = "old", True
    deck.slides.add_slide(deck.slide_layouts[1]).shapes.title.text = "Second"
    path = tmp_path / "deck.pptx"
    deck.save(str(path))
    master = _parts(path)["ppt/notesMasters/notesMaster1.xml"]
    _edit(path, [{"slide": n, "speaker_notes": "one\ntwo"} for n in (1, 2)])
    saved = Presentation(str(tmp_path / "new.pptx"))
    frame = saved.slides[0].notes_slide.notes_text_frame
    assert [(p.runs[0].text, p.runs[0].font.bold) for p in frame.paragraphs] == [
        ("one", True),
        ("two", True),
    ]
    assert _notes(tmp_path / "new.pptx") == ["one\ntwo", "one\ntwo"]
    parts = _parts(tmp_path / "new.pptx")
    assert [parts[name] for name in parts if "/notesMasters/notesMaster" in name] == [master]
    _check_links(tmp_path / "new.pptx")


def test_a_new_slide_gets_notes_of_its_own_and_a_removed_one_takes_its_notes_along(
    tmp_path: Path,
) -> None:
    path = tmp_path / "deck.pptx"
    _deck(path, ["A", "B"])
    _edit(path, [{"slide": n, "speaker_notes": f"old {n}"} for n in (1, 2)], "noted.pptx")
    _edit(
        tmp_path / "noted.pptx",
        [
            {"add_slide": {"after": 1, "speaker_notes": "new"}},
            {"add_slide": {"after": 2}},
            {"remove_slide": 1},
        ],
    )
    assert _notes(tmp_path / "new.pptx") == ["new", "old 2", None]
    _check_links(tmp_path / "new.pptx")


@pytest.mark.parametrize(
    "edits, message",
    [
        ([{"slide": 1, "speaker_notes": ["a"]}], "speaker_notes must be text"),
        ([{"slide": 4, "speaker_notes": "a"}], "slide"),
        ([{"slide": 1, "speaker_notes": "a", "text": "b"}], "Allowed: slide, speaker_notes"),
        ([{"slide": 1, "speaker_notes": "a"}, {"slide": 1, "speaker_notes": "b"}], "once"),
    ],
)
def test_speaker_notes_that_cannot_be_written_say_why(tmp_path: Path, edits, message) -> None:
    path = tmp_path / "deck.pptx"
    _deck(path, ["A"])
    with pytest.raises(ValueError, match=message):
        _edit(path, edits)
    assert not (tmp_path / "new.pptx").exists()


def test_a_copied_slide_keeps_its_picture_but_never_shares_a_chart(tmp_path: Path) -> None:
    picture = io.BytesIO()
    Image.new("RGB", (40, 30), "navy").save(picture, "PNG")
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Ventes"
    slide.shapes.add_picture(picture, Inches(1), Inches(2))
    data = CategoryChartData()
    data.categories = ["Q1", "Q2"]
    data.add_series("€", (1, 2))
    chart = slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(4), Inches(2), Inches(4), Inches(3), data
    )
    source = tmp_path / "deck.pptx"
    deck.save(str(source))
    with pytest.raises(ValueError, match="remove_shapes"):
        _edit(source, [{"add_slide": {"after": 1}}])
    _edit(source, [{"add_slide": {"after": 1, "remove_shapes": [chart.shape_id]}}])
    copied = Presentation(str(tmp_path / "new.pptx")).slides[1]
    assert [shape.shape_type for shape in copied.shapes if hasattr(shape, "image")]
    assert not any(shape.has_chart for shape in copied.shapes)


def test_a_new_slide_joins_the_section_of_the_slide_before_it(tmp_path: Path) -> None:
    source = tmp_path / "deck.pptx"
    _deck(source, ["A", "B"])
    deck = Presentation(str(source))
    first, second = (entry.id for entry in deck.slides._sldIdLst)
    p14 = "http://schemas.microsoft.com/office/powerpoint/2010/main"
    main = "http://schemas.openxmlformats.org/presentationml/2006/main"
    deck.part._element.append(
        etree.fromstring(
            f'<p:extLst xmlns:p="{main}"><p:ext uri="{{521415D9-36F7-43E2-AB2F-B90AF26B5E84}}">'
            f'<p14:sectionLst xmlns:p14="{p14}">'
            f'<p14:section name="Αρχή" id="{{A}}"><p14:sldIdLst><p14:sldId id="{first}"/>'
            f'</p14:sldIdLst></p14:section><p14:section name="Τέλος" id="{{B}}"><p14:sldIdLst>'
            f'<p14:sldId id="{second}"/></p14:sldIdLst></p14:section></p14:sectionLst>'
            f"</p:ext></p:extLst>"
        )
    )
    deck.save(str(source))
    _edit(source, [{"add_slide": {"after": 1}}])
    with zipfile.ZipFile(tmp_path / "new.pptx") as package:
        root = etree.fromstring(package.read("ppt/presentation.xml"))
    listed = [
        [item.get("id") for item in section.iter(f"{{{p14}}}sldId")]
        for section in root.iter(f"{{{p14}}}section")
    ]
    order = [item.get("id") for item in root.iter(f"{{{main}}}sldId")]
    assert [len(section) for section in listed] == [2, 1]
    assert sum(listed, []) == order


def _document(path: Path) -> dict:
    document = Document()
    document.add_heading("Σύμβαση", 1)
    document.add_paragraph().add_run("Όρος ένα").bold = True
    document.add_paragraph("支払条件")
    table = document.add_table(rows=0, cols=2, style="Table Grid")
    for left, right in (("Υπηρεσία", "Τιμή"), ("Support", "300 €")):
        cells = table.add_row().cells
        cells[0].text, cells[1].text = left, right
    document.save(str(path))
    return word.inspect(path)


def _word_edit(path: Path, inspected: dict, edits: list[dict]) -> dict:
    hashes = {item["locator"]: item["text_sha256"] for item in inspected["paragraphs"]}
    for edit in edits:
        place = next((v for v in edit.values() if isinstance(v, str) and v in hashes), "")
        edit.setdefault("expected_text_sha256", hashes.get(place))
    spec = {"expected_source_sha256": inspected["source_sha256"], "edits": edits}
    return word.edit(path, spec, path.with_name("new.docx"), path.parent)


def test_word_paragraphs_and_rows_are_added_and_removed_with_their_look(tmp_path: Path) -> None:
    source = tmp_path / "Σύμβαση.docx"
    before = _document(source)
    result = _word_edit(
        source,
        before,
        [
            {"locator": "paragraph:2", "find": "ένα", "replace": "1"},
            {"insert_after": "paragraph:2", "text": ["Όρος 2", "Όρος 3"]},
            {"insert_before": "paragraph:3", "text": "Πληρωμή", "like": "paragraph:1"},
            {"remove": "paragraph:3"},
            {"insert_row_after": "paragraph:7", "cells": ["Εκπαίδευση", "500 €"]},
            {"insert_row_after": "paragraph:6", "cells": ["研修", "7 €"]},
            {"remove_row": "paragraph:5"},
        ],
    )
    document = Document(str(tmp_path / "new.docx"))
    assert [p.text for p in document.paragraphs] == [
        "Σύμβαση",
        "Όρος 1",
        "Όρος 2",
        "Όρος 3",
        "Πληρωμή",
    ]
    assert [p.runs[0].bold for p in document.paragraphs[1:4]] == [True] * 3
    assert document.paragraphs[4].style.name == "Heading 1"
    assert [[c.text for c in row.cells] for row in document.tables[0].rows] == [
        ["Support", "300 €"],
        ["Εκπαίδευση", "500 €"],
        ["研修", "7 €"],
    ]
    assert result["preservation"]["package_parts_preserved"]
    assert len(result["preservation"]["added_or_removed"]) == 6


def _nested_tables(path: Path) -> dict:
    """A table of three rows whose second row holds another table, with cells that look alike."""
    document = Document()
    document.add_paragraph("Αναφορά")
    outer = document.add_table(rows=3, cols=2)
    outer.cell(0, 0).text = "Posten"
    inner = outer.cell(1, 1).add_table(rows=2, cols=2)
    inner.cell(1, 1).text = "内側"
    outer.cell(2, 0).text = "Letzte Zeile"
    document.save(str(path))
    return word.inspect(path)


def test_a_word_table_paragraph_says_which_row_and_cell_holds_it(tmp_path: Path) -> None:
    """Listed flat, the empty cells of a table and of one inside it can't be told apart."""
    places = [p.get("in_table") for p in _nested_tables(tmp_path / "a.docx")["paragraphs"]]
    inside = "(this table is inside table 1, row 2 of 3, cell 2)"
    assert places == [
        None,
        "table 1, row 1 of 3, cell 1",
        "table 1, row 1 of 3, cell 2",
        "table 1, row 2 of 3, cell 1",
        "table 1, row 2 of 3, cell 2",
        f"table 2, row 1 of 2, cell 1 {inside}",
        f"table 2, row 1 of 2, cell 2 {inside}",
        f"table 2, row 2 of 2, cell 1 {inside}",
        f"table 2, row 2 of 2, cell 2 {inside}",
        "table 1, row 2 of 3, cell 2",
        "table 1, row 3 of 3, cell 1",
        "table 1, row 3 of 3, cell 2",
    ]


@pytest.mark.parametrize(
    ("place", "said"),
    [
        (4, ["now table 1, row 3 of 4", 'above the row "Letzte Zeile | "']),
        (6, ["now table 2, row 2 of 3 (this table is inside table 1, row 2 of 3, cell 2)"]),
        (12, ["now table 1, row 4 of 4", 'below the row "Letzte Zeile | ", the last row']),
    ],
)
def test_a_new_word_row_says_where_it_went(tmp_path: Path, place, said) -> None:
    source = tmp_path / "a.docx"
    edit = {"insert_row_after": f"paragraph:{place}", "cells": ["Σύνολο", "10"]}
    result = _word_edit(source, _nested_tables(source), [edit])
    [change] = result["preservation"]["added_or_removed"]
    assert all(part in change for part in said), change
    # What was said is what a new reading of the saved file finds.
    [new] = [p for p in result["paragraphs"] if p["text"] == "Σύνολο"]
    assert change.split("now ")[1].split(", below")[0].split(" (")[0] in new["in_table"]


def test_a_row_after_the_heading_row_of_a_new_table_is_an_ordinary_row(tmp_path: Path) -> None:
    source = tmp_path / "a.docx"
    rows = [["Θέση", "ποσό"], ["Ενοίκιο", "850"]]
    word.create({"blocks": [{"kind": "table", "rows": rows}]}, source, tmp_path)
    inspected = word.inspect(source)
    _word_edit(source, inspected, [{"insert_row_after": "paragraph:1", "cells": ["Ρεύμα", "95"]}])
    table = Document(tmp_path / "new.docx").tables[0]
    assert [cell.text for cell in table.rows[1].cells] == ["Ρεύμα", "95"]
    shaded = [any(True for _ in row._tr.iter(qn("w:shd"))) for row in table.rows]
    assert shaded == [True, False, False]


def test_every_other_word_change_says_where_it_went_too(tmp_path: Path) -> None:
    source = tmp_path / "a.docx"
    result = _word_edit(
        source,
        _nested_tables(source),
        [
            {"insert_after": "paragraph:1", "text": ["ένα", "δύο"]},
            {"insert_before": "paragraph:11", "text": "注"},
            {"remove_row": "paragraph:2"},
        ],
    )
    assert result["preservation"]["added_or_removed"] == [
        "insert_after paragraph:1: now paragraph:2 to paragraph:3",
        "insert_before paragraph:11: now paragraph:11 in table 1, row 2 of 2, cell 1",
        'remove_row paragraph:2: was in table 1, row 1 of 3: "Posten | "',
    ]
    texts = [p["text"] for p in result["paragraphs"]]
    assert texts[1:3] == ["ένα", "δύο"] and texts[10] == "注"


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        ({"insert_row_after": "paragraph:7", "cells": ["ένα"]}, "2 cells"),
        ({"insert_row_after": "paragraph:2", "cells": ["ένα", "δύο"]}, "table row"),
        ({"remove": "paragraph:7"}, "end with a paragraph"),
        ({"insert_after": "paragraph:2", "text": "ένα\nδύο"}, "one line"),
        ({"insert_after": "paragraph:2", "text": "x", "expected_text_sha256": "0"}, "Stale"),
        ({"insert_after": "paragraph:99", "text": "x", "expected_text_sha256": "0"}, "unavailable"),
    ],
)
def test_word_changes_that_cannot_be_made_say_why(tmp_path: Path, edit, message) -> None:
    source = tmp_path / "a.docx"
    with pytest.raises(ValueError, match=message):
        _word_edit(source, _document(source), [edit])
    assert not (tmp_path / "new.docx").exists()


def _workbook(path: Path) -> dict:
    book = Workbook()
    sheet = book.active
    sheet.title = "Πωλήσεις"
    sheet.append(["Produkt", "Menge", "Preis", "Summe"])
    for cell in sheet[1]:
        cell.font, cell.fill = Font(bold=True), PatternFill("solid", fgColor="FFDDEE")
    for row in range(2, 6):
        sheet.append([f"Είδος {row}", row, 1.5, f"=B{row}*C{row}"])
        sheet.cell(row, 4).number_format = "#,##0.00"
    sheet.column_dimensions["D"].width = 21
    book.save(path)
    return sheets.inspect(path)


def _sheet_edit(path: Path, inspected: dict, changes: list[dict]):
    spec = {
        "expected_source_sha256": inspected["source_sha256"],
        "changes": [{"sheet": "Πωλήσεις", **change} for change in changes],
    }
    sheets.edit(path, spec, path.with_name("new.xlsx"), path.parent)
    return load_workbook(path.with_name("new.xlsx"))["Πωλήσεις"]


def test_a_new_column_is_filled_down_with_the_look_of_its_neighbour(tmp_path: Path) -> None:
    source = tmp_path / "a.xlsx"
    sheet = _sheet_edit(
        source,
        _workbook(source),
        [
            {"cell": "E1", "value": "ΦΠΑ", "format_like": "D1"},
            {"range": "E2:E5", "formula": "=D2*$C$2", "format_like": "D2"},
            {"range": "F1:G1", "value": "–"},
        ],
    )
    assert [sheet.cell(row, 5).value for row in range(1, 6)] == [
        "ΦΠΑ",
        *(f"=D{row}*$C$2" for row in range(2, 6)),
    ]
    assert sheet["E1"].font.bold and sheet["E1"].fill.fgColor.rgb == "00FFDDEE"
    assert sheet["E5"].number_format == "#,##0.00"
    assert sheet.column_dimensions["E"].width == 21
    assert [sheet["F1"].value, sheet["G1"].value] == ["–", "–"]


@pytest.mark.parametrize(
    "change",
    [
        {"range": "E5:E2", "value": 1},
        {"range": "E2:E3", "cell": "E2", "value": 1},
        {"range": "E1:F2000000", "value": 1},
        {"range": "E2:E3", "formula": '=D2&"'},
        {"cell": "E2", "format_like": "Z99"},
        {"range": "E2:E3", "formula": "=A1+Å"},
        {"range": None, "value": 1},
    ],
)
def test_a_range_that_cannot_be_filled_is_refused(tmp_path: Path, change) -> None:
    source = tmp_path / "a.xlsx"
    with pytest.raises(ValueError):
        _sheet_edit(source, _workbook(source), [change])
    assert not (tmp_path / "new.xlsx").exists()


def _excel_workbook(path: Path) -> dict:
    """A workbook with what Excel itself saves: a chart, a filter, a rule, shared formulas, the
    calculation order and markup of later versions."""
    import xlsxwriter

    with xlsxwriter.Workbook(path) as book:
        sheet = book.add_worksheet("Έξοδα")
        date = book.add_format({"num_format": "dd/mm/yyyy"})
        sheet.write_row(0, 0, ["Ημέρα", "Ποσό", "Με ΦΠΑ"], book.add_format({"bold": True}))
        for row in range(1, 5):
            sheet.write_number(row, 0, 46000 + row, date)
            sheet.write_number(row, 1, row * 10)
            sheet.write_formula(row, 2, f"=B{row + 1}*1.24")
        sheet.autofilter("A1:C5")
        sheet.conditional_format("B2:B5", {"type": "data_bar", "data_bar_2010": True})
        sheet.data_validation("B2:B5", {"validate": "decimal", "criteria": ">", "value": 0})
        chart = book.add_chart({"type": "column"})
        chart.add_series({"values": "='Έξοδα'!$B$2:$B$5"})
        sheet.insert_chart("E2", chart)
    with zipfile.ZipFile(path) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    sheet_xml = parts["xl/worksheets/sheet1.xml"].decode()
    sheet_xml = sheet_xml.replace("<f>B2*1.24</f>", '<f t="shared" ref="C2:C5" si="0">B2*1.24</f>')
    for row in (3, 4, 5):
        sheet_xml = sheet_xml.replace(f"<f>B{row}*1.24</f>", '<f t="shared" si="0"/>')
    parts["xl/worksheets/sheet1.xml"] = sheet_xml.encode()
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(
        b"<sheets>",
        b'<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/'
        b'2006"><mc:Choice Requires="x15"/></mc:AlternateContent><sheets>',
    )
    parts["xl/calcChain.xml"] = (
        b'<calcChain xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b'<c r="C2" i="1"/><c r="C3"/></calcChain>'
    )
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
        b"</Types>",
        b'<Override PartName="/xl/calcChain.xml" ContentType="application/vnd.openxmlformats-'
        b'officedocument.spreadsheetml.calcChain+xml"/></Types>',
    )
    parts["xl/_rels/workbook.xml.rels"] = parts["xl/_rels/workbook.xml.rels"].replace(
        b"</Relationships>",
        b'<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        b'relationships/calcChain" Target="calcChain.xml"/></Relationships>',
    )
    with zipfile.ZipFile(path, "w") as package:
        for name, data in parts.items():
            package.writestr(name, data)
    return sheets.inspect(path)


@pytest.mark.parametrize("from_excel", [False, True])
def test_a_cell_gets_its_content_and_every_format_named_for_it(tmp_path: Path, from_excel) -> None:
    source = tmp_path / "Έξοδα.xlsx"
    before = (_excel_workbook if from_excel else _workbook)(source)
    name = "Έξοδα" if from_excel else "Πωλήσεις"
    changes = [
        {"range": "H1:H3", "format": {"number_format": "#,##0.00", "font_color": "#112233"}},
        {"cell": "H3", "formula": "=1+1"},
        {"range": "H2:H3", "format": {"bold": True, "font_color": "#445566"}},
    ]
    spec = {
        "expected_source_sha256": before["source_sha256"],
        "changes": [{"sheet": name, **change} for change in changes],
    }
    sheets.edit(source, spec, tmp_path / "new.xlsx", tmp_path)
    sheet = load_workbook(tmp_path / "new.xlsx")[name]
    assert [sheet[f"H{row}"].number_format for row in (1, 2, 3)] == ["#,##0.00"] * 3
    assert [bool(sheet[f"H{row}"].font.bold) for row in (1, 2, 3)] == [False, True, True]
    assert [sheet[f"H{row}"].font.color.rgb[-6:] for row in (1, 3)] == ["112233", "445566"]
    assert sheet["H3"].value == "=1+1"


@pytest.mark.parametrize("from_excel", [False, True])
def test_two_contents_for_one_cell_are_refused_and_the_cell_is_named(
    tmp_path: Path, from_excel
) -> None:
    source = tmp_path / "Έξοδα.xlsx"
    before = (_excel_workbook if from_excel else _workbook)(source)
    name = "Έξοδα" if from_excel else "Πωλήσεις"
    spec = {
        "expected_source_sha256": before["source_sha256"],
        "changes": [
            {"sheet": name, "range": "H1:H9", "value": "–"},
            {"sheet": name, "cell": "H4", "formula": "=1+1"},
        ],
    }
    with pytest.raises(ValueError, match=f"{name}!H4 gets two contents"):
        sheets.edit(source, spec, tmp_path / "new.xlsx", tmp_path)


def test_cells_of_a_workbook_from_excel_change_and_the_rest_of_it_stays(tmp_path: Path) -> None:
    source = tmp_path / "Έξοδα.xlsx"
    before = _excel_workbook(source)
    assert not before["editable"] and "cells can be changed" in before["editing"]
    spec = {
        "expected_source_sha256": before["source_sha256"],
        "changes": [
            {"sheet": "Έξοδα", "cell": "C2", "value": 0},
            {"sheet": "Έξοδα", "cell": "A3", "value": "2026-03-31"},
            {"sheet": "Έξοδα", "cell": "D1", "value": "備考", "format_like": "C1"},
            {"sheet": "Έξοδα", "range": "D2:D5", "formula": "=C2-$B$2"},
            {
                "sheet": "Έξοδα",
                "cell": "B7",
                "formula": "=SUM(B2:B5)",
                "format": {"bold": True, "fill": "#FFEE00", "number_format": "#,##0.00 €"},
            },
        ],
    }
    result = sheets.edit(source, spec, tmp_path / "new.xlsx", tmp_path)
    assert result["formula_count"] == 8
    sheet = load_workbook(tmp_path / "new.xlsx")["Έξοδα"]
    # The others of the shared formula keep their own, though its first cell is a number now.
    assert [sheet[f"C{row}"].value for row in range(2, 6)] == [
        0,
        "=B3*1.24",
        "=B4*1.24",
        "=B5*1.24",
    ]
    assert sheet["A3"].value.isoformat() == "2026-03-31T00:00:00"
    assert sheet["D1"].font.bold and sheet["D5"].value == "=C5-$B$2"
    assert sheet["B7"].font.bold and sheet["B7"].number_format == "#,##0.00 €"
    assert not sheet["B2"].font.bold
    with (
        zipfile.ZipFile(source) as old,
        zipfile.ZipFile(tmp_path / "new.xlsx") as new,
    ):
        assert set(old.namelist()) - set(new.namelist()) == {"xl/calcChain.xml"}
        for name in new.namelist():
            if name.startswith(("xl/charts/", "xl/drawings/", "xl/worksheets/_rels/", "docProps/")):
                assert new.read(name) == old.read(name)
        saved = new.read("xl/worksheets/sheet1.xml").decode()
        assert "calcChain" not in new.read("[Content_Types].xml").decode()
        assert "AlternateContent" in new.read("xl/workbook.xml").decode()
    for kept in ("<autoFilter", "dataBar", "<dataValidations", "<drawing", "<extLst"):
        assert kept in saved


def test_an_edit_the_calculator_cannot_check_is_still_delivered(tmp_path, monkeypatch) -> None:
    import json

    from alysis_code.office import __main__ as command
    from alysis_code.office.operations import run_operation

    source = tmp_path / "a.xlsx"
    before = _excel_workbook(source)

    def refuse(*_args, **_options):
        raise ValueError("shared formulas are unsupported")

    monkeypatch.setattr("alysis_code.office.calculation.recalculate", refuse)
    monkeypatch.setattr(
        command, "office_capability_status", lambda: {"calculation": {"state": "configured"}}
    )
    (tmp_path / "spec.json").write_text(
        json.dumps(
            {
                "expected_source_sha256": before["source_sha256"],
                "changes": [
                    {"sheet": "Έξοδα", "cell": "B2", "value": 7},
                    {"sheet": "Έξοδα", "cell": "H9", "formula": "=TODAY()"},
                ],
            }
        ),
        encoding="utf-8",
    )
    result = run_operation(
        tmp_path,
        {
            "action": "edit",
            "format": "xlsx",
            "source": "a.xlsx",
            "spec": "spec.json",
            "output": "b.xlsx",
        },
        read_guard=lambda _path: None,
        write_guard=lambda _path: None,
    )
    assert result["calculation"]["state"] == "unavailable"
    assert "shared formulas" in result["calculation"]["reason"]
    assert load_workbook(tmp_path / "b.xlsx")["Έξοδα"]["B2"].value == 7


def test_a_workbook_that_leaves_out_cell_references_can_be_read_and_edited(tmp_path) -> None:
    source = tmp_path / "a.xlsx"
    _workbook(source)
    with zipfile.ZipFile(source) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    sheet_xml = re.sub(rb'<(row|c) r="[A-Z0-9]+"', rb"<\1", parts["xl/worksheets/sheet1.xml"])
    parts["xl/worksheets/sheet1.xml"] = sheet_xml
    with zipfile.ZipFile(source, "w") as package:
        for name, data in parts.items():
            package.writestr(name, data)
    sheet = _sheet_edit(source, sheets.inspect(source), [{"cell": "B3", "value": 99}])
    assert [sheet["A3"].value, sheet["B3"].value, sheet["B4"].value] == ["Είδος 3", 99, 4]


def test_a_sheet_said_to_reach_excels_last_row_can_still_be_read(tmp_path: Path) -> None:
    source = tmp_path / "a.xlsx"
    _workbook(source)
    with zipfile.ZipFile(source) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    parts["xl/worksheets/sheet1.xml"] = re.sub(
        rb'<dimension ref="[^"]+"',
        b'<dimension ref="A1:ALF1048576"',
        parts["xl/worksheets/sheet1.xml"],
    )
    with zipfile.ZipFile(source, "w") as package:
        for name, data in parts.items():
            package.writestr(name, data)
    result = sheets.inspect(source)
    assert result["sheets"][0]["name"] == "Πωλήσεις"


@pytest.mark.parametrize("in_place", [True, False])
def test_a_workbook_with_a_sheet_for_each_day_can_be_read_and_edited(
    tmp_path: Path, in_place
) -> None:
    source = tmp_path / "Στιγμές.xlsx"
    book = Workbook()
    book.security = None
    book.active.title = "1"
    for day in range(1, 32):
        sheet = book.active if day == 1 else book.create_sheet(str(day))
        sheet.append(["Ώρες", day])
        if in_place:
            sheet.auto_filter.ref = "A1:B1"
    book.save(source)
    before = sheets.inspect(source)
    assert [sheet["name"] for sheet in before["sheets"]] == [str(day) for day in range(1, 32)]
    spec = {
        "expected_source_sha256": before["source_sha256"],
        "changes": [{"sheet": "31", "cell": "B1", "value": 8}],
    }
    sheets.edit(source, spec, tmp_path / "new.xlsx", tmp_path)
    saved = load_workbook(tmp_path / "new.xlsx")
    assert [sheet["B1"].value for sheet in saved] == [*range(1, 31), 8]


def test_a_workbook_with_a_table_for_each_customer_can_be_read_and_edited(tmp_path: Path) -> None:
    # Each table is two more parts of the file, so this has far more of them than sheets.
    source = tmp_path / "Kunden.xlsx"
    book = Workbook()
    book.security = None
    for number in range(1, 201):
        sheet = book.active if number == 1 else book.create_sheet()
        sheet.title = f"Kunde {number}"
        sheet.append(["Datum", "Stunden"])
        sheet.append(["2026-01-05", number])
        sheet.add_table(Table(displayName=f"Kunde{number}", ref="A1:B2"))
    book.save(source)
    before = sheets.inspect(source)
    assert before["sheet_count"] == 200 and before["editable"]
    spec = {
        "expected_source_sha256": before["source_sha256"],
        "changes": [{"sheet": "Kunde 200", "cell": "B2", "value": 8}],
    }
    sheets.edit(source, spec, tmp_path / "new.xlsx", tmp_path)
    saved = load_workbook(tmp_path / "new.xlsx")
    assert [sheet["B2"].value for sheet in saved] == [*range(1, 200), 8]


def test_word_text_beside_links_bookmarks_and_tabs_can_be_replaced(tmp_path: Path) -> None:
    document = Document()
    paragraph = document.add_paragraph()
    for name, attributes in (
        ("bookmarkStart", {"id": "1", "name": "_Toc1"}),
        ("bookmarkEnd", {"id": "1"}),
    ):
        mark = OxmlElement(f"w:{name}")
        for key, value in attributes.items():
            mark.set(qn(f"w:{key}"), value)
        paragraph._p.append(mark)
    paragraph.add_run("Κεφάλαιο 1\tΠρώτο 第一 ")
    link = OxmlElement("w:hyperlink")
    link.set(qn("w:anchor"), "_Toc1")
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "δείτε εδώ"
    run.append(text)
    link.append(run)
    paragraph._p.append(link)
    source = tmp_path / "a.docx"
    document.save(str(source))
    before = word.inspect(source)
    assert before["paragraphs"][0]["editable"]
    _word_edit(source, before, [{"locator": "paragraph:1", "find": "第一", "replace": "Μέρος"}])
    after = word.inspect(tmp_path / "new.docx")["paragraphs"][0]["text"]
    assert after == "Κεφάλαιο 1\tΠρώτο Μέρος δείτε εδώ"
    with zipfile.ZipFile(tmp_path / "new.docx") as package:
        saved = package.read("word/document.xml").decode()
    assert "bookmarkStart" in saved and "w:hyperlink" in saved and "<w:tab/>" in saved
    with pytest.raises(ValueError, match="tab, line break"):
        _word_edit(source, before, [{"locator": "paragraph:1", "find": "1\tΠ", "replace": "x"}])


def test_a_deck_longer_than_one_made_here_can_be_read_and_edited(tmp_path: Path) -> None:
    source = tmp_path / "deck.pptx"
    before = _deck(source, [f"Διαφάνεια {number}" for number in range(1, 71)])
    assert before["slide_count"] == 70
    _edit(source, [{"move_slide": {"slide": 70, "after": 0}}])
    assert _texts(tmp_path / "new.pptx")[0][0] == "Διαφάνεια 70"


def _steps_per_filled_cell(folder: Path, rows: int, kind: str) -> float:
    """How much work one more filled cell takes in a sheet with this many rows."""
    source = folder / f"{kind}-{rows}.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "Αρχείο"
    for row in range(1, rows + 1):
        sheet.append([row, row * 2, f"=A{row}+B{row}"])
    if kind == "resave":
        book.security = (
            None  # Else openpyxl's empty protection entry has the cells changed in place.
        )
    else:
        sheet.conditional_formatting.add(
            "B1:B9", FormulaRule(formula=["$B1>3"], fill=PatternFill("solid", fgColor="00A02020"))
        )
    book.save(source)

    def steps(count: int) -> int:
        change: dict = {"range": f"E1:E{count}", "formula": "=C1*2", "format_like": "C1"}
        if kind == "new_rows":
            change = {"range": f"A{rows + 1}:A{rows + count}", "value": 5}
        changes = [{"sheet": sheet.title, **change}]
        spec = {
            "expected_source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "changes": changes,
        }
        output = folder / f"{kind}-{rows}-{count}.xlsx"
        lines = 0

        def count_lines(frame, event, argument):
            nonlocal lines
            lines += event == "line"
            return count_lines

        before = sys.gettrace()
        sys.settrace(count_lines)
        try:
            result = sheets.edit(source, spec, output, folder)
        finally:
            sys.settrace(before)
        assert ("edit_profile" in result) == (kind != "resave")
        return lines

    steps(1)  # Modules that load at first use don't count.
    return (steps(30) - steps(10)) / 20


@pytest.mark.parametrize("kind", ["in_place", "new_rows", "resave"])
def test_filling_a_cell_takes_no_more_work_in_a_longer_sheet(tmp_path: Path, kind) -> None:
    short, long = (_steps_per_filled_cell(tmp_path, rows, kind) for rows in (50, 400))
    assert long < short * 1.5


def test_cells_and_rows_added_between_others_are_saved_in_order(tmp_path: Path) -> None:
    source = tmp_path / "a.xlsx"
    book = Workbook()
    book.active.title = "Πωλήσεις"
    for reference in ("B2", "F2", "B9"):
        book.active[reference] = 1
    book.active.conditional_formatting.add(
        "B2", FormulaRule(formula=["$B2>3"], fill=PatternFill("solid", fgColor="00A02020"))
    )
    book.save(source)
    added = ["D2", "C2", "G2", "A2", "D5", "B5", "A4", "A12", "A1"]
    sheet = _sheet_edit(
        source, sheets.inspect(source), [{"cell": cell, "value": 7} for cell in added]
    )
    assert all(sheet[cell].value == 7 for cell in added)
    with zipfile.ZipFile(tmp_path / "new.xlsx") as saved:
        data = etree.fromstring(saved.read("xl/worksheets/sheet1.xml"))
    space = {"m": data.nsmap[None]}
    rows = [int(row.get("r")) for row in data.iterfind(".//m:sheetData/m:row", space)]
    assert rows == [1, 2, 4, 5, 9, 12]
    cells = [cell.get("r") for cell in data.iterfind(".//m:sheetData/m:row/m:c", space)]
    assert cells == ["A1", "A2", "B2", "C2", "D2", "F2", "G2", "A4", "B5", "D5", "B9", "A12"]


@pytest.mark.parametrize("in_place", [True, False])
@pytest.mark.parametrize("case", ["joins", "totals_row", "occupied_row", "gap", "merged_row"])
def test_a_row_written_directly_below_a_table_joins_it(tmp_path: Path, in_place, case) -> None:
    source = tmp_path / "a.xlsx"
    book = Workbook()
    if not in_place:
        book.security = None
    sheet = book.active
    sheet.title = "Πωλήσεις"
    for row in (["Είδος", "Ποσό"], ["Ενοίκιο", 800], ["Ρεύμα", 120]):
        sheet.append(row)
    table = Table(displayName="Έξοδα", ref="A1:B3")
    if case == "totals_row":
        table.totalsRowCount = 1
    if case == "occupied_row":
        sheet["B4"] = "σημείωση"
    if case == "merged_row":
        sheet.merge_cells("A4:B4")  # An empty line for a note; a table can't hold merged cells.
    sheet.add_table(table)
    book.save(source)
    first = 5 if case == "gap" else 4
    changes = [
        {"cell": f"A{first}", "value": "Γυμναστήριο", "format_like": "A3"},
        {"cell": f"B{first + 1}", "value": 35},
    ]
    saved = _sheet_edit(source, sheets.inspect(source), changes)
    joined = saved.tables["Έξοδα"]
    assert joined.ref == ("A1:B5" if case == "joins" else "A1:B3")
    if joined.autoFilter is not None and case == "joins":
        assert joined.autoFilter.ref == joined.ref


def test_a_new_formula_can_use_a_name_the_workbook_gives_its_cells(tmp_path: Path) -> None:
    import xlsxwriter

    source = tmp_path / "a.xlsx"
    with xlsxwriter.Workbook(source) as book:
        sheet = book.add_worksheet("Φύλλο")
        sheet.write_column("A1", [1, 2, 3])
        book.define_name("Ποσά", "=Φύλλο!$A$1:$A$3")
    before = sheets.inspect(source)
    new = tmp_path / "new.xlsx"

    def write(cell, formula):
        changes = [{"sheet": "Φύλλο", "cell": cell, "formula": formula}]
        spec = {"expected_source_sha256": before["source_sha256"], "changes": changes}
        sheets.edit(source, spec, new, tmp_path)

    write("B1", "=SUM(Ποσά)")
    assert load_workbook(new)["Φύλλο"]["B1"].value == "=SUM(Ποσά)"
    new.unlink()
    with pytest.raises(ValueError, match="Άγνωστο"):
        write("B2", "=Άγνωστο+1")


def test_reading_cells_and_asking_for_a_guide_lead_to_an_edit(tmp_path: Path) -> None:
    from alysis_code.office.operations import run_operation

    def call(**arguments):
        return run_operation(
            tmp_path, arguments, read_guard=lambda _path: None, write_guard=lambda _path: None
        )

    before = _excel_workbook(tmp_path / "Έξοδα.xlsx")
    read = call(action="inspect", source="Έξοδα.xlsx", cells="Έξοδα!A1:C3")
    assert read["to_change_cells"]["spec"]["expected_source_sha256"] == before["source_sha256"]
    # The file says its format itself.
    assert call(action="describe", source="Έξοδα.xlsx")["format"] == "xlsx"
    with pytest.raises(ValueError, match="needs format.*Or give source"):
        call(action="describe")


@pytest.mark.parametrize("format_name", ["docx", "pptx"])
def test_reading_a_document_shows_how_to_change_it(tmp_path: Path, format_name) -> None:
    from alysis_code.office.operations import run_operation

    path = tmp_path / f"έγγραφο.{format_name}"
    before = _document(path) if format_name == "docx" else _deck(path, ["Α", "第二"])
    result = run_operation(
        tmp_path,
        {"action": "inspect", "source": path.name},
        read_guard=lambda _path: None,
        write_guard=lambda _path: None,
    )
    recipe = result["edit_feasibility"]["edit"]["spec"]
    assert recipe["expected_source_sha256"] == before["source_sha256"]
    # Each kind of change has an example, and all of it survives in the start of a long result.
    kinds = {key for edit in recipe["edits"] for key in edit}
    wanted = {"docx": {"replace", "insert_after", "remove_row"}, "pptx": {"text", "add_slide"}}
    assert wanted[format_name] <= kinds
    assert len(str(result["edit_feasibility"])) < 1800


def test_every_value_read_from_a_sheet_carries_its_column(tmp_path: Path) -> None:
    from alysis_code.office.cell_reading import read_part

    book = Workbook()
    book.active.title = "Αγώνες"
    book.active.append(["Ημέρα", None, "Γκολ"])
    book.active.append(["Δευτέρα", "έδρα", 0])
    book.save(tmp_path / "a.xlsx")
    data = (tmp_path / "a.xlsx").read_bytes()
    assert read_part(data, "Αγώνες")["rows"] == [
        {"row": 1, "A": "Ημέρα", "C": "Γκολ"},
        {"row": 2, "A": "Δευτέρα", "B": "έδρα", "C": 0},
    ]
    assert read_part(data, "Αγώνες!B2:C2")["rows"] == [{"row": 2, "B": "έδρα", "C": 0}]


@pytest.mark.parametrize("in_place", [True, False])
def test_an_edit_in_the_wrong_column_is_pointed_out(tmp_path: Path, in_place, monkeypatch) -> None:
    import json

    import xlsxwriter

    from alysis_code.office.operations import run_operation

    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(tmp_path / "missing"))
    with xlsxwriter.Workbook(tmp_path / "a.xlsx") as book:
        sheet = book.add_worksheet("Partidos")
        sheet.write_row("A1", ["Equipo", "Goles a favor", "Goles en contra", "Descanso"])
        for row in range(1, 9):
            sheet.write_row(row, 0, ["Atlético", row, 1, "Descanso"])
        if in_place:
            sheet.autofilter("A1:D9")
    digest = hashlib.sha256((tmp_path / "a.xlsx").read_bytes()).hexdigest()

    def edit(output: str, *changes: dict) -> dict:
        spec = {
            "expected_source_sha256": digest,
            "changes": [{"sheet": "Partidos", **change} for change in changes],
        }
        (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        return run_operation(
            tmp_path,
            {"action": "edit", "source": "a.xlsx", "spec": "spec.json", "output": output},
            read_guard=lambda _path: None,
            write_guard=lambda _path: None,
        )

    title = {"value": "Diferencia"}
    wrong = edit(
        "b.xlsx", {"cell": "F1", **title}, {"range": "F2:F9", "formula": "=(C2 - Partidos!$D2)"}
    )
    text, gap = wrong["check_before_answering"]
    assert text.startswith("8 of the formulas") and "'Descanso'" in text and "F2" in text
    assert "Left empty between them: E." in gap
    right = edit("c.xlsx", {"cell": "E1", **title}, {"range": "E2:E9", "formula": "=B2-C2"})
    assert "check_before_answering" not in right
    # Text a formula only compares, joins or counts is no sign of anything.
    fine = edit(
        "d.xlsx",
        {"cell": "E2", "formula": '=IF(D2="Descanso",B2-C2,0)'},
        {"cell": "E3", "formula": '=A3&" "&D3'},
        {"cell": "E4", "formula": "=COUNTA(D2:D9)-1"},
    )
    assert "check_before_answering" not in fine
    with pytest.raises(ValueError, match="end at column D and row 9"):
        edit("e.xlsx", {"range": "F2:F9", "formula": "=B2-C2", "format_like": "E2"})


def _part_names(path: Path) -> set[str]:
    with zipfile.ZipFile(path) as package:
        return set(package.namelist())


def _chart_slide(deck, title: str, value: float) -> None:
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = title
    slide.notes_slide.notes_text_frame.text = f"σημείωση {title}"
    data = CategoryChartData()
    data.categories = ["Q1"]
    data.add_series("€", (value,))
    slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(2), Inches(4), Inches(3), data
    )


def test_a_removed_slide_leaves_no_data_of_its_chart_in_the_file(tmp_path: Path) -> None:
    picture = io.BytesIO()
    Image.new("RGB", (40, 30), "navy").save(picture, "PNG")
    deck = Presentation()
    for title, value in (("Κόστος", 41), ("Löhne", 42)):
        _chart_slide(deck, title, value)
        # The same picture on both slides is one part of the file.
        deck.slides[-1].shapes.add_picture(io.BytesIO(picture.getvalue()), Inches(6), Inches(2))
    source = tmp_path / "deck.pptx"
    deck.save(str(source))
    _edit(source, [{"remove_slide": 2}])
    before, after = _part_names(source), _part_names(tmp_path / "new.pptx")
    kinds = ("slides/slide", "notesSlides/notesSlide", "charts/chart", "embeddings/", "media/")
    count = {k: (sum(k in n for n in before), sum(k in n for n in after)) for k in kinds}
    assert count == {k: (2, 1) for k in kinds[:-1]} | {"media/": (1, 1)}
    kept = Presentation(str(tmp_path / "new.pptx")).slides[0]
    chart = next(shape.chart for shape in kept.shapes if shape.has_chart)
    assert list(chart.plots[0].series[0].values) == [41]
    assert load_workbook(io.BytesIO(chart.part.chart_workbook.xlsx_part.blob)).active["B2"].value
    with zipfile.ZipFile(tmp_path / "new.pptx") as package:
        listed = re.findall(r'PartName="/([^"]+)"', package.read("[Content_Types].xml").decode())
    assert set(listed) <= after


def test_a_new_slide_takes_lines_as_paragraphs_and_leaves_an_add_ins_notes(tmp_path: Path) -> None:
    source = tmp_path / "deck.pptx"
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Τίτλος"
    slide.placeholders[1].text = "ένα"
    from pptx.opc.package import Part
    from pptx.opc.packuri import PackURI

    main = "http://schemas.openxmlformats.org/presentationml/2006/main"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    tags = Part(
        PackURI("/ppt/tags/tag1.xml"),
        "application/vnd.openxmlformats-officedocument.presentationml.tags+xml",
        deck.part.package,
        f'<p:tagLst xmlns:p="{main}"/>'.encode(),
    )
    rel = slide.part.relate_to(tags, f"{office}/tags")
    slide._element.find(f"{{{main}}}cSld").append(
        etree.fromstring(
            f'<p:custDataLst xmlns:p="{main}" xmlns:r="{office}"><p:tags r:id="{rel}"/>'
            "</p:custDataLst>"
        )
    )
    deck.save(str(source))
    body = slide.placeholders[1].shape_id
    _edit(source, [{"add_slide": {"after": 1, "texts": [{"shape_id": body, "text": "δύο\n三"}]}}])
    frames = [s for s in Presentation(str(tmp_path / "new.pptx")).slides[1].placeholders]
    assert [p.text for p in frames[1].text_frame.paragraphs] == ["δύο", "三"]


def _mark(kind: str, **attributes: str):
    node = OxmlElement(kind)
    for name, value in attributes.items():
        node.set(qn(f"w:{name}"), value)
    return node


@pytest.mark.parametrize("in_table", [False, True])
@pytest.mark.parametrize("kind", ["picture", "footnote", "field", "shared comment"])
def test_word_content_that_was_not_shown_is_never_removed_with_a_paragraph_or_row(
    tmp_path: Path, kind: str, in_table: bool
) -> None:
    document = Document()
    first = document.add_paragraph("Αρχή")
    if in_table:
        table = document.add_table(rows=2, cols=1)
        paragraph = table.cell(0, 0).paragraphs[0]
    else:
        paragraph = document.add_paragraph()
        document.add_paragraph("終わり")
    run = paragraph.add_run()
    if kind == "picture":
        image = io.BytesIO()
        Image.new("RGB", (4, 3), "navy").save(image, "PNG")
        run.add_picture(io.BytesIO(image.getvalue()))
    elif kind == "footnote":
        run._r.append(_mark("w:footnoteReference", id="2"))
    elif kind == "field":
        run._r.append(_mark("w:fldChar", fldCharType="begin"))
    else:
        first._p.insert(0, _mark("w:commentRangeStart", id="5"))
        paragraph._p.append(_mark("w:commentRangeEnd", id="5"))
        run._r.append(_mark("w:commentReference", id="5"))
    source = tmp_path / "Σύμβαση.docx"
    document.save(str(source))
    action = "remove_row" if in_table else "remove"
    with pytest.raises(ValueError, match="This (also )?holds|Only part of a field"):
        _word_edit(source, word.inspect(source), [{action: "paragraph:2"}])
    assert not (tmp_path / "new.docx").exists()


@pytest.mark.parametrize("in_table", [False, True])
def test_one_end_of_a_bookmark_or_comment_stays_when_its_paragraph_goes(
    tmp_path: Path, in_table: bool
) -> None:
    document = Document()
    if in_table:
        table = document.add_table(rows=3, cols=1)
        first, gone, last = (table.cell(row, 0).paragraphs[0] for row in range(3))
    else:
        first, gone, last = (document.add_paragraph() for _ in range(3))
    for paragraph, text in ((first, "Όρος"), (gone, "解除"), (last, "Ende")):
        paragraph.add_run(text)
    gone._p.append(_mark("w:bookmarkStart", id="7", name="τέλος"))
    gone._p.append(_mark("w:commentRangeStart", id="3"))
    gone._p.insert(0, _mark("w:bookmarkStart", id="8", name="own"))
    gone._p.append(_mark("w:bookmarkEnd", id="8"))
    last._p.append(_mark("w:bookmarkEnd", id="7"))
    last._p.append(_mark("w:commentRangeEnd", id="3"))
    last.runs[0]._r.append(_mark("w:commentReference", id="3"))
    source = tmp_path / "s.docx"
    document.save(str(source))
    _word_edit(
        source, word.inspect(source), [{"remove_row" if in_table else "remove": "paragraph:2"}]
    )
    root = Document(str(tmp_path / "new.docx")).element.body
    marks = [node for node in root.iter() if "bookmark" in str(node.tag) or "Range" in node.tag]
    assert sorted(node.get(qn("w:id")) for node in marks) == ["3", "3", "7", "7"]
    assert [p["text"] for p in word.inspect(tmp_path / "new.docx")["paragraphs"]] == [
        "Όρος",
        "Ende",
    ]


def test_new_words_of_a_link_say_that_its_address_stays(tmp_path: Path) -> None:
    from docx.opc.constants import RELATIONSHIP_TYPE

    document = Document()
    paragraph = document.add_paragraph("Δείτε ")
    link = OxmlElement("w:hyperlink")
    link.set(
        qn("r:id"),
        document.part.relate_to(
            "https://old.example/τιμές", RELATIONSHIP_TYPE.HYPERLINK, is_external=True
        ),
    )
    run = paragraph.add_run("τιμές 2025")._r
    link.append(run)
    paragraph._p.append(link)
    paragraph.add_run(" σήμερα")
    source = tmp_path / "s.docx"
    document.save(str(source))
    inspected = word.inspect(source)
    [shown] = inspected["paragraphs"][0]["links"]
    change = {"locator": "paragraph:1", "find": "2025", "replace": "2026"}
    result = _word_edit(source, inspected, [dict(change)])
    assert result["link_addresses_unchanged"] == [
        {"locator": "paragraph:1", "replaced": "τιμές 2025", "url": shown["url"]}
    ]
    (tmp_path / "new.docx").unlink()
    other = _word_edit(source, inspected, [{**change, "find": "σήμερα", "replace": "αύριο"}])
    assert "link_addresses_unchanged" not in other


def test_a_comment_that_goes_with_its_paragraph_is_named(tmp_path: Path) -> None:
    document = Document()
    for text in ("Όρος", "解除", "Ende"):
        document.add_paragraph(text)
    document.paragraphs[1].runs[0]._r.append(_mark("w:commentReference", id="3"))
    source = tmp_path / "s.docx"
    document.save(str(source))
    result = _word_edit(source, word.inspect(source), [{"remove": "paragraph:2"}])
    [said] = result["preservation"]["added_or_removed"]
    assert "1 comment(s) on it went with it" in said


@pytest.mark.parametrize("in_place", [True, False])
@pytest.mark.parametrize(
    ("formula", "joins"),
    [
        ("=SUM(B2:B4)", False),
        ("=Πωλήσεις!B2+Πωλήσεις!B3+Πωλήσεις!B4", False),
        ("=AVERAGE('Πωλήσεις'!$B$2:$B$4)", False),
        ("=C4+1", True),
        ("=C5*1.24", True),
        ("=SUM(Άλλο!B2:B4)", True),
        ("=SUM(C$2:C4)", True),
        ("=B5/SUM(B$2:B$5)", True),
        ("=RANK(B5,B$2:B$4)", True),
    ],
)
def test_a_row_of_totals_stays_outside_the_table_above_it(
    tmp_path: Path, in_place, formula, joins
) -> None:
    import xlsxwriter

    source = tmp_path / "a.xlsx"
    with xlsxwriter.Workbook(source) as book:
        sheet = book.add_worksheet("Πωλήσεις")
        book.add_worksheet("Άλλο")
        sheet.write_row(0, 0, ["Είδος", "Ποσό", "Σύνολο ως εδώ"])
        for row, (name, value) in enumerate((("Ενοίκιο", 800), ("電気", 120), ("Gas", 60)), 1):
            sheet.write_row(row, 0, [name, value])
            sheet.write_formula(row, 2, f"=SUM(C$2:C{row})" if row > 1 else "=B2")
        names = [{"header": name} for name in ("Είδος", "Ποσό", "Σύνολο ως εδώ")]
        sheet.add_table("A1:C4", {"name": "Έξοδα", "columns": names, "autofilter": False})
        if in_place:
            sheet.conditional_format("B2:B4", {"type": "data_bar", "data_bar_2010": True})
    column = "B" if formula.count("B") and "B5" not in formula else "C"
    saved = _sheet_edit(
        source,
        sheets.inspect(source),
        [
            {"sheet": "Πωλήσεις", "cell": "A5", "value": "Γενικό"},
            {"sheet": "Πωλήσεις", "cell": f"{column}5", "formula": formula},
        ],
    )
    assert saved.tables["Έξοδα"].ref == ("A1:C5" if joins else "A1:C4")


def test_a_name_that_reads_like_a_column_takes_no_values_from_a_table() -> None:
    from alysis_code.office.cell_ranges import _uses_like_a_total

    assert _uses_like_a_total("=SUM(B:B)", 5, "Πωλήσεις", (1, 1, 3, 4))
    assert not _uses_like_a_total("=B*2", 5, "Πωλήσεις", (1, 1, 3, 4))


@pytest.mark.parametrize("in_place", [True, False])
def test_the_total_of_a_table_with_one_row_is_not_counted_twice(tmp_path: Path, in_place) -> None:
    import xlsxwriter

    source = tmp_path / "a.xlsx"
    with xlsxwriter.Workbook(source) as book:
        sheet = book.add_worksheet("Έξοδα")
        sheet.write_row(1, 0, ["電気", 10])
        columns = [{"header": "Είδος"}, {"header": "Ποσό"}]
        sheet.add_table("A1:B2", {"name": "T", "columns": columns, "autofilter": False})
        if in_place:
            sheet.conditional_format("B2", {"type": "data_bar", "data_bar_2010": True})
    spec = {
        "expected_source_sha256": sheets.inspect(source)["source_sha256"],
        "changes": [
            {"sheet": "Έξοδα", "cell": "A3", "value": "Σύνολο"},
            {"sheet": "Έξοδα", "cell": "B3", "formula": "=SUM(B2:B2)"},
        ],
    }
    result = sheets.edit(source, spec, tmp_path / "new.xlsx", tmp_path)
    assert load_workbook(tmp_path / "new.xlsx")["Έξοδα"].tables["T"].ref == "A1:B2"
    [left_out] = result["rows_outside_tables"]
    assert (left_out["sheet"], left_out["table"], left_out["row"]) == ("Έξοδα", "T", 3)


@pytest.mark.parametrize("order", [[2, 3], [3, 2]])
def test_slides_that_link_to_each_other_can_go_together(tmp_path: Path, order) -> None:
    deck = Presentation()
    for title in ("Αρχή", "目次", "Ende"):
        deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = title
    deck.slides[1].shapes.title.click_action.target_slide = deck.slides[2]
    source = tmp_path / "deck.pptx"
    deck.save(str(source))
    with pytest.raises(ValueError, match="links to the one to remove"):
        _edit(source, [{"remove_slide": 3}])
    _edit(source, [{"remove_slide": number} for number in order])
    [left] = Presentation(str(tmp_path / "new.pptx")).slides
    assert left.shapes.title.text == "Αρχή"
    assert sum("slides/slide" in name for name in _part_names(tmp_path / "new.pptx")) == 1


@pytest.mark.parametrize("in_table", [False, True])
@pytest.mark.parametrize("kind", ["field", "comment"])
def test_a_field_or_commented_passage_of_several_paragraphs_can_go_whole(
    tmp_path: Path, kind: str, in_table: bool
) -> None:
    document = Document()
    if in_table:
        table = document.add_table(rows=4, cols=1)
        paragraphs = [table.cell(row, 0).paragraphs[0] for row in range(4)]
    else:
        paragraphs = [document.add_paragraph() for _ in range(4)]
    for paragraph, text in zip(paragraphs, ("Όρος", "解除", "Klausel", "τέλος"), strict=True):
        paragraph.add_run(text)
    first, last = paragraphs[1], paragraphs[3]
    if kind == "field":
        first.runs[0]._r.insert(0, _mark("w:fldChar", fldCharType="begin"))
        last.runs[0]._r.append(_mark("w:fldChar", fldCharType="end"))
    else:
        first._p.insert(0, _mark("w:commentRangeStart", id="5"))
        last._p.append(_mark("w:commentRangeEnd", id="5"))
        last.runs[0]._r.append(_mark("w:commentReference", id="5"))
    source = tmp_path / "s.docx"
    document.save(str(source))
    action = "remove_row" if in_table else "remove"
    changes = [{action: f"paragraph:{number}"} for number in (3, 2, 4)]
    with pytest.raises(ValueError, match="holds a comment|Only part of a field"):
        _word_edit(source, word.inspect(source), [dict(changes[2])])
    _word_edit(source, word.inspect(source), changes)
    root = Document(str(tmp_path / "new.docx")).element.body
    assert [p["text"] for p in word.inspect(tmp_path / "new.docx")["paragraphs"]] == ["Όρος"]
    assert not [n for n in root.iter() if "comment" in str(n.tag) or "fldChar" in str(n.tag)]


@pytest.mark.parametrize("gone", [(1, 4), (1, 3), (2, 3)])
def test_halves_of_fields_are_not_taken_for_a_whole_one(tmp_path: Path, gone) -> None:
    document = Document()
    paragraphs = [document.add_paragraph(text) for text in ("α", "β", "旧", "δ", "Ende")]
    for number, kind in enumerate(("begin", "end", "begin", "end")):
        paragraphs[number].runs[0]._r.append(_mark("w:fldChar", fldCharType=kind))
    source = tmp_path / "s.docx"
    document.save(str(source))
    with pytest.raises(ValueError, match="Only part of a field"):
        _word_edit(source, word.inspect(source), [{"remove": f"paragraph:{n}"} for n in gone])


def test_what_stands_inside_a_field_does_not_stay_without_it(tmp_path: Path) -> None:
    document = Document()
    paragraphs = [document.add_paragraph(text) for text in ("α", "目次", "δ", "Ende")]
    paragraphs[0].runs[0]._r.append(_mark("w:fldChar", fldCharType="begin"))
    paragraphs[2].runs[0]._r.append(_mark("w:fldChar", fldCharType="end"))
    source = tmp_path / "s.docx"
    document.save(str(source))
    with pytest.raises(ValueError, match="Only part of a field"):
        _word_edit(source, word.inspect(source), [{"remove": f"paragraph:{n}"} for n in (1, 3)])
    _word_edit(source, word.inspect(source), [{"remove": "paragraph:2"}])


def calculated_by_its_program(path: Path) -> None:
    """Leave out the note that a program without a calculator puts in for its placeholders."""
    with zipfile.ZipFile(path) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    name = "xl/workbook.xml"
    parts[name] = parts[name].replace(b' fullCalcOnLoad="1"', b"")
    with zipfile.ZipFile(path, "w") as package:
        for part, data in parts.items():
            package.writestr(part, data)


@pytest.mark.parametrize("filtered", [True, False])
def test_a_change_of_look_keeps_every_saved_result(tmp_path: Path, monkeypatch, filtered) -> None:
    import json

    import xlsxwriter

    from alysis_code.office import __main__ as command
    from alysis_code.office.operations import run_operation

    def never(*_args, **_options):
        raise AssertionError("nothing to calculate")

    monkeypatch.setattr("alysis_code.office.calculation.recalculate", never)
    monkeypatch.setattr(
        command, "office_capability_status", lambda: {"calculation": {"state": "configured"}}
    )
    with xlsxwriter.Workbook(tmp_path / "a.xlsx") as book:
        sheet = book.add_worksheet("Έξοδα")
        sheet.write_row("A1", ["Ποσό", 5])
        sheet.write_formula("C1", "=_xlfn.FUTUREFUNCTION(B1)", None, 41)
        sheet.write_formula("D1", '=IF(B1>9,"ναι","")', None, "όχι")
        if filtered:
            sheet.autofilter("A1:B1")
    calculated_by_its_program(tmp_path / "a.xlsx")
    data = (tmp_path / "a.xlsx").read_bytes()

    def edit(output: str, change: dict) -> dict:
        spec = {
            "expected_source_sha256": hashlib.sha256(data).hexdigest(),
            "changes": [{"sheet": "Έξοδα", **change}],
        }
        (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        return run_operation(
            tmp_path,
            {"action": "edit", "source": "a.xlsx", "spec": "spec.json", "output": output},
            read_guard=lambda _path: None,
            write_guard=lambda _path: None,
        )

    result = edit("b.xlsx", {"range": "B1:C1", "format": {"bold": True}})
    assert result["calculation"]["state"] == "unchanged"
    sheet = load_workbook(tmp_path / "b.xlsx", data_only=True)["Έξοδα"]
    assert [sheet["C1"].value, sheet["D1"].value] == [41, "όχι"] and sheet["C1"].font.bold
    with pytest.raises(AssertionError, match="nothing to calculate"):
        edit("c.xlsx", {"cell": "B1", "value": 6})


def test_a_changed_date_is_shown_as_a_date_before_and_after(tmp_path: Path) -> None:
    source = tmp_path / "Έξοδα.xlsx"
    before = _excel_workbook(source)
    spec = {
        "expected_source_sha256": before["source_sha256"],
        "changes": [
            {"sheet": "Έξοδα", "cell": "A3", "value": "2026-03-31"},
            {"sheet": "Έξοδα", "cell": "A4", "value": 7, "format": {"number_format": "0"}},
        ],
    }
    result = sheets.edit(source, spec, tmp_path / "new.xlsx", tmp_path)
    moved, plain = result["revision_evidence"]["cell_edits"]["examples"]
    assert moved["previous"]["value"] == "2025-12-11T00:00:00"
    assert moved["current"]["value"] == "2026-03-31T00:00:00"
    assert plain["previous"]["value"] == "2025-12-12T00:00:00" and plain["current"]["value"] == 7


def test_an_empty_text_is_a_result_and_not_a_missing_one(tmp_path: Path) -> None:
    from alysis_code.office import cell_reading

    book = Workbook()
    book.active.append(["Α", '=IF(A1="Α","",1)', "=A1"])
    book.save(tmp_path / "a.xlsx")
    with zipfile.ZipFile(tmp_path / "a.xlsx") as package:
        parts = {name: package.read(name) for name in package.namelist()}
    name = "xl/worksheets/sheet1.xml"
    root = etree.fromstring(parts[name])
    cell = next(c for c in root.iter("{*}c") if c.get("r") == "B1")
    cell.set("t", "str")
    parts[name] = etree.tostring(root)
    with zipfile.ZipFile(tmp_path / "a.xlsx", "w") as package:
        for part, data in parts.items():
            package.writestr(part, data)
    data = (tmp_path / "a.xlsx").read_bytes()
    assert cell_reading.copied_rows(data, "A1:B1") == [["Α"]]
    assert "formulas_without_a_saved_result" not in cell_reading.save_csv(
        data, "A1:B1", tmp_path / "a.csv"
    )
    with pytest.raises(ValueError, match="without a saved result"):
        cell_reading.copied_rows(data, "A1:C1")


def test_a_saved_csv_holds_dates_times_and_durations_as_a_spreadsheet_shows_them(tmp_path):
    import csv
    from datetime import date, datetime, time, timedelta

    from alysis_code.office import cell_reading

    book = Workbook()
    sheet = book.active
    sheet.append(["Ημερομηνία", "Έναρξη", "Ώρα", "Διάρκεια", "Πληρώθηκε", "Ποσό"])
    sheet.append(
        [date(2026, 6, 5), datetime(2026, 6, 5, 14, 30), time(9, 5), timedelta(hours=30), True, 4.5]
    )
    sheet["D2"].number_format = "[h]:mm:ss"
    sheet.append([None, None, None, timedelta(minutes=1, seconds=5), False, 0])
    sheet["D3"].number_format = "[h]:mm:ss"
    stream = io.BytesIO()
    book.save(stream)
    output = tmp_path / "ώρες.csv"
    result = cell_reading.save_csv(stream.getvalue(), "A1:F3", output)
    assert list(csv.reader(output.read_text("utf-8").splitlines()))[1:] == [
        ["2026-06-05", "2026-06-05 14:30:00", "09:05:00", "30:00:00", "TRUE", "4.5"],
        ["", "", "", "00:01:05", "FALSE", "0"],
    ]
    assert "YYYY-MM-DD" in result["note"]


def _workbook_edit(source: Path, changes: list[dict], output: str = "new.xlsx") -> dict:
    """An edit as an agent makes it."""
    import json

    from alysis_code.office.operations import run_operation

    spec = {
        "expected_source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "changes": changes,
    }
    source.with_name("spec.json").write_text(json.dumps(spec), encoding="utf-8")
    return run_operation(
        source.parent,
        {"action": "edit", "source": source.name, "spec": "spec.json", "output": output},
        read_guard=lambda _path: None,
        write_guard=lambda _path: None,
    )


@pytest.mark.parametrize("in_place", [True, False])
def test_a_date_written_over_other_text_in_a_date_column_is_a_date(
    tmp_path: Path, in_place, monkeypatch
) -> None:
    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(tmp_path / "missing"))
    source = tmp_path / "Termine.xlsx"
    book = Workbook()
    book.security = None
    sheet = book.active
    sheet.title = "Termine"
    # A real date, a note in its place, a date as text of an import, empty text, and ISO text.
    for text in ("Liefertermin", datetime(2026, 3, 1), "offen", "31.03.2026", "", "2026-03-31"):
        sheet.append([text])
        sheet.cell(sheet.max_row, 1).number_format = "dd.mm.yyyy"
    if in_place:
        sheet.auto_filter.ref = "A1:A6"
    book.save(source)
    rows = range(3, 7)
    written = [{"sheet": "Termine", "cell": f"A{row}", "value": f"2026-04-0{row}"} for row in rows]
    result = _workbook_edit(source, written)
    assert ("cells_in_place" == result["details"].get("edit_profile")) is in_place
    saved = load_workbook(tmp_path / "new.xlsx").active
    assert [saved[f"A{row}"].value for row in (3, 4, 5)] == [
        datetime(2026, 4, 3),
        datetime(2026, 4, 4),
        datetime(2026, 4, 5),
    ]
    examples = result["details"]["revision_evidence"]["cell_edits"]["examples"]
    assert [example["current"]["type"] for example in examples] == ["d", "d", "d", "s"]
    # A column that keeps ISO dates as text goes on doing so, and that is said.
    assert saved["A6"].value == "2026-04-06"
    assert "Termine!A6 '2026-04-06'" in result["check_before_answering"][0]
    # The look of a real date asks for one.
    like = _workbook_edit(source, [{**written[3], "format_like": "A2"}], "like.xlsx")
    assert load_workbook(tmp_path / "like.xlsx").active["A6"].value == datetime(2026, 4, 6)
    assert "check_before_answering" not in like


@pytest.mark.parametrize("in_place", [True, False])
def test_what_leaves_out_a_new_row_is_pointed_out(tmp_path: Path, in_place, monkeypatch) -> None:
    import xlsxwriter

    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(tmp_path / "missing"))
    source = tmp_path / "Umsatz.xlsx"
    data, other = "Umsatz '26", "Übersicht"
    column = "'Umsatz ''26'!$B$2:$B$5"
    with xlsxwriter.Workbook(source) as book:
        sheet, summary = book.add_worksheet(data), book.add_worksheet(other)
        sheet.write_row("A1", ["Monat", "Umsatz", "Kosten", "Gewinn", "Bisher"])
        for row in range(2, 6):
            sheet.write_row(row - 1, 0, [f"Monat {row}", row, 1])
            sheet.write_formula(row - 1, 3, f"=B{row}-C{row}")
            sheet.write_formula(row - 1, 4, f"=SUM(D$2:D{row})")
        summary.write_formula("A1", f"=SUM({column})")
        summary.write_formula("A2", "=SUM('Umsatz ''26'!B:B)")
        summary.write_formula("A3", '=COUNTIF(A1:A2,"B2:B5")')
        if in_place:
            book.define_name("Umsätze", f"={column}")
            sheet.autofilter("A1:E5")
            sheet.data_validation(
                "H1", {"validate": "list", "source": "=$A$2:$A$5", "input_title": "Monat"}
            )
            chart = book.add_chart({"type": "line"})
            chart.add_series({"values": f"={column}"})
            chart.set_title({"name": "Verlauf"})
            summary.insert_chart("D2", chart)
    row = [
        {"sheet": data, "cell": "A6", "value": "Monat 6"},
        {"sheet": data, "cell": "B6", "value": 6},
        {"sheet": data, "cell": "C6", "value": 1},
    ]
    said = _workbook_edit(source, row, "row.xlsx")["check_before_answering"]
    assert "D5 =B5-C5" in said[0] and "E5 =SUM(D$2:D5)" in said[0]
    assert f"{other}!A1" in said[1] and "A2" not in said[1] and "A3" not in said[1]
    # What covers the whole list grew with it, so only the formulas are left to say.
    assert len(said) == 2
    # A filled row leaves nothing to fill in, and changing a cell or adding totals adds no row.
    filled = [
        {"sheet": data, "cell": "D6", "formula": "=B6-C6"},
        {"sheet": data, "cell": "E6", "formula": "=SUM(D$2:D6)"},
    ]
    said = _workbook_edit(source, [*row, *filled], "filled.xlsx")["check_before_answering"]
    assert not any("D5 =" in item for item in said)
    changed = _workbook_edit(source, [{"sheet": data, "cell": "B5", "value": 9}], "changed.xlsx")
    totals = [
        {"sheet": data, "cell": "A6", "value": "Summe"},
        {"sheet": data, "range": "B6:D6", "formula": "=SUM(B2:B5)"},
    ]
    total = _workbook_edit(source, totals, "total.xlsx")
    assert "check_before_answering" not in changed and "check_before_answering" not in total


@pytest.mark.parametrize(
    "long", ["A" * 100_000, "'" * 100_000, "x.1" * 40_000], ids=["letters", "quotes", "dots"]
)
def test_a_very_long_name_in_a_formula_is_read_at_once(long: str) -> None:
    started = time.monotonic()
    found = list(edit_review._ranges(f"=SUM(Daten!A2:A5,'It''s'!$B$2:$C$9)+{long}", "Blatt"))
    assert time.monotonic() - started < 5
    assert found == [("daten", (1, 2, 1, 5)), ("it's", (2, 2, 3, 9))]


def test_a_subtotal_of_earlier_rows_is_not_asked_to_grow(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(tmp_path / "missing"))
    source = tmp_path / "Jahr.xlsx"
    book = Workbook()
    book.security = None
    for month in ("Jan", "Feb", "Mar"):
        book.active.append([month, 1])
    book.active.append(["Apr"])
    book.active["D1"] = "=SUM(B1:B3)"  # The first quarter, which April is no part of.
    book.save(source)
    said = _workbook_edit(source, [{"sheet": "Sheet", "cell": "B4", "value": 2}])
    assert "D1" in said["check_before_answering"][0]
    assert "A subtotal of earlier rows" in said["check_before_answering"][0]


def test_an_array_formula_that_leaves_out_a_new_row_is_named(tmp_path: Path, monkeypatch) -> None:
    import xlsxwriter

    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(tmp_path / "missing"))
    source = tmp_path / "Liste.xlsx"
    with xlsxwriter.Workbook(source) as book:
        sheet = book.add_worksheet("Liste")
        sheet.write_column("A1", [3, 4, 5])
        sheet.write_dynamic_array_formula("C1", "=SUM(FILTER(A1:A3,A1:A3>3))", None, 9)
        sheet.write_array_formula("C2:C2", "{=SUM(A1:A9*2)}", None, 24)
    said = _workbook_edit(source, [{"sheet": "Liste", "cell": "A4", "value": 6}])
    assert "Liste!C1" in said["check_before_answering"][0]
    assert "C2" not in said["check_before_answering"][0]


@pytest.mark.parametrize("in_place", [True, False])
def test_emptying_cells_below_a_list_adds_no_row(tmp_path: Path, in_place, monkeypatch) -> None:
    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(tmp_path / "missing"))
    source = tmp_path / "Liste.xlsx"
    book = Workbook()
    book.security = None
    sheet = book.active
    for value in (3, 4, 5):
        sheet.append([value])
    sheet["C1"] = "=SUM(A1:A3)"
    if in_place:
        sheet.auto_filter.ref = "A1:A3"
    book.save(source)
    emptied = _workbook_edit(source, [{"sheet": "Sheet", "range": "A4:A9", "value": None}])
    assert "check_before_answering" not in emptied


def test_a_page_break_is_shown_and_does_not_go_unnoticed(tmp_path: Path) -> None:
    source = tmp_path / "Bericht.docx"
    document = Document()
    document.add_paragraph("Titelseite")
    document.add_page_break()
    document.add_paragraph("")
    document.add_paragraph("Zeile").add_run().add_break()
    document.add_paragraph("Kapitel").paragraph_format.page_break_before = True
    document.add_paragraph("Fazit").paragraph_format.page_break_before = False
    document.save(source)
    before = word.inspect(source)
    broken = [item["locator"] for item in before["paragraphs"] if item.get("page_break")]
    assert broken == ["paragraph:2", "paragraph:5"]
    spec = {
        "expected_source_sha256": before["source_sha256"],
        "edits": [
            {"remove": item["locator"], "expected_text_sha256": item["text_sha256"]}
            for item in before["paragraphs"][1:4]
        ],
    }
    result = word.edit(source, spec, tmp_path / "new.docx", tmp_path)
    said = result["preservation"]["added_or_removed"]
    assert ["page break" in line for line in said] == [True, False, False]


def test_a_protected_form_takes_values_in_the_cells_left_open(tmp_path: Path, monkeypatch) -> None:
    import xlsxwriter

    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(tmp_path / "missing"))
    source = tmp_path / "Reisekosten.xlsx"
    with xlsxwriter.Workbook(source) as book:
        sheet = book.add_worksheet("Formular")
        open_cell = book.add_format({"locked": False, "bg_color": "#FFFFCC"})
        sheet.protect("made-up")
        sheet.write_row("A1", ["Name", "Betrag"])
        sheet.write_blank("B2", None, open_cell)
        sheet.set_column("D:D", 12, open_cell)
        sheet.write_formula("B9", "=B2*2")

    def change(cell: str, **more) -> dict:
        return {"sheet": "Formular", "cell": cell, "value": 12.5, **more}

    _workbook_edit(source, [change("B2"), change("D5")])
    saved = load_workbook(tmp_path / "new.xlsx")["Formular"]
    assert (saved["B2"].value, saved["D5"].value, saved["B9"].value) == (12.5, 12.5, "=B2*2")
    assert saved.protection.sheet and not saved["B2"].protection.locked
    # What the owner locked stays locked, and so does the look of every cell.
    for refused in (change("B9"), change("C2"), change("B2", format={"bold": True})):
        with pytest.raises(ValueError, match="is locked"):
            _workbook_edit(source, [refused], "refused.xlsx")
    assert not (tmp_path / "refused.xlsx").exists()


def test_a_slide_folded_up_in_the_outline_view_can_be_removed(tmp_path: Path) -> None:
    deck = Presentation()
    for title in ("Αρχή", "目次", "Ende"):
        deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = title
    plain, source = tmp_path / "plain.pptx", tmp_path / "deck.pptx"
    deck.save(str(plain))
    # What PowerPoint saves when slides are folded up in its outline view.
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    links = "".join(
        f'<Relationship Id="rId{n}" Type="{office}/slide" Target="slides/slide{n}.xml"/>'
        for n in (1, 2, 3)
    )
    folded = "".join(f'<p:sld r:id="rId{n}" collapse="1"/>' for n in (1, 2, 3))
    with zipfile.ZipFile(plain) as old, zipfile.ZipFile(source, "w") as new:
        for name in old.namelist():
            if name != "ppt/viewProps.xml":
                new.writestr(name, old.read(name))
        new.writestr(
            "ppt/viewProps.xml",
            '<p:viewPr xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            f'xmlns:r="{office}"><p:outlineViewPr><p:cViewPr><p:origin x="0" y="0"/></p:cViewPr>'
            f"<p:sldLst>{folded}</p:sldLst></p:outlineViewPr></p:viewPr>",
        )
        new.writestr(
            "ppt/_rels/viewProps.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{links}</Relationships>",
        )
    _edit(source, [{"remove_slide": 2}])
    left = Presentation(str(tmp_path / "new.pptx"))
    assert [slide.shapes.title.text for slide in left.slides] == ["Αρχή", "Ende"]
    view = left.part.part_related_by(f"{office}/viewProps")
    still_folded = [item.get(qn("r:id")) for item in etree.fromstring(view.blob).iter("{*}sld")]
    assert still_folded == ["rId1", "rId3"]
    assert [view.related_part(link).slide for link in still_folded] == list(left.slides)
    assert sum("slides/slide" in name for name in _part_names(tmp_path / "new.pptx")) == 2
