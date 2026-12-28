"""Words are found when a file has curly quotes, long dashes or special spaces, and keep them."""

from __future__ import annotations

import hashlib
import json

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from pptx import Presentation

from alysis_code.documents.finding import _looker
from alysis_code.office import word
from alysis_code.office.everywhere import new_pieces, whole_matches
from alysis_code.office.operations import run_operation

CASES = [
    ("Tarif de l’été 2026", "l'été", "l'hiver", "Tarif de l’hiver 2026"),
    ("They don’t pay", "don't pay", "don't owe", "They don’t owe"),
    ("Bericht 2020–2024", "2020-2024", "2021-2025", "Bericht 2021–2025"),
    (
        "Λέει «ναι» σ’ όλα — πάντα",
        "σ' όλα - πάντα",
        "σ' όλους - πάντα",
        "Λέει «ναι» σ’ όλους — πάντα",
    ),
    ("Der Preis: 3\u202f€ „netto“", '3 € "netto"', '4 € "netto"', "Der Preis: 4\u202f€ „netto“"),
    ("Loyer : 900\u00a0€", "900 €", "950 € par mois", "Loyer : 950\u00a0€ par mois"),
    ("東京 “本社”", '"本社"', '"支店"', "東京 “支店”"),
]


@pytest.mark.parametrize(("text", "find", "replace", "after"), CASES)
def test_words_are_found_as_a_person_sees_them(text, find, replace, after):
    [new], [(times, _)] = new_pieces([(text, True)], [(find, replace)])
    assert (new, times) == (after, 1)


@pytest.mark.parametrize(
    ("text", "find", "places"),
    [
        ("a-b und 1–2 — so", "-", [1]),
        ("it's, it’s", "'", [2]),
        ("it's, it’s", "it’s", [6]),
        ("it's, it’s", "it's", [0, 6]),
        ("2020-24, 2020–24", "2020–24", [9]),
    ],
)
def test_a_sign_alone_and_a_special_one_mean_themselves(text, find, places):
    assert whole_matches(text, find)[0] == places


def test_new_signs_are_written_as_given():
    assert new_pieces([("They don’t", True)], [("don’t", "don't")])[0] == ["They don't"]
    assert new_pieces([("They don't", True)], [("don't", "don’t")])[0] == ["They don’t"]


@pytest.mark.parametrize(("text", "find", "replace", "after"), CASES)
def test_one_paragraph_and_all_paragraphs_of_a_word_file(tmp_path, text, find, replace, after):
    path = tmp_path / "Σχέδιο.docx"
    document = Document()
    document.add_paragraph(text)
    document.save(path)
    source = path.read_bytes()
    digest = {"expected_source_sha256": hashlib.sha256(source).hexdigest()}
    own = {"expected_text_sha256": hashlib.sha256(text.encode()).hexdigest()}
    for number, place in enumerate(({}, {"locator": "paragraph:1", **own})):
        output = tmp_path / f"νέο-{number}.docx"
        edits = [{"find": find, "replace": replace, **place}]
        word.edit(path, digest | {"edits": edits}, output, tmp_path)
        assert Document(output).paragraphs[0].text == after


def test_in_one_paragraph_the_exact_words_come_first(tmp_path):
    path = tmp_path / "a.docx"
    document = Document()
    document.add_paragraph("it's and it’s")
    document.add_paragraph("it’s and it’s")
    document.save(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def edit(number):
        text = document.paragraphs[number - 1].text
        edit = {
            "locator": f"paragraph:{number}",
            "expected_text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "find": "it's",
            "replace": "that's",
        }
        spec = {"expected_source_sha256": digest, "edits": [edit]}
        word.edit(path, spec, tmp_path / "b.docx", tmp_path)

    edit(1)
    assert Document(tmp_path / "b.docx").paragraphs[0].text == "that's and it’s"
    with pytest.raises(ValueError, match="exactly once"):
        edit(2)


def _run(folder, name, key, change):
    digest = hashlib.sha256((folder / name).read_bytes()).hexdigest()
    spec = json.dumps({"expected_source_sha256": digest, key: [change]})
    arguments = {"action": "edit", "source": name, "spec": spec, "output": f"new-{name}"}
    run_operation(folder, arguments, read_guard=str, write_guard=str)
    return folder / f"new-{name}"


def test_a_workbook_and_a_deck_keep_their_own_signs(tmp_path):
    text, find, replace, after = CASES[0]
    change = {"find": find, "replace": replace}
    book = Workbook()
    book.active["B2"] = text
    book.save(tmp_path / "a.xlsx")
    new = _run(tmp_path, "a.xlsx", "changes", change)
    assert load_workbook(new).active["B2"].value == after
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = text
    deck.save(tmp_path / "a.pptx")
    new = _run(tmp_path, "a.pptx", "edits", change)
    assert Presentation(new).slides[0].shapes.title.text == after


@pytest.mark.parametrize(("text", "find"), [case[:2] for case in CASES])
def test_looking_for_words_finds_them_too(text, find):
    closeness, place = _looker(find)(text)
    assert closeness == 0 and place == whole_matches(text, find)[0][0]
