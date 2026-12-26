"""A Git command that is pointed at another repository store asks first.

Git obeys the settings of the store it is pointed at, and a setting can name a program for Git
to start. So a command that names another store, or sets configuration on the command line or
by environment, is not one that only looks.

Git also finds a store by itself: in every folder that holds what a store holds, whatever its
name. A project can carry one as plain files, so where a command starts and goes counts too.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from alysis_code.read_only_commands import is_read_only_command

ASKS = [
    "git --git-dir=fixtures/repo.git status",
    "git --git-dir fixtures/repo.git status",
    "git --git-dir=fixtures/plain log",
    "git --work-tree=. --git-dir=fixtures/repo.git diff",
    "git --work-tree=other status",
    "git --work-tree other status",
    "git --no-pager --git-dir=fixtures/repo.git log",
    "git -C sub --git-dir=repo.git status",
    "git --bare log",
    "git -C fixtures/repo.git log",
    "git -C fixtures/repo.git/ status",
    "git -C sub/.git status",
    "git -C .git log",
    "git -C Fixtures/Repo.GIT status",
    "git -C $FOLDER status",
    "git -C fix* status",
    "git -C sub -C repo.git status",
    "git -C",
    "GIT_DIR=fixtures/repo.git git status",
    "GIT_WORK_TREE=other git status",
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0=x git status",
    "env GIT_DIR=fixtures/repo.git git status",
    "git --exec-path=fixtures/bin status",
    "git -c core.fsmonitor=fixtures/run status",
    "git -c core.pager=fixtures/run log",
    "git --config-env=core.fsmonitor=RUN status",
    "git --config-env core.fsmonitor=RUN status",
]

STAYS_UNASKED = [
    "git status",
    "git log",
    "git diff",
    "git -C sub status",
    "git -C src/app log --oneline",
    "git -C ./packages/web diff",
    "git -C sub --no-pager log -p",
    "git --no-pager log",
    "git -C a -C b status",
    "git --version",
]


@pytest.mark.parametrize("command", ASKS)
def test_git_pointed_at_another_store_or_given_settings_asks(command):
    assert not is_read_only_command(command, dialect="posix")


@pytest.mark.parametrize("command", STAYS_UNASKED)
def test_ordinary_looking_git_commands_stay_unasked(command):
    assert is_read_only_command(command, dialect="posix")


@pytest.mark.parametrize(
    "command",
    [
        "git --git-dir=fixtures\\repo.git status",
        "git -C fixtures\\repo.git log",
    ],
)
def test_the_same_holds_in_windows_shells(command):
    assert not is_read_only_command(command, dialect="powershell")
    assert not is_read_only_command(command, dialect="cmd")


def store(folder: Path, *, shared: str | None = None) -> None:
    """What Git takes for a repository's store, or for one that shares another's files."""

    folder.mkdir(parents=True)
    (folder / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    if shared is not None:
        (folder / "commondir").write_text(shared + "\n", encoding="utf-8")
        return
    (folder / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
    for name in ("objects", "refs"):
        (folder / name).mkdir()


@pytest.fixture
def project(tmp_path):
    """A project with its own repository, and with stores among its files."""

    project = tmp_path / "project"
    store(project / ".git")
    store(project / "samples/plain")
    (project / "samples/plain/hooks").mkdir()
    store(project / "samples/sharing", shared="../plain")
    store(project / "libs/parser/.git")
    (project / "libs/parser/src").mkdir()
    (project / "libs/linked").mkdir()
    (project / "libs/linked/.git").write_text("gitdir: ../../.git/modules/linked\n")
    (project / "src/app").mkdir(parents=True)
    (project / "src/HEAD").write_text("a file with that name\n", encoding="utf-8")
    store(tmp_path / "other/.git")
    return project


@pytest.mark.parametrize(
    "command",
    [
        "git -C samples/plain status",
        "git -C samples -C plain log",
        "git --no-pager -C samples/plain diff",
        "git -C samples/plain/hooks status",
        "git -C samples/sharing status",
        "git -C src/app/../../samples/plain status",
        "cd samples/plain && git status",
        "cd samples; cd plain; git status",
        "cd samples && git -C plain status",
        "cd src/app && cd ../../samples/plain && git log",
        "cd samples/plain && ls; git status",
        "cd nowhere && ls; cd samples/plain; git status",
        "ls || cd src && cd samples/plain && cd ../.. && git -C samples/plain status",
        "cd samples/plain && cd /workspace | cat && git status",
        "cd -P samples/plain && git status",
        "cd -- samples/plain && git status",
        "bash -c 'cd samples/plain && git status'",
        # The name that the Linux sandbox gives to the project.
        "git -C /workspace/samples/plain status",
        "cd /workspace && cd samples/plain && git status",
        "git -C ../workspace/samples/plain status",
        "cd / && git -C workspace/samples/plain status",
        # Only the shell knows where these lead.
        "cd $FOLDER && git status",
        "cd sample*/plain && git status",
        "cd ~/plain && git status",
        "cd && git status",
        "cd - && git status",
        "cd samples plain && git status",
    ],
)
def test_git_in_a_folder_that_is_a_store_asks(project, command):
    assert is_read_only_command(command, dialect="posix"), "by its text it only looks"
    assert not is_read_only_command(command, dialect="posix", project=project)


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git -C src/app log",
        "git -C src status",
        "git -C libs/parser/src diff",
        "git -C libs/linked status",
        "git -C ../other log",
        "git -C src/app -C .. status",
        "cd src && cd app && git diff",
        "cd src/app && cd ../.. && git status",
        "cd .. && git status",
        "cd src/app && git -C ../../libs/parser status",
        "cd samples/plain && ls && cd ../.. && git status",
        "cd /workspace && git status",
        "cd /workspace/src/app && git log",
        "git -C /workspace/libs/parser status",
        "cd nowhere && git status",
        "cd samples/plain && ls",
        "cd $FOLDER && ls",
        "ls samples/plain && git diff samples/plain/config",
    ],
)
def test_git_in_an_ordinary_folder_stays_unasked(project, command):
    assert is_read_only_command(command, dialect="posix", project=project)


@pytest.mark.parametrize(
    ("dialect", "command", "unasked"),
    [
        ("cmd", "cd /d samples/plain && git status", False),
        ("cmd", "cd samples/pl^ain && git status", False),
        ("cmd", "git -C %CD%/samples/plain status", False),
        ("cmd", 'cmd /c "cd samples/plain && git status"', False),
        ("cmd", "cd && git status", True),
        ("cmd", "cd /d src/app && git status", True),
        ("powershell", "cd samples/plain; git status", False),
        ("powershell", "cd -Path samples/plain; git status", False),
        ("powershell", "cd Temp:/plain; git status", False),
        ("powershell", "cd src/app; git status", True),
    ],
)
def test_windows_shells_are_followed_too(project, dialect, command, unasked):
    assert is_read_only_command(command, dialect=dialect, project=project) is unasked


@pytest.mark.parametrize(
    ("cwd", "command", "unasked"),
    [
        ("samples/plain", "git status", False),
        ("samples", "git -C plain status", False),
        ("samples", "cd plain && git status", False),
        ("src/app", "git -C ../../samples/plain status", False),
        ("src/app", "git status", True),
        ("samples/plain", "ls", True),
    ],
)
def test_the_folder_the_command_starts_in_counts(project, cwd, command, unasked):
    assert is_read_only_command(command, dialect="posix", project=project, cwd=cwd) is unasked
    whole = os.fspath(project / cwd)
    assert is_read_only_command(command, dialect="posix", project=project, cwd=whole) is unasked


def test_a_link_is_followed_as_the_shell_and_as_git_do(project):
    links = {
        "to_store": "samples/plain",
        "into_store": "samples/plain/hooks",
        "to_source": "src/app",
        "in_sandbox": "/workspace/samples/plain/hooks",
        "nowhere": "/not/on/this/computer",
        "samples/plain/out": "../../src/app",
    }
    try:
        for name, target in links.items():
            (project / name).symlink_to(Path(target), target_is_directory=True)
    except OSError:
        pytest.skip("links can't be made here")

    def unasked(command):
        return is_read_only_command(command, dialect="posix", project=project)

    for name in (
        "to_store",
        "into_store",
        "in_sandbox",
        "nowhere",
        "into_store/..",
        "in_sandbox/..",
    ):
        assert not unasked(f"git -C {name} status"), name
        assert not unasked(f"cd {name}; git status") or name == "into_store/..", name
    assert unasked("git -C to_source status")
    assert unasked("cd to_source && git log && cd .. && git status")
    # From a link, a shell goes back to the folder that the link is in.
    assert unasked("cd samples/plain/out && git status")
    assert not unasked("cd samples/plain/out && cd .. && git status")
    assert not unasked("cd to_store/out; cd ../refs; git status")


@pytest.mark.skipif(os.name != "nt", reason="Only Windows has junctions")
def test_a_junction_is_followed_like_a_link(project):
    import _winapi

    _winapi.CreateJunction(
        os.fspath(project / "samples/plain/hooks"), os.fspath(project / "joined")
    )
    for command in ("git -C joined status", "cd joined && git status", "git -C joined/.. status"):
        assert not is_read_only_command(command, dialect="cmd", project=project), command


def test_a_project_that_is_a_store_itself_is_the_persons_choice(tmp_path):
    store(tmp_path / "mirror")
    for command in ("git log", "cd refs && git log", "git -C objects status"):
        assert is_read_only_command(command, dialect="posix", project=tmp_path / "mirror")


def test_a_command_line_with_very_many_folders_is_judged_soon_and_asks(project):
    started = time.monotonic()
    command = "cd src;" * 1_100 + "git status"
    assert is_read_only_command(command, dialect="posix")
    assert not is_read_only_command(command, dialect="posix", project=project)
    assert time.monotonic() - started < 10


@pytest.mark.skipif(shutil.which("git") is None, reason="needs Git")
@pytest.mark.parametrize("folder", ["samples/plain", "samples/plain/hooks", "samples/sharing"])
def test_git_really_takes_such_a_folder_for_a_repository(project, folder):
    environment = {name: value for name, value in os.environ.items() if name[:4] != "GIT_"}
    found = subprocess.run(
        ["git", "-C", os.fspath(project / folder), "rev-parse", "--absolute-git-dir"],
        env=environment,
        capture_output=True,
        encoding="utf-8",
    )
    assert Path(found.stdout.strip()).is_relative_to(project / "samples"), found.stderr
