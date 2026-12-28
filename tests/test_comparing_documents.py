"""Two versions of a document are compared in full, whatever their length or format."""

from __future__ import annotations

import io
import re
import time
from pathlib import Path

import pytest

from alysis_code.documents import comparing
from alysis_code.documents.comparing import compare_documents
from alysis_code.office.operations import run_operation

CLAUSES = [
    f"{n}.1 Ο Πελάτης πληρώνει κάθε τιμολόγιο εντός {n} ημερών από την έκδοσή του."
    for n in range(1, 121)
]


def _word(path: Path, lines: list[str], headings: bool = True) -> None:
    from docx import Document

    document = Document()
    for number, line in enumerate(lines, 1):
        if headings and number % 10 == 1:
            document.add_heading(f"Άρθρο {number}", 1)
        document.add_paragraph(line)
    out = io.BytesIO()
    document.save(out)
    path.write_bytes(out.getvalue())


def _run(root: Path, first: str, second: str, **more) -> dict:
    return run_operation(
        root.resolve(),
        {"action": "read", "source": first, "compare_with": second, **more},
        read_guard=lambda _path: None,
        write_guard=lambda _path: None,
    )


def _versions(root: Path) -> None:
    later = list(CLAUSES)
    later[6] = later[6].replace("εντός 7 ημερών", "εντός 70 ημερών")
    del later[59]
    later.append("121.1 Τα έξοδα βαρύνουν τον Πελάτη.")
    _word(root / "v1.docx", CLAUSES, headings=False)
    _word(root / "v2.docx", later, headings=False)


def test_each_change_is_listed_once_with_both_wordings(tmp_path):
    _versions(tmp_path)
    result = _run(tmp_path, "v1.docx", "v2.docx")
    assert result["differences"] == 3 and "next_offset" not in result
    assert "εντός [-7-] {+70+} ημερών" in result["text"]
    assert f"[-{CLAUSES[59]}-]" in result["text"]
    assert "{+121.1 Τα έξοδα βαρύνουν τον Πελάτη.+}" in result["text"]
    same = _run(tmp_path, "v1.docx", "v1.docx")
    assert same["differences"] == 0 and "text" not in same


def test_a_word_file_is_compared_with_text_that_breaks_its_lines_elsewhere(tmp_path):
    lines = ["1. The rent is 850 euros a month and is due on the first day of it.", "2. No pets."]
    _word(tmp_path / "a.docx", lines, headings=False)
    from reportlab.pdfgen import canvas

    sheet = canvas.Canvas(str(tmp_path / "b.pdf"))
    printed = [
        "1. The rent is 950 euros a month",
        "and is due on the first day of it.",
        "2. No pets.",
    ]
    for number, line in enumerate(printed):
        sheet.drawString(72, 700 - 14 * number, line)
    sheet.showPage()
    sheet.rect(50, 50, 400, 600, fill=1)  # a page that is only a picture
    sheet.showPage()
    sheet.save()
    result = _run(tmp_path, "a.docx", "b.pdf")
    assert result["differences"] == 1 and "[-850-] {+950+}" in result["text"]
    assert result["look_at"] == {"b.pdf": [2]} and "not compared" in result["note"]


def test_many_changes_come_in_parts_that_add_up(tmp_path, monkeypatch):
    monkeypatch.setattr(comparing, "READ_CHARACTERS", 2000)
    _word(tmp_path / "v1.docx", CLAUSES)
    _word(tmp_path / "v2.docx", [line.replace("Πελάτης", "Αγοραστής") for line in CLAUSES])
    numbers, offset = [], 0
    while offset is not None:
        result = _run(tmp_path, "v1.docx", "v2.docx", offset=offset)
        numbers += [int(n) for n in re.findall(r"^(\d+)\. \(in the line", result["text"], re.M)]
        offset = result.get("next_offset")
        assert ("still to be read" in result.get("not_the_end", "")) == (offset is not None)
    assert numbers == list(range(1, 121))


def test_the_document_that_cannot_be_read_is_named(tmp_path):
    _word(tmp_path / "v1.docx", CLAUSES[:3])
    (tmp_path / "v2.docx").write_bytes(b"")
    with pytest.raises(ValueError, match="v2.docx: This file is empty"):
        _run(tmp_path, "v1.docx", "v2.docx")
    with pytest.raises(ValueError, match="takes only source and offset"):
        _run(tmp_path, "v1.docx", "v2.docx", find="x")


def test_a_change_of_many_pages_says_how_much_of_it_is_not_shown(tmp_path):
    (tmp_path / "a.txt").write_text("start\nend", encoding="utf-8")
    added = " ".join(f"word{number}" for number in range(5000))
    (tmp_path / "b.txt").write_text(f"start\n{added}\nend", encoding="utf-8")
    result = _run(tmp_path, "a.txt", "b.txt")
    assert result["differences"] == 1 and "4600 more words" in result["text"]
    assert "word0 " in result["text"] and "word4999" in result["text"]


@pytest.fixture
def repeating(tmp_path):
    lines = [f"Τιμή {number % 9}" for number in range(30_000)]
    (tmp_path / "a.txt").write_text("\n".join(lines), encoding="utf-8")
    lines[7::5_000] = ["changed"] * len(lines[7::5_000])
    (tmp_path / "b.txt").write_text("\n".join(lines), encoding="utf-8")
    return tmp_path


def test_long_texts_that_repeat_themselves_are_compared_at_once(repeating):
    start = time.monotonic()
    result = _run(repeating, "a.txt", "b.txt")
    assert time.monotonic() - start < 10
    assert result["differences"] == result["text"].count("{+changed+}") == 6


def test_stop_ends_the_comparing_in_the_middle(repeating, monkeypatch):
    """Matching such texts one by one takes long, and Stop has to work in the middle of it."""
    monkeypatch.setattr(comparing, "_MOST_PAIRS", 10**10)
    tmp_path = repeating
    asked = [time.monotonic()]

    def check() -> None:
        asked.append(time.monotonic())
        if asked[-1] - asked[0] > 0.5:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        compare_documents(tmp_path, "a.txt", "b.txt", check=check)
    assert asked[-1] - asked[0] < 5
