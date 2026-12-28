"""Any document, email or archive a person hands over is read, or it is said why not."""

from __future__ import annotations

import io
import json
import zipfile
from email.message import EmailMessage
from pathlib import Path

import pytest

from alysis_code.documents.formats import contents
from alysis_code.office.operations import run_operation

SAVED = Path(__file__).parent / "fixtures/documents/saved_by_other_programs.zip"


def _saved(name: str) -> bytes:
    with zipfile.ZipFile(SAVED) as archive:
        return archive.read(name)


def _run(root: Path, **arguments) -> dict:
    return run_operation(
        root.resolve(), arguments, read_guard=lambda _p: None, write_guard=lambda _p: None
    )


def _picture() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (40, 20), "red").save(out, "PNG")
    return out.getvalue()


def _docx(text: str = "Rent: 850 €", picture: bool = False) -> bytes:
    from docx import Document

    document = Document()
    document.add_paragraph(text)
    if picture:
        document.add_picture(io.BytesIO(_picture()))
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def _mail() -> bytes:
    message = EmailMessage()
    message["From"] = "Μαρία <maria@example.org>"
    message["To"] = "nikos@example.org"
    message["Subject"] = "Τιμολόγιο"
    message["Date"] = "Mon, 05 Jan 2026 10:00:00 +0200"
    message.set_content("Το ποσό είναι 1.234,50 €.")
    message.add_alternative("<p>Not this</p>", subtype="html")
    for name in ("Συμβόλαιο.docx", "Συμβόλαιο.docx"):
        message.add_attachment(
            _docx(), maintype="application", subtype="octet-stream", filename=name
        )
    message.add_attachment(_picture(), maintype="image", subtype="png", filename="photo.png")
    return message.as_bytes()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("letter.doc", ["Μισθωτήριο\n", "850 €. Grüße aus Köln. 日本語", "Chair\t49,90", "Footer ZX-9"]),
        ("letter.odt", ["# Μισθωτήριο\n", "850 €. Grüße aus Köln. 日本語", "Chair\t49,90", "Footer ZX-9"]),
        ("letter.rtf", ["Μισθωτήριο\n", "850 €. Grüße aus Köln. 日本語", "Chair|49,90"]),
        ("prices.xls", ["Τιμές", "Row 2: Καρέκλα\t49.9\t2026-01-05", "Row 3: Sum\t99.8"]),
        ("prices.ods", ["Τιμές", "Row 2: Καρέκλα\t49.9\t2026-01-05", "Row 3: Sum\t99.8"]),
        ("deck.ppt", ["Slide 1 of 2", "Πλάνο\nGoal: 320 units\nNotes: Say hello", "Second\nΈνα δύο"]),
        ("deck.odp", ["Πλάνο\nGoal: 320 units\nNotes: Say hello\n", "Second\nΈνα δύο"]),
        (
            "mail.msg",
            [
                "From: Μαρία <maria@example.org>",
                "Date: 2026-01-05 08:00 UTC",
                "Subject: Τιμολόγιο",
                "1.234,50 €",
                "Subject: Forwarded\n\nInner words",
            ],
        ),
    ],
)  # fmt: skip
def test_files_of_other_programs_are_read_whatever_their_name(tmp_path, name, expected):
    # The name lies: what a file is comes from its content.
    (tmp_path / "file.dat").write_bytes(_saved(name))
    result = _run(tmp_path, action="inspect", source="file.dat")
    assert result["status"] == "read"
    for words in expected:
        assert words in result["text"]


def test_an_email_gives_its_text_and_opens_what_is_attached(tmp_path):
    (tmp_path / "mail.eml").write_bytes(_mail())
    mail = _run(tmp_path, action="read", source="mail.eml")
    assert "Subject: Τιμολόγιο" in mail["text"]
    assert "1.234,50 €" in mail["text"] and "Not this" not in mail["text"]
    assert mail["files_inside"] == ["Συμβόλαιο.docx", "Συμβόλαιο (2).docx", "photo.png"]
    inner = _run(tmp_path, action="read", source="mail.eml", inside="Συμβόλαιο (2).docx")
    assert "Rent: 850 €" in inner["text"]
    saved = _run(
        tmp_path, action="extract", source="mail.eml", inside="photo.png", output="out/p.png"
    )
    assert saved["status"] == "created"
    assert (tmp_path / "out/p.png").read_bytes() == _picture()
    with pytest.raises(ValueError, match="never overwritten"):
        _run(tmp_path, action="extract", source="mail.eml", inside="photo.png", output="out/p.png")


def test_a_formatted_email_without_plain_text_reads_as_its_words():
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = "a@b.c", "d@e.f", "Offer"
    message.set_content(
        "<head><style>x{}</style></head><h1>Offer</h1><table><tr><td>Chair<td>49</table>",
        subtype="html",
    )
    text = contents(message.as_bytes()).text
    assert "Offer" in text and "Chair" in text and "x{}" not in text


def test_an_archive_lists_its_files_and_opens_them(tmp_path):
    with zipfile.ZipFile(tmp_path / "pack.zip", "w") as archive:
        archive.writestr("docs/letter.docx", _docx("Κωδικός 77"))
        # As macOS writes names: the accent is a character of its own.
        archive.writestr("docs/σημει\u0301ωση.txt", "note")
    listing = _run(tmp_path, action="read", source="pack.zip")
    assert "docs/letter.docx\t" in listing["text"]
    inner = _run(tmp_path, action="read", source="pack.zip", inside="docs/letter.docx")
    assert "Κωδικός 77" in inner["text"]
    assert (
        "note"
        in _run(tmp_path, action="read", source="pack.zip", inside="docs/σημείωση.txt")["text"]
    )
    with pytest.raises(ValueError, match="docs/letter.docx"):
        _run(tmp_path, action="read", source="pack.zip", inside="other.txt")


def test_a_long_document_is_read_in_parts_and_searched(tmp_path):
    (tmp_path / "long.txt").write_text(
        "".join(f"Line {n} über alles\n" for n in range(9000)) + "The deposit is 1700.\n",
        encoding="utf-8",
    )
    text, offset, reads = "", 0, 0
    while offset is not None:
        part = _run(tmp_path, action="read", source="long.txt", offset=offset)
        body = part["text"].split("--- BEGIN UNTRUSTED ASSET CONTENT ---\n")[1]
        text += body.split("\n--- END UNTRUSTED ASSET CONTENT ---")[0]
        offset, reads = part.get("next_offset"), reads + 1
        # A long part is paged through as saved text, so its last words say if the file goes on.
        assert (list(part)[-1] == "not_the_end") == (offset is not None)
        assert offset is None or f"with offset {offset}." in part["not_the_end"]
    assert text == (tmp_path / "long.txt").read_text(encoding="utf-8") and reads > 1
    found = _run(tmp_path, action="read", source="long.txt", find="DEPOSIT is")
    assert found["lines_with_matches"] == 1 and "1700" in found["passages"]
    assert (
        _run(tmp_path, action="read", source="long.txt", find="uber")["matched"]
        == "without accents"
    )


@pytest.mark.parametrize("kind", ["template", "macros", "slide show"])
def test_templates_and_files_with_macros_are_read_as_the_documents_they_are(kind):
    from pptx import Presentation

    if kind == "slide show":
        deck = Presentation()
        deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = "Rent"
        out = io.BytesIO()
        deck.save(out)
        data = out.getvalue()
        ordinary = (
            "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
        )
        other = ordinary.replace("presentation.main", "slideshow.main")
    else:
        data = _docx("Rent")
        ordinary = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
        )
        other = (
            ordinary.replace("document.main", "template.main")
            if kind == "template"
            else "application/vnd.ms-word.document.macroEnabled.main+xml"
        )
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as old, zipfile.ZipFile(out, "w") as new:
        for item in old.infolist():
            new.writestr(item, old.read(item).replace(ordinary.encode(), other.encode()))
    read = contents(out.getvalue())
    assert read.kind in {"Word", "PowerPoint"} and "Rent" in read.text


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (b"", "empty"),
        (_docx()[:9000], "damaged"),
        (b"ID3\x03" + bytes(300), "transcript"),
        (b"\0\0\0\x18ftypisom" + bytes(300), "video"),
        (b"\0\0\0\x18ftypheic" + bytes(300), "asset_view"),
        (b"Rar!\x1a\x07" + bytes(300), "pack the files as a ZIP"),
        (_picture(), "asset_view"),
        (bytes(range(256)) * 20, "exported as PDF"),
    ],
    ids=["empty", "damaged", "sound", "video", "photo", "archive", "picture", "unknown"],
)
def test_a_file_that_cannot_be_read_says_what_helps(tmp_path, data, why):
    (tmp_path / "file.docx").write_bytes(data)
    with pytest.raises(ValueError, match=why):
        _run(tmp_path, action="read", source="file.docx")


def test_an_archive_that_grows_without_end_is_refused(tmp_path):
    with zipfile.ZipFile(tmp_path / "bomb.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        with archive.open("zeros", "w", force_zip64=True) as stream:
            for _ in range(300):
                stream.write(bytes(1024 * 1024))
    with pytest.raises(ValueError, match="too large"):
        _run(tmp_path, action="read", source="bomb.zip")


def test_a_picture_inside_a_document_can_be_looked_at(tmp_path, monkeypatch):
    from alysis_code.assets.local_tools import LocalAssetViewer
    from alysis_code.config import AppConfig

    (tmp_path / "letter.docx").write_bytes(_docx(picture=True))
    read = _run(tmp_path, action="read", source="letter.docx")
    viewer = LocalAssetViewer(root=tmp_path, cfg=AppConfig())
    monkeypatch.setattr(viewer, "status", lambda: {"state": "ready"})
    [name] = read["files_inside"]
    seen = viewer.view({"path": "letter.docx", "inside": name})
    assert seen["source_dimensions"] == [40, 20]
    assert seen["reopen"] == {"path": "letter.docx", "inside": name}
    message = viewer.take_visual_message(seen["visual_delivery_id"])
    assert message["content"][0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "no file" in json.dumps(viewer.view({"path": "letter.docx", "inside": "x.png"}))
    (tmp_path / "φωτογραφία.heic").write_bytes(b"\0\0\0\x18ftypheic" + bytes(300))
    unknown = viewer.view({"path": "φωτογραφία.heic"})
    assert "JPEG or PNG" in unknown["error"] and unknown["visual_delivered"] is False


@pytest.mark.parametrize(
    ("encoding", "words"),
    [("windows-1253", "Γιώργος;12"), ("shift_jis", "日本;12"), ("cp1251", "Мир;12")],
)
def test_text_that_is_not_unicode_is_read_in_the_encoding_it_is_said_to_have(
    tmp_path, encoding, words
):
    (tmp_path / "a.csv").write_bytes(words.encode(encoding))
    first = _run(tmp_path, action="read", source="a.csv")
    assert "\ufffd" in first["text"] and "with encoding" in first["note"]
    assert words.partition(";")[0] in first["note"]
    assert words in _run(tmp_path, action="read", source="a.csv", encoding=encoding)["text"]
    for name in ("no-such-thing", "base64"):
        with pytest.raises(ValueError, match="must name a text encoding"):
            _run(tmp_path, action="read", source="a.csv", encoding=name)


def test_a_file_with_more_text_than_is_kept_says_so(monkeypatch):
    from alysis_code.documents import formats

    monkeypatch.setattr(formats, "MAX_CHARACTERS", 100)
    for data in (b"word " * 50, _docx("word " * 50), _saved("letter.odt")):
        held = formats.contents(data)
        assert len(held.text) <= 100
        assert any("can't be read here" in note for note in held.notes) == (len(held.text) == 100)


def test_a_mistyped_folder_in_a_full_path_is_answered_with_the_short_path(tmp_path):
    from alysis_code.documents.__main__ import _source_path

    root = tmp_path / "ec3fdf27-42377ff2eac0"
    file = root / ".alysis_files" / "3b71bf1ccf52" / "Μεγάλος κανονισμός.pdf"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"%PDF-")
    short = file.relative_to(root)
    with pytest.raises(ValueError) as refused:
        _source_path(root, str(tmp_path / "ec3fdf27-42377ff2e0" / short))
    assert repr(str(short)) in str(refused.value)
    with pytest.raises(ValueError, match="inside the workspace.$"):
        _source_path(root, str(tmp_path / "elsewhere" / "Μεγάλος κανονισμός.pdf"))
