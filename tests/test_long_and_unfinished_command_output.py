"""Output of a command is delivered whole and in time, with or without line breaks."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from alysis_code import command_text, terminal_manager
from alysis_code.background_runner import HostBackgroundRunner
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.terminal_manager import TerminalManager
from alysis_code.tools.shell import shell_run


@pytest.fixture
def start(tmp_path: Path):
    manager = TerminalManager(runner=HostBackgroundRunner(), settings=ShellSandboxSettings())

    def run(code: str) -> tuple[TerminalManager, str]:
        (tmp_path / "command.py").write_text(
            f"import sys, time\nout = sys.stdout.buffer\n{code}\n", encoding="utf-8"
        )
        cmd = subprocess.list2cmdline([sys.executable, "command.py"])
        return manager, manager.start(cmd=cmd, cwd=tmp_path, root=tmp_path)

    yield run
    manager.shutdown_all(kill_timeout_s=1)


def _text(snapshot: Any) -> str:
    return "".join(line.text for line in snapshot.lines)


@pytest.mark.parametrize(
    "prompt", ["Continue? [y/N] ", "Συνέχεια; (ν/ο) ", "続行しますか?", "\r45%"]
)
def test_a_question_without_a_line_break_is_seen_while_the_command_waits(
    start, prompt: str
) -> None:
    manager, process_id = start(f"out.write({prompt.encode()!r}); out.flush(); time.sleep(60)")
    snapshot, timed_out = manager.wait_for_output(
        process_id, timeout_s=20, until="output_available"
    )
    assert not timed_out
    assert snapshot.status == "running"
    assert _text(snapshot) == prompt


def test_what_follows_a_delivered_question_is_delivered_once(start) -> None:
    manager, process_id = start(
        "out.write('Όνομα; '.encode()); out.flush(); time.sleep(1.5); out.write(b'ok\\nend\\n')"
    )
    first, _ = manager.wait_for_output(process_id, timeout_s=20, until="output_available")
    last, _ = manager.wait_for_output(
        process_id, since=first.next_seq, timeout_s=20, until="process_exited"
    )
    assert _text(first) == "Όνομα; "
    assert _text(last) == "ok\nend\n"


def test_output_with_no_line_break_at_all_does_not_stall_the_command(start) -> None:
    manager, process_id = start(
        "for _ in range(400): out.write('ώ'.encode() * 50_000)\nout.write(b'THE END')"
    )
    started = time.monotonic()
    snapshot, timed_out = manager.wait_for_output(process_id, timeout_s=30, until="process_exited")
    assert not timed_out, f"still running after {time.monotonic() - started:.0f}s"
    text = _text(snapshot)
    assert text.endswith("ώώώTHE END")
    assert "\ufffd" not in text
    assert snapshot.total_bytes == 400 * 100_000 + 7


def test_a_line_longer_than_the_buffer_keeps_its_end(start) -> None:
    manager, process_id = start("out.write(b'x' * 1_000_000 + b' failed: disk full\\n')")
    snapshot, _ = manager.wait_for_output(process_id, timeout_s=20, until="process_exited")
    assert _text(snapshot).endswith("xxx failed: disk full\n")


def test_background_output_uses_the_console_encoding_like_other_commands(
    start, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(command_text, "legacy_output_encoding", lambda: "cp737")
    manager, process_id = start("out.write('Κατάλογος\\n'.encode('cp737') + 'Αρχείο\\n'.encode())")
    snapshot, _ = manager.wait_for_output(process_id, timeout_s=20, until="process_exited")
    assert _text(snapshot) == "Κατάλογος\nΑρχείο\n"


@pytest.mark.parametrize("character", ["a", "έ", "語", "🦉"])
def test_a_character_still_arriving_is_held_back(character: str) -> None:
    data = b"ok " + character.encode()
    assert terminal_manager._whole_utf8_length(data) == len(data)
    for cut in range(1, len(character.encode())):
        assert terminal_manager._whole_utf8_length(data[:-cut]) == 3


class _Runner:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout

    def run(self, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess("build", 1, self.stdout, "")


def test_long_command_output_keeps_its_end(tmp_path: Path) -> None:
    lines = [f"Βήμα {number}" for number in range(20_000)]
    output = "\n".join([*lines, "ERROR: λείπει το αρχείο"])
    result = shell_run(root=tmp_path, cmd="build", runner=_Runner(output))
    assert result["truncated"] is True
    assert result["stdout"].startswith("Βήμα 0\nΒήμα 1\n")
    assert result["stdout"].endswith("Βήμα 19999\nERROR: λείπει το αρχείο")
    assert "characters omitted" in result["stdout"]
    assert len(result["stdout"]) < 20_100

    short = shell_run(root=tmp_path, cmd="build", runner=_Runner("x" * 20_000))
    assert (short["stdout"], short["truncated"]) == ("x" * 20_000, False)
