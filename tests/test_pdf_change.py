"""Changing a person's own PDF: what was asked for is done, and everything else stays."""

from __future__ import annotations

import json
import random
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

pytest.importorskip("pypdf")
pytest.importorskip("reportlab")

import pypdfium2 as pdfium
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Text
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    TextStringObject,
)
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen.canvas import Canvas

from alysis_code.documents import __main__ as documents
from alysis_code.documents import pdf_editing, pdf_program
from alysis_code.documents.pdf_change.request import checked, page_numbers
from alysis_code.documents.pdf_change.words import Words
from alysis_code.office.operations import run_operation


def edit(root: Path, source: str, *edits: dict, output: str = "new.pdf", **spec) -> dict:
    return run_operation(
        root,
        {
            "action": "edit",
            "source": source,
            "spec": json.dumps({"edits": edits, **spec}),
            "output": output,
        },
        read_guard=lambda path: None,
        write_guard=lambda path: None,
    )


def texts(path: Path, password: str | None = None) -> list[str]:
    with pdfium.PdfDocument(path, password=password) as pdf:
        return [page.get_textpage().get_text_range() for page in pdf]


def everything(path: Path) -> str:
    """All that can be read out of the file by any means, each stream unpacked."""
    data = path.read_bytes()
    parts = [data]
    for piece in data.split(b"stream")[1:]:
        try:
            parts.append(zlib.decompressobj().decompress(piece.lstrip(b"\r\n")))
        except zlib.error:
            continue
    raw = b"\n".join(parts)
    reader = PdfReader(path)
    words = [page.extract_text() for page in reader.pages] + texts(path)
    words += [str(reader.metadata), str(reader.outline), str(reader.get_fields())]
    words += [str(page.get("/Annots") and [a.get_object() for a in page["/Annots"]]) for page in reader.pages]  # fmt: skip
    words += [raw.decode("latin-1"), raw.decode("utf-16-be", "ignore"), raw[1:].decode("utf-16-be", "ignore")]  # fmt: skip
    return "\n".join(words)


def seen(path: Path, page: int = 0, scale: float = 1.0):
    with pdfium.PdfDocument(path) as pdf:
        return pdf[page].render(scale=scale).to_pil().convert("RGB")


@pytest.fixture
def letter(tmp_path):
    """Two pages that hold the name in every place a PDF can hold one."""
    documents._font_setup()
    path = tmp_path / "letter.pdf"
    canvas = Canvas(str(path), pagesize=(400, 500))
    canvas.setTitle("Σύμβαση Ελένη Βλάχου")
    canvas.setFont("AlysisDocumentRegular", 12)
    canvas.bookmarkPage("one")
    canvas.addOutlineEntry("Ελένη Βλάχου", "one")
    canvas.addOutlineEntry("Όροι", "one")
    canvas.drawString(40, 440, "Η κυρία Ελένη Βλάχου, Πάτρα, συμφωνεί.")
    canvas.drawString(40, 420, "ΕΛΕΝΗ ΒΛΑΧΟΥ και Νίκος Αντωνίου")
    canvas.drawString(40, 400, "Υπογράφει η Ελένη")
    canvas.drawString(40, 385, "Βλάχου αύριο. Της Ελένης Βλάχου.")
    canvas.linkURL("mailto:Eleni.Vlachou@example.org", (40, 340, 200, 360))
    canvas.linkURL("https://example.org/rules", (40, 300, 200, 320))
    canvas.beginForm("head")
    canvas.setFont("AlysisDocumentRegular", 9)
    canvas.drawString(40, 480, "Φάκελος Ελένη Βλάχου 2026")
    canvas.endForm()
    canvas.doForm("head")
    canvas.showPage()
    canvas.doForm("head")
    canvas.setFont("AlysisDocumentRegular", 12)
    canvas.drawString(40, 440, "Δεύτερη σελίδα")
    canvas.save()
    writer = PdfWriter(clone_from=str(path))
    writer.add_annotation(0, Text(rect=(300, 300, 320, 320), text="Ρώτα την Ελένη Βλάχου"))
    writer.add_attachment("notes.txt", "Τηλέφωνο: Ελένη Βλάχου 210".encode())
    writer.add_attachment("other.txt", b"nothing in here")
    writer.root_object[NameObject("/Extra")] = writer._add_object(TextStringObject("Ελένη Βλάχου"))
    writer.write(str(path))
    return path


NAMES = ["Ελένη Βλάχου", "Ελένης Βλάχου", "Eleni.Vlachou"]


def test_a_blacked_out_name_is_nowhere_in_the_file_and_all_else_stays(letter):
    before = letter.read_bytes()
    report = edit(letter.parent, "letter.pdf", {"black_out": NAMES})
    new = letter.parent / "new.pdf"
    found = everything(new).casefold()
    for word in ("Ελένη", "ΕΛΕΝΗ", "Βλάχου", "ΒΛΑΧΟΥ", "Vlachou"):
        assert word.casefold() not in found
    first, second = texts(new)
    for kept in ("Η κυρία", "Πάτρα, συμφωνεί.", "Νίκος Αντωνίου", "Υπογράφει η", "αύριο. Της"):
        assert kept in first
    assert "Φάκελος" in first and "Φάκελος" in second and "Δεύτερη σελίδα" in second
    reader = PdfReader(new)
    assert [item.title for item in reader.outline][1] == "Όροι"
    assert "https://example.org/rules" in str(
        [link.get_object()["/A"] for link in reader.pages[0]["/Annots"]]
    )
    assert reader.attachments["other.txt"] == [b"nothing in here"]
    assert report["blacked_out"] == {"Ελένη Βλάχου": 5, "Ελένης Βλάχου": 1, "Eleni.Vlachou": 0}
    assert set(report["also_removed_from"]) >= {"links", "notes", "attached files", "properties"}
    assert any("Gone as a whole" in note and "attached file" in note for note in report["notes"])
    assert letter.read_bytes() == before
    # Every place it stood in is black.
    picture = seen(new, scale=2)
    dark = sum(1 for pixel in picture.get_flattened_data() if max(pixel) < 20)
    assert dark > 4_000


def test_a_name_that_may_be_left_in_another_form_is_named(letter):
    report = edit(letter.parent, "letter.pdf", {"black_out": ["Ελένη Βλάχου"]})
    assert "Ελένης" in report["still_in_the_file"]
    assert "still_in_the_file" in " ".join(report["notes"])


@pytest.mark.parametrize(
    ("word", "text", "left"),
    [
        ("Ann", "Anna saw Ann, Ann's and ANN.", "Anna saw ███, ███'s and ███."),
        ("Müller", "Muller müller Mül-\nler Müllerin", "██████ ██████ ████████ Müllerin"),
        ("Sommer", "S o m m e r Sommerfest", "███████████ Sommerfest"),
        ("Eva", "E v a, Evas eva", "█████, Evas ███"),
        ("123", "1 2 3 und 123", "1 2 3 und ███"),
        ("王小明", "我叫王小明。", "我叫███。"),
        ("王明", "王　明 李小明 王 明", "███ 李小明 ███"),
        ("山田太郎", "山 田　太 郎様", "███████様"),
        ("김민수", "김 민 수 귀하", "█████ 귀하"),
        ("12", "12 1.2 112 12", "██ 1.2 112 ██"),
        ("דנה", "שלום דנה כהן", "שלום ███ כהן"),
    ],
)
def test_words_are_found_as_a_reader_finds_them(word, text, left):
    assert Words([word]).without(text) == left


def _scan(path: Path) -> None:
    image = Image.new("L", (800, 1000), 255)
    pen = ImageDraw.Draw(image)
    pen.rectangle((100, 100, 300, 140), fill=90)  # The "name".
    pen.rectangle((100, 600, 700, 640), fill=120)
    canvas = Canvas(str(path), pagesize=(400, 500))
    canvas.drawInlineImage(image, 0, 0, 400, 500)
    canvas.save()


@pytest.mark.parametrize("turned", [0, 90])
def test_a_place_that_ends_inside_a_word_is_noticed(tmp_path, turned):
    canvas = Canvas(str(tmp_path / "in.pdf"), pagesize=(400, 300))
    if turned:  # As from a scanner: the page lies on its side and is shown upright.
        canvas.setPageRotation(90)
        canvas.translate(300, 0)
        canvas.rotate(90)
    canvas.setFont("Helvetica", 12)
    canvas.drawString(50, 200, "dass Mira Sommer")
    start = 50 + pdfmetrics.stringWidth("dass ", "Helvetica", 12)
    end = 50 + pdfmetrics.stringWidth("dass Mira", "Helvetica", 12)
    canvas.save()
    letter = pdfmetrics.stringWidth("M", "Helvetica", 12)

    def noted(left, right):
        place = [left / 400, 86 / 300, right / 400, 104 / 300]
        report = edit(tmp_path, "in.pdf", {"black_out_area": place, "page": 1})
        (tmp_path / "new.pdf").unlink()
        return any("through a word" in note for note in report.get("notes", ()))

    assert not noted(start - 1, end + 1)
    assert noted(start + letter / 2, end + 1)  # Half a letter can still be read.
    assert noted(start - 1, end - letter / 2)
    assert noted(start - 12, end + 1)  # Into the word before it.


def test_a_name_in_a_scan_is_said_to_be_unfindable_and_goes_by_its_place(tmp_path):
    _scan(tmp_path / "scan.pdf")
    with pytest.raises(ValueError, match=r"only a picture.*asset_view.*black_out_area"):
        edit(tmp_path, "scan.pdf", {"black_out": ["Berg"]})
    assert not (tmp_path / "new.pdf").exists()
    report = edit(tmp_path, "scan.pdf", {"black_out_area": [0.1, 0.08, 0.4, 0.16], "page": 1})
    assert "now a picture" in " ".join(report["notes"])
    reader = PdfReader(tmp_path / "new.pdf")
    (image,) = reader.pages[0].images
    picture = image.image.convert("L")
    width, height = picture.size
    assert max(picture.crop((int(width * 0.13), int(height * 0.1), int(width * 0.37), int(height * 0.14))).get_flattened_data()) < 40  # fmt: skip
    assert 90 < picture.getpixel((width // 2, int(height * 0.62))) < 150


@pytest.mark.parametrize(
    "hidden",
    [
        "q BT 3 Tr /F1 12 Tf 40 400 Td (Anna Berg) Tj ET Q",  # As a scanning app leaves its text.
        "q 1 g BT /F1 12 Tf 40 400 Td (Anna Berg) Tj ET Q",
        "q 0 0 9 9 re W n BT /F1 12 Tf 40 400 Td (Anna Berg) Tj ET Q",
        "BT /F1 12 Tf 40 900 Td (Anna Berg) Tj ET",
        "BT /F1 12 Tf 40 400 Td [(A) -20 (nn) 30 (a) -300 (Berg)] TJ ET",
        "/Span <</ActualText (Anna Berg)>> BDC EMC",
        "/Span <</ActualText (Anna Berg > all)>> BDC EMC",
        "/Span <</ActualText (<< Anna Berg)>> BDC EMC",
        "/Span <</ActualText (Anna Berg)/A <</B 1>>/C 2>> BDC EMC",
        "/Span <</ActualText (Anna Berg)/MCID 1>>%note\nBDC EMC",
        "/Span <</Alt [(1) <416E6E612042657267>]>> DP",
        "/Span <</ActualText (Anna)>> BDC EMC /Span <</ActualText (Berg)>> BDC EMC",
    ],
    ids=[
        "no ink",
        "white",
        "cut off",
        "beside the page",
        "single letters",
        "read aloud",
        "with a sign",
        "with two signs",
        "nested",
        "with a comment",
        "a point",
        "in pieces",
    ],
)
def test_a_name_that_nobody_sees_is_taken_out_too(tmp_path, hidden):
    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500))
    canvas.setFont("Helvetica", 12)
    canvas.drawString(40, 300, "Anna Berg signs. The rest stays.")
    canvas._code.append(hidden)
    canvas.save()
    edit(tmp_path, "a.pdf", {"black_out": ["Anna Berg"]})
    found = everything(tmp_path / "new.pdf")
    assert "Anna" not in found and "Berg" not in found
    assert "signs. The rest stays." in texts(tmp_path / "new.pdf")[0]


HIDDEN = b"/Span <</ActualText (Anna Berg > 1)>> BDC BT ET EMC"


@pytest.mark.parametrize("pages", [None, "1"], ids=["everywhere", "one page"])
@pytest.mark.parametrize("place", ["drawing", "drawing in a drawing", "note", "named"])
def test_a_name_beside_the_letters_of_a_drawing_is_taken_out(tmp_path, place, pages):
    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500))
    canvas.drawString(40, 300, "Anna Berg signs. The rest stays.")
    if place == "named":
        canvas._code.append("/Span /P1 BDC EMC")
    if place.startswith("drawing"):
        canvas._code.append("/D1 Do")
    canvas.save()
    writer = PdfWriter(clone_from=tmp_path / "a.pdf")
    page = writer.pages[0]

    def drawing(content, **resources):
        stream = DecodedStreamObject()
        stream.set_data(content)
        box = ArrayObject(map(NumberObject, (0, 0, 9, 9)))
        entries = {"/Type": NameObject("/XObject"), "/Subtype": NameObject("/Form"), "/BBox": box}
        inner = DictionaryObject({NameObject(f"/{key}"): value for key, value in resources.items()})
        entries["/Resources"] = DictionaryObject({NameObject("/XObject"): inner})
        stream.update({NameObject(key): value for key, value in entries.items()})
        return writer._add_object(stream)

    held = drawing(HIDDEN)
    if place == "drawing in a drawing":
        held = drawing(b"/D2 Do", D2=held)
    if place == "note":
        note = Text(rect=(0, 0, 9, 9), text="ok")
        note[NameObject("/AP")] = DictionaryObject({NameObject("/N"): held})
        writer.add_annotation(0, note)
    elif place == "named":
        mark = DictionaryObject({NameObject("/ActualText"): TextStringObject("Anna Berg")})
        named = DictionaryObject({NameObject("/P1"): mark})
        page["/Resources"][NameObject("/Properties")] = named
    else:
        objects = DictionaryObject({NameObject("/D1"): held})
        page["/Resources"][NameObject("/XObject")] = objects
    writer.write(tmp_path / "a.pdf")
    assert "Anna" in everything(tmp_path / "a.pdf")
    edit(tmp_path, "a.pdf", {"black_out": ["Anna Berg"], **({"pages": pages} if pages else {})})
    found = everything(tmp_path / "new.pdf")
    assert "Anna" not in found and "Berg" not in found
    assert "signs. The rest stays." in texts(tmp_path / "new.pdf")[0]


def test_a_long_page_is_blacked_out_soon(tmp_path):
    from alysis_code.documents.pdf_change.black_out import _TELLING_MARK

    lines = b"BT /F1 9 Tf 40 700 Td (Invoice line text) Tj ET\n" * 20_000
    start = time.perf_counter()
    assert not _TELLING_MARK.search(b"/P <</MCID 0>> BDC " + lines + b"EMC")
    assert _TELLING_MARK.search(lines + b"/P << /Lang (el)>> BDC EMC")
    assert time.perf_counter() - start < 2


def test_blacking_out_never_replaces_the_file_with_the_words(letter):
    with pytest.raises(ValueError, match="new output path"):
        edit(letter.parent, "letter.pdf", {"black_out": NAMES}, output="letter.pdf")


def test_only_the_chosen_pages_are_blacked_out(letter):
    report = edit(letter.parent, "letter.pdf", {"black_out": NAMES, "pages": "2"})
    first, second = texts(letter.parent / "new.pdf")
    assert "Ελένη Βλάχου" in first and "Ελένη" not in second
    assert "Only the named pages" in " ".join(report["notes"])


@pytest.fixture
def form(tmp_path):
    path = tmp_path / "form.pdf"
    canvas = Canvas(str(path), pagesize=(400, 500))
    fields = canvas.acroForm
    fields.textfield(name="name", x=100, y=440, width=200, height=18)
    fields.textfield(name="note", x=100, y=340, width=200, height=80, fieldFlags="multiline")
    fields.textfield(name="zip", x=100, y=310, width=100, height=18, maxlen=5)
    fields.choice(name="course", x=100, y=280, width=100, height=18, options=["Dance", "Choir"], value="Dance")  # fmt: skip
    fields.checkbox(name="news", x=100, y=250, size=14)
    for value, x in (("monthly", 100), ("yearly", 140)):
        fields.radio(name="pay", value=value, x=x, y=220, size=14, selected=False)
    canvas.drawString(40, 480, "Membership")
    canvas.showPage()
    canvas.drawString(40, 480, "Second page")
    canvas.save()
    return path


def test_a_form_is_filled_in_and_shows_it(form):
    answers = {
        "name": "Ελένη Müller 王",
        "note": "First line\nand a second one that is long enough to need a line break of its own",
        "zip": "10437",
        "course": "choir",
        "news": True,
        "pay": "yearly",
    }
    report = edit(form.parent, "form.pdf", {"fill": answers})
    assert report["filled"] == 6
    values = {name: field.get("/V") for name, field in PdfReader(form.parent / "new.pdf").get_fields().items()}  # fmt: skip
    assert values["name"] == answers["name"] and values["course"] == "Choir"
    assert values["news"] == "/Yes" and values["pay"] == "/yearly"
    # What the fields draw, as any viewer shows it.
    with pdfium.PdfDocument(form.parent / "new.pdf") as pdf:
        pdf.init_forms()
        page = pdf[0]
        pdfium.raw.FPDFPage_Flatten(page, pdfium.raw.FLAT_NORMALDISPLAY)
        shown = pdf[0].get_textpage().get_text_range()
    assert "Ελένη Müller 王" in shown and "Choir" in shown and "10437" in shown
    assert "Membership" in shown and "line break" in shown.replace("\r\n", " ")


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ({"course": "Chess"}, "Its options: Dance, Choir"),
        ({"zip": "104375"}, "at most 5 characters"),
        ({"surname": "x"}, "The fields: name, note, zip"),
        ({"name": "a\nb"}, "one line only"),
        ({"pay": "weekly"}, "Its options: monthly, yearly"),
    ],
)
def test_a_wrong_answer_says_what_the_form_takes(form, answers, message):
    with pytest.raises(ValueError, match=message):
        edit(form.parent, "form.pdf", {"fill": answers})


def test_inspecting_a_form_lists_its_fields(form):
    found = documents.inspect_pdf(form.parent, "form.pdf", None)
    fields = {field["name"]: field for field in found["form_fields"]}
    assert fields["course"]["options"] == ["Dance", "Choir"]
    assert fields["zip"]["max_characters"] == 5 and fields["pay"]["type"] == "one of"


@pytest.mark.parametrize("share", [0.115, 0.12, 0.13])
def test_writing_placed_by_eye_stands_above_the_printed_line(tmp_path, share):
    canvas = Canvas(str(tmp_path / "in.pdf"), pagesize=(400, 500))
    canvas.line(120, 430, 360, 430)
    canvas.save()
    edit(tmp_path, "in.pdf", {"write": "Jörg gjpy", "page": 1, "at": [0.31, share]})
    with pdfium.PdfDocument(tmp_path / "new.pdf") as pdf:
        textpage = pdf[0].get_textpage()
        bottoms = [textpage.get_charbox(n)[1] for n in range(textpage.count_chars())]
    assert 430 < min(bottoms) < 434


def test_a_printed_form_is_written_on_its_lines_and_boxes(tmp_path):
    canvas = Canvas(str(tmp_path / "printed.pdf"), pagesize=(400, 500))
    canvas.drawString(40, 440, "Name:")
    canvas.line(120, 437, 360, 437)
    canvas.rect(40, 400, 10, 10)
    canvas.drawString(58, 401, "I bring a cake")
    canvas.rect(40, 380, 10, 10)
    canvas.drawString(58, 381, "I help")
    canvas.drawString(40, 340, "Signature:")
    canvas.save()
    Image.new("RGBA", (200, 80), (20, 30, 160, 255)).save(tmp_path / "sign.png")
    report = edit(
        tmp_path,
        "printed.pdf",
        {"write": "Zoë Łaska", "page": 1, "after": "Name"},
        {"tick": "I bring a cake", "page": 1},
        {"picture": "sign.png", "page": 1, "after": "Signature", "width": 0.2},
    )
    assert "notes" not in report
    with pdfium.PdfDocument(tmp_path / "new.pdf") as pdf:
        textpage = pdf[0].get_textpage()
        assert "Zoë Łaska" in textpage.get_text_range()
        at = textpage.get_text_range().index("Z")
        left, bottom, _, _ = textpage.get_charbox(at)
    assert 120 < left < 126 and 437 < bottom < 442
    picture = seen(tmp_path / "new.pdf", scale=2)

    def box(top):
        return min(map(min, picture.crop((84, top, 96, top + 12)).get_flattened_data()))

    assert box(184) < 100 and box(224) > 200
    with pytest.raises(ValueError, match="No box to tick"):
        edit(tmp_path, "printed.pdf", {"tick": "Name", "page": 1}, output="b.pdf")
    with pytest.raises(ValueError, match="not in the text of page 1"):
        edit(tmp_path, "printed.pdf", {"write": "x", "page": 1, "after": "Phone"}, output="b.pdf")


def test_page_numbers_and_stamps_stand_where_the_page_is_seen(tmp_path):
    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500))
    for turned in (0, 90, 180, 270):
        canvas.setPageRotation(turned)
        canvas.drawString(150, 250, f"turned {turned}")
        canvas.showPage()
    canvas.save()
    edit(tmp_path, "a.pdf", {"page_numbers": "Σελίδα {page} / {pages}"}, {"stamp": "COPY", "place": "top right", "color": "#0000ff"})  # fmt: skip
    for number, text in enumerate(texts(tmp_path / "new.pdf")):
        assert f"Σελίδα {number + 1} / 4" in text and "COPY" in text and "turned" in text
        picture = seen(tmp_path / "new.pdf", number)
        width, height = picture.size
        foot = picture.crop((width // 2 - 50, height - 42, width // 2 + 50, height - 24))
        assert min(min(pixel) for pixel in foot.get_flattened_data()) < 120
        corner = picture.crop((width - 110, 20, width - 20, 70))
        assert sum(1 for r, g, b in corner.get_flattened_data() if b > 200 and r < 100) > 200


def test_a_removed_page_leaves_the_file_with_all_that_led_to_it(tmp_path):
    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500), pageCompression=0)
    for number, word in enumerate(("alpha", "SECRET", "gamma"), 1):
        canvas.bookmarkPage(f"p{number}")
        canvas.addOutlineEntry(f"Part {number}", f"p{number}")
        canvas.drawString(40, 440, word)
        canvas.linkAbsolute("", "p2", (40, 300, 90, 320))
        canvas.linkAbsolute("", "p3", (40, 200, 90, 220))
        canvas.showPage()
    canvas.save()
    report = edit(tmp_path, "a.pdf", {"keep": "3,1"})
    assert [text.strip() for text in texts(tmp_path / "new.pdf")] == ["gamma", "alpha"]
    assert "SECRET" not in everything(tmp_path / "new.pdf")
    reader = PdfReader(tmp_path / "new.pdf")
    assert [item.title for item in reader.outline] == ["Part 1", "Part 3"]
    assert [reader.get_destination_page_number(item) for item in reader.outline] == [1, 0]
    assert [len(page["/Annots"]) for page in reader.pages] == [1, 1]
    assert "Links to removed pages were taken away: 2." in report["notes"]
    edit(tmp_path, "a.pdf", {"remove": "1,3"}, {"turn": 90}, output="b.pdf")
    assert PdfReader(tmp_path / "b.pdf").pages[0].rotation == 90


def _signed(form: Path) -> Path:
    writer = PdfWriter(clone_from=str(form))
    signature = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Sig"),
            NameObject("/Name"): TextStringObject("Anna Berg"),
            NameObject("/Contents"): ByteStringObject(b"certificate of Anna Berg"),
        }
    )
    field = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Widget"),
            NameObject("/FT"): NameObject("/Sig"),
            NameObject("/T"): TextStringObject("signature"),
            NameObject("/V"): writer._add_object(signature),
            NameObject("/Rect"): ArrayObject(map(NumberObject, (0, 0, 0, 0))),
        }
    )
    reference = writer._add_object(field)
    writer.pages[0]["/Annots"].append(reference)
    writer.root_object["/AcroForm"]["/Fields"].append(reference)
    path = form.parent / "signed.pdf"
    writer.write(str(path))
    return path


def test_a_signature_is_kept_where_it_can_be_and_its_end_is_said_where_not(form):
    signed = _signed(form)
    report = edit(form.parent, "signed.pdf", {"fill": {"name": "Ben"}})
    # Only added to: the signed part is there byte for byte.
    assert (form.parent / "new.pdf").read_bytes().startswith(signed.read_bytes().rstrip())
    assert "signature stays" in " ".join(report["notes"])
    assert PdfReader(form.parent / "new.pdf").get_fields()["name"]["/V"] == "Ben"
    report = edit(form.parent, "signed.pdf", {"turn": 90}, output="turned.pdf")
    assert "no longer valid" in " ".join(report["notes"])
    with pytest.raises(ValueError, match="digitally signed"):
        edit(form.parent, "signed.pdf", {"turn": 90}, output="signed.pdf")
    edit(form.parent, "signed.pdf", {"black_out": ["Membership"]}, output="black.pdf")
    assert "Anna Berg" not in everything(form.parent / "black.pdf")


def test_passwords_are_asked_for_kept_set_and_taken_off(form):
    root = form.parent
    edit(root, "form.pdf", {"set_password": "nüsse"}, output="locked.pdf")
    with pytest.raises(ValueError, match="Ask the person"):
        edit(root, "locked.pdf", {"turn": 90})
    with pytest.raises(ValueError, match="not right"):
        edit(root, "locked.pdf", {"turn": 90}, password="wrong")
    edit(root, "locked.pdf", {"turn": 90}, password="nüsse", output="turned.pdf")
    with pytest.raises(pdfium.PdfiumError):
        texts(root / "turned.pdf")
    assert "Membership" in texts(root / "turned.pdf", "nüsse")[0]
    edit(root, "locked.pdf", {"remove_password": True}, password="nüsse", output="open.pdf")
    assert "Membership" in texts(root / "open.pdf")[0]


def test_protection_against_changes_needs_its_own_password(form):
    writer = PdfWriter(clone_from=str(form))
    writer.encrypt("", owner_password="boss", permissions_flag=4, algorithm="AES-256")
    writer.write(str(form.parent / "fixed.pdf"))
    with pytest.raises(ValueError, match="protected it against changes"):
        edit(form.parent, "fixed.pdf", {"remove_password": True})
    edit(form.parent, "fixed.pdf", {"turn": 90}, password="boss")


def test_a_pdf_with_large_pictures_becomes_smaller(tmp_path):
    image = Image.effect_noise((1800, 1800), 60).convert("RGB")
    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500))
    canvas.drawInlineImage(image, 100, 100, 200, 200)
    canvas.save()
    # An inline picture stays; one that stands in the file on its own is made smaller.
    writer = PdfWriter(clone_from=str(tmp_path / "a.pdf"))
    writer.write(str(tmp_path / "a.pdf"))
    from reportlab.lib.utils import ImageReader

    canvas = Canvas(str(tmp_path / "b.pdf"), pagesize=(400, 500))
    canvas.drawImage(ImageReader(image), 100, 100, 200, 200)
    canvas.drawString(40, 440, "beside it")
    canvas.save()
    report = edit(tmp_path, "b.pdf", {"compress": True})
    assert (tmp_path / "new.pdf").stat().st_size < 0.3 * (tmp_path / "b.pdf").stat().st_size
    assert report["bytes_after"] < report["bytes_before"] and "beside it" in texts(tmp_path / "new.pdf")[0]  # fmt: skip


@pytest.mark.parametrize(
    ("limit", "value", "code", "message"),
    [
        ("CHANGE_SECONDS", 0.5, "import time; time.sleep(60)", "longer than"),
        ("_MOST_MEMORY", 1024, "import time; time.sleep(60)", "more memory"),
        ("CHANGE_SECONDS", 60, "raise SystemExit(3)", "without a result"),
        ("CHANGE_SECONDS", 60, "import no_such_library", "lacks.*no_such_library"),
    ],
)
def test_a_pdf_that_keeps_the_worker_busy_is_given_up(form, monkeypatch, limit, value, code, message):  # fmt: skip
    started = []
    popen = subprocess.Popen

    def start(*args, **options):
        started.append(popen(*args, **options))
        return started[-1]

    monkeypatch.setattr(pdf_editing if limit == "CHANGE_SECONDS" else pdf_program, limit, value)
    monkeypatch.setattr(pdf_program, "engine_program", lambda *_: [sys.executable, "-c", code])
    monkeypatch.setattr(pdf_program.subprocess, "Popen", start)
    before = sorted(form.parent.rglob("*"))
    with pytest.raises(ValueError, match=message):
        edit(form.parent, "form.pdf", {"turn": 90})
    assert started[0].poll() is not None and sorted(form.parent.rglob("*")) == before


def test_the_engine_itself_never_loads_pypdf_and_passes_no_password_on_the_command_line(form):
    code = f"""
import json, subprocess, sys
from pathlib import Path
from alysis_code.office.operations import run_operation
commands, popen = [], subprocess.Popen
def start(command, **options):
    commands.append(command)
    return popen(command, **options)
subprocess.Popen = start
run_operation(Path({str(form.parent)!r}), {{"action": "edit", "source": "form.pdf", "output": "x.pdf",
    "spec": json.dumps({{"edits": [{{"set_password": "s3cr3t"}}]}})}},
    read_guard=lambda path: None, write_guard=lambda path: None)
assert "pypdf" not in sys.modules
assert commands and "s3cr3t" not in str(commands)
"""
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


def test_a_damaged_pdf_says_so_and_nothing_is_written(form):
    (form.parent / "cut.pdf").write_bytes(form.read_bytes()[:900])
    with pytest.raises(ValueError, match="damaged"):
        edit(form.parent, "cut.pdf", {"turn": 90})
    assert not (form.parent / "new.pdf").exists()


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("{", "not JSON"),
        ('{"redactions": [{"text": "x"}]}', '"black_out".*describe'),
        ('{"edits": []}', "list of 1 to"),
        ('{"edits": [{"blackout": ["x"]}]}', "takes one of black_out"),
        ('{"edits": [{"write": "x", "page": 1}]}', "for its place"),
        ('{"edits": [{"turn": 45}]}', "90, 180 or 270"),
        ('{"edits": [{"stamp": "x", "text": "y"}]}', "text: not known for stamp"),
        ('{"edits": [{"keep": "a-b"}]}', "only these pages"),
        ('{"edits": [{"black_out_area": [0.5, 0, 0.1, 1], "page": 1}]}', "shares of the page"),
    ],
)
def test_a_wrong_request_says_how_it_goes(spec, message):
    with pytest.raises(ValueError, match=message):
        checked(spec)


def test_pages_are_chosen_in_any_order():
    assert page_numbers("5,1-2", 5) == [5, 1, 2]
    assert page_numbers("3-1", 3) == [3, 2, 1]
    for wrong in ("0", "2-9", "1,1"):
        with pytest.raises(ValueError):
            page_numbers(wrong, 5)


def test_the_last_check_reads_what_stands_beside_the_letters(tmp_path, monkeypatch):
    from alysis_code.documents.pdf_change.black_out import BlackOut

    canvas = Canvas(str(tmp_path / "a.pdf"))
    canvas.drawString(40, 300, "Anna Berg signs.")
    canvas._code.append(HIDDEN.decode())
    canvas.save()
    monkeypatch.setattr(BlackOut, "_marks", lambda _self: None)
    with pytest.raises(ValueError, match="could not be taken out of page 1"):
        BlackOut(PdfWriter(clone_from=tmp_path / "a.pdf"), ["Anna Berg"], [], None).run()


def _contents(path: Path) -> list[bytes]:
    """Every stream of the file as it is packed, and the images written into a page's content."""
    with pdfium.PdfDocument(path) as pdf:
        placed = [bytes(thing.get_data()) for page in pdf for thing in page.get_objects((pdfium.raw.FPDF_PAGEOBJ_IMAGE,))]  # fmt: skip
    return placed + [s._data for s in PdfWriter(clone_from=path)._objects if hasattr(s, "_data")]


def _dark(path: Path, place, page: int = 0) -> bool:
    picture = seen(path, page, 2)
    width, height = picture.size
    left, top, right, bottom = place
    inner = (left * width + 4, top * height + 4, right * width - 4, bottom * height - 4)
    return max(max(pixel) for pixel in picture.crop(inner).get_flattened_data()) < 60


def _line_of_text() -> Image.Image:
    """A scan with one small line on a white page: more than 97 % of any place is paper."""
    image = Image.new("L", (800, 1000), 255)
    pen = ImageDraw.Draw(image)
    pen.text((120, 185), "Patient: Anna Berg", fill=0, font_size=18)
    pen.text((120, 700), "Another line stays", fill=0, font_size=18)
    return image


@pytest.mark.parametrize("turned", [0, 90, 180, 270])
@pytest.mark.parametrize("edges", [None, (50, 30, 350, 470)], ids=["whole", "cut page"])
@pytest.mark.parametrize("inline", [True, False], ids=["inline", "image"])
def test_a_scan_with_little_on_it_is_really_gone_under_the_box(tmp_path, inline, edges, turned):
    from reportlab.lib.utils import ImageReader

    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500))
    canvas.translate(-20, 700)
    place = (0, 0, 400, 500)
    if inline:
        canvas.drawInlineImage(_line_of_text(), *place)
    else:
        canvas.drawImage(ImageReader(_line_of_text()), *place)
    canvas.save()
    writer = PdfWriter(clone_from=tmp_path / "a.pdf")
    page = writer.pages[0]
    for key in ("/MediaBox", "/CropBox"):
        page[NameObject(key)] = ArrayObject(map(NumberObject, (-20, 700, 380, 1200)))
    if edges:
        x0, y0, x1, y1 = edges
        page[NameObject("/CropBox")] = ArrayObject(map(NumberObject, (x0 - 20, y0 + 700, x1 - 20, y1 + 700)))  # fmt: skip
    page[NameObject("/Rotate")] = NumberObject(turned)
    writer.write(tmp_path / "a.pdf")
    before = _contents(tmp_path / "a.pdf")
    # The name as it is seen, wherever the page is cut and turned.
    picture = seen(tmp_path / "a.pdf", scale=2).convert("L").point(lambda shade: 255 * (shade < 128))  # fmt: skip
    width, height = picture.size
    x0, y0, x1, y1 = edges or (0, 0, 400, 500)
    wide, high = x1 - x0, y1 - y0
    left, top, right, bottom = 55 - x0, 75 - (500 - y1), 345 - x0, 135 - (500 - y1)
    left, top, right, bottom = {
        0: (left / wide, top / high, right / wide, bottom / high),
        90: (1 - bottom / high, left / wide, 1 - top / high, right / wide),
        180: (1 - right / wide, 1 - bottom / high, 1 - left / wide, 1 - top / high),
        270: (top / high, 1 - right / wide, bottom / high, 1 - left / wide),
    }[turned]
    place = [left, top, right, bottom]
    crop = (left * width, top * height, right * width, bottom * height)
    assert picture.crop(tuple(map(round, crop))).getbbox(), "the name stands there"
    report = edit(tmp_path, "a.pdf", {"black_out_area": place, "page": 1})
    assert "now a picture" in " ".join(report["notes"])
    assert not {data for data in before if len(data) > 1000} & set(_contents(tmp_path / "new.pdf"))
    assert _dark(tmp_path / "new.pdf", place)
    after = seen(tmp_path / "new.pdf", scale=2).convert("L")
    assert after.size == picture.size and min(after.get_flattened_data()) == 0
    # Outside the box there is only the other line, where it was.
    ImageDraw.Draw(after).rectangle(tuple(map(round, (crop[0] - 4, crop[1] - 4, crop[2] + 4, crop[3] + 4))), fill=255)  # fmt: skip
    ImageDraw.Draw(picture).rectangle(tuple(map(round, crop)), fill=0)
    old, new = picture.getbbox(), after.point(lambda shade: 255 * (shade < 128)).getbbox()
    assert all(abs(a - b) <= 4 for a, b in zip(old, new, strict=True))


#: Letters drawn as areas, as programs write text without its letters.
OUTLINES = "{x} 300 m {y} 312 l {z} 300 l f"
DRAWN = {
    "letters": " ".join(OUTLINES.format(x=x, y=x + 4, z=x + 8) for x in (101, 111, 121)),
    "curves": "101 300 m 101 312 109 312 109 300 c f",
    "rows of lines": " ".join(f"{101 + n % 3} {300 + n} 9 .3 re f" for n in range(12)),
    "bars": " ".join(f"{101 + 3 * n} 298 {1 + n % 2} 14 re f" for n in range(12)),
    "bars that lie": " ".join(f"101 {290 + 3 * n} 60 {0.6 + n % 2} re f" for n in range(9)),
    "dashes of a thick line": "[1 2 3 1] 0 d 14 w 101 305 m 160 305 l S",
    "dots": "1 J 2 w 101 300 m 101 300 l S 105 303 m 105 303 l S",
    "cut out": "101 300 m 105 312 l 109 300 l W n 0 0 400 500 re f",
    "a pattern": "/Pattern cs /P1 scn 0 0 400 500 re f",
    "a mask": "/G1 gs 0 0 400 500 re f",
    "a shading": "q 101 300 60 12 re W n /S1 sh Q",
}


@pytest.mark.parametrize("height", [20, 300], ids=["small box", "big box"])
@pytest.mark.parametrize("drawn", DRAWN)
def test_letters_drawn_as_shapes_are_gone_under_the_box(tmp_path, drawn, height):
    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500))
    canvas.drawString(40, 40, "The rest is seen.")
    canvas._code.append(f"q {DRAWN[drawn]} Q")
    canvas.save()
    writer = PdfWriter(clone_from=tmp_path / "a.pdf")
    stream = DecodedStreamObject()
    stream.set_data(b"0 0 0 rg 101 300 m 105 312 l 109 300 l f")
    frame = ArrayObject(map(NumberObject, (0, 0, 400, 500)))
    numbers = {"/PatternType": 1, "/PaintType": 1, "/TilingType": 1, "/XStep": 400, "/YStep": 500}
    stream.update({NameObject(key): NumberObject(value) for key, value in numbers.items()})
    stream.update({NameObject("/BBox"): frame, NameObject("/Resources"): DictionaryObject()})
    mask = DecodedStreamObject()
    mask.set_data(stream.get_data())
    group = DictionaryObject({NameObject("/S"): NameObject("/Transparency"), NameObject("/CS"): NameObject("/DeviceRGB")})  # fmt: skip
    mask.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Form"), NameObject("/BBox"): frame, NameObject("/Group"): group})  # fmt: skip
    soft = DictionaryObject({NameObject("/S"): NameObject("/Alpha"), NameObject("/G"): writer._add_object(mask)})  # fmt: skip
    shade = DictionaryObject(
        {
            NameObject("/ShadingType"): NumberObject(2),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/Coords"): ArrayObject(map(NumberObject, (101, 0, 161, 0))),
            NameObject("/Function"): DictionaryObject(
                {
                    NameObject("/FunctionType"): NumberObject(2),
                    NameObject("/Domain"): ArrayObject(map(NumberObject, (0, 1))),
                    NameObject("/N"): NumberObject(1),
                }
            ),
        }
    )
    named = {
        "/Pattern": ("/P1", writer._add_object(stream)),
        "/ExtGState": ("/G1", DictionaryObject({NameObject("/SMask"): soft})),
        "/Shading": ("/S1", shade),
    }
    for kind, (name, value) in named.items():
        writer.pages[0]["/Resources"][NameObject(kind)] = DictionaryObject({NameObject(name): value})  # fmt: skip
    writer.write(tmp_path / "a.pdf")
    place = [0.2, 1 - (302 + height * 0.6) / 500, 0.6, 1 - (302 - height * 0.4) / 500]
    report = edit(tmp_path, "a.pdf", {"black_out_area": place, "page": 1})
    assert "now a picture" in " ".join(report["notes"])
    assert "101 300" not in everything(tmp_path / "new.pdf")
    assert _dark(tmp_path / "new.pdf", place)


@pytest.mark.parametrize("by", ["word", "area"])
def test_a_page_with_a_plain_ground_and_rules_keeps_its_text(tmp_path, by):
    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500))
    canvas._code += [
        "q 1 g 0 0 400 500 re f Q",  # The paper, as many programs draw it.
        "q 0 0 400 500 re W n 0.5 0 0 0.5 0 0 cm 0.9 g 60 500 m 60 700 l 700 700 l 700 500 l h f Q",
        "q .8 g 34 300 m 34 292 40 290 44 290 c 340 290 l 346 290 350 294 350 300 c 350 330 l 34 330 l h f Q",
        "q 0.5 w 30 297 m 350 297 l S 60 280 m 60 340 l S Q",
        "q 40 298.6 28 .6 re 68 298.6 27 .6 re f Q",  # The line under the name, in two parts.
    ]
    canvas.setFont("Helvetica", 12)
    canvas.drawString(40, 300, "Anna Berg signs. The rest stays.")
    canvas.save()
    place = [39 / 400, 188.5 / 500, 96 / 400, 204 / 500]
    wanted = {"black_out": ["Anna Berg"]} if by == "word" else {"black_out_area": place, "page": 1}
    report = edit(tmp_path, "a.pdf", wanted)
    assert "now a picture" not in " ".join(report.get("notes", ()))
    (text,) = texts(tmp_path / "new.pdf")
    assert "signs. The rest stays." in text and "Anna" not in everything(tmp_path / "new.pdf")
    assert _dark(tmp_path / "new.pdf", place)


@pytest.mark.parametrize("kind", ["image", "drawing"])
def test_what_all_pages_could_show_is_gone_with_the_only_page_that_did(tmp_path, kind):
    """Some programs give every page one list of all that is drawn anywhere in the document."""
    from reportlab.lib.utils import ImageReader

    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500), pageCompression=0)
    canvas.beginForm("name")
    canvas.drawString(60, 400, "Patient Anna Berg")
    canvas.endForm()
    canvas.beginForm("head")
    canvas.drawString(60, 450, "Clinic")
    canvas.endForm()
    for number in (1, 2):
        canvas.doForm("head")
        if number == 1 and kind == "drawing":
            canvas.doForm("name")
        elif number == 1:
            canvas.drawImage(ImageReader(_line_of_text()), 0, 0, 400, 500)
        canvas.drawString(60, 40, f"Page {number}")
        canvas.showPage()
    canvas.save()
    writer = PdfWriter(clone_from=tmp_path / "a.pdf")
    shared = writer._add_object(writer.pages[0]["/Resources"])
    for page in writer.pages:
        page[NameObject("/Resources")] = shared
    writer.write(tmp_path / "a.pdf")
    before = {data for data in _contents(tmp_path / "a.pdf") if len(data) > 1000}
    place = [0.1, 0.17, 0.5, 0.22]
    edit(tmp_path, "a.pdf", {"black_out_area": place, "page": 1})
    new = tmp_path / "new.pdf"
    assert "Anna" not in everything(new) and not before & set(_contents(new))
    assert "Clinic" in texts(new)[1] and "Page 2" in texts(new)[1]
    assert _dark(new, place)
    if kind == "drawing":
        assert "Clinic" in texts(new)[0] and "Page 1" in texts(new)[0]


def _drawing(writer: PdfWriter, content: bytes, matrix, **objects):
    stream = DecodedStreamObject()
    stream.set_data(content)
    named = DictionaryObject({NameObject(f"/{name}"): thing for name, thing in objects.items()})
    entries = {
        "/Type": NameObject("/XObject"),
        "/Subtype": NameObject("/Form"),
        "/BBox": ArrayObject(map(NumberObject, (0, 0, 2000, 2000))),
        "/Matrix": ArrayObject(map(FloatObject, matrix)),
        "/Resources": DictionaryObject({NameObject("/XObject"): named}),
    }
    stream.update({NameObject(key): value for key, value in entries.items()})
    return writer._add_object(stream)


@pytest.mark.parametrize("nested", [False, True], ids=["in a drawing", "in two drawings"])
@pytest.mark.parametrize("on_it", [True, False], ids=["on the image", "beside it"])
def test_an_image_in_a_moved_and_scaled_drawing_is_found_where_it_is_seen(tmp_path, nested, on_it):
    from reportlab.lib.utils import ImageReader

    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500))
    canvas.drawImage(ImageReader(_line_of_text()), 0, 0, 80, 100)
    canvas.save()
    writer = PdfWriter(clone_from=tmp_path / "a.pdf")
    page = writer.pages[0]
    ((name, image),) = page["/Resources"]["/XObject"].items()
    # In its own places the image stands at the page's foot on the left, seen it is at 200, 300.
    if nested:
        inner = _drawing(writer, f"q 40 0 0 50 0 0 cm {name} Do Q".encode(), (2, 0, 0, 2, 0, 0), **{name[1:]: image.indirect_reference})  # fmt: skip
        held = _drawing(writer, b"q 1 0 0 1 100 100 cm /In Do Q", (2, 0, 0, 2, 0, 200), In=inner)
    else:
        held = _drawing(writer, f"q 40 0 0 50 0 0 cm {name} Do Q".encode(), (4, 0, 0, 4, 200, 400), **{name[1:]: image.indirect_reference})  # fmt: skip
    page["/Resources"][NameObject("/XObject")] = DictionaryObject({NameObject("/Out"): held})
    content = DecodedStreamObject()
    content.set_data(
        b"q 0.5 0 0 0.5 100 100 cm /Out Do Q BT /F1 12 Tf 20 20 Td (The rest stays.) Tj ET"
    )
    page[NameObject("/Contents")] = writer._add_object(content)
    writer.write(tmp_path / "a.pdf")
    before = {data for data in _contents(tmp_path / "a.pdf") if len(data) > 1000}
    place = [0.51, 0.21, 0.69, 0.26] if on_it else [0.02, 0.8, 0.2, 0.9]
    report = edit(tmp_path, "a.pdf", {"black_out_area": place, "page": 1})
    pictured = "now a picture" in " ".join(report.get("notes", ()))
    left = before & set(_contents(tmp_path / "new.pdf"))
    assert (pictured, bool(left)) == ((True, False) if on_it else (False, True))
    assert _dark(tmp_path / "new.pdf", place)


def _with_drawn_letters(path: Path, drawings: dict[str, bytes], content: bytes, **objects) -> None:
    """A page whose font /T draws each letter by a small program of its own, 100 units high."""
    writer = PdfWriter()
    page = writer.add_blank_page(400, 500)
    programs = DictionaryObject()
    changes = ArrayObject()
    for letter, drawing in drawings.items():
        stream = DecodedStreamObject()
        stream.set_data(drawing)
        programs[NameObject(f"/{letter}")] = writer._add_object(stream)
        changes += [NumberObject(ord(letter)), NameObject(f"/{letter}")]
    pictures = DictionaryObject(
        {NameObject(f"/{name}"): writer._add_object(thing) for name, thing in objects.items()}
    )
    font = {
        "/Type": NameObject("/Font"),
        "/Subtype": NameObject("/Type3"),
        "/FontBBox": ArrayObject(map(NumberObject, (0, 0, 0, 0))),
        "/FontMatrix": ArrayObject(map(FloatObject, (0.01, 0, 0, 0.01, 0, 0))),
        "/CharProcs": programs,
        "/Encoding": DictionaryObject({NameObject("/Differences"): changes}),
        "/FirstChar": NumberObject(97),
        "/LastChar": NumberObject(122),
        "/Widths": ArrayObject([NumberObject(60)] * 26),
        "/Resources": DictionaryObject({NameObject("/XObject"): pictures}),
    }
    held = writer._add_object(DictionaryObject({NameObject(k): v for k, v in font.items()}))
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/T"): held})}
    )
    stream = DecodedStreamObject()
    stream.set_data(content)
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(path)


def _gray_picture(data: bytes, width: int) -> DecodedStreamObject:
    image = DecodedStreamObject()
    image.set_data(data)
    entries = {
        "/Type": NameObject("/XObject"),
        "/Subtype": NameObject("/Image"),
        "/Width": NumberObject(width),
        "/Height": NumberObject(len(data) // width),
        "/BitsPerComponent": NumberObject(8),
        "/ColorSpace": NameObject("/DeviceGray"),
    }
    image.update({NameObject(key): value for key, value in entries.items()})
    return image


@pytest.mark.parametrize("where", ["on the drawing", "around it", "beside it"])
@pytest.mark.parametrize("kind", ["image", "inline image", "shapes"])
def test_a_scan_that_is_a_letter_of_a_font_is_gone_under_the_box(tmp_path, kind, where):
    data = bytes(random.Random(5).randrange(256) for _ in range(1600))
    # The letter covers 300 by 200 points from 50, 200 on, though it says that it's narrow.
    drawing = {
        "image": b"60 0 d0 q 300 0 0 200 0 0 cm /Scan Do Q",
        "inline image": b"60 0 d0 q 300 0 0 200 0 0 cm BI /W 40 /H 40 /BPC 8 /CS /G ID "
        + data.replace(b"EI", b"xx")
        + b" EI Q",
        "shapes": b"60 0 d0 20.123 60 m 40 90 l 60 60 l f 250.5 180 m 290 190 l 270 150 l f",
    }[kind]
    secret = b"20.123" if kind == "shapes" else data[:40]
    pictures = {"Scan": _gray_picture(data, 40)} if kind == "image" else {}
    _with_drawn_letters(
        tmp_path / "a.pdf", {"a": drawing}, b"BT /T 100 Tf 50 200 Td (a) Tj ET", **pictures
    )
    assert any(secret in part for part in _contents(tmp_path / "a.pdf"))
    place = {
        "on the drawing": [0.15, 0.4, 0.3, 0.52],
        "around it": [0.1, 0.15, 0.95, 0.65],
        "beside it": [0.3, 0.7, 0.5, 0.8],
    }[where]
    report = edit(tmp_path, "a.pdf", {"black_out_area": place, "page": 1})
    pictured = "now a picture" in " ".join(report.get("notes", ()))
    left = any(secret in part for part in _contents(tmp_path / "new.pdf"))
    # One that lies in the box as a whole is taken out alone: nothing around it was part of it.
    assert (pictured, left) == (where == "on the drawing", where == "beside it")
    assert _dark(tmp_path / "new.pdf", place)


@pytest.mark.parametrize("before", [True, False])
def test_a_drawing_in_a_font_that_another_page_shows_too_is_named(tmp_path, before):
    drawing = b"60 0 d0 20 60 m 40 90 l 60 60 l f 250 180 m 290 190 l 270 150 l f"
    large = b"BT /T 100 Tf 50 200 Td (a) Tj ET"
    # A smaller one lies in its box as a whole, as a letter of a heading would.
    small = b"BT /T 40 Tf 20 30 Td (a) Tj ET"
    both = [small, large] if before else [large, small]
    _with_drawn_letters(tmp_path / "a.pdf", {"a": drawing}, b" ".join(both))
    _with_second_page(tmp_path / "a.pdf", large)
    part = {"black_out_area": [0.15, 0.4, 0.3, 0.52], "page": 1}
    whole = {"black_out_area": [0.02, 0.76, 0.4, 0.96], "page": 1}
    report = edit(tmp_path, "a.pdf", part, whole)
    assert "also shown on page 2" in " ".join(report["notes"])


@pytest.mark.parametrize("odd", ["resources of the page", "letter not listed", "kind elsewhere"])
def test_a_scan_in_an_odd_font_is_gone_under_a_small_box_too(tmp_path, odd):
    data = bytes(random.Random(7).randrange(256) for _ in range(1600))
    _with_drawn_letters(
        tmp_path / "a.pdf",
        {"a": b"60 0 d0 q 300 0 0 200 0 0 cm /Scan Do Q"},
        b"BT /T 100 Tf 50 200 Td (a) Tj ET",
        Scan=_gray_picture(data, 40),
    )
    writer = PdfWriter(clone_from=tmp_path / "a.pdf")
    resources = writer.pages[0]["/Resources"]
    font = resources["/Font"]["/T"]
    if odd == "resources of the page":
        resources[NameObject("/XObject")] = font.pop("/Resources")["/XObject"]
    elif odd == "letter not listed":
        listed = ArrayObject([NumberObject(98), NameObject("/b")])
        font["/Encoding"][NameObject("/Differences")] = listed
    else:
        font[NameObject("/Subtype")] = writer._add_object(NameObject("/Type3"))
    writer.write(tmp_path / "a.pdf")
    assert (
        min(seen(tmp_path / "a.pdf").convert("L").tobytes()) < 200
    )  # The scan is seen however odd its font is.
    # On the scan, and neither where its letter would stand nor in its middle.
    place = [60 / 400, (500 - 320) / 500, 90 / 400, (500 - 280) / 500]
    edit(tmp_path, "a.pdf", {"black_out_area": place, "page": 1})
    assert not any(data[:40] in part for part in _contents(tmp_path / "new.pdf"))


def test_a_font_without_its_drawings_stops_nothing(tmp_path):
    _with_drawn_letters(tmp_path / "a.pdf", {"a": b"60 0 d0"}, b"BT /T 20 Tf 40 400 Td (a) Tj ET")
    writer = PdfWriter(clone_from=tmp_path / "a.pdf")
    font = writer.pages[0]["/Resources"]["/Font"]["/T"]
    font[NameObject("/CharProcs")] = ArrayObject([NumberObject(1)])
    writer.write(tmp_path / "a.pdf")
    edit(tmp_path, "a.pdf", {"black_out_area": [0.1, 0.1, 0.3, 0.3], "page": 1})
    assert _dark(tmp_path / "new.pdf", [0.1, 0.1, 0.3, 0.3])


def test_ordinary_drawn_letters_beside_the_box_stay_letters(tmp_path):
    letters = {letter: b"60 0 0 0 55 70 d1 5 0 45 70 re f" for letter in "abcdefgh"}
    _with_drawn_letters(
        tmp_path / "a.pdf",
        letters,
        b"BT /T 20 Tf 14 TL 40 400 Td (abcdefgh) Tj T* (hgfedcba) Tj ET",
    )
    # From the third to the fifth letter of the first line.
    place = [64 / 400, (500 - 414) / 500, 100 / 400, (500 - 400) / 500]
    report = edit(tmp_path, "a.pdf", {"black_out_area": place, "page": 1})
    assert "now a picture" not in " ".join(report.get("notes", ()))
    (shown,) = texts(tmp_path / "new.pdf")
    assert "".join(shown.split()) == "abfghhgfedcba"


@pytest.mark.parametrize("size", [28, 60])
@pytest.mark.parametrize("by", ["words", "area"])
def test_a_heading_of_drawn_letters_is_blacked_out_like_any_other(tmp_path, by, size):
    # Browsers and programs for charts write many fonts so: each letter is a small drawing.
    letters = {
        letter: b"60 0 0 0 55 70 d1 5 0 %d 70 re f" % (30 + number)
        for number, letter in enumerate("abcdefgh")
    }
    # The heading "ab cd", then a line of ordinary letters, "ab cd ef".
    gap = 1.8 * size
    content = b"BT /T %d Tf 20 400 Td (ab) Tj %d 0 Td (cd) Tj ET " % (size, gap)
    content += b"BT /T 12 Tf 20 340 Td (ab) Tj 22 0 Td (cd) Tj 22 0 Td (ef) Tj ET"
    _with_drawn_letters(tmp_path / "a.pdf", letters, content)
    _with_second_page(tmp_path / "a.pdf", b"BT /T 40 Tf 20 200 Td (dcba) Tj ET")
    if by == "words":
        change = {"black_out": ["cd"], "pages": "1"}
    else:  # The box ends a little below the top of the letters.
        left, right, top = 20 + gap, 20 + gap + 1.2 * size, 400 + 0.7 * size
        place = [left / 400, (500 - top + 4) / 500, right / 400, (500 - 402) / 500]
        change = {"black_out_area": place, "page": 1}
    report = edit(tmp_path, "a.pdf", change)
    said = " ".join(report.get("notes", ()))
    assert "now a picture" not in said and "also shown on page" not in said
    first, second = texts(tmp_path / "new.pdf")
    kept = "ababef" if by == "words" else "ababcdef"
    assert "".join(first.split()) == kept and "".join(second.split()) == "dcba"


def _with_second_page(path: Path, content: bytes, form: bytes = b"") -> None:
    """One more page with everything the first one can show, and a drawing /X on it."""
    writer = PdfWriter(clone_from=path)
    page = writer.add_blank_page(400, 500)
    resources = DictionaryObject(writer.pages[0]["/Resources"])
    drawing = DecodedStreamObject()
    drawing.set_data(form)
    drawing[NameObject("/Type")] = NameObject("/XObject")
    drawing[NameObject("/Subtype")] = NameObject("/Form")
    drawing[NameObject("/BBox")] = ArrayObject(map(NumberObject, (0, 0, 400, 500)))
    held = {NameObject("/X"): writer._add_object(drawing)}
    resources[NameObject("/XObject")] = DictionaryObject(held)
    page[NameObject("/Resources")] = resources
    stream = DecodedStreamObject()
    stream.set_data(content)
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(path)


def test_drawn_letters_nobody_sees_any_more_leave_the_file(tmp_path):
    # Each letter has a width of its own, so that its drawing can be told from the others.
    letters = {
        letter: b"60 0 0 0 55 70 d1 5 0 %d.25 70 re f" % (20 + number)
        for number, letter in enumerate("abcdefgh")
    }
    _with_drawn_letters(tmp_path / "a.pdf", letters, b"BT /T 20 Tf 40 400 Td (abcdefgh) Tj ET")
    # The second page shows "c" in the font that its drawing takes over, "d" after a change back.
    _with_second_page(
        tmp_path / "a.pdf",
        b"BT /T 20 Tf 40 400 Td (a) Tj ET q /X Do Q q /None 9 Tf Q BT 80 300 Td (d) Tj ET",
        b"BT 40 200 Td (c) Tj ET",
    )
    place = [64 / 400, (500 - 414) / 500, 112 / 400, (500 - 400) / 500]  # From "c" to "f".
    report = edit(tmp_path, "a.pdf", {"black_out_area": place, "page": 1})
    assert "picture" not in " ".join(report.get("notes", ()))
    parts = _contents(tmp_path / "new.pdf")
    left = {letter for letter, drawn in letters.items() if any(drawn in part for part in parts)}
    assert left == set("abcdgh")
    before, after = seen(tmp_path / "a.pdf", page=1), seen(tmp_path / "new.pdf", page=1)
    assert before.tobytes() == after.tobytes()


def test_a_covered_scan_in_a_font_is_named_where_another_page_shows_it(tmp_path):
    data = bytes(random.Random(6).randrange(256) for _ in range(1600))
    _with_drawn_letters(
        tmp_path / "a.pdf",
        {"a": b"60 0 d0 q 300 0 0 200 0 0 cm /Scan Do Q"},
        b"BT /T 100 Tf 50 200 Td (a) Tj ET",
        Scan=_gray_picture(data, 40),
    )
    _with_second_page(tmp_path / "a.pdf", b"BT /T 50 Tf 50 200 Td (a) Tj ET")
    report = edit(tmp_path, "a.pdf", {"black_out_area": [0.1, 0.15, 0.95, 0.65], "page": 1})
    assert "also shown on page 2" in " ".join(report["notes"])


def test_a_covered_button_and_list_say_nothing_any_more(tmp_path):
    writer = PdfWriter()
    page = writer.add_blank_page(400, 500)
    picture = writer._add_object(_gray_picture(bytes(range(256)) * 8, 64))

    def field(kind: str, bottom: int, **entries) -> DictionaryObject:
        rect = ArrayObject(map(NumberObject, (100, bottom, 200, bottom + 40)))
        entries |= {"Type": NameObject("/Annot"), "Subtype": NameObject("/Widget"), "Rect": rect}
        entries |= {"FT": NameObject(kind), "T": TextStringObject(f"f{bottom}")}
        return DictionaryObject({NameObject(f"/{key}"): value for key, value in entries.items()})

    def look() -> DictionaryObject:
        said = {"/CA": TextStringObject("Σοφία Berg"), "/I": picture}
        said["/BG"] = ArrayObject([FloatObject(0.9)])
        return DictionaryObject({NameObject(key): value for key, value in said.items()})

    chosen = ArrayObject([NumberObject(1)])
    options = ArrayObject([TextStringObject("ja"), TextStringObject("nein")])
    button = {"Ff": NumberObject(65536)}
    fields = [
        field("/Btn", 300, MK=look(), **button),
        field("/Ch", 240, I=chosen, Opt=options),
        field("/Btn", 100, MK=look(), **button),
    ]
    page[NameObject("/Annots")] = ArrayObject(writer._add_object(one) for one in fields)
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject(
        {NameObject("/Fields"): ArrayObject(page["/Annots"])}
    )
    writer.write(tmp_path / "a.pdf")

    edit(tmp_path, "a.pdf", {"black_out_area": [0.2, 0.3, 0.6, 0.55], "page": 1})

    covered, chosen, other = (
        note.get_object() for note in PdfReader(tmp_path / "new.pdf").pages[0]["/Annots"]
    )
    assert set(covered["/MK"]) == {"/BG"} and "/I" not in chosen
    assert other["/MK"]["/CA"] == "Σοφία Berg" and "/I" in other["/MK"]


def _with_fields(path: Path, *fields: dict) -> None:
    """A page that says "Flat 4" and has these form fields."""
    canvas = Canvas(str(path), pagesize=(400, 500))
    canvas.drawString(50, 450, "Flat 4")
    canvas.save()
    writer = PdfWriter(clone_from=path)
    notes = ArrayObject()
    for number, entries in enumerate(fields):
        bottom = 300 - 200 * number
        rect = ArrayObject(map(NumberObject, (100, bottom, 200, bottom + 40)))
        entries |= {"/Type": NameObject("/Annot"), "/Subtype": NameObject("/Widget")}
        entries |= {"/Rect": rect, "/T": TextStringObject(f"f{number}")}
        notes.append(
            writer._add_object(DictionaryObject({NameObject(k): v for k, v in entries.items()}))
        )
    writer.pages[0][NameObject("/Annots")] = notes
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject({NameObject("/Fields"): notes})
    writer.write(path)


def _fields(path: Path) -> list[DictionaryObject]:
    return [note.get_object() for note in PdfReader(path).pages[0]["/Annots"]]


def test_the_symbol_of_a_checkbox_is_no_word(tmp_path):
    # A tick is the letter "4" of the font of symbols.
    symbol = DictionaryObject({NameObject("/CA"): TextStringObject("4")})
    box = {"/FT": NameObject("/Btn"), "/V": NameObject("/Yes"), "/AS": NameObject("/Yes")}
    _with_fields(tmp_path / "a.pdf", box | {"/MK": symbol})
    report = edit(tmp_path, "a.pdf", {"black_out": ["4"], "pages": "1"})
    assert "also_removed_from" not in report
    (kept,) = _fields(tmp_path / "new.pdf")
    assert kept["/V"] == kept["/AS"] == "/Yes" and kept["/MK"]["/CA"] == "4"


def test_a_covered_button_leads_nowhere_and_leaves_the_other_one_its_caption(tmp_path):
    def said(text: str) -> TextStringObject:
        return TextStringObject(text)

    def button() -> dict:
        address = DictionaryObject(
            {
                NameObject("/S"): NameObject("/URI"),
                NameObject("/URI"): said("mailto:sofia@berg.example"),
            }
        )
        entries = {"/FT": NameObject("/Btn"), "/Ff": NumberObject(65536), "/MK": look}
        return entries | {"/A": address, "/TU": said("Σοφία Berg"), "/Contents": said("Σοφία")}

    look = DictionaryObject({NameObject("/CA"): said("Γράψε μου")})
    _with_fields(tmp_path / "a.pdf", button(), button())
    writer = PdfWriter(clone_from=tmp_path / "a.pdf")
    first, second = (note.get_object() for note in writer.pages[0]["/Annots"])
    first[NameObject("/MK")] = second[NameObject("/MK")] = writer._add_object(look)
    writer.write(tmp_path / "a.pdf")

    edit(tmp_path, "a.pdf", {"black_out_area": [0.2, 0.3, 0.6, 0.45], "page": 1})

    covered, other = _fields(tmp_path / "new.pdf")
    assert not {"/A", "/TU", "/Contents"} & set(covered) and not covered["/MK"]
    assert other["/MK"]["/CA"] == "Γράψε μου" and "/A" in other and "/TU" in other


def test_an_area_on_one_page_and_words_on_another_leave_nothing_under_the_area(tmp_path):
    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500))
    for number in (1, 2, 3):
        canvas.drawString(40, 450, f"Page {number} by Anna Berg")
        canvas.acroForm.textfield(name=f"f{number}", value=f"value{number}", x=100, y=300, width=200, height=18)  # fmt: skip
        canvas.showPage()
    canvas.save()
    writer = PdfWriter(clone_from=tmp_path / "a.pdf")
    for number in range(3):
        note = writer.add_annotation(number, Text(rect=(150, 330, 170, 350), text=f"secret{number + 1}"))  # fmt: skip
        popup = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Popup"),
                NameObject("/Rect"): ArrayObject(map(NumberObject, (300, 10, 390, 60))),
                NameObject("/Parent"): note.indirect_reference,
            }
        )
        writer.pages[number]["/Annots"].append(writer._add_object(popup))
        writer.add_annotation(number, Text(rect=(10, 10, 30, 30), text=f"Anna Berg asks {number + 1}"))  # fmt: skip
    writer.write(tmp_path / "a.pdf")
    edit(
        tmp_path,
        "a.pdf",
        {"black_out": ["Anna Berg"], "pages": "1"},
        {"black_out_area": [0.2, 0.28, 0.8, 0.42], "page": 2},
    )
    found = everything(tmp_path / "new.pdf")
    assert "secret2" not in found and "value2" not in found
    # What was not asked for stays: the words on page 2, and all of page 3.
    for kept in ("secret1", "value1", "Anna Berg asks 2", "secret3", "value3", "Anna Berg asks 3"):
        assert kept in found
    assert "Anna Berg asks 1" not in found
    first, second, third = texts(tmp_path / "new.pdf")
    assert "Anna" not in first and "Anna" in second and "Anna" in third
    kinds = [[a.get_object()["/Subtype"] for a in page["/Annots"]] for page in PdfReader(tmp_path / "new.pdf").pages]  # fmt: skip
    assert kinds[1] == ["/Widget", "/Text"] and "/Popup" in kinds[0]


@pytest.fixture
def described(tmp_path):
    """Two tagged pages whose structure says every line once more, with small pictures of them."""
    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500), pageCompression=0)
    canvas.setTitle("Report on Anna Berg")
    canvas.bookmarkPage("one")
    canvas.addOutlineEntry("Findings", "one")
    for number in (1, 2):
        for mark, y in ((0, 400), (1, 300)):
            canvas._code.append(f"/P <</MCID {mark}>> BDC")
            canvas.drawString(40, y, f"Line {mark} of page {number}")
            canvas._code.append("EMC")
        canvas._code.append(f"/P <</MCID 2>> BDC /Span <</ActualText (around {number})>> BDC")
        canvas.beginForm(f"form{number}")
        canvas._code.append("/P <</MCID 0>> BDC")
        canvas.drawString(40, 200, f"Form of page {number}")
        canvas._code.append("EMC")
        canvas.endForm()
        canvas.doForm(f"form{number}")
        canvas._code.append("EMC EMC")
        canvas.showPage()
    canvas.save()
    writer = PdfWriter(clone_from=tmp_path / "a.pdf")

    def element(kids, **entries):
        item = DictionaryObject({NameObject("/S"): NameObject("/P"), NameObject("/K"): ArrayObject(kids)})  # fmt: skip
        item.update({NameObject(f"/{key}"): value for key, value in entries.items()})
        return writer._add_object(item)

    sections = []
    for number, page in enumerate(writer.pages, 1):
        thumb = DecodedStreamObject()
        thumb.set_data(b"small picture %d" % number)
        page[NameObject("/Thumb")] = writer._add_object(thumb)
        ((_, form),) = page["/Resources"]["/XObject"].items()
        inside = DictionaryObject({NameObject("/Type"): NameObject("/MCR"), NameObject("/MCID"): NumberObject(0), NameObject("/Stm"): form.indirect_reference})  # fmt: skip
        summary = DictionaryObject({NameObject("/O"): NameObject("/Table"), NameObject("/Summary"): TextStringObject(f"summary {number}")})  # fmt: skip
        parts = [
            element([NumberObject(0)], ActualText=TextStringObject(f"said zero {number}")),
            element([NumberObject(1)], Alt=TextStringObject(f"said one {number}"), A=summary),
            element([inside], E=TextStringObject(f"said form {number}")),
        ]
        sections.append(element(parts, Pg=page.indirect_reference, Alt=TextStringObject(f"section {number}"), Lang=TextStringObject("en")))  # fmt: skip
        for part in parts:
            part.get_object()[NameObject("/Pg")] = page.indirect_reference
    root = DictionaryObject({NameObject("/Type"): NameObject("/StructTreeRoot"), NameObject("/K"): ArrayObject(sections)})  # fmt: skip
    writer.root_object[NameObject("/StructTreeRoot")] = writer._add_object(root)
    writer.write(tmp_path / "a.pdf")
    return tmp_path


@pytest.mark.parametrize(
    ("place", "gone", "kept"),
    [
        ([0.05, 0.37, 0.6, 0.42], ["Line 1 of page 1", "said one 1", "summary 1"], ["said zero 1", "said form 1", "around 1", "Line 0 of page 1"]),
        ([0.05, 0.57, 0.6, 0.62], ["Form of page 1", "said form 1", "around 1"], ["said zero 1", "said one 1", "summary 1", "Line 1 of page 1"]),
    ],
    ids=["a line", "a line in a drawing"],
)  # fmt: skip
def test_what_is_said_in_place_of_a_blacked_out_line_is_gone_with_it(described, place, gone, kept):
    before = everything(described / "a.pdf")
    assert all(text in before for text in (*gone, *kept, "section 1", "small picture 1"))
    report = edit(described, "a.pdf", {"black_out_area": place, "page": 1})
    found = everything(described / "new.pdf")
    assert not [text for text in (*gone, "section 1", "small picture 1") if text in found]
    for text in (
        *kept,
        "said one 2",
        "summary 2",
        "said form 2",
        "section 2",
        "small picture 2",
        "around 2",
    ):
        assert text in found
    # The title and the bookmarks belong to no place on a page, so they are only named.
    (note,) = [note for note in report["notes"] if "title" in note]
    assert "bookmarks" in note and "attached" not in note


def test_nothing_is_said_any_more_in_place_of_a_page_that_became_a_picture(described):
    writer = PdfWriter(clone_from=described / "a.pdf")
    page = writer.pages[0]
    page[NameObject("/Contents")] = writer._add_object(DecodedStreamObject())
    page["/Contents"].set_data(PdfReader(described / "a.pdf").pages[0].get_contents().get_data() + b"\n0 0 m 400 500 l S")  # fmt: skip
    writer.write(described / "a.pdf")
    edit(described, "a.pdf", {"black_out_area": [0.05, 0.37, 0.7, 0.6], "page": 1})
    found = everything(described / "new.pdf")
    assert not [text for text in ("said zero 1", "said one 1", "said form 1", "section 1") if text in found]  # fmt: skip
    assert "said zero 2" in found and "section 2" in found


def _twice(tmp_path) -> Path:
    from reportlab.lib.utils import ImageReader

    canvas = Canvas(str(tmp_path / "a.pdf"), pagesize=(400, 500))
    image = ImageReader(_line_of_text())
    for _ in range(2):
        canvas.drawImage(image, 0, 0, 400, 500)
        canvas.showPage()
    canvas.save()
    return tmp_path / "a.pdf"


def test_an_image_that_another_page_shows_too_is_named(tmp_path):
    before = {data for data in _contents(_twice(tmp_path)) if len(data) > 1000}
    area = {"black_out_area": [0.1, 0.15, 0.8, 0.27]}
    report = edit(tmp_path, "a.pdf", {**area, "page": 1})
    assert any("also shown on page 2" in note for note in report["notes"])
    assert before & set(_contents(tmp_path / "new.pdf"))
    report = edit(tmp_path, "a.pdf", {**area, "page": 1}, {**area, "page": 2}, output="b.pdf")
    assert not any("also shown" in note for note in report["notes"])
    assert not before & set(_contents(tmp_path / "b.pdf"))


@pytest.mark.parametrize("missed", ["_as_pictures", "_first_versions", "_compare"])
def test_the_last_check_finds_an_image_that_met_a_box(tmp_path, monkeypatch, missed):
    from alysis_code.documents.pdf_change.black_out import BlackOut

    writer = PdfWriter(clone_from=_twice(tmp_path))
    shared = writer._add_object(writer.pages[0]["/Resources"])
    for page in writer.pages:
        page[NameObject("/Resources")] = shared
    writer.pages[1][NameObject("/Contents")] = writer._add_object(DecodedStreamObject())
    writer.write(tmp_path / "a.pdf")

    def broken(work, *given):
        if missed == "_compare":  # The image is seen, but the page is not made a picture.
            whole(work, *given)
            work.pictures.clear()
            work._draw_boxes(1, work.places[1])

    whole = getattr(BlackOut, missed)
    areas = [(1, [0.1, 0.15, 0.8, 0.27])]
    BlackOut(PdfWriter(clone_from=tmp_path / "a.pdf"), [], areas, None).run()
    monkeypatch.setattr(BlackOut, missed, broken)
    with pytest.raises(ValueError, match="could not be taken out of"):
        BlackOut(PdfWriter(clone_from=tmp_path / "a.pdf"), [], areas, None).run()
