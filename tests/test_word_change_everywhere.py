"""One change for every place in a Word file: "change the rent to 1.250 € everywhere"."""

from __future__ import annotations

import hashlib

import pytest
from docx import Document

from alysis_code.office import word
from alysis_code.office.everywhere import whole_matches


@pytest.fixture
def contract(tmp_path):
    path = tmp_path / "Μισθωτήριο.docx"
    document = Document()
    document.add_paragraph("Η μίσθωση είναι 1.240 € και η εγγύηση 11.240 €.")
    line = document.add_paragraph("Ο κ. ")
    line.add_run("Παππάς").bold = True
    line.add_run(" πληρώνει 1.240\u00a0€, και ο Παππάς πάλι 1.240 €. Οι Παππάδες όχι.")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Παππάς", "1.240 €"
    document.sections[0].footer.paragraphs[0].text = "Παππάς & Υιοί"
    document.save(path)
    return path


def _edit(path, edits):
    spec = {"expected_source_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    return word.edit(path, spec | {"edits": edits}, path.with_name("νέο.docx"), path.parent)


def test_every_place_changes_and_longer_figures_stay(contract):
    result = _edit(contract, [{"find": "1.240 €", "replace": "1.250 €"}])
    new = Document(contract.with_name("νέο.docx"))
    assert [p.text for p in new.paragraphs] == [
        "Η μίσθωση είναι 1.250 € και η εγγύηση 11.240 €.",
        "Ο κ. Παππάς πληρώνει 1.250\u00a0€, και ο Παππάς πάλι 1.250 €. Οι Παππάδες όχι.",
    ]
    assert new.tables[0].cell(0, 1).text == "1.250 €"
    [change] = result["preservation"]["replaced_everywhere"]
    assert len(change["paragraphs"]) == 3 and change["left_inside_longer_words"] == 1


@pytest.mark.parametrize(
    ("find", "text", "places"),
    [
        ("2026", "Vom 24.12.2026 bis 2026-12-31, Nr. 12026", [10, 19]),
        ("240 €", "1.240 €, 240 €, 1,240 €", [9]),
        ("5 %", "15 % und 5 %, 2,5 %", [9]),
        ("3", "3 oder 3,50 oder 1.3", [0]),
        ("Anna", "Annas Haus, Anna-Lena, (Anna)", [12, 24]),
        ("東京", "東京に行く。東京支店", [0, 6]),
        ("Tokyo", "Tokyo支店, Tokyos", [0]),
        ("ירושלים", "בירושלים", [1]),
    ],
)
def test_what_counts_as_a_place_of_its_own(find, text, places):
    assert whole_matches(text, find)[0] == places


def test_a_name_keeps_its_look_and_the_footer_is_named(contract):
    result = _edit(
        contract,
        [{"find": "Παππάς", "replace": "Νικολάου"}, {"find": "1.240 €", "format": {"bold": True}}],
    )
    line = Document(contract.with_name("νέο.docx")).paragraphs[1]
    assert line.text.count("Νικολάου") == 2 and "Παππάδες" in line.text
    assert {run.text: bool(run.bold) for run in line.runs}["Νικολάου"]
    assert [
        change.get("tell_the_person_it_still_stands_in")
        for change in result["preservation"]["replaced_everywhere"]
    ] == [["footer"], None]


@pytest.mark.parametrize(
    ("edits", "why"),
    [
        ([{"find": "240", "replace": "250"}], "only inside longer ones"),
        ([{"find": "Υιοί", "replace": "Κόρες"}], "footer"),
        ([{"find": "Παππάς"}], "replace, format or both"),
        (
            [{"find": "Ο κ. Παππάς", "replace": "Α"}, {"find": "Παππάς", "replace": "Β"}],
            "Two edits change the same words",
        ),
    ],
    ids=["part-of-a-figure", "only-in-the-footer", "nothing-to-do", "overlap"],
)
def test_what_cannot_be_changed_everywhere_says_why(contract, edits, why):
    with pytest.raises(ValueError, match=why):
        _edit(contract, edits)
    assert not contract.with_name("νέο.docx").exists()
