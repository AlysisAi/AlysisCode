"""One part of a document is as long as the model's window has room for, and arrives whole."""

import json

import pytest
from reportlab.pdfgen.canvas import Canvas

from alysis_code.documents.reading import READ_CHARACTERS
from alysis_code.office.operations import run_operation
from alysis_code.tools.artifacts import (
    document_part_bytes,
    document_part_characters,
    document_room_bytes,
)

LINES = {
    "de": "§ 52 Bei einer Kündigung fällt eine Gebühr von 80 % der Miete an.",
    "el": "Άρθρο 52 Σε περίπτωση ακύρωσης οφείλεται το 80 % του μισθώματος.",
    "zh": "第五十二条 取消预订须支付租金的百分之八十，押金在离店后十四天内退还。",
}


def _read(root, window: int, **arguments) -> dict:
    return run_operation(
        root,
        {"action": "read", **arguments},
        read_guard=lambda _path: None,
        write_guard=lambda _path: None,
        characters=document_part_characters(window),
        room=document_part_bytes(window),
    )


def _size(result: dict) -> int:
    return len(json.dumps(result, ensure_ascii=False).encode("utf-8"))


@pytest.mark.parametrize("window", [32_000, 128_000, 200_000, 1_000_000])
@pytest.mark.parametrize("script", LINES)
def test_every_part_of_a_long_text_fits_and_nothing_is_left_out(tmp_path, window, script):
    line = LINES[script] + "\n"
    text = "".join(f"{number} {line}" for number in range(100_000 // len(line)))
    (tmp_path / "contract.txt").write_text(text, encoding="utf-8")
    parts, offset = 0, 0
    while offset is not None:
        part = _read(tmp_path, window, source="contract.txt", offset=offset)
        assert _size(part) <= document_room_bytes(window)
        first = text[offset:].split("\n", 1)[0]
        assert first in part["text"]
        following = part.get("next_offset")
        assert text[: following or len(text)].rstrip().rsplit("\n", 1)[-1] in part["text"]
        parts, offset = parts + 1, following
    assert parts >= -(-len(text) // READ_CHARACTERS)
    if window == 1_000_000:
        assert parts == 3


def test_a_folder_and_a_pdf_keep_to_the_room_and_a_roomy_model_reads_a_pdf_in_fewer_parts(tmp_path):
    folder = tmp_path / "Συμβόλαια"
    folder.mkdir()
    for number in range(8):
        (folder / f"{number}.txt").write_text((LINES["el"] + "\n") * 150, encoding="utf-8")
    canvas = Canvas(str(tmp_path / "report.pdf"))
    for page in range(60):
        for line in range(40):
            canvas.drawString(40, 780 - 18 * line, f"Page {page + 1}, line {line}: " + "cost " * 8)
        canvas.showPage()
    canvas.save()

    def parts(window: int) -> int:
        count, pages = 0, None
        while True:
            chosen = {"pages": pages} if pages else {}
            part = _read(tmp_path, window, source="report.pdf", **chosen)
            assert _size(part) <= document_room_bytes(window)
            count, pages = count + 1, part.get("next_pages")
            if not pages:
                assert part["last_page"] == 60
                return count

    for window in (32_000, 200_000):
        assert _size(_read(tmp_path, window, source="Συμβόλαια")) <= document_room_bytes(window)
    assert parts(1_000_000) < parts(32_000) / 4


def test_an_ordinary_contract_is_one_part_for_a_small_model(tmp_path):
    """A 60-clause contract of 20,000 letters came in two parts to a model with room for four. It
    translated the first and handed that over as the whole contract."""
    text = "\n".join(f"§ {number} {LINES['de'] * 5}" for number in range(1, 61))
    (tmp_path / "Mietvertrag.txt").write_text(text, encoding="utf-8")
    assert len(text) > 19_000
    whole = _read(tmp_path, 100_000, source="Mietvertrag.txt")
    assert "§ 60 " in whole["text"] and "next_offset" not in whole and "not_the_end" not in whole


def test_control_characters_and_long_lines_keep_to_the_room(tmp_path):
    (tmp_path / "a.txt").write_text('"\\\t😀' * 40_000, encoding="utf-8")
    offset = 0
    for _ in range(3):
        part = _read(tmp_path, 32_000, source="a.txt", offset=offset)
        assert _size(part) <= document_part_bytes(32_000) and part["next_offset"] > offset
        offset = part["next_offset"]
