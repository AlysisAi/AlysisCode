"""Recursive deletes of the project, a folder above it, or the home folder are found."""

from __future__ import annotations

from pathlib import Path

import pytest

from alysis_code.critical_paths import critical_delete_targets


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    home = tmp_path / "home" / "me"
    project = home / "code" / "app"
    (project / "src").mkdir(parents=True)
    return {"home": home.resolve(), "project": project.resolve()}


def _targets(
    command: str, layout: dict[str, Path], *, dialect: str, cwd: Path | None = None
) -> list[Path]:
    return critical_delete_targets(
        command,
        cwd=cwd or layout["project"],
        workspace_root=layout["project"],
        home=layout["home"],
        dialect=dialect,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("dialect", "command", "expected"),
    [
        ("posix", "rm -rf .", "project"),
        ("posix", "rm -rf ./*", "project"),
        ("posix", "rm -r *", "project"),
        ("posix", "rm -rf ..", "code"),
        ("posix", "rm -rf src/..", "project"),
        ("posix", "rm -rf ~", "home"),
        ("posix", "rm -rf $HOME", "home"),
        ("posix", 'rm -rf "${HOME}"', "home"),
        ("posix", "rm -rf ${HOME}", "home"),
        ("posix", "rm -rf ${HOME}/*", "home"),
        ("posix", "cd ${HOME} && rm -rf *", "home"),
        ("posix", "rm -rf ${PWD}/*", "project"),
        ("powershell", "Remove-Item -Recurse -Force ${HOME}", "home"),
        ("powershell", "Remove-Item -Recurse -Force ${env:USERPROFILE}", "home"),
        ("posix", "rm -rf $(pwd)", "project"),
        ("posix", "sudo rm -Rf .", "project"),
        ("posix", "find . -delete", "project"),
        ("posix", "bash -c 'rm -rf ..'", "code"),
        ("cmd", "rd /s /q .", "project"),
        ("cmd", "rmdir /S /Q ..", "code"),
        ("cmd", "del /s /q *", "project"),
        ("cmd", "rd ./S/Q", "project"),
        ("cmd", "del /q/S *", "project"),
        ("cmd", "rd /s /q %USERPROFILE%", "home"),
        ("cmd", 'cmd /c "rd /s /q ."', "project"),
        ("cmd", 'powershell -Command "Remove-Item -Recurse -Force ."', "project"),
        ("powershell", "Remove-Item -Recurse -Force $env:USERPROFILE", "home"),
        ("powershell", "Remove-Item -Path .\\* -Recurse", "project"),
        ("powershell", "ri -r ..", "code"),
        # The folder the delete runs in counts, not the one the command starts in.
        ("posix", "cd .. && rm -rf *", "code"),
        ("posix", "cd src && rm -rf ..", "project"),
        ("powershell", "Set-Location ..; Remove-Item * -Recurse -Force", "code"),
        ("cmd", "cd src & rd /s /q ..", "project"),
        # What stands in front of the command, and what it is handed.
        ("posix", "sudo -u ana rm -rf ~", "home"),
        ("posix", "timeout 5 rm -rf ~", "home"),
        ("posix", "if [ -d Ω ]; then rm -rf ~; fi", "home"),
        ("posix", 'd=~; rm -rf "$d"', "home"),
        ("posix", "find . -mindepth 1 -maxdepth 1 -exec rm -rf {} +", "project"),
        ("cmd", "rd/s/q .", "project"),
        ("cmd", "@rd /s /q .", "project"),
        ("cmd", "if exist Ω rd /s /q .", "project"),
        ("powershell", "Get-ChildItem -Force | Remove-Item -Recurse -Force", "project"),
        ("powershell", "$d = $env:USERPROFILE; Remove-Item $d -Recurse", "home"),
        ("powershell", "Remove-Item -Recurse (Get-Location).Path", "project"),
    ],
)
def test_critical_targets_are_found(layout, dialect, command, expected) -> None:  # type: ignore[no-untyped-def]
    paths = {
        "project": layout["project"],
        "code": layout["project"].parent,
        "home": layout["home"],
    }
    assert paths[expected] in _targets(command, layout, dialect=dialect)


@pytest.mark.parametrize(
    ("dialect", "command"),
    [
        ("posix", "rm -rf build"),
        ("posix", "rm -rf ${HOME}/notes/old"),
        ("posix", "rm -rf ${HOME:-nowhere}x"),
        ("posix", "rm -rf node_modules dist"),
        ("posix", "rm -f ."),
        ("posix", "rm -rf src/*.tmp"),
        ("posix", "find . -name '*.pyc' -delete"),
        ("posix", "echo rm -rf ."),
        ("posix", "rm -rf ../other-project"),
        ("cmd", "rd /s /q build"),
        ("cmd", "rd ."),
        ("powershell", "Remove-Item -Recurse -Force .\\dist"),
        ("powershell", "Get-ChildItem -Recurse ."),
        # The content of a folder inside the project, reached by changing into it.
        ("posix", "cd src && rm -rf *"),
        ("posix", "cd src; rm -rf ./*; cd .."),
        ("cmd", "cd src && del /s /q *"),
        ("powershell", "Set-Location src; Remove-Item * -Recurse"),
        ("powershell", "Get-ChildItem *.log | Remove-Item -Recurse"),
        ("powershell", "Get-ChildItem | ? { $_.Name -like 'Ω*' } | Remove-Item -Recurse"),
        # Text, not a command.
        ("posix", "# rm -rf ~"),
        ("posix", "cat > σημείωση.md <<'E'\nrm -rf ~\nE"),
    ],
)
def test_ordinary_deletes_are_not_critical(layout, dialect, command) -> None:  # type: ignore[no-untyped-def]
    assert _targets(command, layout, dialect=dialect) == []


def test_targets_resolve_against_the_working_folder(layout) -> None:  # type: ignore[no-untyped-def]
    src = layout["project"] / "src"
    assert _targets("rm -rf ..", layout, dialect="posix", cwd=src) == [layout["project"]]
    assert _targets("rm -rf .", layout, dialect="posix", cwd=src) == []


@pytest.mark.parametrize("dialect", ["posix", "cmd", "powershell"])
def test_another_spelling_of_the_project_folder_is_the_project_folder(layout, dialect) -> None:  # type: ignore[no-untyped-def]
    other = Path(str(layout["project"]).upper())
    if dialect == "cmd" and not other.drive:
        pytest.skip("cmd absolute paths require a Windows drive")
    try:
        same = other.samefile(layout["project"])
    except OSError:
        same = False
    if not same:
        pytest.skip("this volume tells letter case apart")
    commands = {
        "posix": f"rm -rf '{other.as_posix()}'",
        "cmd": f'rd /s /q "{other}"',
        "powershell": f"Remove-Item -Recurse -Force '{other}'",
    }
    assert _targets(commands[dialect], layout, dialect=dialect) == [other]


def test_a_loop_of_links_among_the_targets_does_not_hide_the_project(layout) -> None:  # type: ignore[no-untyped-def]
    loop = layout["project"] / "loop"
    loop.symlink_to(loop)
    assert _targets("rm -rf loop .", layout, dialect="posix") == [layout["project"]]
