"""File patterns and line ends in searches and listings mean what the person who wrote them meant."""

from __future__ import annotations

import unicodedata
from pathlib import Path

import pytest

from alysis_code.tools import search
from alysis_code.tools.fs import fs_list
from alysis_code.tools.path_globs import without_alternatives
from alysis_code.tools.search import search_rg
from alysis_code.tools.symbols import symbol_search


def _nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    for name in (
        "app/[id]/page.tsx",
        "app/i/page.tsx",
        "app/list.ts",
        "docs/σημειώσεις.md",
        f"docs/{_nfd('Café crème')}.txt",
        "{{name}}/setup.py",
        "test_1.py",
        "test_a.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def needle():\n    pass\n", encoding="utf-8")
    return tmp_path


@pytest.fixture(params=["rg", "python"])
def backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "python":
        monkeypatch.setattr(search, "_rg_available", lambda: False)
    elif not search._rg_available():
        pytest.skip("ripgrep is not installed")
    return request.param


CASES = [
    ("app/[id]/page.tsx", {"app/[id]/page.tsx", "app/i/page.tsx"}),
    ("app/[id]/*", {"app/[id]/page.tsx", "app/i/page.tsx"}),
    ("**/*.{ts,tsx}", {"app/list.ts", "app/[id]/page.tsx", "app/i/page.tsx"}),
    ("docs/{σημειώσεις,άλλο}.md", {"docs/σημειώσεις.md"}),
    ("docs/Café crème.txt", {f"docs/{_nfd('Café crème')}.txt"}),
    ("docs/*crème.txt", {f"docs/{_nfd('Café crème')}.txt"}),
    (f"docs/{_nfd('σημειώσεις')}.md", {"docs/σημειώσεις.md"}),
    ("{{name}}/*.py", {"{{name}}/setup.py"}),
    ("test_[0-9].py", {"test_1.py"}),
]


@pytest.mark.parametrize(("pattern", "expected"), CASES)
def test_a_search_finds_the_files_a_pattern_names(
    project: Path, backend: str, pattern: str, expected: set[str]
) -> None:
    found = search_rg(root=project, pattern="needle", globs=[pattern])
    assert found["backend"] == backend
    names = {unicodedata.normalize("NFC", match["path"]) for match in found["matches"]}
    assert names == {unicodedata.normalize("NFC", name) for name in expected}


@pytest.mark.parametrize("without_links", [False, True])
@pytest.mark.parametrize(("pattern", "expected"), CASES)
def test_a_listing_finds_the_files_a_pattern_names(
    project: Path, without_links: bool, pattern: str, expected: set[str]
) -> None:
    listed = fs_list(root=project, globs=[pattern], without_links=without_links)
    names = [unicodedata.normalize("NFC", entry["path"]) for entry in listed["entries"]]
    assert sorted(names) == sorted(unicodedata.normalize("NFC", name) for name in expected)
    assert listed["scope"]["globs"] == [pattern]


def test_symbols_are_found_in_a_folder_with_brackets(project: Path) -> None:
    (project / "app/[id]/δράση.py").write_text("def needle():\n    pass\n", encoding="utf-8")
    found = symbol_search(root=project, query="needle", globs=["app/[id]/*.py"])
    assert [match["path"] for match in found["matches"]] == ["app/[id]/δράση.py"]


def test_a_file_named_with_brackets_can_be_left_out(project: Path, backend: str) -> None:
    found = search_rg(root=project, pattern="needle", globs=["app/**", "!app/[id]/page.tsx"])
    assert [match["path"] for match in found["matches"]] == ["app/list.ts"]


@pytest.mark.parametrize(
    ("pattern", "lines"),
    [
        ("τέλος$", [1, 3]),
        (r"[^;]$", [1, 3]),
        (r"τέλος\s*$", [1, 3]),
        (r"τέλος\r", [1]),
    ],
)
def test_the_end_of_a_line_is_one_in_windows_files_too(
    tmp_path: Path, backend: str, pattern: str, lines: list[int]
) -> None:
    (tmp_path / "κώδικας.js").write_bytes("τέλος\r\nτέλος;\r\nτέλος\n".encode())
    found = search_rg(root=tmp_path, pattern=pattern)
    assert [match["line"] for match in found["matches"]] == lines


def test_alternatives() -> None:
    assert without_alternatives("a.{b,c}") == ["a.b", "a.c"]
    assert without_alternatives("{a,b{1,2}}/x") == ["a/x", "b1/x", "b2/x"]
    assert without_alternatives("{slug}.py") == ["{slug}.py"]
    assert without_alternatives("{,test_}a.py") == ["a.py", "test_a.py"]
    assert without_alternatives("{,}") == ["{,}"]
    many = "{a,b}" * 12
    assert without_alternatives(many) == [many]
