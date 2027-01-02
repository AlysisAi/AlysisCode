"""Names that a Mac's disk stores with their accents apart follow the ignore rules and are found.

Where the tests don't run on a Mac, only the engine's own idea of the system is changed: Git there
matches what it reads from ``--stdin`` as it is too, so its answers are the same.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.document import Document

from alysis_code import bounded_capture, git_safe
from alysis_code.cli_impl.file_mention_completer import FileMentionCompleter
from alysis_code.cli_impl.workspace_file_index import scan_workspace
from alysis_code.ide.change_ledger import ChangeLedger
from alysis_code.tools import search
from alysis_code.tools.fs import fs_list

pytestmark = [
    pytest.mark.skipif(shutil.which("git") is None, reason="needs Git"),
    pytest.mark.skipif(os.name == "nt", reason="Windows takes the two spellings for two names"),
]

_RULES = "Geheim-é\n*-ö.log\n/Αρχείο/πρόχειρο.txt\n!wichtig-ö.log\n"
_IGNORED = ["Geheim-é/hidden1.txt", "notiz-ö.log", "Unter/Geheim-é/b.txt", "Αρχείο/πρόχειρο.txt"]
_SHOWN = ["wichtig-ö.log", "Übung/a.txt", "Αρχείο/τελικό.txt"]


def _split(name: str) -> str:
    return unicodedata.normalize("NFD", name)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if sys.platform != "darwin":
        monkeypatch.setattr(git_safe, "sys", SimpleNamespace(platform="darwin"), raising=False)
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    (root / ".gitignore").write_text(_RULES, encoding="utf-8")
    for name in map(_split, _IGNORED + _SHOWN):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("needle\n", encoding="utf-8")
    return root


def test_the_file_list_of_the_terminal_leaves_ignored_names_out(project: Path) -> None:
    snapshot = scan_workspace(project)
    assert not snapshot.unavailable
    # The names stay as the disk has them, so that a reference opens the file.
    files = {path for path in snapshot.paths if not path.endswith("/")}
    assert files == {".gitignore", *map(_split, _SHOWN)}


@pytest.mark.parametrize("git_answers", [True, False])
def test_the_file_tool_leaves_ignored_names_out(
    project: Path, monkeypatch: pytest.MonkeyPatch, git_answers: bool
) -> None:
    shown, rules = _SHOWN, _RULES
    if not git_answers:
        # The tool's own reading of the root's rules knows names and whole paths, not folders.
        monkeypatch.setattr(bounded_capture, "ask_git", lambda *args, **kwargs: None)
        shown = [*_SHOWN, "Geheim-é/hidden1.txt", "Unter/Geheim-é/b.txt"]
        rules = rules.replace("Geheim-é\n", "")
        (project / ".gitignore").write_text(rules, encoding="utf-8")
    listed = {entry["path"] for entry in fs_list(root=project)["entries"]}
    assert listed == {".gitignore", *map(_split, shown)}


@pytest.mark.parametrize("with_ripgrep", [True, False])
def test_a_search_leaves_ignored_names_out_unless_asked_for(
    project: Path, monkeypatch: pytest.MonkeyPatch, with_ripgrep: bool
) -> None:
    if not with_ripgrep:
        monkeypatch.setattr(search, "_rg_available", lambda: False)
    elif not search._rg_available():
        pytest.skip("needs ripgrep")

    def found(**kwargs) -> set[str]:
        result = search.search_rg(root=project, pattern="needle", **kwargs)
        return {match["path"] for match in result["matches"]}

    assert found() == set(map(_split, _SHOWN))
    assert found(globs=["!Übung/**"]) == {_split(name) for name in _SHOWN if "Übung" not in name}
    # As before, a pattern that names an ignored file wins, but not over an ignored folder above it.
    assert found(globs=["*-ö.log"]) == set(map(_split, ["notiz-ö.log", "wichtig-ö.log"]))
    assert found(globs=["*.txt"]) == {
        _split(name) for name in [*_IGNORED, *_SHOWN] if name.endswith(".txt") and "é" not in name
    }


def test_a_search_finds_the_same_however_the_names_are_stored(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not search._rg_available():
        pytest.skip("needs ripgrep")
    composed = project.parent / "composed"
    for file in filter(Path.is_file, project.rglob("*")):
        if ".git" not in file.parts:
            name = unicodedata.normalize("NFC", file.relative_to(project).as_posix())
            (composed / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, composed / name)
    for globs in (
        ["*.txt"],
        ["Geheim-é"],
        ["Geheim-é/**"],
        ["**/Geheim-é/*.txt"],
        ["*.txt", "!Übung"],
        ["!*.log"],
        ["*", "!Geheim-é"],
        ["!Geheim-é", "*.txt"],
    ):
        in_both = [
            {
                unicodedata.normalize("NFC", match["path"])
                for match in search.search_rg(root=root, pattern="needle", globs=globs)["matches"]
            }
            for root in (project, composed)
        ]
        assert in_both[0] == in_both[1], globs


def test_a_restore_point_knows_the_ignored_names(project: Path) -> None:
    ledger = ChangeLedger(project, storage_root=project.parent / "storage")
    ledger.capture("chat", kind="baseline", turn_id=None, paths=())
    ignored = list(map(_split, _IGNORED))
    assert ledger._ignored([*ignored, *map(_split, _SHOWN)]) == set(ignored)


@pytest.mark.skipif(sys.platform == "darwin", reason="there Git composes the names itself")
def test_elsewhere_the_two_spellings_stay_two_names(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_safe, "sys", SimpleNamespace(platform="linux"), raising=False)
    status = subprocess.run(
        ["git", "-C", str(project), "ls-files", "-z", "--others", "--exclude-standard"],
        capture_output=True,
        check=True,
    )
    by_git = {os.fsdecode(name) for name in status.stdout.split(b"\0") if name}
    listed = {entry["path"] for entry in fs_list(root=project)["entries"]}
    assert _split("notiz-ö.log") in listed
    assert listed == by_git


@pytest.mark.skipif(sys.platform != "darwin", reason="needs a disk that takes both for one name")
def test_a_rule_for_folders_alone_counts_on_a_mac(project: Path) -> None:
    (project / ".gitignore").write_text("Geheim-é/\nÜbung/\n", encoding="utf-8")
    left = {path for path in scan_workspace(project).paths if not path.endswith("/")}
    assert left == {
        ".gitignore",
        *map(_split, ["notiz-ö.log", "wichtig-ö.log", "Αρχείο/πρόχειρο.txt", "Αρχείο/τελικό.txt"]),
    }


@pytest.mark.parametrize("typed", ["Crème", "crè", "Übung/a", "Αθήνα", "αθή", "ホテル"])
@pytest.mark.parametrize("typed_form", ["NFC", "NFD"])
@pytest.mark.parametrize("stored_form", ["NFC", "NFD"])
def test_a_typed_name_finds_the_file_however_it_is_stored(
    typed: str, typed_form: str, stored_form: str
) -> None:
    names = ["Crème/rezept.md", "Übung/a.txt", "Αθήνα/χάρτης.md", "ホテル/ガイド.md", "Creme.md"]
    stored = tuple(unicodedata.normalize(stored_form, name) for name in names)
    index = SimpleNamespace(cached=lambda root: SimpleNamespace(paths=stored, truncated=False))
    completer = FileMentionCompleter(workdir_provider=lambda: ".", index=index)
    text = "@" + unicodedata.normalize(typed_form, typed)
    (item,) = completer.get_completions(Document(text), None)
    # The reference names the file as the disk has it.
    assert item.display_text in stored
    composed = unicodedata.normalize("NFC", item.display_text)
    assert composed.casefold().startswith(typed.casefold())
