"""On Linux a sandboxed command reaches the project by its own path, not only as /workspace."""

from __future__ import annotations

import os
import shlex
import shutil
import sys
from pathlib import Path

import pytest

from alysis_code.sandbox_runner import BwrapShellRunner, _link_at_own_path

ROOT = Path("/home/μαρία/Έργα/μαγαζί 1")
LINK = ["--symlink", "/workspace", str(ROOT)]


def test_the_link_is_left_out_only_where_it_could_not_be_made() -> None:
    base = ["bwrap", "--bind", str(ROOT), "/workspace", "--tmpfs", "/tmp"]

    assert _link_at_own_path(base, ROOT) == LINK
    assert _link_at_own_path([*base, "--dir", "/home/μαρία"], ROOT) == LINK
    assert _link_at_own_path([*base, "--ro-bind", "/home/μαρία/x", "/home/μαρία/x"], ROOT) == LINK
    for inside in (["--ro-bind", "/v", f"{ROOT}/.venv"], ["--dir", f"{ROOT}/bin"]):
        assert _link_at_own_path([*base, *inside], ROOT) == []
    for around in (["--ro-bind", "/home/μαρία", "/home/μαρία"], ["--bind", "/v", str(ROOT)]):
        assert _link_at_own_path([*base, *around], ROOT) == []


@pytest.mark.skipif(
    not sys.platform.startswith("linux")
    or os.environ.get("ALYSIS_RUN_LINUX_CONTAINMENT_TESTS") != "1"
    or shutil.which("bwrap") is None,
    reason="set ALYSIS_RUN_LINUX_CONTAINMENT_TESTS=1 on a host with Bubblewrap",
)
@pytest.mark.parametrize("name", ["shop", "μαγαζί 1", "店 '2'"])
def test_a_command_can_name_the_project_by_its_own_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    monkeypatch.setenv("PATH", os.defpath)
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    (root / "a.txt").write_text("here\n", encoding="utf-8")
    (tmp_path / "private.txt").write_text("not for commands\n", encoding="utf-8")
    runner = BwrapShellRunner(profile="hardened", network="off", clear_env=True)
    own = shlex.quote(str(root))

    def run(command: str) -> tuple[int, str]:
        done = runner.run(root=root, cwd=root, cmd=command, timeout_s=30)
        return done.returncode, done.stdout

    assert run(f"cd {own} && cat a.txt && echo new > {own}/b.txt") == (0, "here\n")
    assert (root / "b.txt").read_text(encoding="utf-8") == "new\n"
    # What is closed at /workspace is closed here too, and nothing beside the project shows.
    assert run(f"echo x > {own}/.git/config")[0] != 0
    assert run(f"ls -A {shlex.quote(str(tmp_path))}") == (0, f"{name}\n")
    assert run(f"cat {shlex.quote(str(tmp_path / 'private.txt'))}")[0] != 0
