"""One PDF from several files, or from chosen pages, with document_operation."""

from __future__ import annotations

import io

import pypdfium2 as pdfium
import pytest
from docx import Document
from openpyxl import Workbook
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)
from reportlab.pdfgen.canvas import Canvas
from test_document_operations import Surface, tools_for

from alysis_code.documents import pdf_program
from alysis_code.office import renderer_path

needs_office = pytest.mark.skipif(renderer_path() is None, reason="LibreOffice is not installed")


def make_pdf(path, texts, *, password=None):
    canvas = Canvas(str(path), encrypt=password)
    for text in texts:
        canvas.drawString(72, 720, text)
        canvas.showPage()
    canvas.save()


def make_form(path, value):
    canvas = Canvas(str(path))
    canvas.drawString(72, 720, "Formularz")
    canvas.acroForm.textfield(name="imie", value=value, x=72, y=600, width=300, height=30)
    canvas.save()


def texts(path):
    pdf = pdfium.PdfDocument(path)
    try:
        return [page.get_textpage().get_text_range().strip() for page in pdf]
    finally:
        pdf.close()


def join(tool, output, *sources):
    parts = [{"path": part} if isinstance(part, str) else part for part in sources]
    return tool.run({"action": "create", "format": "pdf", "sources": parts, "output": output})


@needs_office
def test_office_files_pictures_and_pdfs_become_one_pdf_with_text_that_can_be_selected(tmp_path):
    for name in ("Επιστολή Ράλλη.docx", "Lettre d'Inès.docx"):
        document = Document()
        document.add_paragraph(name)
        document.save(tmp_path / name)
    book = Workbook()
    book.active["A1"] = "Zażółć"
    book.save(tmp_path / "tabela.xlsx")
    make_pdf(tmp_path / "scan.pdf", ["one", "two", "three"])
    Image.new("RGB", (800, 400), "red").save(tmp_path / "φωτο.jpg")
    tool = tools_for(tmp_path)["document_operation"]
    result = join(
        tool,
        "όλα/μαζί.pdf",
        "Lettre d'Inès.docx",
        {"path": "scan.pdf", "pages": "3,1-2"},
        "Επιστολή Ράλλη.docx",
        "tabela.xlsx",
        "φωτο.jpg",
    )
    assert result["status"] == "created"
    assert result["page_count"] == 7
    assert "needs no second check" in result["next"]
    assert [part["pages_in_output"] for part in result["sources"]] == ["1", "2-4", "5", "6", "7"]
    read = texts(tmp_path / "όλα/μαζί.pdf")
    assert read[:4] == ["Lettre d'Inès.docx", "three", "one", "two"]
    assert "Ράλλη" in read[4]
    assert "Zażółć" in read[5]
    with pdfium.PdfDocument(tmp_path / "όλα/μαζί.pdf") as pdf:
        assert pdf[6].get_width() > pdf[6].get_height()  # A lying picture on a lying page.
        assert pdf[6].render().to_pil().convert("RGB").getpixel((420, 300))[0] > 240
    assert all((tmp_path / page["image"]).is_file() for page in result["pages"])
    # Nothing else is left behind, and the files it was made from are as they were.
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(".alysis")]
    assert texts(tmp_path / "scan.pdf") == ["one", "two", "three"]


def test_pages_are_taken_out_of_one_pdf(tmp_path):
    make_pdf(tmp_path / "contrato.pdf", [f"página {n}" for n in range(1, 7)])
    tool = tools_for(tmp_path)["document_operation"]
    asked = {"action": "create", "title": "Anexo", "output": "anexo.pdf"}
    result = tool.run({**asked, "sources": [{"path": "contrato.pdf", "pages": "5-"}]})
    assert "title was not used" in result["notes"][0]
    assert texts(tmp_path / "anexo.pdf") == ["página 5", "página 6"]


def test_what_was_filled_into_a_form_stays_readable(tmp_path):
    make_form(tmp_path / "wniosek.pdf", "Lukasz")
    make_pdf(tmp_path / "list.pdf", ["list"])
    tool = tools_for(tmp_path)["document_operation"]
    result = join(tool, "razem.pdf", "wniosek.pdf", "list.pdf")
    assert "Lukasz" in texts(tmp_path / "razem.pdf")[0]
    assert len(result["notes"]) == 1 and "wniosek.pdf" in result["notes"][0]


@pytest.mark.parametrize(
    "sources,message",
    [
        ([{"path": "a.pdf", "pages": "4"}], "3 pages"),
        ([{"path": "a.pdf", "pages": "3-1"}], "can't be taken"),
        ([{"path": "a.pdf", "pages": "all"}], "must look like"),
        ([{"path": "a.pdf"}, {"path": "locked.pdf"}], "locked.pdf.*password"),
        ([{"path": "a.pdf"}, {"path": "broken.png"}], "broken.png"),
        ([{"path": "a.pdf"}, {"path": "notes.txt"}], "notes.txt"),
        (["a.pdf"], "Each of sources"),
        ([], "1 to 100"),
        ([{"path": "../elsewhere.pdf"}], "."),
    ],
)
def test_what_cannot_be_joined_is_named_and_nothing_is_written(tmp_path, sources, message):
    root = tmp_path / "work"
    root.mkdir()
    make_pdf(tmp_path / "elsewhere.pdf", ["private"])
    make_pdf(root / "a.pdf", ["1", "2", "3"])
    make_pdf(root / "locked.pdf", ["secret"], password="geheim")
    (root / "broken.png").write_bytes(b"not a picture")
    (root / "notes.txt").write_text("notes")
    before = {path.name for path in root.iterdir()}
    tool = tools_for(root)["document_operation"]
    with pytest.raises(ValueError, match=message):
        tool.run({"action": "create", "format": "pdf", "sources": sources, "output": "out.pdf"})
    assert not (root / "out.pdf").exists()
    assert {path.name for path in root.iterdir()} - {"sessions"} == before - {"sessions"}


def test_a_sensitive_file_among_them_is_asked_about(tmp_path):
    (tmp_path / ".ssh").mkdir()
    make_pdf(tmp_path / ".ssh/keys.pdf", ["private"])
    make_pdf(tmp_path / "a.pdf", ["a"])
    surface = Surface(allow=False)
    tool = tools_for(tmp_path, surface=surface)["document_operation"]
    with pytest.raises(Exception, match="(?i)declined|denied|approv"):
        join(tool, "out.pdf", "a.pdf", ".ssh/keys.pdf")
    assert surface.requests
    assert not (tmp_path / "out.pdf").exists()


def test_a_file_that_stands_there_is_left_alone(tmp_path):
    make_pdf(tmp_path / "a.pdf", ["a"])
    make_pdf(tmp_path / "out.pdf", ["the person's own"])
    tool = tools_for(tmp_path)["document_operation"]
    with pytest.raises(ValueError, match="left as it is"):
        join(tool, "out.pdf", "a.pdf")
    assert texts(tmp_path / "out.pdf") == ["the person's own"]


def test_an_upright_phone_photo_stays_upright(tmp_path):
    photo = Image.new("RGB", (400, 200), "white")
    photo.paste("blue", (0, 0, 100, 200))
    exif = Image.Exif()
    exif[0x0112] = 6  # The camera was held upright: turn it a quarter to the right.
    photo.save(tmp_path / "IMG.jpg", exif=exif)
    tool = tools_for(tmp_path)["document_operation"]
    join(tool, "zdjecie.pdf", "IMG.jpg")
    with pdfium.PdfDocument(tmp_path / "zdjecie.pdf") as pdf:
        assert pdf[0].get_height() > pdf[0].get_width()
        page = pdf[0].render().to_pil().convert("RGB")
    middle = page.width // 2
    colours = [page.getpixel((middle, y)) for y in range(0, page.height, 5)]
    blue = [i for i, (r, _, b) in enumerate(colours) if b > 200 and r < 60]
    assert blue and max(blue) < len(colours) / 2


def test_a_scan_of_several_pages_gives_a_page_for_each(tmp_path):
    frames = [Image.new("L", (200, 300), shade) for shade in (0, 120, 240)]
    stream = io.BytesIO()
    frames[0].save(stream, format="TIFF", save_all=True, append_images=frames[1:])
    (tmp_path / "fax.tif").write_bytes(stream.getvalue())
    tool = tools_for(tmp_path)["document_operation"]
    assert join(tool, "fax.pdf", "fax.tif")["page_count"] == 3


def make_report(path, chapters, *, form=False):
    """A page of contents with a link to each chapter, chapters that link back, and bookmarks."""
    canvas = Canvas(str(path))
    canvas.bookmarkPage("contents")
    for number, title in enumerate(chapters):
        canvas.drawString(72, 700 - 30 * number, title)
        canvas.linkRect("", f"c{number}", (72, 695 - 30 * number, 300, 715 - 30 * number))
    canvas.linkURL("https://example.org/zaż%C3%B3łć?a=1", (72, 100, 300, 120))
    if form:
        canvas.acroForm.textfield(name="imię", value="Größe", x=72, y=200, width=200, height=30)
    canvas.showPage()
    for number, title in enumerate(chapters):
        canvas.bookmarkPage(f"c{number}", fit="XYZ", left=0, top=800 - number)
        canvas.addOutlineEntry(title, f"c{number}", level=number % 2, closed=number == 0)
        canvas.drawString(72, 720, title)
        canvas.linkRect("", "contents", (72, 40, 200, 60))
        canvas.showPage()
    canvas.save()


def where_links_lead(path):
    """For each page, the page numbers and addresses its links lead to."""
    reader = PdfReader(path)
    numbers = {page.indirect_reference.idnum: n for n, page in enumerate(reader.pages, 1)}
    result = []
    for page in reader.pages:
        found = []
        for annotation in page.get("/Annots", []):
            annotation = annotation.get_object()
            if annotation["/Subtype"] == "/Link":
                dest = annotation.get("/Dest")
                if dest:
                    found.append(numbers[dest[0].idnum])
                else:
                    address = (annotation.get("/A") or {}).get("/URI")
                    if isinstance(address, bytes):
                        address = address.decode("utf-16")
                    found.append(address)
        result.append(found)
    return result


def bookmarks(path):
    reader = PdfReader(path)

    def of(entries):
        return [
            of(entry)
            if isinstance(entry, list)
            else (entry.title, reader.get_destination_page_number(entry) + 1)
            for entry in entries
        ]

    return of(reader.outline)


ADDRESS = "https://example.org/zaż%C3%B3łć?a=1"


@pytest.mark.parametrize("form", [False, True])
def test_links_and_bookmarks_lead_to_the_same_pages_in_the_joined_file(tmp_path, form):
    make_report(tmp_path / "a.pdf", ["Übersicht", "Größe", "Schluß"], form=form)
    make_pdf(tmp_path / "between.pdf", ["between"])
    make_report(tmp_path / "b.pdf", ["Αρχή", "Τέλος"], form=form)
    tool = tools_for(tmp_path)["document_operation"]
    result = join(tool, "all.pdf", "a.pdf", "between.pdf", "b.pdf")
    assert "error" not in result, result
    assert where_links_lead(tmp_path / "all.pdf") == [
        [2, 3, 4, ADDRESS],
        [1],
        [1],
        [1],
        [],
        [7, 8, ADDRESS],
        [6],
        [6],
    ]
    assert bookmarks(tmp_path / "all.pdf") == [
        ("Übersicht", 2),
        [("Größe", 3)],
        ("Schluß", 4),
        ("Αρχή", 7),
        [("Τέλος", 8)],
    ]
    # Where on the page, and what was left open, stay as they were too.
    first = PdfReader(tmp_path / "all.pdf").pages[0]["/Annots"][0].get_object()["/Dest"]
    assert [first[1], first[3]] == ["/XYZ", 800]
    assert not any("link" in note or "bookmark" in note for note in result.get("notes", []))


def test_links_to_pages_that_were_not_taken_are_gone_and_the_result_says_so(tmp_path):
    make_report(tmp_path / "a.pdf", ["Uno", "Dos", "Tres", "Cuatro"])
    tool = tools_for(tmp_path)["document_operation"]
    result = join(tool, "part.pdf", {"path": "a.pdf", "pages": "3,1"})
    assert where_links_lead(tmp_path / "part.pdf") == [[2], [1, ADDRESS]]
    assert bookmarks(tmp_path / "part.pdf") == [("Uno", 1), [("Dos", 1)]]
    assert result["notes"] == [
        "a.pdf: links to pages that weren't taken are gone: 3.",
        "a.pdf: bookmarks that lead to none of the pages taken are gone: 2.",
    ]


def test_the_pages_are_saved_when_the_links_cannot_be_kept(tmp_path, monkeypatch):
    make_report(tmp_path / "a.pdf", ["Un", "Deux"])
    run = pdf_program.run

    def failing(request, *args, **kwargs):
        if request["work"] == "connect":
            raise pdf_program.NoAnswer("ended")
        return run(request, *args, **kwargs)

    monkeypatch.setattr(pdf_program, "run", failing)
    result = join(tools_for(tmp_path)["document_operation"], "all.pdf", "a.pdf")
    assert len(texts(tmp_path / "all.pdf")) == 3
    assert "could not be kept" in result["notes"][0]


def write(path, change, *, pages=("page",)):
    """A PDF with something that reportlab doesn't write, put in with pypdf."""
    make_pdf(path, pages)
    writer = PdfWriter(clone_from=str(path))
    change(writer)
    writer.write(path)


def drawing(writer, content):
    look = DecodedStreamObject()
    look.set_data(content)
    look.update(
        {
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject(map(NumberObject, (0, 0, 100, 100))),
        }
    )
    return writer._add_object(look)


def is_dark(path, page, x, y):
    """Whether the page is dark at that point, in points from the bottom left."""
    pdf = pdfium.PdfDocument(path)
    try:
        pdf.init_forms()
        picture = pdf[page - 1].render(scale=1).to_pil().convert("L")
        return picture.getpixel((x, picture.height - y)) < 128
    finally:
        pdf.close()


def with_layers(path, *hidden):
    """A page with a black square at x = 100, 200, … for each layer, drawn unless it is hidden."""

    def change(writer):
        page = writer.pages[0]
        layers = [
            writer._add_object(
                DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/OCG"),
                        NameObject("/Name"): TextStringObject("Lösung"),
                    }
                )
            )
            for _ in hidden
        ]
        content = DecodedStreamObject()
        content.set_data(
            b"".join(
                b"/OC /L%d BDC %d 100 50 50 re f EMC\n" % (n, 100 * n)
                for n in range(1, len(layers) + 1)
            )
        )
        page[NameObject("/Contents")] = writer._add_object(content)
        page["/Resources"][NameObject("/Properties")] = DictionaryObject(
            {NameObject(f"/L{n}"): layer for n, layer in enumerate(layers, 1)}
        )
        usual = DictionaryObject(
            {
                NameObject("/OFF"): ArrayObject(
                    layer for layer, is_hidden in zip(layers, hidden, strict=True) if is_hidden
                )
            }
        )
        writer.root_object[NameObject("/OCProperties")] = DictionaryObject(
            {NameObject("/OCGs"): ArrayObject(layers), NameObject("/D"): usual}
        )

    write(path, change)


def test_hidden_layers_stay_hidden(tmp_path, monkeypatch):
    with_layers(tmp_path / "a.pdf", True, False)
    with_layers(tmp_path / "b.pdf", False, True)
    tool = tools_for(tmp_path)["document_operation"]
    join(tool, "all.pdf", "a.pdf", "b.pdf", "a.pdf")
    seen = [[is_dark(tmp_path / "all.pdf", page, x, 120) for x in (120, 220)] for page in (1, 2, 3)]
    assert seen == [[False, True], [True, False], [False, True]]

    # Where that can't be done, the person gets no file that shows what was hidden.
    run = pdf_program.run

    def failing(request, *args, **kwargs):
        if request["work"] == "connect":
            raise pdf_program.NoAnswer("ended")
        return run(request, *args, **kwargs)

    monkeypatch.setattr(pdf_program, "run", failing)
    with pytest.raises(ValueError, match="hidden layers"):
        join(tool, "again.pdf", "a.pdf")
    assert not (tmp_path / "again.pdf").exists()


def test_fields_look_as_before_and_hidden_ones_stay_hidden(tmp_path):
    square = b"0 0 100 100 re f"

    def change(writer):
        def field(x, flags, look=square):
            return DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Annot"),
                    NameObject("/Subtype"): NameObject("/Widget"),
                    NameObject("/FT"): NameObject("/Tx"),
                    NameObject("/T"): TextStringObject(f"pole {x}"),
                    NameObject("/F"): NumberObject(flags),
                    NameObject("/Rect"): ArrayObject(map(NumberObject, (x, 100, x + 50, 150))),
                    NameObject("/AP"): DictionaryObject({NameObject("/N"): drawing(writer, look)}),
                }
            )

        note = field(300, 4, b"1 g 0 0 100 100 re f")
        note[NameObject("/Subtype")] = NameObject("/Square")
        # Shown, hidden, not for the screen, and one that lies on a white square.
        fields = [
            writer._add_object(it) for it in (field(100, 4), field(200, 2), field(250, 32), field(300, 4))
        ]  # fmt: skip
        writer.pages[0][NameObject("/Annots")] = ArrayObject([*fields, writer._add_object(note)])
        writer.root_object[NameObject("/AcroForm")] = DictionaryObject(
            {NameObject("/Fields"): ArrayObject(fields)}
        )

    write(tmp_path / "formularz.pdf", change)
    result = join(tools_for(tmp_path)["document_operation"], "all.pdf", "formularz.pdf")
    places = (120, 220, 270, 320)
    assert [is_dark(tmp_path / "formularz.pdf", 1, x, 120) for x in places] == [
        True, False, False, True,
    ]  # fmt: skip
    assert [is_dark(tmp_path / "all.pdf", 1, x, 120) for x in places] == [True, False, False, True]
    assert result["notes"] == ["formularz.pdf: what its form fields hold is now fixed text."]


@pytest.mark.parametrize(
    "name", ["宋体".encode("gbk"), "ＭＳ 明朝".encode("shift-jis"), b"Caf\xe9"]
)
def test_names_in_another_encoding_keep_their_bytes(tmp_path, name):
    from alysis_code.documents.pdf_change.pages import open_to_change, saved

    written = b"/" + b"".join(b"#%02X" % byte for byte in name)
    make_pdf(tmp_path / "a.pdf", ["page"])
    data = (tmp_path / "a.pdf").read_bytes().replace(b"/Helvetica", written)
    after = PdfReader(io.BytesIO(saved(open_to_change(data))))
    font = next(iter(after.pages[0]["/Resources"]["/Font"].values())).get_object()
    assert font["/BaseFont"].encode("utf-8", "surrogateescape")[1:] == name


def test_a_file_that_would_look_different_is_not_used(tmp_path, monkeypatch):
    from alysis_code.documents import joined_links
    from alysis_code.documents.pdf_change import pages

    make_pdf(tmp_path / "a.pdf", ["one"])
    monkeypatch.setattr(pages, "saved", lambda writer: other)
    make_pdf(tmp_path / "b.pdf", ["another"])
    other = (tmp_path / "b.pdf").read_bytes()
    with pytest.raises(ValueError, match="look different"):
        joined_links.connect(tmp_path / "a.pdf", [], [], [], tmp_path / "c.pdf")
    assert not (tmp_path / "c.pdf").exists()


def test_ticks_stay_ticks_and_empty_boxes_stay_empty(tmp_path):
    def change(writer):
        whole, broken = drawing(writer, b"0 0 100 100 re f"), drawing(writer, b"")
        del broken.get_object()["/BBox"]
        empty = drawing(writer, b"")
        boxes = []
        # Ticked, ticked with a drawing that is damaged, not ticked, and one of a group whose
        # answer is another one.
        for x, state, looks in (
            (100, "/да", {"/да": whole, "/Off": empty}),
            (200, "/да", {"/да": broken, "/0": whole, "/Off": empty}),
            (300, None, {"/да": whole, "/Off": empty}),
            (400, "/нет", {"/да": whole, "/Off": empty}),
        ):
            box = {
                "/Type": NameObject("/Annot"),
                "/Subtype": NameObject("/Widget"),
                "/FT": NameObject("/Btn"),
                "/T": TextStringObject(f"box {x}"),
                "/F": NumberObject(4),
                "/Rect": ArrayObject(map(NumberObject, (x, 100, x + 50, 150))),
                "/AP": DictionaryObject(
                    {
                        NameObject("/N"): DictionaryObject(
                            {NameObject(name): look for name, look in looks.items()}
                        )
                    }
                ),
            }
            if state:
                box["/V"] = NameObject(state)
            boxes.append(
                writer._add_object(DictionaryObject({NameObject(k): v for k, v in box.items()}))
            )
        writer.pages[0][NameObject("/Annots")] = ArrayObject(boxes)
        writer.root_object[NameObject("/AcroForm")] = DictionaryObject(
            {NameObject("/Fields"): ArrayObject(boxes)}
        )

    write(tmp_path / "анкета.pdf", change)
    join(tools_for(tmp_path)["document_operation"], "all.pdf", "анкета.pdf")
    ticked = [is_dark(tmp_path / "all.pdf", 1, x, 120) for x in (120, 220, 320, 420)]
    assert ticked == [True, True, False, False]
