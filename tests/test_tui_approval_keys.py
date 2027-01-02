"""The approval card's keys are ordinary letters, and the message box stays open behind it.

A key answers the card only when it stands alone. Letters that are part of a sentence, typed
before the card opened or over it, belong to the message box and decide nothing.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from alysis_code.approval_scope import exact_command_scope
from alysis_code.cli_impl.tui import app as app_module
from alysis_code.cli_impl.tui.app import _render_approval_rows, _status_line_fragments
from alysis_code.cli_impl.tui.state import TuiState
from alysis_code.surface import NestedSubagentSurface
from alysis_code.surface.types import ApprovalRequest

# How close together two keys belong to one run of typing. Each test picks the value that puts
# its keys far on one side of it, so a busy machine cannot turn one case into the other.
QUICK = 0.1
SLOW = 3.0
ESC = "\x1b"


def _command_request(**changes) -> ApprovalRequest:
    command = "touch made.txt"
    fields = {
        "kind": "shell_run",
        "reason": "r",
        "preview": command,
        "command": command,
        "allow_for_session_scope": exact_command_scope(command, kind="shell_run"),
        **changes,
    }
    return ApprovalRequest(**fields)


def _card(
    monkeypatch, steps, *, pause: float, request: ApprovalRequest | None = None, helpers: int = 0
):
    """Open a card in the real TUI, play ``steps`` on the keyboard and report the outcome.

    A string is one burst of typing, a number a wait. ``decision`` is None when the steps left
    the card open; ``sent`` is what Enter then sends from the message box. With ``helpers`` that
    many of them ask, one after the other, and ``later`` holds the answers after the first.
    """
    monkeypatch.setattr(app_module, "_TYPING_PAUSE_SECONDS", pause)
    shown, answered, sent = threading.Event(), threading.Event(), threading.Event()
    seen = SimpleNamespace(decision=None, later=[], sent=[])

    class Session:
        def __init__(self, surface):
            self.surface = surface

        def run_turn(self, text, *, cancellation_token=None):
            self.surface.on_user_message(text)
            if text != "go":
                seen.sent.append(text)
                sent.set()
                return 0
            ask = self.surface._approval_ui

            def ask_and_say_so(asked):
                # The message box counts as just typed in until the pause has passed.
                threading.Timer(pause + 0.4, shown.set).start()
                return ask(asked)

            self.surface._approval_ui = ask_and_say_so
            if not helpers:
                seen.decision = self.surface.request_approval(request or _command_request())
                answered.set()
                return 0
            # A helper works in a thread of its own and hands its questions to the turn's surface.
            nested = NestedSubagentSurface(
                self.surface, subagent_name="explore", subagent_mode="readonly"
            )
            with ThreadPoolExecutor(max_workers=1) as helper:
                asked = helper.submit(nested.request_approval, _command_request())
                seen.decision = asked.result()
                for _ in range(helpers - 1):
                    # Answers a card that should not have opened, so that the test ends.
                    say_no = threading.Timer(3, pipe.send_text, ["n"])
                    say_no.start()
                    asked = helper.submit(nested.request_approval, _command_request())
                    seen.later.append(asked.result())
                    say_no.cancel()
            answered.set()
            return 0

        def close(self):
            pass

    with create_pipe_input() as pipe:

        def person():
            if shown.wait(30):
                for step in steps:
                    if isinstance(step, str):
                        pipe.send_text(step)
                    else:
                        time.sleep(step)
                # Esc counts once no Alt+letter or arrow key can follow from it.
                if not answered.wait(15 if ESC in steps or helpers else 1.5):
                    # Stopping the turn closes the card whatever was typed.
                    pipe.send_text("\x03")
                    answered.wait(30)
                    seen.decision = None
                time.sleep(0.5)
                pipe.send_text("\r")
                sent.wait(1.5)
            pipe.send_text("\x15/exit\r")

        keyboard = threading.Thread(target=person, daemon=True)
        keyboard.start()
        pipe.send_text("go\r")
        app_module.run_tui(
            TuiState(model_name="m", username="u"),
            owl_color=False,
            input=pipe,
            output=DummyOutput(),
            session_builder=Session,
        )
        keyboard.join(30)
    return seen


@pytest.mark.parametrize(
    ("key", "allow", "always"),
    [("y", True, False), ("a", True, True), ("n", False, False), (ESC, False, False)],
)
def test_a_key_on_its_own_answers_the_card(monkeypatch, key, allow, always):
    seen = _card(monkeypatch, [key], pause=QUICK)

    assert (seen.decision.allow, seen.decision.allow_for_session) == (allow, always)
    assert seen.sent == []


@pytest.mark.parametrize(
    "sentence",
    ["yes but not here", "and also", "no wait", "do it later", "ναι, αλλά όχι εδώ", "安装"],
)
def test_a_sentence_over_the_card_is_text_and_decides_nothing(monkeypatch, sentence):
    seen = _card(monkeypatch, [sentence], pause=QUICK)

    assert seen.decision is None
    assert seen.sent == [sentence]


def test_letters_typed_one_by_one_are_still_a_sentence(monkeypatch):
    steps = [part for letter in "any" for part in (letter, 0.05)]
    seen = _card(monkeypatch, steps, pause=SLOW)

    assert seen.decision is None
    assert seen.sent == ["any"]


def test_a_key_after_a_pause_answers_and_keeps_the_typed_text(monkeypatch):
    seen = _card(monkeypatch, ["and also", 1.0, "y"], pause=QUICK)

    assert seen.decision.allow is True
    assert seen.sent == ["and also"]


def test_enter_confirms_a_key_at_once(monkeypatch):
    seen = _card(monkeypatch, ["y\r"], pause=SLOW)

    assert seen.decision.allow is True
    assert seen.sent == []


@pytest.mark.parametrize("typed", ["and also", "ναι, αλλά όχι εδώ"])
def test_esc_refuses_over_typed_text_and_keeps_the_typed_text(monkeypatch, typed):
    seen = _card(monkeypatch, [typed, 0.2, ESC], pause=SLOW)

    assert seen.decision.allow is False
    assert seen.sent == [typed]


def test_the_line_below_an_open_card_names_the_keys_that_work():
    def line(**state):
        return "".join(text for _style, text in _status_line_fragments(running=True, **state))

    assert line(approval_open=True).strip() == "Esc to say no - Ctrl+C to interrupt"
    # Enter neither steers nor queues while a card is open.
    assert line(approval_open=True, input_pending=True) == line(approval_open=True)
    assert line(approval_open=True, queued_count=2) == line(approval_open=True)


def test_enter_decides_nothing_alone(monkeypatch):
    seen = _card(monkeypatch, ["\r"], pause=QUICK)

    assert seen.decision is None
    assert seen.sent == []


def test_stopping_the_turn_right_after_a_key_wins(monkeypatch):
    seen = _card(monkeypatch, ["y\x03"], pause=QUICK)

    assert seen.decision.allow is False
    # The turn was stopped, and nobody said no to the command.
    assert seen.decision.status == "cancelled:cancelled_by_user"


def test_stopping_the_turn_at_a_helpers_card_is_no_refusal(monkeypatch):
    seen = _card(monkeypatch, ["\x03"], pause=QUICK, helpers=2)

    # The second helper asked when the turn was already stopped: no card opened for it.
    for decision in (seen.decision, *seen.later):
        assert decision.allow is False
        assert decision.status == "cancelled:cancelled_by_user"


def test_always_is_offered_only_when_it_can_stick(monkeypatch):
    one_off = _command_request(allow_for_session_scope=None)

    def keys(request):
        rows = _render_approval_rows(request, 70)
        return "".join(text for row in rows for _style, text in row)

    assert "[a]" in keys(_command_request())
    assert "[a]" not in keys(one_off)
    assert "[y]" in keys(one_off) and "[n]" in keys(one_off)

    seen = _card(monkeypatch, ["a"], pause=QUICK, request=one_off)
    assert seen.decision is None
    assert seen.sent == ["a"]


def test_the_card_says_where_and_why_in_the_persons_words():
    request = _command_request(reason="review mode requires confirmation for shell commands")

    rows = _render_approval_rows(request, 90, folder="~/projects/shop")
    text = "\n".join("".join(part for _style, part in row) for row in rows)

    assert "touch made.txt" in text
    assert "~/projects/shop" in text
    assert "Ask first" in text and "review mode" not in text
