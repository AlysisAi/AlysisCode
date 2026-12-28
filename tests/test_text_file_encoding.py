from __future__ import annotations

import time

import pytest

from alysis_code.text_file_encoding import other_encoding_hint


@pytest.mark.parametrize(
    ("encoding", "name", "words"),
    [
        ("cp1252", "windows-1252", ["Getränke", "Büro"]),
        ("cp1250", "windows-1250", ["Zákazník", "Příbram"]),
        ("cp1251", "windows-1251", ["Город", "Имя"]),
        ("cp1253", "windows-1253", ["Δημήτρης", "Ποσό"]),
        ("shift_jis", "shift_jis", ["名前", "東京都"]),
        ("gb18030", "gb18030", ["姓名", "北京市"]),
    ],
)
def test_the_words_of_a_file_tell_its_encoding(encoding, name, words):
    data = f"Id;{';'.join(words)}\r\n1;{words[0]};x\r\n".encode(encoding)
    # Also when the reading ended inside a character.
    for read in (data, data + words[0][-1].encode(encoding)[:1]):
        reading = next(
            part for part in other_encoding_hint(read).split("; ") if f"{name} (" in part
        )
        assert all(repr(word) in reading for word in words)


def test_words_that_show_nothing_new_are_left_out():
    hint = other_encoding_hint("für über müde Käse".encode("cp1252"))
    assert "'für', 'Käse'" in hint and "müde" not in hint


def test_bytes_that_no_usual_encoding_reads_still_get_an_answer():
    assert other_encoding_hint(b"\xff\xff\x81\x98\x00\xff").startswith("encoding set to")


def test_a_long_run_without_spaces_is_looked_through_quickly():
    """A page from an older program with a picture written into it as one long word."""
    page = b"<img src=data:image/png;base64," + b"iVBORw0KGgo" * 90_000 + b">Gr\xfc\xdfe"
    started = time.process_time()
    assert "Grüße" in other_encoding_hint(page)
    assert time.process_time() - started < 5
