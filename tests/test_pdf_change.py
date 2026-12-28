"""Changing a person's own PDF: what was asked for is done, and everything else stays."""

from __future__ import annotations

import json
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
