"""A folder that holds links to other folders, as Documents does on Windows, can be used."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from test_full_access_outside_files import _tools, place  # noqa: F401 - fixture
from test_scoped_access import access  # noqa: F401 - fixture

from alysis_code import host_file_policy
from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.agent.turn.snapshot import _run_with_command_mutation_detection
from alysis_code.host_file_policy import HostFilePolicy, HostFilePolicyError
from alysis_code.host_read_worker import execute
from alysis_code.linked_folders import walk_without_links
from alysis_code.tools import search
from alysis_code.tools.fs import FsError, _files_beside_links, fs_list, lists_one_level


def _link(link: Path, target: Path) -> None:
    """What the system itself puts there: a junction on Windows, else a symbolic link."""
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def _fill(folder: Path, home: Path) -> None:
    (folder / "Έγγραφα").mkdir(parents=True)
    (folder / "Έγγραφα" / "τιμές.py").write_text("def geheim_hier(): pass\n", encoding="utf-8")
    (folder / "Übersicht.txt").write_text("geheim hier\n", encoding="utf-8")
    music = home / "Musik"
    music.mkdir()
    (music / "fremd.txt").write_text("geheim dort\n", encoding="utf-8")
    (music / "fremd.py").write_text("def geheim_dort(): pass\n", encoding="utf-8")
    (home / "private-data" / "eigen.py").write_text("def geheim_eigen(): pass\n", encoding="utf-8")
    _link(folder / "My Music", music)
    _link(folder / "Έγγραφα" / "δεδομένα", home / "private-data")
    _link(folder / "im Kreis", folder)
    gone = home / "weg"
    gone.mkdir()
    _link(folder / "ins Leere", gone)
    gone.rmdir()


def _check(result: dict, *found: str, links=("My Music", "Έγγραφα/δεδομένα", "im Kreis")) -> None:
    text = json.dumps(result, ensure_ascii=False)
    for name in found:
        assert name in text
    for hidden in ("fremd", "geheim dort", "geheim_dort", "eigen", "chat.json", "im Kreis/"):
        assert hidden not in text
    note = result["linked_folders_left_out"]
    assert set(links) <= set(note["folders"])
    assert note["count"] == len(note["folders"])


@pytest.mark.parametrize("mode", ["fullaccess", "review"])
@pytest.mark.parametrize("ripgrep", [True, False])
def test_what_lies_behind_a_link_is_left_out_and_named(
    place,  # noqa: F811
    tmp_path,
    monkeypatch,
    mode,
    ripgrep,
):
    root, outside, home = place
    # Outside the task in Full access, in the task itself in a mode that asks.
    folder = outside if mode == "fullaccess" else root
    _fill(folder, home)
    if not ripgrep:
        monkeypatch.setattr(search, "_rg_available", lambda: False)
    tools, _surface = _tools(root, tmp_path, mode=mode)
    where = {"root_path": str(folder) if mode == "fullaccess" else "."}

    _check(tools["fs_list"].run(where), "Übersicht.txt", "Έγγραφα/τιμές.py")
    listed = tools["fs_list"].run({**where, "globs": ["*"]})
    _check(listed, "Übersicht.txt", links=("My Music", "im Kreis"))
    for reach in ("My Music/*", "*/*.txt", "**/fremd.*", "Έγγραφα/../My Music/*"):
        listed = tools["fs_list"].run({**where, "globs": [reach], "without_links": False})
        assert listed["entries"] == []
    _check(tools["search_rg"].run({**where, "pattern": "geheim"}), "Übersicht.txt", "τιμές.py")
    _check(tools["symbol_search"].run({**where, "query": "geheim"}), "geheim_hier")


def test_a_folder_without_links_is_listed_as_before(place, tmp_path):  # noqa: F811
    root, outside, _home = place
    (outside / "a.txt").write_text("a", encoding="utf-8")
    result = _tools(root, tmp_path)[0]["fs_list"].run({"root_path": str(outside)})
    assert [entry["path"] for entry in result["entries"]] == ["a.txt"]
    assert "linked_folders_left_out" not in result


def test_alysis_own_data_in_the_folder_still_refuses_it(place, tmp_path):  # noqa: F811
    root, _outside, home = place
    tools, _surface = _tools(root, tmp_path)
    with pytest.raises(AgentRuntimeError, match="private host state"):
        tools["fs_list"].run({"root_path": str(home)})


@pytest.mark.parametrize(
    "pattern",
    ["*", "**/*", "**", "*.txt", "**/*.txt", "β/*", "β/**", "β/**/*.txt", "**/γ/*", "*/*/*"]
    + ["β/../*.txt", "./a.txt", "[ab].*", "?.txt", ".*", "nichts/*", "β/γ/δ.txt", "../*"],
)
def test_patterns_mean_the_same_with_and_without_links(tmp_path, pattern):
    base = tmp_path / "Ordner"
    for name in ("a.txt", "b.md", ".κρυφό", "β/c.txt", "β/γ/δ.txt", "β/γ/e.md", "ζ/γ/f.txt"):
        (base / name).parent.mkdir(parents=True, exist_ok=True)
        (base / name).write_text("x", encoding="utf-8")
    (tmp_path / "draußen.txt").write_text("x", encoding="utf-8")
    plain, linked = (
        {
            entry["path"]
            for entry in fs_list(root=base, globs=[pattern], without_links=without)["entries"]
        }
        for without in (False, True)
    )
    if pattern.endswith("**"):  # Python 3.12 finds folders only for it, 3.13 files too.
        assert plain <= linked and linked
    else:
        assert plain == linked


def test_an_absolute_pattern_is_refused(tmp_path):
    with pytest.raises(FsError, match="below root_path"):
        list(_files_beside_links(tmp_path, str(tmp_path / "*")))


def test_a_folder_that_becomes_a_link_meanwhile_is_not_entered(tmp_path):
    folder, other = tmp_path / "Ordner", tmp_path / "anderswo"
    (folder / "sub").mkdir(parents=True)
    other.mkdir()
    (other / "fremd.txt").write_text("x", encoding="utf-8")
    walk = walk_without_links(folder)
    assert next(walk)[1] == ["sub"]
    (folder / "sub").rmdir()
    _link(folder / "sub", other)
    assert list(walk) == []


def test_the_contained_worker_leaves_links_out_too(tmp_path):
    folder, other = tmp_path / "Ordner", tmp_path / "anderswo"
    folder.mkdir()
    other.mkdir()
    (folder / "da.txt").write_text("x", encoding="utf-8")
    (other / "fremd.txt").write_text("x", encoding="utf-8")
    _link(folder / "Verweis", other)
    result = execute("fs_list", {"root_path": ".", "without_links": True}, folder)
    assert [entry["path"] for entry in result["entries"]] == ["da.txt"]


@pytest.mark.parametrize("access_kind", ["read_folders", "write_folders"])
def test_a_command_is_not_given_a_folder_that_holds_links_and_hears_what_can_use_it(
    access,  # noqa: F811
    tmp_path,
    access_kind,
):
    manager, extra, requests, _events = access
    other = tmp_path / "anderswo"
    other.mkdir()
    (extra / "Übersicht").mkdir()
    _link(extra / "Übersicht" / "Μουσική", other)
    with pytest.raises(
        HostFilePolicyError, match="fs_list.*search_rg.*fs_read.*without permissions"
    ):
        manager.prepare({access_kind: [str(extra)]}, command="ls", tool="shell_run")
    (extra / "Übersicht" / "Μουσική").rmdir() if os.name == "nt" else (
        extra / "Übersicht" / "Μουσική"
    ).unlink()
    (tmp_path / "geheim.txt").write_text("x", encoding="utf-8")
    os.link(tmp_path / "geheim.txt", extra / "Übersicht" / "Όνομα.txt")
    with pytest.raises(HostFilePolicyError, match="hard-linked.*fs_list.*search_rg.*fs_read"):
        manager.prepare({access_kind: [str(extra)]}, command="ls", tool="shell_run")
    assert requests == []


@pytest.mark.parametrize("tool", ["fs_list", "search_rg", "fs_read", "fs_write"])
def test_the_file_tools_can_be_given_a_folder_that_holds_links(
    access,  # noqa: F811
    tmp_path,
    tool,
):
    manager, extra, requests, _events = access
    other = tmp_path / "anderswo"
    other.mkdir()
    _link(extra / "Μουσική", other)
    (extra / "da.txt").write_text("x", encoding="utf-8")
    args = (
        {"root_path": str(extra)}
        if tool in {"fs_list", "search_rg"}
        else {"path": str(extra / "da.txt"), "content": "y"}
    )
    assert manager.external_file_root(tool, args).path == str(extra)
    assert len(requests) == 1

    # A file with a second name does not stop the others, but is refused itself.
    (tmp_path / "geheim.txt").write_text("x", encoding="utf-8")
    os.link(tmp_path / "geheim.txt", extra / "Name.txt")
    manager.external_file_root(tool, args)
    asked = len(requests)
    with pytest.raises(HostFilePolicyError, match="hard-linked"):
        manager.external_file_root("fs_read", {"path": str(extra / "Name.txt")})
    assert len(requests) == asked


@pytest.mark.parametrize("mode", ["fullaccess", "review"])
@pytest.mark.parametrize("ripgrep", [True, False])
def test_a_file_with_a_second_name_stops_only_itself(
    place,  # noqa: F811
    tmp_path,
    monkeypatch,
    mode,
    ripgrep,
):
    root, outside, home = place
    folder = outside if mode == "fullaccess" else root
    (folder / "Bau" / "debug").mkdir(parents=True)
    (folder / "Λίστα.txt").write_text("geheim hier\n", encoding="utf-8")
    (folder / "da.py").write_text("def geheim_hier(): pass\n", encoding="utf-8")
    own = home / "private-data" / "eigen.py"
    own.write_text("def geheim_eigen(): pass\n", encoding="utf-8")
    os.link(own, folder / "Bau" / "debug" / "Name.py")
    if not ripgrep:
        monkeypatch.setattr(search, "_rg_available", lambda: False)
    tools, _surface = _tools(root, tmp_path, mode=mode)
    where = {"root_path": str(folder) if mode == "fullaccess" else "."}

    listed = tools["fs_list"].run(where)
    assert {entry["path"] for entry in listed["entries"]} == {
        "Λίστα.txt",
        "da.py",
        "Bau/debug/Name.py",
    }
    for name, args in (
        ("search_rg", {"pattern": "geheim"}),
        ("symbol_search", {"query": "geheim"}),
    ):
        found = tools[name].run({**where, **args, "without_links": False})
        text = json.dumps(found, ensure_ascii=False)
        assert "geheim_hier" in text and "geheim_eigen" not in text
        assert found["files_not_searched"]["files"] == ["Bau/debug/Name.py"]
    path = folder / "Bau" / "debug" / "Name.py"
    with pytest.raises(AgentRuntimeError, match="hard-linked"):
        tools["fs_read"].run({"path": str(path) if mode == "fullaccess" else "Bau/debug/Name.py"})

    # Such a file may not shape what a search leaves out either.
    os.link(own, folder / ".gitignore")
    with pytest.raises(AgentRuntimeError, match="hard-linked"):
        tools["search_rg"].run({**where, "pattern": "geheim"})


def test_a_list_of_one_folder_does_not_look_further_down(place, tmp_path, monkeypatch):  # noqa: F811
    root, outside, home = place
    _fill(outside, home)
    deep = outside / "Έγγραφα"
    real = os.scandir
    seen = []

    def scandir(path="."):
        seen.append(os.fspath(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    listed = _tools(root, tmp_path)[0]["fs_list"].run({"root_path": str(outside), "globs": ["*"]})
    assert [entry["path"] for entry in listed["entries"]] == ["Übersicht.txt"]
    assert "My Music" in listed["linked_folders_left_out"]["folders"]
    assert str(outside) in seen and not any(path.startswith(str(deep)) for path in seen)


def test_a_folder_too_large_to_check_says_so_and_what_works(place, tmp_path, monkeypatch):  # noqa: F811
    root, outside, _home = place
    (outside / "Λίστα.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(host_file_policy, "SEARCH_CHECK_LONGEST_S", -1)
    tools, _surface = _tools(root, tmp_path)
    says = "too many files.*Nothing was searched.*fs_list"
    with pytest.raises(AgentRuntimeError, match=f"{re.escape(outside.name)} holds {says}"):
        tools["search_rg"].run({"root_path": str(outside), "pattern": "x"})
    listed = tools["fs_list"].run({"root_path": str(outside), "globs": ["*"]})
    assert [entry["path"] for entry in listed["entries"]] == ["Λίστα.txt"]


@pytest.mark.parametrize(
    ("globs", "one"),
    [(["*"], True), (["*.txt", ".*"], True), (None, False), ([], False), (["**"], False)]
    + [(["*", "**/*"], False), (["β/*"], False), ([".."], False), (["../*"], False)]
    + [("*", False), ([1], False)],
)
def test_which_listings_are_of_one_folder(globs, one):
    assert lists_one_level(globs) is one


def test_other_recursive_readers_still_refuse_links(tmp_path):
    (tmp_path / "Ordner").mkdir()
    _link(tmp_path / "Verweis", tmp_path / "Ordner")
    with pytest.raises(HostFilePolicyError, match="linked directory"):
        HostFilePolicy((), ()).guard_read(tmp_path, ".", recursive=True)


@pytest.mark.parametrize("git", [False, True], ids=["plain folder", "Git project"])
def test_a_command_runs_in_a_project_that_holds_a_junction_to_another_place(
    tmp_path, monkeypatch, git
):
    root, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
    (root / "data").mkdir(parents=True)
    (root / "data" / "τιμές.csv").write_text("1\n", encoding="utf-8")
    if git:
        # Listed by Git although it lies behind a link by then, as with a junction on Windows.
        for command in (["init", "-q"], ["add", "."]):
            subprocess.run(["git", "-C", str(root), *command], check=True, capture_output=True)
    (root / "data").rename(elsewhere)
    link = root / "data"
    _link(link, elsewhere)
    if os.name != "nt":  # Python sees a junction as a folder that is no symbolic link.
        islink = os.path.islink
        monkeypatch.setattr(os.path, "islink", lambda path: Path(path) != link and islink(path))
        monkeypatch.setattr(os.path, "isjunction", lambda path: Path(path) == link)

    def command() -> str:
        (root / "notes.md").write_text("by the command\n", encoding="utf-8")
        (link / "τιμές.csv").write_text("2, by the command\n", encoding="utf-8")
        return "ran"

    assert _run_with_command_mutation_detection(root=root, enabled=True, operation=command) == (
        "ran",
        ["notes.md"],
    )
