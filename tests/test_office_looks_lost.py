"""New words take one look. What stood out inside the old ones must not go without a word."""

from __future__ import annotations

import hashlib
import json
import re
import zipfile

import pytest
import xlsxwriter
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor
from openpyxl import load_workbook
from pptx import Presentation
from pptx.dml.color import RGBColor as SlideColor
from pptx.enum.dml import MSO_THEME_COLOR

from alysis_code.office import word
from alysis_code.office.operations import run_operation


def _run(folder, source, changes):
    digest = hashlib.sha256((folder / source).read_bytes()).hexdigest()
    key = "changes" if source.endswith(".xlsx") else "edits"
    spec = json.dumps({"expected_source_sha256": digest, key: changes})
    output = f"νέο.{source.rpartition('.')[2]}"
    arguments = {"action": "edit", "source": source, "spec": spec, "output": output}
    details = run_operation(folder, arguments, read_guard=str, write_guard=str)["details"]
    lost = details.get("looks_lost", {})
    if lost:
        assert "don't say the formatting was kept" in lost["note"]
    return folder / output, lost.get("places", [])


def _document(folder, pieces, *, tracked=False, change=lambda document, runs: None):
    document = Document()
    line = document.add_paragraph()
    runs = [line.add_run(text) for text in pieces]
    change(document, runs)
    if tracked:
        document.settings.element.insert(0, OxmlElement("w:trackRevisions"))
    document.save(folder / "Κανόνες.docx")
    return "".join(pieces)


RULES = ("Quiet hours are from ", "10 pm to 7 am", " on every day.")
GERMAN = "Die Ruhezeit gilt täglich von 22 bis 7 Uhr"


@pytest.mark.parametrize("way", ["everywhere", "part", "text"])
@pytest.mark.parametrize("tracked", [False, True])
def test_a_sentence_written_anew_names_its_lost_look(tmp_path, way, tracked):
    def bold(_, runs):
        runs[1].bold = True

    old = _document(tmp_path, RULES, tracked=tracked, change=bold)
    shown = word.inspect(tmp_path / "Κανόνες.docx")["paragraphs"][0]
    here = {"locator": "paragraph:1", "expected_text_sha256": shown["text_sha256"]}
    edit = {
        "everywhere": {"find": old, "replace": GERMAN},
        "part": {**here, "find": old, "replace": GERMAN},
        "text": {**here, "text": GERMAN},
    }[way]
    _, lost = _run(tmp_path, "Κανόνες.docx", [edit])
    assert lost == [
        {"locator": "paragraph:1", "words": "10 pm to 7 am", "lost": {"bold": True}},
    ]


def _italic(_, runs):
    runs[1].italic = True


def _colour_and_size(_, runs):
    runs[1].font.color.rgb, runs[1].font.size = RGBColor(0xC0, 0, 0), Pt(14)


def _marked(_, runs):
    marker = OxmlElement("w:highlight")
    marker.set(qn("w:val"), "yellow")
    runs[1]._r.get_or_add_rPr().append(marker)


def _own_style(document, runs):
    document.styles.add_style("Έντονο", WD_STYLE_TYPE.CHARACTER).font.bold = True
    runs[1].style = "Έντονο"


def _link(document, runs):
    link = OxmlElement("w:hyperlink")
    address = "https://example.org/ώρες"
    link.set(
        qn("r:id"), document.part.relate_to(address, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    )
    runs[1]._r.addprevious(link)
    link.append(runs[1]._r)


@pytest.mark.parametrize(
    ("change", "look"),
    [
        (_italic, {"italic": True}),
        (_colour_and_size, {"font_size": 14.0, "font_color": "#C00000"}),
        (_marked, {"highlight": "yellow"}),
        (_own_style, {"bold": True}),
        (_link, {"link": "https://example.org/ώρες"}),
    ],
)
def test_every_look_is_named_in_every_script(tmp_path, change, look):
    old = _document(tmp_path, ("静かな時間は", "22時から7時まで", "です。"), change=change)
    edit = {"find": old, "replace": "Ώρες κοινής ησυχίας κάθε μέρα"}
    new, [lost] = _run(tmp_path, "Κανόνες.docx", [edit])
    assert lost == {"locator": "paragraph:1", "words": "22時から7時まで", "lost": look}
    assert Document(new).paragraphs[0].text == "Ώρες κοινής ησυχίας κάθε μέρα"


def test_a_link_without_any_words_left_is_not_said_to_open_its_address(tmp_path):
    old = _document(tmp_path, ("Δείτε ", "τις τιμές", " εδώ"), change=_link)
    source = tmp_path / "Κανόνες.docx"
    spec = {"expected_source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    spec["edits"] = [{"find": old, "replace": "Preise stehen auf der Seite"}]
    result = word.edit(source, spec, tmp_path / "νέο.docx", tmp_path)
    assert "link_addresses_unchanged" not in result
    assert result["looks_lost"]["places"][0]["lost"] == {"link": "https://example.org/ώρες"}


def test_plain_words_that_became_bold_are_named(tmp_path):
    def bold_beginning(_, runs):
        runs[0].bold = True

    old = _document(tmp_path, ("Wichtig:", " Bitte leise sein"), change=bold_beginning)
    _, lost = _run(tmp_path, "Κανόνες.docx", [{"find": old, "replace": "Σημαντικό: ησυχία"}])
    assert lost == [
        {"locator": "paragraph:1", "words": "Bitte leise sein", "took_on": {"bold": True}}
    ]


def test_a_document_that_keeps_every_look_says_nothing(tmp_path):
    def looks(document, runs):
        runs[1].bold = True
        # Set, but no other look than the words beside it have.
        runs[2].bold = False
        document.styles["Normal"].font.size = Pt(11)
        runs[2].font.size = Pt(11)

    _document(tmp_path, RULES, change=looks)
    edits = [
        {"find": "Quiet hours are from", "replace": "Die Ruhezeit gilt von"},
        {"find": "10 pm to 7 am", "replace": "22 bis 7 Uhr"},
        {"find": "on every day", "replace": "an jedem Tag"},
    ]
    new, lost = _run(tmp_path, "Κανόνες.docx", edits)
    assert lost == []
    assert [run.text for run in Document(new).paragraphs[0].runs if run.bold] == ["22 bis 7 Uhr"]


def test_a_look_the_edit_asks_for_and_words_only_taken_out_are_no_loss(tmp_path):
    def bold(_, runs):
        runs[1].bold = True

    old = _document(tmp_path, RULES, change=bold)
    _, lost = _run(
        tmp_path, "Κανόνες.docx", [{"find": old, "replace": GERMAN, "format": {"bold": False}}]
    )
    assert lost == []
    (tmp_path / "νέο.docx").unlink()
    here = {"locator": "paragraph:1", "find": " from 10 pm to 7 am", "replace": ""}
    digest = word.inspect(tmp_path / "Κανόνες.docx")["paragraphs"][0]["text_sha256"]
    _, lost = _run(tmp_path, "Κανόνες.docx", [{**here, "expected_text_sha256": digest}])
    assert lost == []


def test_words_changed_in_a_whole_deck_name_their_lost_look(tmp_path):
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    line = slide.placeholders[1].text_frame.paragraphs[0]
    for text in ("Ανοιχτά ", "κάθε Κυριακή", " στις 9"):
        line.add_run().text = text
    line.runs[1].font.italic = True
    line.runs[1].hyperlink.address = "https://example.org/ώρες"
    deck.save(tmp_path / "Σχέδιο.pptx")
    edit = {"find": "Ανοιχτά κάθε Κυριακή", "replace": "Sonntags offen"}
    _, lost = _run(tmp_path, "Σχέδιο.pptx", [edit])
    [place] = lost
    assert (place["slide"], place["words"]) == (1, "κάθε Κυριακή")
    assert place["lost"]["italic"] is True
    assert place["lost"]["link"].startswith("https://example.org/")
    (tmp_path / "νέο.pptx").unlink()
    assert _run(tmp_path, "Σχέδιο.pptx", [{"find": "Κυριακή", "replace": "Sonntag"}])[1] == []


@pytest.fixture
def prices(tmp_path):
    with xlsxwriter.Workbook(tmp_path / "Τιμές.xlsx") as made:
        red = made.add_format({"bold": True, "font_color": "#C00000"})
        sheet = made.add_worksheet("Φ")
        for cell in ("A1", "A2"):
            sheet.write_rich_string(cell, "Από ", red, "10 €", " την ημέρα")
    return tmp_path


def _pieces(path, cell):
    value = load_workbook(path, rich_text=True)["Φ"][cell].value
    if isinstance(value, str):
        return value
    return [(str(piece), bool(getattr(piece, "font", None) and piece.font.b)) for piece in value]


def test_a_cell_keeps_the_looks_of_the_words_that_stay(prices):
    changes = [{"sheet": "Φ", "cell": "A1", "value": "Από 12 € την ημέρα"}]
    new, lost = _run(prices, "Τιμές.xlsx", changes)
    assert _pieces(new, "A1") == [("Από ", False), ("12 €", True), (" την ημέρα", False)]
    assert _pieces(new, "A2") == [("Από ", False), ("10 €", True), (" την ημέρα", False)]
    assert lost == []


@pytest.mark.parametrize(
    ("change", "after"),
    [
        ({"value": "Ab 10 Euro täglich"}, "Ab 10 Euro täglich"),
        ({"value": 10}, None),
        ({"formula": "=5+5"}, None),
        ({"value": "Από 12 € την ημέρα", "format": {"italic": True}}, "Από 12 € την ημέρα"),
    ],
)
def test_a_cell_that_loses_its_bold_words_names_them(prices, change, after):
    new, lost = _run(prices, "Τιμές.xlsx", [{"sheet": "Φ", "cell": "A2", **change}])
    [place] = lost
    assert (place["sheet"], place["cell"], place["words"]) == ("Φ", "A2", "10 €")
    assert place["lost"]["bold"] is True and place["lost"]["font_color"] == "#C00000"
    if after:
        assert _pieces(new, "A2") == after


def test_reading_a_document_shows_only_the_words_that_stand_out(tmp_path):
    def looks(document, runs):
        runs[1].bold = True
        runs[1].font.color.rgb = RGBColor(0xC0, 0, 0)
        # Word parts a text into runs at will, for its spelling and its languages.
        plain = document.add_paragraph("Τα υπόλοιπα ")
        runs = [plain.add_run(text) for text in ("μένουν ", "東京", " όπως είναι.")]
        runs[0].bold = False
        fonts = OxmlElement("w:rFonts")
        fonts.set(qn("w:eastAsia"), "MS Mincho")
        runs[2]._r.get_or_add_rPr().append(fonts)
        heading = document.add_heading("Ώρες ", 1)
        heading.add_run("(χωρίς έμφαση)").bold = False

    _document(tmp_path, RULES, change=looks)
    read = word.inspect(tmp_path / "Κανόνες.docx")
    first, plain, heading = read["paragraphs"]
    assert first["stands_out"] == [
        {"words": "10 pm to 7 am", "bold": True, "font_color": "#C00000"}
    ]
    assert "stands_out" not in plain
    assert heading["stands_out"] == [{"words": "Ώρες", "bold": True}]
    assert "separate edits" in read["looks"]


def test_a_document_in_one_look_reads_as_before(tmp_path):
    _document(tmp_path, RULES, change=lambda document, runs: _link(document, runs))
    read = word.inspect(tmp_path / "Κανόνες.docx")
    assert "looks" not in read and "stands_out" not in read["paragraphs"][0]


def _shaded(run, color):
    shade = OxmlElement("w:shd")
    shade.set(qn("w:val"), "clear")
    shade.set(qn("w:fill"), color)
    run._r.get_or_add_rPr().append(shade)


def _font(run, **names):
    fonts = run._r.get_or_add_rPr().get_or_add_rFonts()
    for name, value in names.items():
        fonts.set(qn(f"w:{name}"), value)


def _black(_, runs):
    runs[1].font.color.rgb = RGBColor(0, 0, 0)


def _black_in_a_text_with_dark_shading(_, runs):
    for run in runs:
        _shaded(run, "1F3864")
    runs[1].font.color.rgb = RGBColor(0, 0, 0)


@pytest.mark.parametrize(
    "change",
    [
        _black,
        lambda _, runs: _shaded(runs[1], "FFFFFF"),
        # The theme of python-docx's own document has Cambria for its text.
        lambda _, runs: _font(runs[1], ascii="Cambria", hAnsi="Cambria"),
        lambda _, runs: _font(runs[1], asciiTheme="minorHAnsi", hAnsiTheme="minorHAnsi"),
        lambda _, runs: runs[1]._r.get_or_add_rPr().append(OxmlElement("w:cs")),
    ],
    ids=["black", "white behind", "the theme's font", "the theme's font by its place", "script"],
)
def test_a_document_says_nothing_of_a_look_that_nobody_can_see(tmp_path, change):
    old = _document(tmp_path, ("Ώρες ησυχίας ", "από τις δέκα", " κάθε μέρα"), change=change)
    assert "stands_out" not in word.inspect(tmp_path / "Κανόνες.docx")["paragraphs"][0]
    assert _run(tmp_path, "Κανόνες.docx", [{"find": old, "replace": GERMAN}])[1] == []


def test_black_on_a_dark_ground_and_white_on_a_coloured_one_are_looks(tmp_path):
    old = _document(tmp_path, RULES, change=_black_in_a_text_with_dark_shading)
    _, [lost] = _run(tmp_path, "Κανόνες.docx", [{"find": old, "replace": GERMAN}])
    assert lost["lost"] == {"font_color": "#000000"}
    (tmp_path / "νέο.docx").unlink()

    def white_in_yellow(document, runs):
        shade = OxmlElement("w:shd")
        shade.set(qn("w:val"), "clear")
        shade.set(qn("w:fill"), "FFFF00")
        document.paragraphs[0]._p.get_or_add_pPr().append(shade)
        _shaded(runs[1], "FFFFFF")

    old = _document(tmp_path, RULES, change=white_in_yellow)
    _, [lost] = _run(tmp_path, "Κανόνες.docx", [{"find": old, "replace": GERMAN}])
    assert lost["lost"] == {"background": "#FFFFFF"}


def test_what_a_table_style_colours_is_not_guessed(tmp_path):
    document = Document()
    table = document.add_table(rows=2, cols=1, style="Medium Shading 1 Accent 1")
    for row in table.rows:  # The first row is bold and white by the style, the second isn't.
        line = row.cells[0].paragraphs[0]
        runs = [line.add_run(text) for text in ("Τιμή ", "δέκα ευρώ", " την ημέρα")]
        runs[1].font.color.rgb, runs[1].bold = RGBColor(0xFF, 0xFF, 0xFF), True
    document.save(tmp_path / "Τιμές.docx")
    edit = {"find": "Τιμή δέκα ευρώ την ημέρα", "replace": "Zehn Euro am Tag"}
    _, lost = _run(tmp_path, "Τιμές.docx", [edit])
    assert lost == []


def _deck(folder, change):
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    box = slide.shapes.add_textbox(0, 0, Pt(300), Pt(50))
    for shape in (slide.placeholders[1], box):
        frame = shape.text_frame
        for text in ("Ανοιχτά ", "κάθε Κυριακή", " στις 9"):
            frame.paragraphs[0].add_run().text = text
        change(frame.paragraphs[0].runs[1], shape is box)
    deck.save(folder / "Σχέδιο.pptx")
    return [{"find": "Ανοιχτά κάθε Κυριακή στις 9", "replace": "Sonntags ab 9 Uhr offen"}]


def _same_as_inherited(run, in_box):
    run.font.size = Pt(18 if in_box else 32)  # The master's body text has 32 points.
    run.font.color.theme_color = MSO_THEME_COLOR.TEXT_1
    run.font.name = "+mn-lt"


def _raised(run, _):
    run._r.get_or_add_rPr().set("baseline", "30.5%")


def test_a_deck_says_nothing_of_a_look_that_its_text_has_anyway(tmp_path):
    assert _run(tmp_path, "Σχέδιο.pptx", _deck(tmp_path, _same_as_inherited))[1] == []


def test_a_deck_with_shares_written_as_percentages_is_changed(tmp_path):
    new, lost = _run(tmp_path, "Σχέδιο.pptx", _deck(tmp_path, _raised))
    assert [place["lost"] for place in lost] == [{"superscript": True}] * 2
    texts = [shape.text_frame.text for shape in Presentation(new).slides[0].shapes]
    assert texts.count("Sonntags ab 9 Uhr offen") == 2


def _with_other_size_and_colour(run, _):
    run.font.size, run.font.color.rgb = Pt(18.5), SlideColor.from_string("C00000")


def test_a_deck_names_a_look_that_differs_from_what_its_text_inherits(tmp_path):
    _, lost = _run(tmp_path, "Σχέδιο.pptx", _deck(tmp_path, _with_other_size_and_colour))
    assert [place["lost"] for place in lost] == [
        {"font_size": 18.5, "font_color": "#C00000"},
    ] * 2


@pytest.mark.parametrize(
    "look",
    ['<color rgb="FF000000"/>', '<color indexed="8"/>', '<color theme="1"/>', "", '<b val="0"/>'],
)
def test_a_cell_says_nothing_of_a_look_that_nobody_can_see(prices, look):
    source = prices / "Τιμές.xlsx"
    with zipfile.ZipFile(source) as made:
        parts = {name: made.read(name) for name in made.namelist()}
    texts = parts["xl/sharedStrings.xml"].decode()
    parts["xl/sharedStrings.xml"] = re.sub(
        r"<rPr><b/>.*?</rPr>", f"<rPr>{look}</rPr>", texts
    ).encode()
    with zipfile.ZipFile(source, "w") as made:
        for name, data in parts.items():
            made.writestr(name, data)
    changes = [{"sheet": "Φ", "cell": "A1", "value": "Zehn Euro am Tag"}]
    assert _run(prices, "Τιμές.xlsx", changes)[1] == []
