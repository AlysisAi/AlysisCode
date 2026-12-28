"""Files that are fine but more than a preview can show, and damaged ones, in the file checks."""

import io
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from docx import Document
from PIL import Image

from alysis_code.artifact_checks import ArtifactChecks
from alysis_code.bots import artifact_validation
from alysis_code.bots.artifact_validation import check_file, failed
from alysis_code.bots.desktop_worker import Computer, Quoting


def pdf(path, *, pages=1, size=(200, 200)):
    images = [Image.new("RGB", size, "white") for _ in range(pages)]
    images[0].save(path, save_all=True, append_images=images[1:], resolution=72)


def states(report):
    return {item["id"]: item["status"] for item in report["items"]}


def test_a_sound_pdf_beyond_the_preview_is_not_checked_rather_than_failed(tmp_path):
    name = "εγχειρίδιο χρήσης.pdf"
    pdf(tmp_path / name, pages=51)
    report = check_file(tmp_path, name)
    assert states(report) == {"structure": "passed", "render": "not_checked"}
    assert not failed(report)
    assert report["preview"] is None


def test_a_poster_is_checked_like_any_other_page(tmp_path):
    pdf(tmp_path / "poster.pdf", size=(1684, 2384))
    report = check_file(tmp_path, "poster.pdf")
    assert states(report) == {"structure": "passed", "render": "passed"}


def locked_pdf(monkeypatch, path):
    """A PDF that PDFium says needs a password."""
    import pypdfium2
    from pypdfium2.raw import FPDF_ERR_PASSWORD

    pdf(path)

    def refuse(*_args, **_kwargs):
        raise pypdfium2.PdfiumError("Failed to load document", err_code=FPDF_ERR_PASSWORD)

    monkeypatch.setattr(pypdfium2, "PdfDocument", refuse)


def test_a_pdf_with_a_password_is_not_checked_rather_than_failed(tmp_path, monkeypatch):
    locked_pdf(monkeypatch, tmp_path / "λογαριασμός.pdf")
    report = check_file(tmp_path, "λογαριασμός.pdf")
    assert states(report) == {"structure": "not_checked"}
    assert not failed(report)


def test_a_pdf_that_is_not_one_still_fails(tmp_path):
    (tmp_path / "σελίδα.pdf").write_text("<html>Σφάλμα</html>", encoding="utf-8")
    assert failed(check_file(tmp_path, "σελίδα.pdf"))


def test_an_office_file_too_slow_to_render_is_not_checked_rather_than_failed(tmp_path, monkeypatch):
    document = Document()
    document.add_paragraph("Ετήσια έκθεση")
    document.save(tmp_path / "έκθεση.docx")
    never = tmp_path / "soffice"
    never.write_text("#!/bin/sh\nexec sleep 30\n")
    never.chmod(0o755)
    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(never))
    monkeypatch.setattr(
        ArtifactChecks,
        "_conversion_options",
        lambda self: {"timeout_seconds": 0.2, "cancel_check": None},
    )
    report = ArtifactChecks(tmp_path).check("έκθεση.docx")
    assert states(report)["render"] == "not_checked"
    assert not failed(report)


def damaged(path, part):
    """A package whose directory is sound and one compressed part is not."""
    document = Document()
    document.add_paragraph("Πρακτικά συνάντησης " * 200)
    whole = io.BytesIO()
    document.save(whole)
    data = bytearray(whole.getvalue())
    with zipfile.ZipFile(whole) as package:
        entry = package.getinfo(part)
    start = entry.header_offset + 30 + len(entry.filename)
    data[start : start + entry.compress_size] = b"\xff" * entry.compress_size
    path.write_bytes(bytes(data))


def test_a_damaged_office_file_fails_its_check(tmp_path):
    damaged(tmp_path / "πρακτικά.docx", "word/document.xml")
    assert states(check_file(tmp_path, "πρακτικά.docx")) == {"structure": "failed"}


def test_a_check_that_breaks_on_a_file_leaves_the_computer_open(monkeypatch):
    def broken(_root, _name):
        raise LookupError("no such part: αρχείο")

    monkeypatch.setattr(artifact_validation, "check_file", broken)
    computer = Computer.__new__(Computer)
    computer._check = None
    done = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        computer._check_pool = pool
        receipt = computer.dispatch("check_file_start", {"name": "a.docx"})
        computer._check[1].add_done_callback(lambda _future: done.set())
        assert done.wait(5)
        with pytest.raises(Quoting, match="αρχείο"):
            computer.dispatch("check_file_result", receipt)
    assert computer._check is None
