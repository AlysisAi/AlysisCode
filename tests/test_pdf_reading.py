"""PDF content a person sees on the page reaches the reader, in every route that reads PDFs."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from types import SimpleNamespace

import pypdfium2 as pdfium
import pytest
from PIL import Image
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

import alysis_code.documents as document_tools
from alysis_code.artifact_checks import ArtifactChecks
from alysis_code.bots import documents
from alysis_code.documents.__main__ import run
from alysis_code.office.operations import run_operation
from alysis_code.owls_artifacts import create_output


def utf16(text: str) -> bytes:
    return b"<" + ("\ufeff" + text).encode("utf-16-be").hex().encode() + b">"


def form_bytes(answer: str, label: str, note: str) -> bytes:
    """A filled-in form as other programs save it, with no drawn copy of the typed answer."""
    square = b"0 0 10 10 re f"
    page = b"BT /F1 12 Tf 50 700 Td (Application) Tj ET"
    objects = [
        b"<</Type/Catalog/Pages 2 0 R/AcroForm<</NeedAppearances true/Fields[6 0 R 7 0 R 11 0 R 12 0 R]"
        b"/DA(/Helv 12 Tf 0 g)/DR<</Font<</Helv 5 0 R>>>>>>>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 800]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>/Annots[6 0 R 8 0 R 9 0 R 10 0 R 11 0 R 12 0 R]>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(page), page),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        b"<</Type/Annot/Subtype/Widget/FT/Tx/T(f1)/TU" + utf16(label) + b"/V" + utf16(answer) + b""
        b"/Rect[150 640 400 660]/DA(/Helv 12 Tf 0 g)/P 3 0 R>>",
        b"<</FT/Btn/Ff 49152/T(size)/V/Large/Kids[8 0 R 9 0 R]>>",
        b"<</Type/Annot/Subtype/Widget/Parent 7 0 R/AS/Off/Rect[150 600 160 610]"
        b"/AP<</N<</Small 13 0 R/Off 14 0 R>>>>>>",
        b"<</Type/Annot/Subtype/Widget/Parent 7 0 R/AS/Large/Rect[170 600 180 610]"
        b"/AP<</N<</Large 13 0 R/Off 14 0 R>>>>>>",
        b"<</Type/Annot/Subtype/Text/Rect[350 500 370 520]/Contents" + utf16(note) + b">>",
        b"<</Type/Annot/Subtype/Widget/FT/Btn/T(agree)/V/Yes/AS/Yes/Rect[150 560 160 570]/P 3 0 R"
        b"/AP<</N<</Yes 13 0 R/Off 14 0 R>>>>>>",
        b"<</Type/Annot/Subtype/Widget/FT/Tx/T(phone)/Rect[150 520 400 540]/P 3 0 R>>",
        b"<</Type/XObject/Subtype/Form/BBox[0 0 10 10]/Length %d>>stream\n%s\nendstream"
        % (len(square), square),
        b"<</Type/XObject/Subtype/Form/BBox[0 0 10 10]/Length 0>>stream\n\nendstream",
    ]
    out = io.BytesIO(b"%PDF-1.7\n")
    out.seek(0, io.SEEK_END)
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n%s\nendobj\n" % (number, body))
    start = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(b"trailer<</Size %d/Root 1 0 R>>\n" % (len(objects) + 1))
    out.write(b"startxref\n%d\n%%%%EOF" % start)
    return out.getvalue()


def extract(root: Path, **changes) -> dict:
    values = {"first_page": 1, "last_page": None, "max_chars": 12_000, **changes}
    return run(
        SimpleNamespace(workspace=str(root), command="extract", source="document.pdf", **values)
    )


def owl_text(data: bytes) -> str:
    return documents.pdf_text(data, 0, 50_000)[0].text


def dark(image: Image.Image, box: tuple[float, float, float, float]) -> int:
    """Dark pixels inside a box given in PDF points of a 600 by 800 page."""
    scale = image.width / 600
    left, bottom, right, top = box
    area = image.convert("L").crop(
        tuple(int(value * scale) for value in (left, 800 - top, right, 800 - bottom))
    )
    return sum(area.histogram()[:100])


@pytest.mark.parametrize(
    ("answer", "label", "note"),
    [
        ("Maria Smith", "Full name", "Check the date"),
        ("Μαρία Παπαδοπούλου", "Ονοματεπώνυμο", "Να ελεγχθεί"),
        ("田中花子", "氏名", "確認してください"),
    ],
)
def test_answers_and_notes_in_a_filled_in_form_are_read(tmp_path, answer, label, note):
    data = form_bytes(answer, label, note)
    (tmp_path / "document.pdf").write_bytes(data)
    for text in (owl_text(data), extract(tmp_path)["pages"][0]["content"]):
        assert "Application" in text
        assert f"[Form field] {label}: {answer}" in text
        assert text.count("[Form field] size: Large") == 1
        assert "[Form field] agree: [checked]" in text
        assert "[Form field] phone: [empty]" in text
        assert f"[Note on the page] {note}" in text


def test_a_picture_of_a_filled_in_form_shows_its_answers(tmp_path):
    data = form_bytes("Maria Smith", "Full name", "note")
    (tmp_path / "document.pdf").write_bytes(data)
    url = documents.pdf_page_image(data, 1)[0].data_url
    seen = Image.open(io.BytesIO(base64.b64decode(url.split(",")[1])))
    rendered = run(
        SimpleNamespace(
            workspace=str(tmp_path), command="render", source="document.pdf", preview_dir="review"
        )
    )
    for image in (seen, Image.open(tmp_path / rendered["pages"][0]["image"])):
        assert dark(image, (150, 640, 400, 660)) > 20  # the typed answer
        assert dark(image, (150, 560, 160, 570)) > 5  # the ticked box
        assert dark(image, (150, 520, 400, 540)) == 0  # the field left empty


def test_a_hyphen_that_ends_a_line_is_read_as_it_is_printed(tmp_path):
    fonts = Path(document_tools.__file__).parent / "fonts"
    pdfmetrics.registerFont(TTFont("Reading", str(fonts / "LiberationSans-Regular.ttf")))
    canvas = Canvas(str(tmp_path / "document.pdf"))
    canvas.setFont("Reading", 12)
    lines = ["Reported COVID-", "19 cases; the hyphen-", "ation of συνεργα-", "σίας"]
    for number, line in enumerate(lines):
        canvas.drawString(50, 700 - 16 * number, line)
    canvas.save()
    printed = "\n".join(lines)
    assert printed in owl_text((tmp_path / "document.pdf").read_bytes())
    assert printed in extract(tmp_path)["pages"][0]["content"]


def rendered(root: Path) -> dict:
    return run(
        SimpleNamespace(
            workspace=str(root), command="render", source="document.pdf", preview_dir="review"
        )
    )


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("origin", [0, 1000, -300])
def test_rotated_and_shifted_pages_are_not_reported_as_cut_off(tmp_path, rotation, origin):
    """Landscape scans and cropped pages: their text is inside the area a viewer shows."""
    canvas = Canvas(str(tmp_path / "source.pdf"), pagesize=(400, 800))
    canvas.translate(origin, origin)
    canvas.drawString(20, 780, "Top left")
    canvas.drawString(330, 20, "Bottom right")
    canvas.save()
    with pdfium.PdfDocument(tmp_path / "source.pdf") as pdf:
        page = pdf[0]
        page.set_mediabox(origin - 50, origin - 50, origin + 450, origin + 850)
        page.set_cropbox(origin, origin, origin + 400, origin + 800)
        page.set_rotation(rotation)
        pdf.save(tmp_path / "document.pdf")
    assert rendered(tmp_path)["pages"][0]["characters_outside_page"] == 0


def test_text_past_the_visible_area_is_still_reported(tmp_path):
    canvas = Canvas(str(tmp_path / "document.pdf"), pagesize=(400, 800))
    canvas.setPageRotation(90)
    canvas.drawString(395, 400, "cut off")
    canvas.save()
    assert rendered(tmp_path)["pages"][0]["characters_outside_page"] >= 5


@pytest.mark.parametrize(
    ("size", "expected"),
    [((2480, 3508), 2160), ((5000, 900), 2160), ((400, 800), 1200)],
)
def test_large_pages_such_as_phone_scans_are_shown_smaller(tmp_path, size, expected):
    canvas = Canvas(str(tmp_path / "document.pdf"), pagesize=size)
    canvas.drawInlineImage(Image.new("RGB", (60, 40), "navy"), 10, 10, 200, 130)
    canvas.save()
    page = rendered(tmp_path)["pages"][0]
    assert abs(max(Image.open(tmp_path / page["image"]).size) - expected) <= 1


def test_every_pdf_route_takes_turns_in_pdfium(tmp_path, monkeypatch):
    """Two threads inside PDFium at once can end the whole process, so each route must hold
    the lock whenever it is there; owls and subagents use PDFs on several threads."""
    (tmp_path / "document.pdf").write_bytes(form_bytes("Μαρία", "Όνομα", "note"))
    (tmp_path / "draft.md").write_text("# Αναφορά\n\nΚείμενο.\n", encoding="utf-8")
    entered = []

    def guard(owner, name):
        original = getattr(owner, name)

        def guarded(*args, **kwargs):
            entered.append((name, document_tools.PDFIUM_LOCK.locked()))
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, guarded)

    guard(pdfium.PdfDocument, "__init__")
    guard(pdfium.PdfDocument, "get_page")
    guard(pdfium.PdfPage, "render")
    guard(pdfium.PdfPage, "get_textpage")
    guard(pdfium.PdfDocument, "close")

    data = (tmp_path / "document.pdf").read_bytes()
    routes = {
        "owl text": lambda: owl_text(data),
        "owl picture": lambda: documents.pdf_page_image(data, 1),
        "extract": lambda: extract(tmp_path),
        "render": lambda: rendered(tmp_path),
        "check": lambda: ArtifactChecks(tmp_path).check("document.pdf"),
        "create": lambda: run_operation(
            tmp_path,
            {"action": "create", "format": "pdf", "source": "draft.md", "output": "new.pdf"},
            read_guard=lambda path: None,
            write_guard=lambda path: None,
        ),
        "owl file": lambda: create_output(
            tmp_path / "outputs", "owl", {"name": "Αναφορά.pdf", "summary": "s", "text": "Κείμενο."}
        ),
    }
    for route, use in routes.items():
        entered.clear()
        use()
        assert entered, route
        assert all(held for _, held in entered), (route, entered)
        assert not document_tools.PDFIUM_LOCK.locked()


@pytest.mark.parametrize("damaged", [False, True])
def test_a_pdf_is_read_where_files_cannot_be_pinned_by_their_folder(tmp_path, monkeypatch, damaged):
    """Windows has no descriptor-relative opens, which the reader once needed."""
    from alysis_code import file_staging

    monkeypatch.setattr(file_staging, "capability_status", lambda: {"state": "unavailable"})

    def unavailable(*_args, **_kwargs):
        raise file_staging.StagingError("unsupported_platform", "Unavailable on this platform.")

    monkeypatch.setattr(file_staging, "_open_regular_source", unavailable)
    source = tmp_path / "τιμολόγιο.pdf"
    canvas = Canvas(str(source))
    for number in range(1, 61):
        canvas.drawString(50, 700, f"Invoice {number}")
        canvas.showPage()
    canvas.save()
    if damaged:
        source.write_bytes(source.read_bytes()[:100])
    arguments = {"action": "inspect", "source": source.name, "pages": "59-60"}
    if damaged:
        with pytest.raises(ValueError, match="(?i)damaged|incomplete"):
            run_operation(tmp_path, arguments, read_guard=str, write_guard=str)
        return
    result = run_operation(tmp_path, arguments, read_guard=str, write_guard=str)
    assert [page["page"] for page in result["pages"]] == [59, 60]
    assert "Invoice 60" in result["pages"][1]["content"]
