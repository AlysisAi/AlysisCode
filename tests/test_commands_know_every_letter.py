"""A sandboxed command reads and shows letters outside English, also without a LANG setting."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from alysis_code.sandbox_runner import BwrapShellRunner, _container_env, _sanitized_env

SETTINGS = ("LANG", "LC_ALL", "LC_CTYPE")


def _set(monkeypatch: pytest.MonkeyPatch, settings: dict[str, str]) -> None:
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"LC_CTYPE": "UTF-8"},
        {"LC_CTYPE": "C.UTF-8"},
        {"LANG": "el_GR.UTF-8"},
        {"LANG": "de_DE.UTF-8", "LC_ALL": "C"},
    ],
)
@pytest.mark.parametrize("clear_env", [True, False])
def test_a_command_gets_the_language_settings_as_they_are(
    monkeypatch: pytest.MonkeyPatch, settings: dict[str, str], clear_env: bool
) -> None:
    _set(monkeypatch, settings)

    env = _sanitized_env(clear_env=clear_env)

    assert {name: env[name] for name in SETTINGS if name in env} == settings


def test_a_container_does_not_get_the_letters_of_this_computer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # "UTF-8" alone is a Mac's name for it, which programs on Linux refuse.
    _set(monkeypatch, {"LC_CTYPE": "UTF-8"})

    assert "LC_CTYPE" not in _container_env(True)


@pytest.mark.skipif(
    not sys.platform.startswith("linux")
    or os.environ.get("ALYSIS_RUN_LINUX_CONTAINMENT_TESTS") != "1"
    or shutil.which("bwrap") is None,
    reason="set ALYSIS_RUN_LINUX_CONTAINMENT_TESTS=1 on a host with Bubblewrap",
)
@pytest.mark.parametrize(("written", "asked"), [("ΤΙΜΗ", "τιμη"), ("ЦЕНА", "цена"), ("É", "é")])
def test_a_search_that_ignores_case_finds_every_letter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, written: str, asked: str
) -> None:
    _set(monkeypatch, {"LC_CTYPE": "C.UTF-8"})
    monkeypatch.setenv("PATH", os.defpath)
    (tmp_path / "a.txt").write_text(f"{written} 1\n", encoding="utf-8")
    runner = BwrapShellRunner(profile="hardened", network="off", clear_env=True)

    def run(command: str) -> tuple[int, str]:
        done = runner.run(root=tmp_path, cwd=tmp_path, cmd=command, timeout_s=30)
        return done.returncode, done.stdout + done.stderr

    assert run(f"grep -i {asked} a.txt") == (0, f"{written} 1\n")
    assert f"/{written}" in run(f"bash -c 'cat < /{written}'")[1]
