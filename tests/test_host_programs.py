"""Programs Alysis starts itself never come from the folder it happens to run in."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

import pytest

import alysis_code
import alysis_code.host_programs as host_programs


def _program(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"")
    return path


@pytest.fixture
def windows(monkeypatch, tmp_path):
    """Windows' rules, with the current folder a project that holds programs of its own."""
    monkeypatch.setattr(host_programs, "_IS_WINDOWS", True)
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    project = tmp_path / "έργο"
    for name in ("git.exe", "taskkill.exe"):
        _program(project, name)
        _program(project / "bin", name)
    monkeypatch.chdir(project)
    return tmp_path


def test_a_program_comes_from_windows_or_path_and_not_from_the_current_folder(windows, monkeypatch):
    system = _program(windows / "Windows" / "System32", "taskkill.exe")
    git = _program(windows / "Program Files" / "Git", "git.exe")
    _program(git.parent, "taskkill.exe")
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "bin", f'"{git.parent}"']))

    assert host_programs.host_program("git") == str(git)
    assert host_programs.host_program("taskkill") == str(system)


def test_a_missing_program_is_not_looked_for_in_the_current_folder(windows, monkeypatch):
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(windows / "nothing")]))

    found = Path(host_programs.host_program("git.exe"))

    assert found.is_absolute() and found.name == "git.exe" and not found.exists()


def test_other_systems_look_the_name_up_themselves(monkeypatch):
    monkeypatch.setattr(host_programs, "_IS_WINDOWS", False)
    assert host_programs.host_program("git") == "git"


# Tools for building Alysis itself, run by its developers in its own source folder.
_BUILD_TOOLS = {"hosted_release.py", "build_identity.py", "windows_mxc_candidate_builder.py"}
_STARTS = re.compile(
    r"""(?<!_run_git\()(?<!run_installer_git\()(?<!Literal)\[\s*["'](git|rg|taskkill|powershell)(\.exe)?["'],"""
)


def test_no_program_is_started_by_its_bare_name():
    """The installers name Git too, and `run_installer_git` finds it for them."""
    source = Path(host_programs.__file__).parent
    bare = [
        f"{path.relative_to(source).as_posix()}: {match[0]}"
        for path in sorted(source.rglob("*.py"))
        if path.name not in _BUILD_TOOLS
        for match in _STARTS.finditer(path.read_text(encoding="utf-8"))
    ]

    assert bare == []


def test_windows_programs_are_started_by_their_full_path():
    """A new ``["taskkill", …]`` belongs in ``[host_program("taskkill"), …]``."""
    source = Path(alysis_code.__file__).parent
    bare = {
        (path.relative_to(source).as_posix(), node.elts[0].value)
        for path in source.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.List)
        and len(node.elts) > 1
        and isinstance(node.elts[0], ast.Constant)
        and node.elts[0].value in {"rg", "taskkill", "powershell", "powershell.exe"}
    }
    assert not bare
