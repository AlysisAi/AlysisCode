"""Colour, size, alignment and weight of text, asked for in the same words in Word and PowerPoint."""

from __future__ import annotations

import pytest
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Pt
from pptx import Presentation
from pptx.enum.text import PP_ALIGN

from alysis_code.office import slides, word

RED = {"font_color": "#C00000", "font_size": 28, "align": "center", "bold": True}


def _word(tmp_path, **spec):
    path = tmp_path / "a.docx"
    word.create(spec, path, tmp_path)
    return path


def _edit_word(path, tmp_path, *changes, name="b.docx"):
    listed = word.inspect(path)
    digests = {item["locator"]: item["text_sha256"] for item in listed["paragraphs"]}
    edits = []
    for change in changes:
        place = next(
            change[key] for key in ("locator", "insert_before", "insert_after") if key in change
        )
        edits.append({**change, "expected_text_sha256": digests[place]})
    output = tmp_path / name
    word.edit(
        path,
        {"expected_source_sha256": listed["source_sha256"], "edits": edits},
        output,
        tmp_path,
    )
    return Document(output)


def _looks(paragraph):
    return [
        (run.text, run.bold, str(run.font.color.rgb) if run.font.color.rgb else None)
        for run in paragraph.runs
    ]


def test_a_word_document_is_created_with_the_look_asked_for(tmp_path):
    path = _word(
        tmp_path,
        title={"text": "Τιμοκατάλογος", "format": RED},
        blocks=[
            {"kind": "heading", "text": "Σύνοψη", "format": {"font_color": "#1F4E79"}},
            {
                "kind": "paragraph",
                "runs": [
                    {"text": "Έως "},
                    {
                        "text": "σήμερα",
                        "format": {"italic": True, "underline": True, "bold": False},
                    },
                ],
                "format": {"bold": True, "align": "right"},
            },
            {
                "kind": "table",
                "rows": [["Είδος", {"text": "Τιμή", "format": {"align": "right"}}], ["Μήλα", "2"]],
            },
        ],
    )
    document = Document(path)
    title, heading, paragraph = document.paragraphs[:3]
    assert document.core_properties.title == "Τιμοκατάλογος"
    assert title.style.name == "Title" and title.alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert _looks(title) == [("Τιμοκατάλογος", True, "C00000")]
    assert title.runs[0].font.size == Pt(28)
    assert _looks(heading) == [("Σύνοψη", None, "1F4E79")]
    assert paragraph.alignment == WD_ALIGN_PARAGRAPH.RIGHT
    first, second = paragraph.runs
    assert first.bold and not first.italic
    assert second.bold is False and second.italic and second.underline
    header = document.tables[0].rows[0].cells[1].paragraphs[0]
    assert header.alignment == WD_ALIGN_PARAGRAPH.RIGHT and header.runs[0].bold


def test_left_and_right_are_sides_of_the_page_in_right_to_left_text(tmp_path):
    # Word stores the side where the lines begin.
    path = _word(
        tmp_path,
        blocks=[
            {
                "kind": "paragraph",
                "text": "שלום עולם",
                "format": {"align": "left", "font_size": 20},
            },
            {"kind": "paragraph", "text": "Hello", "format": {"align": "left"}},
        ],
    )
    hebrew, english = Document(path).paragraphs
    assert hebrew._p.pPr.find(qn("w:jc")).get(qn("w:val")) == "right"
    assert english._p.pPr.find(qn("w:jc")).get(qn("w:val")) == "left"
    assert hebrew.runs[0]._r.rPr.find(qn("w:szCs")).get(qn("w:val")) == "40"
    order = [child.tag for child in hebrew._p.pPr]
    assert order.index(qn("w:bidi")) < order.index(qn("w:jc"))
    edited = _edit_word(path, tmp_path, {"locator": "paragraph:1", "format": {"align": "right"}})
    assert edited.paragraphs[0]._p.pPr.find(qn("w:jc")).get(qn("w:val")) == "left"


def test_existing_word_text_gets_a_new_look_and_keeps_the_rest(tmp_path):
    source = tmp_path / "old.docx"
    document = Document()
    paragraph = document.add_paragraph("Η παράδοση ")
    italic = paragraph.add_run("γίνεται στις 5 Μαΐου")
    italic.italic = True
    italic.font.name = "Georgia"
    document.add_paragraph("Δεύτερη")
    document.add_paragraph("Τρίτη")
    document.save(source)
    edited = _edit_word(
        source,
        tmp_path,
        {"locator": "paragraph:1", "find": "5 Μαΐου", "format": {"bold": True}},
        {"locator": "paragraph:2", "find": "Δεύτερη", "replace": "Νέα", "format": RED},
        {"insert_before": "paragraph:1", "text": "Προσφορά", "format": RED},
    )
    added, first, second, third = edited.paragraphs
    assert _looks(added) == [("Προσφορά", True, "C00000")]
    assert added.alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert _looks(first) == [
        ("Η παράδοση ", None, None),
        ("γίνεται στις ", None, None),
        ("5 Μαΐου", True, None),
    ]
    assert all(run.italic and run.font.name == "Georgia" for run in first.runs[1:])
    assert first.alignment is None
    assert _looks(second) == [("Νέα", True, "C00000")]
    assert _looks(third) == [("Τρίτη", None, None)]


def test_words_across_runs_tabs_and_links_are_formatted(tmp_path):
    path = _word(
        tmp_path,
        blocks=[
            {
                "kind": "paragraph",
                "runs": [
                    {"text": "Πηγή:\tτο "},
                    {"text": "μητρώο τιμών", "url": "https://example.invalid/α"},
                    {"text": " του 2026"},
                ],
            }
        ],
    )
    edited = _edit_word(
        path,
        tmp_path,
        {"locator": "paragraph:1", "find": "\tτο μητρώο", "format": {"bold": True}},
    )
    paragraph = edited.paragraphs[0]
    assert paragraph.text == "Πηγή:\tτο μητρώο τιμών του 2026"
    bold = "".join(
        node.text
        for run in paragraph._p.iter(qn("w:r"))
        if run.rPr is not None and run.rPr.find(qn("w:b")) is not None
        for node in run.iter(qn("w:t"))
    )
    assert bold == "το μητρώο"
    assert paragraph.hyperlinks[0].text == "μητρώο τιμών"


def _edit_slides(path, tmp_path, *changes):
    listed = slides.inspect(path)
    output = tmp_path / "b.pptx"
    slides.edit(
        path,
        {"expected_source_sha256": listed["source_sha256"], "edits": list(changes)},
        output,
        tmp_path,
    )
    return Presentation(output).slides[0].shapes


def _digest(text):
    return slides._hash(text)


def test_slides_take_the_same_format(tmp_path):
    path = tmp_path / "a.pptx"
    slides.create(
        {
            "slides": [
                {
                    "title": {"text": "Πωλήσεις", "format": RED},
                    "body": [
                        "Απλό",
                        {
                            "runs": [
                                {"text": "Έως "},
                                {"text": "10%", "format": {"font_color": "#00AA00"}},
                            ],
                            "format": {"italic": True},
                        },
                    ],
                    "elements": [
                        {
                            "type": "text",
                            "text": "Πλαίσιο",
                            "format": {"align": "right", "font_size": 12},
                            "x": 1,
                            "y": 6,
                            "width": 4,
                            "height": 1,
                        }
                    ],
                }
            ]
        },
        path,
        tmp_path,
    )
    title, body, box = Presentation(path).slides[0].shapes
    heading = title.text_frame.paragraphs[0]
    assert heading.alignment == PP_ALIGN.CENTER
    assert str(heading.runs[0].font.color.rgb) == "C00000" and heading.runs[0].font.size == Pt(28)
    plain, styled = body.text_frame.paragraphs
    assert not plain.runs[0].font.italic and all(run.font.italic for run in styled.runs)
    assert str(styled.runs[1].font.color.rgb) == "00AA00"
    assert box.text_frame.paragraphs[0].alignment == PP_ALIGN.RIGHT
    assert box.text_frame.paragraphs[0].runs[0].font.size == Pt(12)

    title, body, box = _edit_slides(
        path,
        tmp_path,
        {
            "slide": 1,
            "shape_id": title.shape_id,
            "expected_text_sha256": _digest("Πωλήσεις"),
            "text": "Έσοδα",
            "format": {"font_color": "#0000FF"},
        },
        {
            "slide": 1,
            "shape_id": body.shape_id,
            "expected_text_sha256": _digest("Απλό\nΈως 10%"),
            "format": {"bold": True, "align": "center"},
        },
    )
    assert title.text_frame.text == "Έσοδα"
    assert str(title.text_frame.paragraphs[0].runs[0].font.color.rgb) == "0000FF"
    assert body.text_frame.text == "Απλό\nΈως 10%"
    for paragraph in body.text_frame.paragraphs:
        assert paragraph.alignment == PP_ALIGN.CENTER
        assert all(run.font.bold for run in paragraph.runs)
    assert str(body.text_frame.paragraphs[1].runs[1].font.color.rgb) == "00AA00"


@pytest.mark.parametrize(
    ("style", "message"),
    [
        ({}, "format must be an object"),
        ({"colour": "red"}, "Unsupported format fields: colour. Allowed: align, bold"),
        ({"font_color": "red"}, "#RRGGBB"),
        ({"font_size": 0}, "from 6 to 200 points"),
        ({"bold": "yes"}, "bold must be true or false"),
        ({"align": "middle"}, "align must be left, center or right"),
    ],
)
def test_a_format_that_cannot_be_applied_is_refused_with_what_is_possible(tmp_path, style, message):
    with pytest.raises(ValueError, match=message):
        _word(tmp_path, blocks=[{"kind": "paragraph", "text": "α", "format": style}])
    spec = {"slides": [{"title": {"text": "α", "format": style}}]}
    with pytest.raises(ValueError, match=message):
        slides.create(spec, tmp_path / "a.pptx", tmp_path)


def test_alignment_of_single_words_is_refused(tmp_path):
    runs = [{"text": "α", "format": {"align": "center"}}]
    with pytest.raises(ValueError, match="align belongs in the format of the whole paragraph"):
        _word(tmp_path, blocks=[{"kind": "paragraph", "runs": runs}])
