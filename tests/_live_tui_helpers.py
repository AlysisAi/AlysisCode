"""Shared test helper: type into a running TUI and wait for what the keys lead to.

The TUI reads its keys on its own thread and runs turns on others. A key that was sent has
therefore changed nothing yet, and a turn that returned has not yet handed the composer back.
A test waits for each of these with :class:`LiveTui`, never for an amount of time.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

# Every wait returns as soon as its state appears; the bound only ends a failure. Keep it
# generous: the TUI parses synthetic keys slowly on a busy machine (parallel CI workers).
STATE_TIMEOUT = 30.0

_MARKER = "¤"


class LiveTui:
    """The running TUI as a test's feeder thread sees it."""

    def __init__(self, pipe: Any) -> None:
        self._pipe = pipe
        self._turn_threads: list[threading.Thread] = []
        self.application: Any = None
        self.composer: Any = None

    def send_text(self, text: str) -> None:
        self._pipe.send_text(text)

    @property
    def focused_buffer(self) -> Any:
        """The text field that gets the keys; None in a menu that has none."""
        return self.application.layout.current_buffer

    def wait_until(self, reached: Callable[[], Any], what: str) -> None:
        deadline = time.monotonic() + STATE_TIMEOUT
        while not reached():
            assert time.monotonic() < deadline, f"the TUI never got to: {what}"
            time.sleep(0.01)

    def wait_until_keys_handled(self) -> None:
        """Wait until every key sent so far has been handled, also one that must do nothing.

        Keys are handled in order, so a character typed after them shows up once they are done.
        Not for a lone Esc: the next character would turn it into an Alt key.
        """
        self.send_text(_MARKER)
        self.wait_until(self._marker_shown, "the marker typed after the test's keys")
        self.send_text("\x7f")
        self.wait_until(lambda: not self._marker_shown(), "that marker's removal")

    def _marker_shown(self) -> bool:
        buffer = self.focused_buffer
        return buffer is not None and _MARKER in buffer.text

    def wait_for_turns(self, count: int) -> None:
        """Wait until ``count`` background turns are over and the composer is free again."""
        self.wait_until(lambda: len(self._turn_threads) >= count, f"the end of turn {count}")
        # The last thing a turn's thread does is to ask the UI to take the turn back. Until the
        # UI has done so, "/exit" would be refused as typed in the middle of a turn.
        thread = self._turn_threads[count - 1]
        thread.join(timeout=STATE_TIMEOUT)
        assert not thread.is_alive(), f"the thread of turn {count} never ended"
        taken_back = threading.Event()
        self.application.loop.call_soon_threadsafe(taken_back.set)
        assert taken_back.wait(timeout=STATE_TIMEOUT), f"the UI never took turn {count} back"

    def _turn_completed(self) -> None:
        self._turn_threads.append(threading.current_thread())


def run_live_tui(
    feed: Callable[[LiveTui], None], *, state: Any = None, **run_tui_options: Any
) -> tuple[Any, list[tuple[str, str]]]:
    """Run the TUI while ``feed`` types into it from another thread.

    A feeder that fails, or whose keys do not end the TUI, closes the input. That ends the TUI
    whatever has focus, so the test reports the feeder's error instead of waiting forever.
    """
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from alysis_code.cli_impl.tui import app as app_module
    from alysis_code.cli_impl.tui.state import TuiState

    build_application = app_module.Application
    built = threading.Event()
    ended = threading.Event()
    feed_errors: list[BaseException] = []

    with create_pipe_input() as pipe, pytest.MonkeyPatch.context() as patch:
        tui = LiveTui(pipe)

        def capture_application(*args: Any, **kwargs: Any) -> Any:
            application = build_application(*args, **kwargs)
            tui.application = application
            tui.composer = application.layout.current_buffer
            built.set()
            return application

        def run_feed() -> None:
            try:
                tui.wait_until(lambda: built.is_set() or ended.is_set(), "a built application")
                if not built.is_set():
                    return  # run_tui failed before that; its own error is the one to report
                feed(tui)
                tui.wait_until(ended.is_set, "its end after the last key")
            except BaseException as exc:  # noqa: BLE001 - reported by the test's own thread
                feed_errors.append(exc)
                pipe.close()

        patch.setattr(app_module, "Application", capture_application)
        feeder = threading.Thread(target=run_feed, daemon=True)
        feeder.start()
        try:
            result, transcript = app_module.run_tui(
                state or TuiState(model_name="test-model", username="tester"),
                owl_color=False,
                input=pipe,
                output=DummyOutput(),
                on_turn_complete=tui._turn_completed,
                **run_tui_options,
            )
        except EOFError:
            if not feed_errors:
                raise
        finally:
            ended.set()
            feeder.join(timeout=STATE_TIMEOUT)

    if feed_errors:
        raise feed_errors[0]
    assert not feeder.is_alive()
    return result, transcript
