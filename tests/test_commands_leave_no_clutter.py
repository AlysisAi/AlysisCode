"""A small Python check leaves nothing beside the person's own files."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from alysis_code.process_basics import COMMAND_ENV_DEFAULTS
from alysis_code.sandbox_runner import BwrapShellRunner, HostShellRunner

_CHECK = "from τιμές import σύνολο; print(σύνολο(2, 3))"


def _files(root: Path) -> list[str]:
    return sorted(path.name for path in root.rglob("*"))


@pytest.mark.skipif(os.name == "nt", reason="the command is written for a POSIX shell")
def test_a_check_on_this_computer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    (tmp_path / "τιμές.py").write_text("def σύνολο(a, b):\n    return a + b\n", encoding="utf-8")
    cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(_CHECK)}"
    result = HostShellRunner().run(root=tmp_path, cwd=tmp_path, cmd=cmd, timeout_s=30)
    assert result.stdout.strip() == "5"
    assert _files(tmp_path) == ["τιμές.py"]


def test_python_writes_every_letter_on_a_computer_of_another_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What Windows does by itself for a pipe; here the computer's language is named."""
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.setenv("PYTHONUTF8", "0")
    monkeypatch.setenv("PYTHONCOERCECLOCALE", "0")
    monkeypatch.setenv("LC_ALL", "C")
    (tmp_path / "show.py").write_text("print('Ζωή, 東京, łódź')\n", encoding="utf-8")
    python = subprocess.list2cmdline([sys.executable])
    result = HostShellRunner().run(
        root=tmp_path, cwd=tmp_path, cmd=f"{python} show.py", timeout_s=30
    )
    assert result.stdout.strip() == "Ζωή, 東京, łódź", result.stderr


@pytest.mark.skipif(
    not sys.platform.startswith("linux")
    or os.environ.get("ALYSIS_RUN_LINUX_CONTAINMENT_TESTS") != "1"
    or shutil.which("bwrap") is None,
    reason="set ALYSIS_RUN_LINUX_CONTAINMENT_TESTS=1 on a host with Bubblewrap",
)
def test_a_check_in_the_sandbox_of_linux(tmp_path: Path) -> None:
    (tmp_path / "τιμές.py").write_text("def σύνολο(a, b):\n    return a + b\n", encoding="utf-8")
    runner = BwrapShellRunner()
    cmd = f"python3 -c {shlex.quote(_CHECK)}"
    result = runner.run(root=tmp_path, cwd=tmp_path, cmd=cmd, timeout_s=30)
    assert result.stdout.strip() == "5", result.stderr
    assert "__pycache__" not in _files(tmp_path)
    # The other defaults reach a command in there too.
    names = " ".join(f'"${name}"' for name in COMMAND_ENV_DEFAULTS)
    result = runner.run(root=tmp_path, cwd=tmp_path, cmd=f"echo {names}", timeout_s=30)
    assert result.stdout.split() == list(COMMAND_ENV_DEFAULTS.values())
