"""One change for every place in a deck: "it's 2027 now, change it on all slides"."""

from __future__ import annotations

import hashlib
import json

import pytest
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches

from alysis_code.office.operations import run_operation


@pytest.fixture
def deck(tmp_path):
    deck = Presentation()
    first = deck.slides.add_slide(deck.slide_layouts[1])
    first.shapes.title.text = "Σχέδιο 2026"
    line = first.placeholders[1].text_frame.paragraphs[0]
    for text, bold in (("Μάρτιος 20", True), ("26, 24.12.2026 και 12026", False)):
        run = line.add_run()
        run.text, run.font.bold = text, bold
    first.notes_slide.notes_text_frame.text = "Πες το 2026"
    second = deck.slides.add_slide(deck.slide_layouts[6])
    table = second.shapes.add_table(1, 2, 0, 0, Inches(4), Inches(1)).table
    table.cell(0, 0).text, table.cell(0, 1).text = "Έτος", "2026"
    group = second.shapes.add_group_shape()
    group.shapes.add_textbox(0, 0, Inches(2), Inches(1)).text_frame.text = "Στόχος 2026"
    data = CategoryChartData()
    data.categories = ["α"]
    data.add_series("Έσοδα", (1,))
    chart = second.shapes.add_chart(
        XL_CHART_TYPE.PIE, 0, Inches(2), Inches(3), Inches(3), data
    ).chart
    chart.chart_title.text_frame.text = "Έσοδα 2026"
    deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(tmp_path / "Σχέδιο.pptx")
    return tmp_path


def _edit(folder, edits):
    digest = hashlib.sha256((folder / "Σχέδιο.pptx").read_bytes()).hexdigest()
    spec = json.dumps({"expected_source_sha256": digest, "edits": edits})
    arguments = {"action": "edit", "source": "Σχέδιο.pptx", "spec": spec, "output": "νέο.pptx"}
    return run_operation(folder, arguments, read_guard=str, write_guard=str)


def test_every_slide_table_group_and_note_changes(deck):
    result = _edit(deck, [{"find": "2026", "replace": "2027"}])
    first, second, _ = Presentation(deck / "νέο.pptx").slides
    assert first.shapes.title.text == "Σχέδιο 2027"
    line = first.placeholders[1].text_frame.paragraphs[0]
    assert line.text == "Μάρτιος 2027, 24.12.2027 και 12026"
    # The new words have the look the old ones began with.
    assert [(run.text, run.font.bold) for run in line.runs][0] == ("Μάρτιος 2027", True)
    assert first.notes_slide.notes_text_frame.text == "Πες το 2027"
    table, group, _chart = second.shapes
    assert table.table.cell(0, 1).text == "2027"
    assert group.shapes[0].text_frame.text == "Στόχος 2027"
    [change] = result["details"]["replaced_everywhere"]
    assert change["slides"] == [1, 2] and change["times"] == 6
    assert change["left_inside_longer_words"] == 1
    assert change["tell_the_person_it_still_stands_in"] == ["a chart"]
    assert result["details"]["edited_slides"] == [1, 2]


def test_two_names_can_change_places(deck):
    edits = [{"find": "Σχέδιο", "replace": "Στόχος"}, {"find": "Στόχος", "replace": "Σχέδιο"}]
    _edit(deck, edits)
    first, second, _ = Presentation(deck / "νέο.pptx").slides
    assert first.shapes.title.text == "Στόχος 2026"
    assert second.shapes[1].shapes[0].text_frame.text == "Σχέδιο 2026"


@pytest.mark.parametrize(
    ("find", "why"),
    [("Έσοδα", "on no slide.*a chart"), ("026", "only inside longer ones"), ("Λείπει", "no notes")],
)
def test_words_that_are_on_no_slide_say_so(deck, find, why):
    with pytest.raises(ValueError, match=why):
        _edit(deck, [{"find": find, "replace": "Χ"}])
    assert not (deck / "νέο.pptx").exists()
