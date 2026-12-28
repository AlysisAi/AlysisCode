"""What a person ignores in every project stays out of the commits Alysis makes for them."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from alysis_code.git_ignore_rules import personal_ignore_rules
from alysis_code.git_native import _personal_ignore_rules
from alysis_code.macos_git import global_preferences
from alysis_code.sandbox_runner import BwrapShellRunner

RULES = "# überall\n.DS_Store\nσκουπίδια/\n"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: folder))
    for name in ("XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL"):
        monkeypatch.delenv(name, raising=False)
    return folder


def _ignore(home: Path, where: str) -> None:
    path = home / where
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(RULES, encoding="utf-8")
    config = "[user]\n\tname = Zoë\n\temail = z@example.invalid\n"
    if where != ".config/git/ignore":
        config += f"[core]\n\texcludesFile = ~/{where}\n"
    (home / ".gitconfig").write_text(config, encoding="utf-8")


WHERE = pytest.mark.parametrize("where", [".config/git/ignore", ".αγνόησε"])


@WHERE
@pytest.mark.skipif(os.name == "nt", reason="reads the settings with a POSIX Git")
def test_the_rules_come_with_the_other_preferences(home: Path, where: str) -> None:
    _ignore(home, where)
    project = home / "project"
    project.mkdir()
    preferences = global_preferences(project, git=shutil.which("git") or "git")
    assert preferences.ignored.decode() == RULES
    assert "Zoë" in preferences.config.decode() and b"excludes" not in preferences.config


@WHERE
def test_windows_finds_the_same_rules(home: Path, where: str) -> None:
    _ignore(home, where)
    assert _personal_ignore_rules([]).decode() == RULES.replace("\n", os.linesep)


def test_a_file_git_could_not_use_gives_no_rules(tmp_path: Path) -> None:
    (tmp_path / "zeros").write_bytes(b"a\0b")
    (tmp_path / "huge").write_bytes(b"a\n" * 200_000)
    (tmp_path / "no-end").write_bytes(b"*.log")
    for name in ("zeros", "huge", "missing", "x" * 300):
        assert personal_ignore_rules(str(tmp_path / name), writable=()) == b""
    assert personal_ignore_rules(str(tmp_path / "no-end"), writable=()) == b"*.log\n"
    assert personal_ignore_rules("rules-in-the-project", writable=()) == b""


@pytest.mark.skipif(os.name == "nt", reason="links need a right there")
def test_a_command_cannot_have_another_file_read_as_the_rules(tmp_path: Path) -> None:
    project = tmp_path / "Έργο"
    project.mkdir()
    (tmp_path / "secret").write_text("secret\n")
    (project / "rules").symlink_to("../secret")
    (project / "folder").symlink_to(tmp_path)
    (tmp_path / "by-link").symlink_to(project / "rules")
    (tmp_path / "elsewhere").symlink_to("secret")
    for name in ("Έργο/rules", "Έργο/folder/secret", "by-link"):
        assert personal_ignore_rules(str(tmp_path / name), writable=[project]) == b"", name
    # A link that no command could make, as people keep for their settings.
    found = personal_ignore_rules(str(tmp_path / "elsewhere"), writable=[project])
    assert found == b"secret\n"


def test_a_folder_named_in_other_letters_is_the_same_folder(tmp_path: Path) -> None:
    project = tmp_path / "Έργο"
    project.mkdir()
    (project / "rules").write_text("secret\n")
    other = tmp_path / "ΈΡΓΟ" / "rules"
    if not other.exists():
        pytest.skip("this disk tells capitals and small letters apart")
    assert personal_ignore_rules(str(other), writable=[project]) == b""


@WHERE
@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs Bubblewrap")
def test_a_commit_of_everything_in_the_sandbox_leaves_them_out(
    home: Path, tmp_path: Path, where: str
) -> None:
    _ignore(home, where)
    with (home / where).open("ab") as handle:
        handle.write("# für alle\n".encode("latin-1"))  # must not cost the person's name
    root = tmp_path / "project"
    (root / "σκουπίδια").mkdir(parents=True)
    (root / "docs").mkdir()
    for name in ("a.txt", ".DS_Store", "σκουπίδια/x", "docs/.DS_Store"):
        (root / name).write_text("x\n", encoding="utf-8")
    # The project's own rules count before the person's.
    (root / "docs" / ".gitignore").write_text("!.DS_Store\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)

    def run(cmd: str) -> str:
        done = BwrapShellRunner().run(root=root, cwd=root, cmd=cmd, timeout_s=30)
        if done.stderr.startswith("bwrap:"):
            pytest.skip("Bubblewrap cannot start here")
        assert done.returncode == 0, done.stderr
        return done.stdout

    run("git add -A && git commit -qm Αρχή")
    assert run("git -c core.quotePath=false ls-files").split() == [
        "a.txt",
        "docs/.DS_Store",
        "docs/.gitignore",
    ]
    assert run("git log -1 --format=%an").strip() == "Zoë"
