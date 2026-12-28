"""Git that the engine starts itself never starts a program the project names."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import alysis_code
from alysis_code.git_safe import build_git_cmd, build_git_process_env

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="requires git")

KINDS = ("clean", "smudge", "process")


@pytest.fixture(autouse=True)
def person(tmp_path_factory, monkeypatch):
    """The person's own Git settings, apart from this computer's."""
    settings = tmp_path_factory.mktemp("person") / "gitconfig"
    settings.write_text("[user]\n\tname = Ελένη\n\temail = person@example.invalid\n", "utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    return settings


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _repository(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    # The same bytes on every system: Windows would write its own line ends.
    (root / "σημείωση.txt").write_bytes(b"one\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "first")
    return root


def _settings(command: list[str]) -> dict[str, str]:
    """What the command's ``-c`` options leave in force; the last one wins."""
    return dict(
        value.split("=", 1)
        for option, value in zip(command, command[1:], strict=False)
        if option == "-c"
    )


def _run(root: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        build_git_cmd(root, args), env=build_git_process_env(), capture_output=True, check=False
    )


def _is_off(command: list[str], driver: str) -> bool:
    settings = _settings(command)
    return all(settings.get(f"filter.{driver}.{kind}") == "" for kind in KINDS)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("placed", ["repository", "included", "worktree"])
@pytest.mark.parametrize("args", [["status"], ["diff", "--name-only", "HEAD"], ["add", "-A"]])
def test_a_filter_the_project_names_is_off(tmp_path, kind, placed, args):
    root = _repository(tmp_path / "project")
    key = f"filter.Own.Name.{kind}"
    if placed == "repository":
        _git(root, "config", key, "a-program")
    elif placed == "included":
        (root / "more").write_text(f'[filter "Own.Name"]\n\t{kind} = a-program\n', "utf-8")
        _git(root, "config", "include.path", "../more")
    else:
        _git(root, "config", "extensions.worktreeConfig", "true")
        _git(root, "config", "--worktree", key, "a-program")

    assert _is_off(build_git_cmd(root, args), "Own.Name")


def test_a_filter_the_person_set_up_keeps_working(tmp_path, person):
    root = _repository(tmp_path / "project")
    with person.open("a", encoding="utf-8") as settings:
        settings.write('[filter "lfs"]\n\tclean = git-lfs clean -- %f\n\trequired = true\n')

    assert not any(key.startswith("filter.") for key in _settings(build_git_cmd(root, ["status"])))

    # The same name in the project is the project's program, not the person's.
    _git(root, "config", "filter.lfs.clean", "a-program")
    assert _is_off(build_git_cmd(root, ["status"]), "lfs")


def test_a_filter_of_a_nested_repository_is_off(tmp_path):
    root = _repository(tmp_path / "project")
    inner = _repository(root / "μέσα")
    deepest = _repository(inner / "deep")
    _git(inner, "add", "deep")
    _git(inner, "commit", "-qm", "nested")
    _git(root, "add", "μέσα")
    _git(root, "commit", "-qm", "nested")
    _git(inner, "config", "filter.inner.process", "a-program")
    _git(deepest, "config", "filter.deepest.clean", "a-program")

    below = root / "below"
    below.mkdir()
    for folder in (root, below):
        for args in (["status"], ["add", "--all"]):  # Both look for changes inside it.
            command = build_git_cmd(folder, args)
            assert _is_off(command, "inner") and _is_off(command, "deepest")


@pytest.mark.parametrize("disable_filters", [False, True])
def test_hooks_defined_in_the_configuration_are_off_unless_turned_on(
    tmp_path, person, disable_filters
):
    root = _repository(tmp_path / "project")
    _git(root, "config", "hook.of the project.command", "a-program")
    _git(root, "config", "hook.of the project.event", "post-index-change")
    _git(root, "config", "hook.of the project.enabled", "true")
    with person.open("a", encoding="utf-8") as settings:
        settings.write('[hook "own"]\n\tcommand = a-program\n\tevent = post-index-change\n')
    keys = ("hook.of the project.enabled", "hook.own.enabled")

    off = _settings(build_git_cmd(root, ["status"], disable_filters=disable_filters))
    on = _settings(
        build_git_cmd(
            root,
            ["status"],
            env={**os.environ, "ALYSIS_GIT_HOOKS": "1"},
            disable_filters=disable_filters,
        )
    )

    assert [off.get(key) for key in keys] == ["false", "false"]
    assert not any(key in on for key in keys)


def test_files_with_a_project_filter_are_still_compared(tmp_path):
    root = _repository(tmp_path / "project")
    (root / ".git/info/attributes").write_text("*.txt filter=own\n", encoding="utf-8")
    _git(root, "config", "filter.own.clean", "a-program")
    _git(root, "config", "filter.own.required", "true")
    (root / "σημείωση.txt").write_text("two, longer\n", encoding="utf-8")

    result = _run(root, ["-c", "core.quotepath=false", "status", "--porcelain"])

    assert result.returncode == 0, result.stderr
    assert result.stdout.decode("utf-8") == " M σημείωση.txt\n"


@pytest.mark.parametrize("disable_filters", [False, True])
def test_a_filter_git_cannot_be_told_to_leave_out_stops_the_command(tmp_path, disable_filters):
    root = _repository(tmp_path / "project")
    _git(root, "config", "filter.a=b.clean", "a-program")

    with pytest.raises(OSError, match="not supported"):
        build_git_cmd(root, ["status"], disable_filters=disable_filters)
    assert build_git_cmd(root, ["rev-parse", "HEAD"])[-2:] == ["rev-parse", "HEAD"]


@pytest.mark.parametrize(
    "args", [["diff"], ["show", "HEAD"], ["--no-pager", "-c", "a.b=diff", "log", "-p"]]
)
def test_diffs_start_no_program_of_the_project(tmp_path, args):
    root = _repository(tmp_path / "project")
    marker = tmp_path / "ran"
    program = tmp_path / "program.sh"
    program.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n", encoding="utf-8")
    program.chmod(0o755)
    (root / ".git/info/attributes").write_text("*.txt diff=own\n", encoding="utf-8")
    for key in ("diff.external", "diff.own.command", "diff.own.textconv", "gpg.program"):
        _git(root, "config", key, str(program))
    _git(root, "config", "log.showSignature", "true")
    (root / "σημείωση.txt").write_text("two\n", encoding="utf-8")

    result = _run(root, args)

    assert result.returncode == 0, result.stderr
    assert b"diff --git" in result.stdout
    assert not marker.exists()
    command = build_git_cmd(root, args)
    assert {"--no-ext-diff", "--no-textconv"} <= set(command)


def test_blame_converts_no_text_with_a_program_of_the_project(tmp_path):
    root = _repository(tmp_path / "project")
    marker = tmp_path / "ran"
    program = tmp_path / "program.sh"
    program.write_text(f"#!/bin/sh\necho ran >> '{marker}'\ncat \"$1\"\n", encoding="utf-8")
    program.chmod(0o755)
    (root / ".git/info/attributes").write_text("*.txt diff=own\n", encoding="utf-8")
    _git(root, "config", "diff.own.textconv", str(program))
    args = ["blame", "--line-porcelain", "-L1,1", "--", "σημείωση.txt"]

    result = _run(root, args)

    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith(b"\tone\n")
    assert not marker.exists()
    assert "--no-textconv" in build_git_cmd(root, args)


@pytest.mark.parametrize("args", [["diff"], ["diff", "--cached"], ["show", "HEAD"], ["log", "-p"]])
def test_no_second_diff_runs_inside_a_nested_repository(tmp_path, args):
    root = _repository(tmp_path / "project")
    inner = _repository(root / "inner")
    marker = tmp_path / "ran"
    program = tmp_path / "program.sh"
    program.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n", encoding="utf-8")
    program.chmod(0o755)
    _git(inner, "config", "diff.external", str(program))
    _git(root, "config", "diff.submodule", "diff")
    for step in ("add", "again", "staged", "changed"):
        (inner / "σημείωση.txt").write_text(f"{step}\n", encoding="utf-8")
        _git(inner, "commit", "-qam", step)
        if step != "changed":
            _git(root, "add", "inner")
        if step in ("add", "again"):
            _git(root, "commit", "-qm", step)

    result = _run(root, args)

    assert result.returncode == 0, result.stderr
    # Git names the two commits, not what changed between them.
    assert b"+Subproject commit " in result.stdout
    assert b"Submodule inner" not in result.stdout
    assert not marker.exists()


def test_a_missing_object_is_not_fetched(tmp_path):
    root = _repository(tmp_path / "project")
    blob = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD:σημείωση.txt"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    stored = root / ".git/objects" / blob[:2] / blob[2:]
    stored.chmod(0o600)  # Git writes it read-only, which Windows refuses to delete
    stored.unlink()
    for key, value in {
        "core.repositoryformatversion": "1",
        "extensions.partialClone": "origin",
        "remote.origin.promisor": "true",
        "remote.origin.url": "ssh://example.invalid/project",
        "core.sshCommand": "a-program",
    }.items():
        _git(root, "config", key, value)

    result = _run(root, ["cat-file", "blob", blob])

    assert result.returncode != 0
    assert b"a-program" not in result.stderr and b"cannot run" not in result.stderr


# Places that start Git without the shared command, and why no project decides what runs.
ELSEWHERE = {
    "build_identity.py": "stamps a build of Alysis's own source, and must load by itself",
    "bots/hosted_release.py": "builds a release from Alysis's own source",
    "windows_mxc_candidate_builder.py": "builds a release from Alysis's own source",
    "extensions/install.py": "a new repository that the install itself makes",
    "skills/install.py": "a new repository that the install itself makes",
    "skills/workbench.py": "a new repository that the install itself makes",
    "git_safe.py": "the shared command",
}


def test_every_git_the_engine_starts_uses_the_shared_command():
    """A new ``["git", …]`` belongs in ``build_git_cmd`` or ``ask_git``."""
    source = Path(alysis_code.__file__).parent
    found = set()
    for path in source.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "git" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.List) or len(node.elts) < 2:
                continue
            first = node.elts[0]
            if isinstance(first, ast.Call) and first.args:  # host_program("git")
                first = first.args[0]
            if isinstance(first, ast.Constant) and first.value in {"git", "git.exe"}:
                found.add(path.relative_to(source).as_posix())
    assert found <= set(ELSEWHERE), sorted(found - set(ELSEWHERE))


def test_the_environment_of_every_git_forbids_the_network():
    env = build_git_process_env({**os.environ, "GIT_ALLOW_PROTOCOL": "ssh"})
    assert env["GIT_ALLOW_PROTOCOL"] == "none"
    assert env["GIT_NO_LAZY_FETCH"] == "1"
