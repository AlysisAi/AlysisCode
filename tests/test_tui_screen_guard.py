"""Nothing but the full-screen view may write to the terminal while the view is open."""

from __future__ import annotations

import ast
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

import alysis_code.cli_impl.tui as tui_package
from alysis_code.cli_impl.tui.screen_guard import terminal_reserved_for_screen

if os.name != "posix":  # pragma: no cover - a pseudo-terminal needs POSIX
    pytest.skip("needs a pseudo-terminal", allow_module_level=True)

import pty
import select


class _Terminal:
    """A pseudo-terminal standing in for the person's, installed as ``sys.stderr``.

    Entered inside the test body: pytest puts its own error stream back between a
    fixture and the body, and a test of that stream would prove nothing.
    """

    def __enter__(self) -> _Terminal:
        self._master, slave = pty.openpty()
        self._stream = os.fdopen(slave, "w", encoding="utf-8", buffering=1)
        self._previous, sys.stderr = sys.stderr, self._stream
        return self

    def __exit__(self, *_exc: object) -> None:
        sys.stderr = self._previous
        self._stream.close()
        os.close(self._master)

    def shown(self) -> str:
        data = b""
        while select.select([self._master], [], [], 0.2)[0]:
            data += os.read(self._master, 65536)
        return data.decode("utf-8")


def _unconfigured_logger() -> logging.Logger:
    logger = logging.getLogger("tests.screen_guard.unconfigured")
    logger.handlers.clear()
    logger.propagate = False  # no handler anywhere: Python's last resort writes to stderr
    return logger


def _log() -> None:
    _unconfigured_logger().warning("stray: Δεν βρέθηκε ο φάκελος")


def _print() -> None:
    print("stray: printed 警告", file=sys.stderr)


def _native_write() -> None:
    os.write(sys.stderr.fileno(), "stray: écrit\n".encode())


def _child_process() -> None:
    subprocess.run(
        [sys.executable, "-c", "import sys; sys.stderr.write('stray: child')"],
        stderr=sys.stderr,
        check=True,
    )


@pytest.mark.parametrize(
    "write", [_log, _print, _native_write, _child_process], ids=lambda f: f.__name__
)
def test_stray_output_goes_to_the_log_and_never_to_the_open_view(write, tmp_path: Path) -> None:
    log = tmp_path / "logs" / "terminal.log"
    with _Terminal() as terminal:
        write()
        assert "stray:" in terminal.shown(), "the source must reach an unguarded terminal"

        with terminal_reserved_for_screen(log):
            write()
            assert terminal.shown() == ""
        assert "stray:" in log.read_text(encoding="utf-8")
        assert log.stat().st_mode & 0o077 == 0

        write()
        assert "stray:" in terminal.shown(), "the stream must come back when the view closes"


def test_the_terminal_comes_back_when_the_view_fails(tmp_path: Path) -> None:
    with _Terminal() as terminal:
        with pytest.raises(RuntimeError), terminal_reserved_for_screen(tmp_path / "terminal.log"):
            raise RuntimeError("the view failed")
        _print()
        assert "stray: printed" in terminal.shown()


def test_an_unusable_log_still_keeps_the_view_clean(tmp_path: Path) -> None:
    blocked = tmp_path / "a-file"
    blocked.write_text("not a folder")
    with _Terminal() as terminal:
        with terminal_reserved_for_screen(blocked / "logs" / "terminal.log"):
            _print()
            assert terminal.shown() == ""
        _print()
        assert "stray: printed" in terminal.shown()


def test_a_stream_the_person_redirected_stays_where_they_sent_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chosen = tmp_path / "errors.txt"
    log = tmp_path / "terminal.log"
    with chosen.open("w", encoding="utf-8") as stream:
        monkeypatch.setattr(sys, "stderr", stream)
        with terminal_reserved_for_screen(log):
            _print()
    assert "stray: printed" in chosen.read_text(encoding="utf-8")
    assert not log.exists() or "stray" not in log.read_text(encoding="utf-8")


def test_the_log_stays_bounded(tmp_path: Path) -> None:
    log = tmp_path / "terminal.log"
    log.write_bytes(b"x" * 1_000_001)
    with _Terminal(), terminal_reserved_for_screen(log):
        _print()
    assert log.stat().st_size < 1_000
    assert (tmp_path / "terminal.previous.log").stat().st_size == 1_000_001


def test_every_full_screen_view_runs_under_the_guard() -> None:
    """A new full-screen view that forgets the guard would bring the garbled screen back."""

    def guarded_runs(tree: ast.AST) -> set[int]:
        return {
            node.lineno
            for block in ast.walk(tree)
            if isinstance(block, ast.With)
            and any(
                isinstance(item.context_expr, ast.Call)
                and getattr(item.context_expr.func, "id", "") == "terminal_reserved_for_screen"
                for item in block.items
            )
            for node in ast.walk(block)
            if isinstance(node, ast.Call)
        }

    views = 0
    for path in Path(tui_package.__file__).parent.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        full_screen = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and any(
                k.arg == "full_screen" and getattr(k.value, "value", None) is True
                for k in node.keywords
            )
        ]
        runs = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"run", "run_async"}
            and getattr(node.func.value, "id", "") == "app"
        ]
        views += len(full_screen)
        if full_screen:
            assert len(runs) == len(full_screen), path.name
            assert set(runs) <= guarded_runs(tree), path.name
    assert views >= 4
