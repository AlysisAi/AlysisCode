from __future__ import annotations

import shutil
from pathlib import Path

import pytest

import alysis_code.tools.search as search_mod
from alysis_code.tools.symbols import symbol_search

_FILES = (
    "app.py",
    "src/app.py",
    "src/lib/util.py",
    "src/lib/util.min.js",
    "web/a.ts",
    "web/b.tsx",
    "έγγραφα/σημειώσεις 1.md",
    "έγγραφα/αρχείο/παλιό.md",
    "build[1]/x.py",
    ".github/ci.yml",
    ".gitlab-ci.yml",
    ".git/config",
)


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    for name in _FILES:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def needle():\n    pass\n", encoding="utf-8")
    # The engine serves several folders, so its own working folder is not the searched one.
    monkeypatch.chdir(tmp_path)
    return root


@pytest.mark.parametrize("backend", ["rg", "python"])
@pytest.mark.parametrize(
    ("globs", "root_path", "expected"),
    [
        (["*.py"], ".", {"app.py", "src/app.py", "src/lib/util.py", "build[1]/x.py"}),
        (["src/*.py"], ".", {"src/app.py"}),
        (["src/**/*.py"], ".", {"src/app.py", "src/lib/util.py"}),
        (["**/util.*"], ".", {"src/lib/util.py", "src/lib/util.min.js"}),
        (["./src/**"], ".", {"src/app.py", "src/lib/util.py", "src/lib/util.min.js"}),
        (["*.{ts,tsx}"], ".", {"web/a.ts", "web/b.tsx"}),
        (["έγγραφα/*.md"], ".", {"έγγραφα/σημειώσεις 1.md"}),
        (["σημειώσεις [0-9].md"], ".", {"έγγραφα/σημειώσεις 1.md"}),
        (["*.py", "!src/**"], ".", {"app.py", "build[1]/x.py"}),
        (["*.py", "!lib"], ".", {"app.py", "src/app.py", "build[1]/x.py"}),
        (["!*.md", "!*.ts*", "!*.js", "!build*"], ".", {"app.py", "src/app.py", "src/lib/util.py"}),
        # From the searched folder, and from the workspace.
        (["lib/*.py"], "src", {"src/lib/util.py"}),
        (["src/lib/*.py"], "src", {"src/lib/util.py"}),
        # A hidden folder or file that the search names is no longer one to leave out.
        (None, ".github", {".github/ci.yml"}),
        (["*.yml"], ".github", {".github/ci.yml"}),
        (["**/*"], ".github", {".github/ci.yml"}),
        ([".gitlab*"], ".", {".gitlab-ci.yml"}),
        # A pattern that says something about the name asks for hidden files too.
        (["*.yml"], ".", {".gitlab-ci.yml"}),
        (["**/*ci.yml"], ".", {".gitlab-ci.yml"}),
        (["σημ*", "*-ci.*"], ".", {"έγγραφα/σημειώσεις 1.md", ".gitlab-ci.yml"}),
        (["?*", "!*.*s*", "!*.md", "!*.py"], ".", set()),
    ],
)
def test_file_patterns_choose_the_same_files_with_and_without_ripgrep(
    tree: Path, monkeypatch: pytest.MonkeyPatch, backend, globs, root_path, expected
) -> None:
    if backend == "rg" and shutil.which("rg") is None:
        pytest.skip("ripgrep is not installed")
    if backend == "python":
        monkeypatch.setattr(search_mod, "_rg_available", lambda: False)
    out = search_mod.search_rg(root=tree, pattern="needle", root_path=root_path, globs=globs)
    assert out["backend"] == backend
    assert {match["path"] for match in out["matches"]} == expected


@pytest.mark.parametrize("backend", ["rg", "python"])
@pytest.mark.parametrize("globs", [None, ["*"], ["**/config", "*.yml"]])
def test_searching_hidden_files_never_shows_gits_own(
    tree: Path, monkeypatch: pytest.MonkeyPatch, backend, globs
) -> None:
    if backend == "rg" and shutil.which("rg") is None:
        pytest.skip("ripgrep is not installed")
    if backend == "python":
        monkeypatch.setattr(search_mod, "_rg_available", lambda: False)
    out = search_mod.search_rg(root=tree, pattern="needle", globs=globs, include_hidden=True)
    paths = {match["path"] for match in out["matches"]}
    assert ".github/ci.yml" in paths and ".git/config" not in paths


@pytest.mark.parametrize("backend", ["rg", "python"])
def test_searching_a_folder_that_is_not_there_says_so(tree: Path, monkeypatch, backend) -> None:
    monkeypatch.setattr(search_mod, "_rg_available", lambda: backend == "rg")
    with pytest.raises(search_mod.SearchError, match="Not found: φάκελος"):
        search_mod.search_rg(root=tree, pattern="needle", root_path="φάκελος")


@pytest.mark.parametrize(
    ("globs", "root_path", "expected"),
    [
        (["src/**/*.py"], ".", {"src/app.py", "src/lib/util.py"}),
        (["*.py", "!lib"], ".", {"app.py", "src/app.py", "build[1]/x.py"}),
        (["lib/*.py"], "src", {"src/lib/util.py"}),
        (["src/lib/*.py"], "src", {"src/lib/util.py"}),
    ],
)
def test_symbol_search_reads_file_patterns_the_same_way(tree, globs, root_path, expected) -> None:
    out = symbol_search(root=tree, query="needle", root_path=root_path, globs=globs)
    assert {match["path"] for match in out["matches"]} == expected


@pytest.mark.parametrize("backend", ["rg", "python"])
@pytest.mark.parametrize(
    ("globs", "expected"),
    [
        (None, {"app.py", "έργο/κρατώ.log", "έργο/build/x.py", "src/deep/keep.py"}),
        (["*.log"], {"a.log", "έργο/κρατώ.log", "έργο/β.log"}),
        (["!*.log"], {"app.py", "έργο/build/x.py", "src/deep/keep.py"}),
        # These match folders too. An ignored or hidden one stays out all the same.
        (["έργο/**"], {"έργο/κρατώ.log", "έργο/β.log", "έργο/build/x.py"}),
        (["src/**", "!*.log"], {"src/deep/keep.py"}),
        (
            ["**/*"],
            {
                "app.py",
                "a.log",
                "έργο/κρατώ.log",
                "έργο/β.log",
                "έργο/build/x.py",
                "src/deep/keep.py",
            },
        ),
    ],
)
def test_ignored_files_stay_out_with_and_without_ripgrep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend, globs, expected
) -> None:
    if backend == "rg" and shutil.which("rg") is None:
        pytest.skip("ripgrep is not installed")
    if backend == "python":
        monkeypatch.setattr(search_mod, "_rg_available", lambda: False)
    files = {
        ".gitignore": "# τοπικά\nnode_modules/\n*.log\n/build\nsrc/**/tmp\n",
        "έργο/.gitignore": "!κρατώ.log\n",
        "node_modules/lib/index.js": "needle",
        "έργο/node_modules/lib/index.js": "needle",
        "a.log": "needle",
        "έργο/κρατώ.log": "needle",
        "έργο/β.log": "needle",
        "build/x.py": "needle",
        "έργο/build/x.py": "needle",
        "src/deep/tmp/x.py": "needle",
        "src/deep/keep.py": "needle",
        "app.py": "needle",
        "έργο/.κρυφό/x.py": "needle",
        ".git/config": "needle",
        ".env": "needle",
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    try:
        (tmp_path / "link.py").symlink_to(tmp_path / "app.py")
    except OSError:
        pass  # Windows without the right to make links
    out = search_mod.search_rg(root=tmp_path, pattern="needle", globs=globs)
    assert {match["path"] for match in out["matches"]} == expected


@pytest.mark.parametrize("include_hidden", [False, True])
@pytest.mark.parametrize("glob", ["**/*", "**", "*", "?*", "src/**", "src/**/*"])
def test_ripgrep_does_not_read_ignored_folders_for_a_pattern_that_takes_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, glob: str, include_hidden: bool
) -> None:
    if shutil.which("rg") is None:
        pytest.skip("ripgrep is not installed")
    files = {
        ".gitignore": "node_modules/\n*.log\naus[[]a]\nbuild\n",
        "src/πακέτο/.gitignore": "!build\n/{x}\n/y\n",
        # What was installed can be tens of thousands of files, each with many matches.
        "node_modules/a/index.js": "needle",
        "src/πακέτο/node_modules/a/index.js": "needle",
        "src/aus[a]/b.js": "needle",
        "src/build/b.js": "needle",
        "src/πακέτο/y/{z}/b.js": "needle",
    }
    hidden = {"src/.cache/b.js", ".cache/src/b.js", "src/πακέτο/.eslintrc"}
    shown = {
        "a.js",
        "src/a.js",
        "src/ausa/b.js",
        # The pattern asks for files, also for those that are ignored by their own name.
        "a.log",
        "src/πακέτο/β.log",
        # Taken back by the ignore file next to it.
        "src/πακέτο/build/b.js",
    }
    for name in [*files, *hidden, *shown]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(files.get(name, "needle"), encoding="utf-8")
    read: set[str] = set()
    loads = search_mod.json.loads

    def _loads(line, *args, **kwargs):
        found = loads(line, *args, **kwargs)
        if found["type"] == "match":
            read.add(Path(found["data"]["path"]["text"]).relative_to(tmp_path).as_posix())
        return found

    monkeypatch.setattr(search_mod.json, "loads", _loads)
    out = search_mod.search_rg(
        root=tmp_path, pattern="needle", globs=[glob], include_hidden=include_hidden
    )
    if include_hidden:
        shown |= hidden
    if glob.startswith("src/"):
        shown = {name for name in shown if name.startswith("src/")}
    assert {match["path"] for match in out["matches"]} == shown
    assert read - {"src/πακέτο/.eslintrc"} == shown - {"src/πακέτο/.eslintrc"}
