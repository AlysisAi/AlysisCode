"""All documents of a folder are read or searched in one call, and every file is accounted for."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from alysis_code.documents import folder_reading, reading
from alysis_code.office.operations import run_operation


def _run(root: Path, *, read_guard=lambda _path: None, **arguments) -> dict:
    return run_operation(
        root.resolve(),
        {"action": "read", **arguments},
        read_guard=read_guard,
        write_guard=lambda _path: None,
    )


def _pdf(path: Path, *pages: str) -> None:
    from reportlab.pdfgen import canvas

    sheet = canvas.Canvas(str(path))
    for text in pages:
        for number, line in enumerate(text.splitlines()):
            sheet.drawString(72, 760 - 14 * number, line)
        if not text:
            sheet.rect(50, 50, 400, 600, fill=1)
        sheet.showPage()
    sheet.save()


@pytest.fixture
def invoices(tmp_path):
    folder = tmp_path / "Τιμολόγια"
    folder.mkdir()
    for number in range(1, 13):
        _pdf(folder / f"invoice {number}.pdf", f"Invoice {number}\nTotal EUR {number}.50")
    _pdf(folder / "scan.pdf", "")
    (folder / "broken.pdf").write_bytes((folder / "invoice 3.pdf").read_bytes()[:300])
    shutil.copy(folder / "invoice 2.pdf", folder / "invoice 2 (copy).pdf")
    (folder / "note.csv").write_text("Σύνολο;7,50", encoding="utf-8")
    (folder / ".hidden").write_text("x", encoding="utf-8")
    (folder / "2024").mkdir()
    return tmp_path


def _names(result: dict) -> list[str]:
    return re.findall(r"^=== (.+?) ===$", result["text"], re.MULTILINE)


def test_every_file_is_read_or_named_with_the_reason(invoices):
    result = _run(invoices, source="Τιμολόγια")
    assert result["files_in_folder"] == 16 and "next_offset" not in result
    names = _names(result)
    assert [name for name in names if "copy" not in name] == [
        *(f"invoice {number}.pdf" for number in range(1, 13)),  # 2 before 10, as people count
        "note.csv",
        "scan.pdf",
    ]
    assert "Total EUR 12.50" in result["text"] and "Σύνολο;7,50" in result["text"]
    [unread] = result["not_read"]
    assert unread["files"] == ["broken.pdf"] and "damaged" in unread["why"]
    assert result["look_at"] == [{"file": "scan.pdf", "pages": [1]}]
    assert [sorted(names) for names in result["same_file_twice"]] == [
        ["invoice 2 (copy).pdf", "invoice 2.pdf"]
    ]
    assert result["folders_inside_not_opened"] == ["2024"]
    assert ".hidden" not in str(result)


def test_a_folder_that_takes_several_parts_leaves_nothing_out(invoices, monkeypatch):
    monkeypatch.setattr(folder_reading, "READ_CHARACTERS", 90)
    seen, unread, offset, parts = [], [], 0, 0
    while offset is not None:
        result = _run(invoices, source="Τιμολόγια", offset=offset)
        seen += _names(result)
        unread += [name for group in result.get("not_read", []) for name in group["files"]]
        assert result["same_file_twice"]  # also when the two are in different parts
        offset, parts = result.get("next_offset"), parts + 1
        assert ("still to be read" in result.get("not_the_end", "")) == (offset is not None)
    assert parts > 2 and len(seen) == len(set(seen)) == 15 and unread == ["broken.pdf"]


def test_long_documents_do_not_keep_out_the_others(tmp_path, monkeypatch):
    monkeypatch.setattr(folder_reading, "FILE_CHARACTERS", 200)
    _pdf(tmp_path / "a.pdf", *(f"page {number} " + "word " * 15 for number in range(1, 9)))
    (tmp_path / "b.txt").write_text("line of text\n" * 100, encoding="utf-8")
    (tmp_path / "c.txt").write_text("the last one", encoding="utf-8")
    result = _run(tmp_path, source=".")
    pdf, text = result["files_that_go_on"]
    assert pdf["file"] == "a.pdf" and text["file"] == "b.txt" and "the last one" in result["text"]
    page = f"page {pdf['next_page']} "
    assert page not in result["text"]
    assert page in str(_run(tmp_path, source="a.pdf", pages=str(pdf["next_page"])))
    rest = _run(tmp_path, source="b.txt", offset=text["next_offset"])
    assert rest["text"].count("line of text") + result["text"].count("line of text") == 100


def test_a_search_names_the_files_and_those_it_could_not_search(invoices):
    result = _run(invoices, source="Τιμολόγια", find="total eur 11.50")
    assert result["files_with_matches"] == 1 and "=== invoice 11.pdf (as written" in result["text"]
    assert result["not_read"][0]["files"] == ["broken.pdf"]
    assert result["look_at"][0]["file"] == "scan.pdf"
    assert _run(invoices, source="Τιμολόγια", find="συνολο")["files_with_matches"] == 1


def test_a_refused_or_linked_file_is_named_and_the_rest_is_read(invoices, tmp_path):
    folder = invoices / "Τιμολόγια"
    (tmp_path / "secret.txt").write_text("secret words", encoding="utf-8")
    try:
        (folder / "link.txt").symlink_to(tmp_path / "secret.txt")
    except OSError:
        pytest.skip("no links here")

    def guard(path: str) -> None:
        if path.endswith("note.csv"):
            raise ValueError("Reading this file was declined.")

    result = _run(invoices, source="Τιμολόγια", read_guard=guard)
    unread = {name: group["why"] for group in result["not_read"] for name in group["files"]}
    assert set(unread) == {"broken.pdf", "link.txt", "note.csv"}
    assert "declined" in unread["note.csv"] and "secret words" not in str(result)
    assert "Total EUR 12.50" in result["text"]


def test_a_folder_takes_only_what_applies_to_one(invoices):
    for extra in ({"pages": "1"}, {"inside": "a.txt"}):
        with pytest.raises(ValueError, match="source is a folder"):
            _run(invoices, source="Τιμολόγια", **extra)
    with pytest.raises(ValueError, match="offset must be smaller"):
        _run(invoices, source="Τιμολόγια", offset=16)
    with pytest.raises(ValueError, match="inside the workspace"):
        _run(invoices, source="..")
    (invoices / "empty").mkdir()
    assert _run(invoices, source="empty")["files_in_folder"] == 0


def test_a_short_pdf_does_not_carry_notes_that_do_not_apply(invoices):
    whole = _run(invoices, source="Τιμολόγια/invoice 1.pdf")
    assert whole["note"] == "This is the text of the whole PDF."
    assert "asset_view" in _run(invoices, source="Τιμολόγια/scan.pdf")["note"]
    assert reading.READ_CHARACTERS > folder_reading.FILE_CHARACTERS


def test_the_tool_reads_the_whole_project_folder_and_leaves_secrets_closed(invoices):
    from test_document_operations import tools_for

    folder = invoices / "Τιμολόγια"
    (folder / "id_rsa").write_text("-----BEGIN OPENSSH " + "PRIVATE KEY-----", encoding="utf-8")
    for mode in ("auto", "readonly"):
        tool = tools_for(folder, mode=mode)["document_operation"]
        result = tool.run({"action": "read", "source": "."})
        assert "Total EUR 12.50" in result["text"] and "PRIVATE KEY" not in str(result)
        why = {name: group["why"] for group in result["not_read"] for name in group["files"]}
        assert "by its name" in why["id_rsa"]
