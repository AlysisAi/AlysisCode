"""Which files count as changed goes by the line ends that the person's own Git keeps.

On Windows the contained reader reads a repository without Git, and can open none of the files
where Git for Windows and the person keep their settings. The host reads those for it.
"""

import base64
import json
import os
import subprocess
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("dulwich")
from dulwich.repo import Repo

from alysis_code import contained_read_tools, git_native, host_read_worker, windows_toolchain
from alysis_code.config import ConfigError
from alysis_code.git_shell_inspection import git_shell_inspect
from alysis_code.tools import git_readonly as reader

LINES = "eins\r\nδύο\r\nthree\r\n四\r\ncinq\r\n"
CHANGED = LINES.replace("three", "τρία")


def git(root, *args, check=True, input=None):
    command = ["git", "-C", os.fspath(root), *args]
    done = subprocess.run(command, capture_output=True, check=check, input=input)
    return done.stdout.decode("utf-8")


@pytest.fixture
def person(tmp_path, monkeypatch):
    """A computer with the engine's Git, a Git the person installed, and their own settings."""
    computer = tmp_path / "computer"
    home, bundled, installed = (computer / name for name in ("home", "engine", "Git für alle"))
    for folder in (home, bundled / "etc", installed / "etc", installed / "cmd"):
        folder.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(windows_toolchain, "tool_installation_roots", lambda: {"git": bundled})
    monkeypatch.setattr(git_native, "host_program", lambda name: str(installed / "cmd/git.exe"))

    class Person:
        engine = bundled / "etc/gitconfig"
        system = installed / "etc/gitconfig"
        own = home / ".gitconfig"

    return Person


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # What Git itself goes by here comes from the test alone.
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = tmp_path / "Έργο"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "core.quotepath", "false")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    return root


def commit_two_files(root, setting):
    for name in ("λίστα.txt", "ruhig.txt"):
        (root / name).write_bytes(LINES.encode())
    git(root, "-c", f"core.autocrlf={setting}", "add", ".")
    git(root, "commit", "-m", "Zwei Dateien")


def in_worker(root, tool, monkeypatch, capsys, **arguments):
    """The answer of the worker to what the host sends it, as on Windows."""
    monkeypatch.setattr(contained_read_tools, "READS_GIT_ITSELF", True)
    for name in ("git_status", "git_diff"):
        monkeypatch.setitem(host_read_worker._READ_MODULES, name, ".tools.git_readonly")
    host = contained_read_tools.ContainedReadTools.__new__(contained_read_tools.ContainedReadTools)
    host.root, host.opaque_files = root, ()
    raw = base64.b64encode(host._request(tool, arguments)).decode()
    monkeypatch.chdir(root)
    monkeypatch.setattr("sys.argv", ["worker", raw])
    capsys.readouterr()
    host_read_worker.main()
    answer = json.loads(capsys.readouterr().out)
    assert answer["ok"], answer
    return answer["result"]


@pytest.mark.parametrize("where", ["engine", "system", "own"])
@pytest.mark.parametrize("setting", ["true", "input", "yes", "2"])
def test_only_the_changed_line_of_the_changed_file_is_shown(
    person, repo, monkeypatch, capsys, where, setting
):
    commit_two_files(repo, "true")
    (repo / "λίστα.txt").write_bytes(CHANGED.encode())
    getattr(person, where).write_text(f"[core]\n\tautocrlf = {setting}\n")
    status = in_worker(repo, "git_status", monkeypatch, capsys)["status"]
    assert status == git(repo, "-c", f"core.autocrlf={setting}", "status", "--porcelain", "-b")
    assert status.splitlines()[1:] == [" M λίστα.txt"]
    diff = in_worker(repo, "git_diff", monkeypatch, capsys)["diff"]
    assert "ruhig.txt" not in diff
    changed = [line for line in diff.splitlines() if line[:1] in "+-" and line[:3] not in "+++---"]
    assert changed == ["-three", "+τρία"]
    shell = in_worker(repo, "git_shell_inspect", monkeypatch, capsys, argv=["diff", "--name-only"])
    assert "ruhig.txt" not in str(shell)


@pytest.mark.parametrize("where", ["engine", "system", "own"])
@pytest.mark.parametrize("setting", ["false", "no", "0"])
def test_a_link_kept_as_a_plain_file_is_no_change(
    person, repo, monkeypatch, capsys, where, setting
):
    (repo / "Ziel.txt").write_text("δύο\n", encoding="utf-8")
    target = git(repo, "hash-object", "-w", "--stdin", input=b"Ziel.txt").strip()
    git(repo, "add", ".")
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{target},σύνδεσμος")
    git(repo, "commit", "-m", "Ein Link")
    (repo / "σύνδεσμος").write_bytes(b"Ziel.txt")  # as Git for Windows checks it out
    # Where links cannot be made, Git notes that in a new repository. An older one may lack it.
    git(repo, "config", "--unset-all", "core.symlinks", check=False)

    def status():
        return in_worker(repo, "git_status", monkeypatch, capsys)["status"]

    assert status().splitlines()[1:] == [" T σύνδεσμος"]
    getattr(person, where).write_text(f"[core]\n\tsymlinks = {setting}\n")
    assert status() == git(repo, "-c", "core.symlinks=false", "status", "--porcelain", "-b")
    assert status().splitlines()[1:] == []
    assert in_worker(repo, "git_diff", monkeypatch, capsys)["diff"] == ""


@pytest.mark.parametrize("setting", ["true", "false", "input"])
def test_files_stored_with_windows_line_ends_stay_unchanged(
    person, repo, monkeypatch, capsys, setting
):
    commit_two_files(repo, "false")
    person.system.write_text(f"[core]\n\tautocrlf = {setting}\n")
    # Touched and rewritten with the same text, so that Git has to look at it as well.
    (repo / "ruhig.txt").write_bytes(LINES.encode())
    assert git(repo, "-c", f"core.autocrlf={setting}", "status", "--porcelain") == ""
    status = in_worker(repo, "git_status", monkeypatch, capsys)["status"]
    assert status.splitlines()[1:] == []
    assert in_worker(repo, "git_diff", monkeypatch, capsys)["diff"] == ""


@pytest.mark.parametrize("stored", ["true", "false"])
def test_a_text_that_was_not_fetched_yet_stops_no_status(person, repo, monkeypatch, capsys, stored):
    """A partial clone has the names of the stored texts, and fetches a text when it needs it."""
    commit_two_files(repo, stored)
    (repo / "λίστα.txt").write_bytes(CHANGED.encode())
    expected = git(repo, "-c", "core.autocrlf=true", "status", "--porcelain", "-b")
    assert expected.splitlines()[1:] == [" M λίστα.txt"]
    text = git(repo, "rev-parse", "HEAD:ruhig.txt").strip()
    changed = git(repo, "rev-parse", "HEAD:λίστα.txt").strip()
    for name in {text, changed}:
        (repo / ".git/objects" / name[:2] / name[2:]).unlink()
    person.system.write_text("[core]\n\tautocrlf = true\n")
    assert in_worker(repo, "git_status", monkeypatch, capsys)["status"] == expected


def test_the_nearest_setting_wins(person, repo, monkeypatch, capsys):
    commit_two_files(repo, "true")
    person.engine.write_text("[core]\n\tautocrlf = true\n")
    person.system.write_text("[core]\n\tautocrlf = false\n\teol = lf\n")
    assert git_native.line_end_settings() == {"core.autocrlf": "false", "core.eol": "lf"}
    everything = ["M ruhig.txt", "M λίστα.txt"]

    def listed():
        status = in_worker(repo, "git_status", monkeypatch, capsys)["status"]
        return [line.strip() for line in status.splitlines()[1:]]

    assert listed() == everything
    person.own.write_text("[core]\n\tautocrlf = input\n")
    assert listed() == []
    git(repo, "config", "core.autocrlf", "false")
    assert listed() == everything


def test_no_file_of_the_project_stands_in_for_the_persons_settings(
    person, repo, monkeypatch, capsys
):
    commit_two_files(repo, "true")
    person.system.write_text("[core]\n\tautocrlf = true\n")
    # Without a home folder "~" is a name like any other, and this file would be read.
    monkeypatch.setattr(os.path, "expanduser", lambda path: path)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    (repo / "~").mkdir()
    (repo / "~/.gitconfig").write_text("[core]\n\tautocrlf = false\n")
    (repo / "etc").mkdir()
    (repo / "etc/gitconfig").write_text("[core]\n\tautocrlf = false\n")
    status = in_worker(repo, "git_status", monkeypatch, capsys)["status"]
    assert sorted(status.splitlines()[1:]) == ["?? etc/", "?? ~/"]
    assert "GIT_CONFIG_GLOBAL" not in os.environ


def test_looking_never_stops_at_a_file_whose_line_ends_would_not_come_back(
    person, repo, monkeypatch, capsys
):
    commit_two_files(repo, "true")
    person.system.write_text("[core]\n\tautocrlf = true\n")
    git(repo, "config", "core.safecrlf", "true")
    (repo / "λίστα.txt").write_bytes(CHANGED.encode() + "τέλος\n".encode())
    status = in_worker(repo, "git_status", monkeypatch, capsys)["status"]
    assert status == git(repo, "-c", "core.autocrlf=true", "status", "--porcelain", "-b")


def test_a_commit_goes_by_the_same_line_ends(person, tmp_path, monkeypatch):
    root = person.engine.parent.parent
    monkeypatch.setattr(
        windows_toolchain, "installed_tools", lambda: {"git": (root / "cmd/git.exe", root)}
    )
    person.engine.write_text("[core]\n\tautocrlf = true\n")
    person.system.write_text("[core]\n\tautocrlf = false\n[credential]\n\thelper = geheim\n")
    git_native.safe_global_config(tmp_path / "settings")
    told = (tmp_path / "settings").read_text()
    assert "autocrlf = false" in told
    assert "geheim" not in told


@pytest.mark.parametrize(
    "program", ["cmd", "bin", "mingw64/bin", "MinGW32/bin", "clangarm64/bin", "usr/bin"]
)
def test_an_installation_is_known_by_its_shape(person, monkeypatch, program):
    person.system.write_text("[core]\n\tautocrlf = input\n")
    path = person.system.parent.parent / program / "git.exe"
    monkeypatch.setattr(git_native, "host_program", lambda name: str(path))
    assert git_native.line_end_settings() == {"core.autocrlf": "input"}


@pytest.mark.parametrize("program", ["chocolatey/bin", "Werkzeuge", "scoop/shims", "a/b/bin"])
def test_a_folder_above_other_programs_gives_no_settings(person, tmp_path, monkeypatch, program):
    shared = tmp_path / "ProgramData"
    (shared / "etc").mkdir(parents=True)
    (shared / "etc/gitconfig").write_text("[core]\n\tautocrlf = true\n")
    monkeypatch.setattr(git_native, "host_program", lambda name: str(shared / program / "git.exe"))
    assert git_native.line_end_settings() == {}


def test_an_installed_git_decides_nothing_but_line_ends(person, tmp_path, monkeypatch):
    monkeypatch.setattr(windows_toolchain, "installed_tools", lambda: {})
    person.system.write_text(
        "[core]\n\tautocrlf = input\n[user]\n\temail = fremd@example.invalid\n"
        "\tsigningkey = fremd\n[commit]\n\tgpgsign = true\n"
        '[gpg "ssh"]\n\tprogram = C:/fremd/signer.exe\n'
    )
    person.own.write_text("[user]\n\tname = Ελένη\n", encoding="utf-8")
    git_native.safe_global_config(tmp_path / "settings")
    told = (tmp_path / "settings").read_text(encoding="utf-8")
    assert "autocrlf = input" in told and "Ελένη" in told
    assert "fremd" not in told and "gpgsign" not in told


def test_the_engines_own_git_on_path_keeps_its_settings(person, tmp_path, monkeypatch):
    root = person.engine.parent.parent
    own = (root / "cmd/git.exe", root)
    monkeypatch.setattr(windows_toolchain, "installed_tools", lambda: {"git": own})
    monkeypatch.setattr(git_native, "host_program", lambda name: str(own[0]))
    person.engine.write_text("[core]\n\tautocrlf = true\n[user]\n\temail = a@example.invalid\n")
    git_native.safe_global_config(tmp_path / "settings")
    assert "a@example.invalid" in (tmp_path / "settings").read_text()


def test_only_line_ends_reach_the_reader(person):
    person.own.write_text(
        "[user]\n\tname = Ανώνυμος\n[core]\n\tautocrlf = true\n\thooksPath = x\n"
        "[http]\n\textraHeader = geheim\n",
        encoding="utf-8",
    )
    assert git_native.line_end_settings() == {"core.autocrlf": "true"}
    with pytest.raises(ValueError):
        with reader.given_settings({"core.hooksPath": "x"}):
            pass


@pytest.mark.parametrize("included", [False, True])
def test_a_settings_file_that_cannot_be_read_is_named_without_its_text(
    person, repo, tmp_path, monkeypatch, capsys, included
):
    commit_two_files(repo, "true")
    (repo / "λίστα.txt").write_bytes(CHANGED.encode())
    person.system.write_text("[core]\n\tautocrlf = true\n")
    broken = person.own.with_name("mehr") if included else person.own
    person.own.write_text("[include]\n\tpath = mehr\n")
    broken.write_text("[http]\nextraHeader: Bearer geheim = 1\n")
    # What has nothing to do with line ends is answered as ever.
    history = in_worker(repo, "git_history", monkeypatch, capsys, mode="log")
    assert [commit["subject"] for commit in history["commits"]] == ["Zwei Dateien"]
    log = in_worker(repo, "git_shell_inspect", monkeypatch, capsys, argv=["log", "--oneline"])
    assert "Zwei Dateien" in log["stdout"] and log["stderr"] == ""
    staged = in_worker(repo, "git_diff", monkeypatch, capsys, staged=True)
    assert "settings_note" not in staged
    # The rest goes by the settings that are known, and says which are not.
    status = in_worker(repo, "git_status", monkeypatch, capsys)
    assert status["status"].splitlines()[1:] == [" M λίστα.txt"]
    diff = in_worker(repo, "git_diff", monkeypatch, capsys)
    assert "+τρία" in diff["diff"] and "ruhig.txt" not in diff["diff"]
    shell = [
        in_worker(repo, "git_shell_inspect", monkeypatch, capsys, argv=argv)
        for argv in (["status"], ["status", "--porcelain=v2"], ["diff"], ["diff", "--name-only"])
    ]
    said = [status["settings_note"], diff["settings_note"], *(answer["stderr"] for answer in shell)]
    assert all(str(person.own) in note and "geheim" not in note for note in said)
    # A commit would store files by these settings, so it stops, and doesn't tell the line either.
    monkeypatch.setattr(windows_toolchain, "installed_tools", lambda: {})
    with pytest.raises(ConfigError, match=r"\.gitconfig") as stopped:
        git_native.safe_global_config(tmp_path / "settings")
    assert "geheim" not in "".join(traceback.format_exception(stopped.value))


def test_a_settings_file_that_only_git_can_read_stops_no_look(person, repo, monkeypatch, capsys):
    commit_two_files(repo, "true")
    person.own.write_text('[url\t"https://x/"]\n\tinsteadOf = y\n[core]\n\tautocrlf = true\n')
    git(repo, "config", "--file", os.fspath(person.own), "core.autocrlf")
    status = in_worker(repo, "git_status", monkeypatch, capsys)
    assert status["status"].startswith("## main\n")
    assert str(person.own) in status["settings_note"]


def test_what_stores_files_never_goes_by_half_of_the_settings(person, repo, monkeypatch):
    person.own.write_text("[core\n")
    monkeypatch.setattr(reader, "os", SimpleNamespace(name="nt"))
    with Repo(os.fspath(repo)) as opened, pytest.raises(ConfigError, match=r"\.gitconfig"):
        reader._normalizer(opened)


def test_the_shell_reader_is_the_same_one(person, repo):
    commit_two_files(repo, "true")
    with reader.given_settings({"core.autocrlf": "true"}):
        assert "λίστα" not in str(git_shell_inspect(root=repo, argv=["status", "--porcelain"]))
