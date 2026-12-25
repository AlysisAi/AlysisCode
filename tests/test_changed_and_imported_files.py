"""Which files repo_map and test_discover connect to a change or an import."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from alysis_code.tools.repo_map import repo_map
from alysis_code.tools.test_discovery import test_discover as discover


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _changed_repo(root: Path, names: list[str]) -> None:
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x = 1\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "first")
    for name in names:
        (root / name).write_text("x = 2\n", encoding="utf-8")


@pytest.mark.parametrize("name", ["υπολογισμός.py", "計算.py", "Größe.py", "a b.py"])
def test_a_changed_file_is_named_as_it_is_on_disk(tmp_path: Path, name: str) -> None:
    _changed_repo(tmp_path, [name])
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / f"test_{name}").write_text("def test_it(): pass\n", encoding="utf-8")

    assert repo_map(root=tmp_path)["paths"] == [name]
    found = discover(root=tmp_path, changed_only=True)
    assert found["paths"] == [name]
    assert [test["path"] for test in found["candidate_tests"]] == [f"tests/test_{name}"]


def test_changed_files_are_named_from_the_folder_that_is_open(tmp_path: Path) -> None:
    _changed_repo(tmp_path, ["app/main.py", "other/main.py"])

    assert repo_map(root=tmp_path / "app")["paths"] == ["main.py"]
    assert discover(root=tmp_path / "app", changed_only=True)["paths"] == ["main.py"]


@pytest.mark.parametrize(
    ("spec", "file"),
    [
        ("../lib", "lib.ts"),
        ("./b.js", "src/b.ts"),
        ("./View.jsx", "src/View.tsx"),
        ("./user.service", "src/user.service.ts"),
        ("./χρήστης.model", "src/χρήστης.model.ts"),
        ("./parts", "src/parts/index.ts"),
        ("..", "index.ts"),
        ("./data.json", "src/data.json"),
        ("../../outside", None),
    ],
)
def test_an_import_leads_to_the_file_it_names(tmp_path: Path, spec: str, file: str | None) -> None:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.ts").write_text(f'import x from "{spec}"\n', encoding="utf-8")
    (tmp_path / "outside.ts").write_text("", encoding="utf-8")
    if file is not None:
        (root / file).parent.mkdir(parents=True, exist_ok=True)
        (root / file).write_text("", encoding="utf-8")

    edges = repo_map(root=root, paths=["src/main.ts"])["import_edges"]
    assert [edge["to"] for edge in edges] == ([file] if file else [])
