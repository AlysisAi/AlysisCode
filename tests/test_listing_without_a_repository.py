"""A folder without Git, such as a project unpacked from an archive, is listed by its .gitignore."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from alysis_code.git_safe import check_ignore_input, check_ignore_output
from alysis_code.tools import fs as fs_mod
from alysis_code.tools import path_globs, search
from alysis_code.tools.fs import fs_list
from alysis_code.tools.ignore_rules import IgnoreRules, as_git_reads


def _project(root: Path, rules: dict[str, str], files: list[str]) -> None:
    for name in files:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x", encoding="utf-8")
    for folder, text in rules.items():
        (root / folder).mkdir(parents=True, exist_ok=True)
        (root / folder / ".gitignore").write_text(text, encoding="utf-8")


def _paths(result: dict) -> set[str]:
    return {entry["path"] for entry in result["entries"]}


_RULES = {
    "": "*.log\nausgabe/\n/docs/*\n!docs/σχέδιο.md\n# *.md\n\n*.{py,js}\n",
    "データ": "*\n!*.csv\n!.gitignore\n",
}
_FILES = [
    "main.py",
    "x.log",
    "ausgabe/a/b.txt",
    "tools/ausgabe",
    "tools/ausgabe2/x.py",
    "docs/rest.md",
    "docs/σχέδιο.md",
    "データ/表.csv",
    "データ/大.bin",
]
_SHOWN = {
    ".gitignore",
    "main.py",
    "tools/ausgabe",
    "tools/ausgabe2/x.py",
    "docs/σχέδιο.md",
    "データ/.gitignore",
    "データ/表.csv",
}


@pytest.mark.parametrize("repository", [False, True])
@pytest.mark.parametrize("without_links", [False, True])
def test_a_listing_is_the_same_with_and_without_a_repository(
    tmp_path: Path, repository: bool, without_links: bool
) -> None:
    if repository:
        if shutil.which("git") is None:
            pytest.skip("needs Git")
        subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    _project(tmp_path, _RULES, _FILES)
    result = fs_list(root=tmp_path, without_links=without_links)
    assert _paths(result) == _SHOWN
    # How many were left out is said, so that nobody takes them for missing.
    assert result["scope"]["gitignore"]["ignored_files"] == 4
    assert result["scope"]["gitignore"]["git_repository_resolved"] is repository


def test_an_ignored_folder_can_be_listed_by_its_name(tmp_path: Path) -> None:
    _project(tmp_path, _RULES, _FILES)
    assert _paths(fs_list(root=tmp_path, root_path="ausgabe")) == {"a/b.txt"}
    top = fs_list(root=tmp_path, globs=["*"])
    assert _paths(top) == {".gitignore", "main.py"}
    assert top["folders_here"] == ["docs", "tools", "データ"]


def test_ignored_files_take_no_place_in_a_short_list(tmp_path: Path) -> None:
    _project(tmp_path, {"": "erzeugt/\n"}, [f"erzeugt/{n}.js" for n in range(30)] + ["ώρα.py"])
    result = fs_list(root=tmp_path, max_results=2)
    assert _paths(result) == {".gitignore", "ώρα.py"}
    assert result["truncated"] is False


_TOP = {
    "": "Geheim-é/\n*-ö.log\nsub/**/er/\nwerk/*\n",
    "sub": "!wichtig-ö.log\n",
}
_BELOW = {
    "sub/Geheim-é/hidden2.txt": False,
    "sub/tief-ö.log": False,
    "sub/deep/er/z.txt": False,
    "sub/wichtig-ö.log": True,
    "sub/.cfg/inner2.txt": True,
    "sub/aus/b.txt": True,
    "sub/αρχείο.txt": True,
}


@pytest.mark.parametrize("way", ["list", "list in Git", "ripgrep", "python"])
def test_a_folder_below_the_top_follows_the_rules_of_the_top(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    root = tmp_path / "project"
    # What lies above the project is not opened.
    _project(tmp_path, {"": "*.txt\n"}, [])
    _project(root, _TOP, [*_BELOW, "werk/a.txt", "Geheim-é/c.txt"])
    if way == "list in Git":
        subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    if way == "ripgrep" and not search._rg_available():
        pytest.skip("needs ripgrep")
    if way == "python":
        monkeypatch.setattr(search, "_rg_available", lambda: False)

    def found(folder: str, **kwargs) -> set[str]:
        if way.startswith("list"):
            result = fs_list(root=root, root_path=folder)
            return {f"{folder}/{path}" for path in _paths(result)} - {f"{folder}/.gitignore"}
        result = search.search_rg(root=root, pattern="x", root_path=folder, **kwargs)
        return {match["path"] for match in result["matches"]}

    hidden = set() if way.startswith("list") else {"sub/.cfg/inner2.txt"}
    shown = {name for name, visible in _BELOW.items() if visible} - hidden
    assert found("sub") == shown
    if not way.startswith("list"):
        assert found("sub", include_hidden=True) - {"sub/.gitignore"} == shown | hidden
        assert found("sub", globs=["**"]) == shown | {"sub/tief-ö.log"}
    if way != "list in Git":
        # A folder that is left out whole can be asked for by its name.
        assert found("werk") == {"werk/a.txt"}
        assert found("Geheim-é") == {"Geheim-é/c.txt"}


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_a_gitignore_that_is_a_link_is_not_read(tmp_path: Path) -> None:
    (tmp_path / "elsewhere").write_text("*.txt\n", encoding="utf-8")
    root = tmp_path / "project"
    _project(root, {}, ["α.txt"])
    (root / ".gitignore").symlink_to(tmp_path / "elsewhere")
    assert "α.txt" in _paths(fs_list(root=root))


def test_a_confined_worker_reads_no_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(tmp_path, {"": "*.txt\n"}, ["α.txt"])
    monkeypatch.setattr(fs_mod, "worker_is_confined", lambda: True)
    assert "α.txt" in _paths(fs_list(root=tmp_path))


@pytest.mark.parametrize(
    ("rule", "left_out"),
    [
        ("*α" * 12 + "b", "α" * 60 + "b"),
        ("**/" * 14 + "b", "d/" * 20 + "b"),
        ("**/*α*α*/" * 6 + "b", "ααα/" * 20 + "b"),
        # To ripgrep these are alternatives, to Git letters.
        ("{α,αα}" * 40 + "b", None),
    ],
)
def test_a_rule_that_can_fit_in_many_ways_holds_nothing_up(
    tmp_path: Path, rule: str, left_out: str | None
) -> None:
    names = ["α" * 60 + "/x.txt", "d/" * 20 + "x.txt", "ααα/" * 20 + "x.txt"]
    _project(tmp_path, {"": f"{rule}\n"}, names + [left_out] * bool(left_out))
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from alysis_code.tools import fs, search\n"
        "root = Path(sys.argv[1])\n"
        "found = [fs.fs_list(root=root)['entries']]\n"
        "for available in (search._rg_available(), False):\n"
        "    search._rg_available = lambda: available\n"
        "    found.append(search.search_rg(root=root, pattern='x', globs=['**/*.txt'])['matches'])\n"
        "for entries in found:\n"
        "    print(ascii(sorted(entry['path'] for entry in entries)))\n"
    )
    # In a process of its own: an expression that runs without end can't be stopped otherwise.
    done = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    listed, *searched = done.stdout.splitlines()
    assert listed == ascii(sorted([".gitignore", *names]))
    assert searched == [ascii(sorted(names))] * 2


@pytest.mark.parametrize("way", ["list", "search", "patterns"])
def test_each_of_many_rules_is_made_ready_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    rules = [f"{way}_{number}/*.tmp" for number in range(600)]
    names = [f"αρχείο{number}.py" for number in range(20)]
    _project(tmp_path, {} if way == "patterns" else {"": "\n".join(rules)}, names)
    monkeypatch.setattr(search, "_rg_available", lambda: False)
    made: list[str] = []
    compiled = re.compile

    def _compile(pattern, *args, **kwargs):
        made.append(pattern)
        return compiled(pattern, *args, **kwargs)

    monkeypatch.setattr(path_globs.re, "compile", _compile)
    if way == "list":
        found = _paths(fs_list(root=tmp_path)) - {".gitignore"}
    else:
        globs = ["*.py", *(f"!{rule}" for rule in rules)] if way == "patterns" else None
        result = search.search_rg(root=tmp_path, pattern="x", globs=globs)
        found = {match["path"] for match in result["matches"]}
    assert found == set(names)
    assert len(rules) <= len(made) < 2 * len(rules)


# The .gitignore for macOS that many projects start from names "Icon" with a carriage return.
_LINES = b"# x\r\nIcon\r\r\n\r\n f\xc3\xa9\nend  \nkept\\ \nodd\\\\ \n\\#a\n\\!b\ntab\t\nline\xe2\x80\xa8end\r\n!last"


@pytest.mark.parametrize("asked", ["the rules", "Git"])
def test_the_lines_of_a_gitignore_are_read_as_git_reads_them(tmp_path: Path, asked: str) -> None:
    ignored = {"Icon\r", " fé", "end", "kept ", "odd\\", "#a", "!b", "tab\t", "line\u2028end"}
    others = {
        "Icon",
        "fé",
        "end  ",
        "kept",
        "kept\\",
        "odd",
        "a",
        "b",
        "tab",
        "line",
        "last",
        "# x",
    }
    (tmp_path / ".gitignore").write_bytes(_LINES)
    if asked == "the rules":
        rules = IgnoreRules(tmp_path, as_git_reads)
        found = {name for name in ignored | others if rules.leave_out((name,))}
    else:
        if shutil.which("git") is None or os.name == "nt":
            pytest.skip("needs Git and names that Windows doesn't allow")
        subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
        done = subprocess.run(
            ["git", "-C", str(tmp_path), "check-ignore", "--stdin", "-z"],
            input=check_ignore_input(ignored | others),
            capture_output=True,
        )
        found = check_ignore_output(done.stdout, ignored | others)
    assert found == ignored


@pytest.mark.parametrize("way", ["list", "ripgrep", "python"])
def test_a_folder_named_icon_is_not_the_icon_of_a_mac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    names = {"src/components/Icon/Icon.tsx", "src/icon.ts"}
    _project(tmp_path, {}, sorted(names))
    (tmp_path / ".gitignore").write_bytes(b".DS_Store\nIcon\r\r\n\n._*\n")
    if way == "ripgrep" and not search._rg_available():
        pytest.skip("needs ripgrep")
    if way == "python":
        monkeypatch.setattr(search, "_rg_available", lambda: False)
    if way == "list":
        assert _paths(fs_list(root=tmp_path)) == {".gitignore", *names}
    else:
        for globs in (["src/**"], ["**/*"]):
            found = search.search_rg(root=tmp_path, pattern="x", globs=globs)
            assert {match["path"] for match in found["matches"]} == names
