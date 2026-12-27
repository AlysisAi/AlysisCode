from __future__ import annotations

import json
import os
import shutil
import sys
import time
import unicodedata

import pytest

import alysis_code.tools.search as search_mod


@pytest.fixture(params=["rg", "python"])
def backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "rg" and shutil.which("rg") is None:
        pytest.skip("ripgrep is not installed")
    if request.param == "python":
        monkeypatch.setattr(search_mod, "_rg_available", lambda: False)
    return request.param


@pytest.mark.parametrize(
    ("encoding", "line"), [("cp1253", "σύνολο: Total 42"), ("cp932", "合計,Total 42")]
)
def test_a_match_in_an_older_encoding_shows_the_line(tmp_path, backend, encoding, line) -> None:
    (tmp_path / "report.csv").write_bytes(f"first\n{line}\n".encode(encoding))
    (match,) = search_mod.search_rg(root=tmp_path, pattern="Total")["matches"]
    assert (match["path"], match["line"]) == ("report.csv", 2)
    assert match["text"].endswith("Total 42") and "\ufffd" in match["text"]


@pytest.mark.skipif(sys.platform != "linux", reason="other systems only hold Unicode names")
def test_a_file_name_in_an_older_encoding_is_found_and_can_be_sent(tmp_path, backend) -> None:
    name = os.path.join(os.fsencode(tmp_path), "τιμές.txt".encode("cp1253"))
    with open(name, "w", encoding="utf-8") as handle:
        handle.write("Total 42\n")
    out = search_mod.search_rg(root=tmp_path, pattern="Total")
    assert len(out["matches"]) == 1
    json.dumps(out, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("filler", ["x", "λ", "語"])
def test_a_match_far_along_a_long_line_is_in_the_text_shown(tmp_path, backend, filler) -> None:
    (tmp_path / "data.json").write_text(f"{filler * 5000}NEEDLE: 42{filler * 5000}\n", "utf-8")
    out = search_mod.search_rg(root=tmp_path, pattern="needle", case_sensitive=False)
    (match,) = out["matches"]
    assert "NEEDLE: 42" in match["text"]
    assert match["text"].startswith("...") and match["text"].endswith("...(truncated)")
    assert match["text_truncated"] and len(match["text"]) < 300


def test_a_file_full_of_matches_leaves_room_and_time_for_the_others(
    tmp_path, backend, monkeypatch
) -> None:
    read: list[str] = []
    decode = json.loads
    monkeypatch.setattr(search_mod.json, "loads", lambda line: read.append(line) or decode(line))
    (tmp_path / "a.log").write_text("αίτημα INFO ok\n" * 200_000, encoding="utf-8")
    (tmp_path / "z.txt").write_text("INFO here\n", encoding="utf-8")
    (tmp_path / "eight.txt").write_text("INFO\n" * 8, encoding="utf-8")
    out = search_mod.search_rg(root=tmp_path, pattern="INFO")
    paths = [match["path"] for match in out["matches"]]
    assert {name: paths.count(name) for name in paths} == {"a.log": 8, "z.txt": 1, "eight.txt": 8}
    assert out["truncated"] and out["per_file_truncated"]
    assert len(read) < 100
    (tmp_path / "a.log").unlink()
    out = search_mod.search_rg(root=tmp_path, pattern="INFO")
    assert not out["truncated"] and not out["per_file_truncated"]


def test_a_search_that_runs_out_of_time_keeps_what_it_found(tmp_path, backend, monkeypatch) -> None:
    for index in range(50):
        (tmp_path / f"{index:02d}.txt").write_text("βρέθηκε\n", encoding="utf-8")
    clock = iter(range(10_000))
    monkeypatch.setattr(search_mod.time, "monotonic", lambda: next(clock) / 4)
    out = search_mod.search_rg(root=tmp_path, pattern="βρέθηκε")
    assert 0 < len(out["matches"]) < 50
    assert out["timed_out"] and out["truncated"]


def test_a_very_long_line_does_not_keep_a_search_past_its_time(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(search_mod, "_rg_available", lambda: False)
    monkeypatch.setattr(search_mod, "_SEARCH_RG_TIMEOUT_S", 0.5)
    (tmp_path / "data.json").write_text('{"name":"abc def","id":1},' * 40_000, encoding="utf-8")
    started = time.monotonic()
    with pytest.raises(search_mod.SearchError, match="timed out"):
        search_mod.search_rg(root=tmp_path, pattern='"name".*"version"')
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    ("pattern", "found"),
    [
        (r"Needle \w{2,3}$", True),
        (r"needle", False),
        (r"\$\{i\} Needle", True),
        (r"\${i} Needle", True),
        (r"\${e} Needle", False),
        (r"[{}] Needle", True),
    ],
)
def test_a_pattern_means_the_same_on_a_very_long_line(
    tmp_path, monkeypatch, pattern, found
) -> None:
    monkeypatch.setattr(search_mod, "_rg_available", lambda: False)
    for name, before in (("short.txt", ""), ("long.txt", "αβ " * 10_000)):
        (tmp_path / name).write_text(f"{before}${{i}} Needle end", encoding="utf-8")
    out = search_mod.search_rg(root=tmp_path, pattern=pattern, case_sensitive=True)
    assert len(out["matches"]) == (2 if found else 0)


def test_a_match_near_the_end_of_a_big_file_is_found_with_its_context(tmp_path, backend) -> None:
    lines = [f"γραμμή {number}" for number in range(1, 80_001)]
    lines[70_000] = "τιμή NEEDLE"
    (tmp_path / "big.txt").write_text("\n".join(lines), encoding="utf-8")
    out = search_mod.search_rg(root=tmp_path, pattern="NEEDLE", before_context=1, after_context=1)
    assert out["matches"] == [
        {
            "path": "big.txt",
            "line": 70_001,
            "text": "τιμή NEEDLE",
            "before_context": [{"line": 70_000, "text": "γραμμή 70000"}],
            "after_context": [{"line": 70_002, "text": "γραμμή 70002"}],
        }
    ]


def test_text_files_are_searched_and_binary_ones_are_not(tmp_path, backend) -> None:
    (tmp_path / "notes.txt").write_text("Ποσό 42\n", encoding="utf-16")
    (tmp_path / "separators.txt").write_text("one\x0b\u2028two\nΠοσό 42\n", encoding="utf-8")
    (tmp_path / "program.bin").write_bytes(b"\0\1" + "Ποσό 42\n".encode())
    out = search_mod.search_rg(root=tmp_path, pattern="Ποσό 42")
    # A line is what the file tools number: only a line feed ends one.
    assert sorted((match["path"], match["line"]) for match in out["matches"]) == [
        ("notes.txt", 1),
        ("separators.txt", 2),
    ]


@pytest.mark.parametrize("literal", [True, False])
@pytest.mark.parametrize("word", ["Μάρτιος", "café", "がぎぐ", "한국어"])
@pytest.mark.parametrize(("written", "asked"), [("NFD", "NFC"), ("NFC", "NFD"), ("NFC", "NFC")])
def test_a_word_is_found_however_its_accents_are_stored(
    tmp_path, backend, literal, word, written, asked
) -> None:
    (tmp_path / "a.txt").write_text(unicodedata.normalize(written, f"x {word} y\n"), "utf-8")
    pattern = unicodedata.normalize(asked, word)
    out = search_mod.search_rg(root=tmp_path, pattern=pattern, literal=literal)
    assert len(out["matches"]) == 1 and out["pattern"] == pattern


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_the_end_of_a_line_is_found_whatever_ends_it(tmp_path, backend, ending) -> None:
    (tmp_path / "a.txt").write_bytes(ending.join(["Σύνολο;", "Σύνολο; 3", "", ""]).encode())
    out = search_mod.search_rg(root=tmp_path, pattern="λο;$|^$")
    assert [(match["line"], match["text"]) for match in out["matches"]] == [(1, "Σύνολο;"), (3, "")]


@pytest.mark.skipif(shutil.which("rg") is None, reason="needs ripgrep")
@pytest.mark.parametrize(
    "pattern",
    [r"Σύν[^\r\n]*$", r"C:\\reports|λο;$", r"\xDf|λο;$", r"[^\]\r]λο;$", r"[^[:space:]\r]$"],
)
def test_a_pattern_that_only_looks_like_a_line_ending_finds_the_end_of_a_line(
    tmp_path, monkeypatch, pattern
) -> None:
    monkeypatch.setattr(search_mod, "_rg_available", lambda: True)
    (tmp_path / "windows.txt").write_bytes("Σύνολο;\r\n".encode())
    (tmp_path / "unix.txt").write_bytes("Σύνολο;\n".encode())
    out = search_mod.search_rg(root=tmp_path, pattern=pattern)
    assert sorted(match["path"] for match in out["matches"]) == ["unix.txt", "windows.txt"]


@pytest.mark.skipif(shutil.which("rg") is None, reason="needs ripgrep")
@pytest.mark.parametrize(
    "pattern", [r"\r$", "\r", r"\x0D$", r"λο;\r", r"\x{D}", r"\u000d", r"[;\r]\r"]
)
def test_ripgrep_still_finds_the_windows_line_endings_themselves(
    tmp_path, monkeypatch, pattern
) -> None:
    monkeypatch.setattr(search_mod, "_rg_available", lambda: True)
    (tmp_path / "windows.txt").write_bytes("Σύνολο;\r\n".encode())
    (tmp_path / "unix.txt").write_bytes("Σύνολο;\n".encode())
    out = search_mod.search_rg(root=tmp_path, pattern=pattern)
    assert [match["path"] for match in out["matches"]] == ["windows.txt"]
