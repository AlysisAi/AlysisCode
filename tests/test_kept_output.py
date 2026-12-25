"""Endless output must not fill the memory; everything else stays as communicate() has it."""

from __future__ import annotations

import codecs
import os
import random
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from alysis_code import kept_output
from alysis_code.command_text import command_text
from alysis_code.kept_output import KeptStream, keep_output_bounded
from alysis_code.process_reaping import (
    CommandCancelledError,
    ProcessGroupRegistry,
    run_in_tracked_process_group,
)
from alysis_code.tools import shell

_FOREVER = "import sys\nwhile True: sys.stdout.write('Συνέχεια; (ν/ο) ' * 500 + '\\n')"


@pytest.fixture(params=["select", "threads"], autouse=True)
def _way_of_reading(request, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows can only read with threads; run every test that way here too."""
    if request.param == "threads":
        monkeypatch.setattr(kept_output, "os", SimpleNamespace(name="nt", read=os.read))


@pytest.fixture(autouse=True)
def _commands_print_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Windows, Python prints to a pipe in the system's own character set otherwise."""
    monkeypatch.setenv("PYTHONUTF8", "1")


def _start(code: str, **options) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **options,
    )


@pytest.mark.parametrize("text", [True, False])
def test_output_that_fits_is_what_communicate_returns(text: bool) -> None:
    code = (
        "import sys; sys.stdout.buffer.write('ένα\\r\\nδύο\\r三\\n'.encode() * 9000);"
        "sys.stderr.buffer.write(b'Stra\\xdfe\\n'); sys.exit(3)"
    )
    options = command_text() if text else {}
    with _start(code, **options) as plain, _start(code, **options) as kept:
        keep_output_bounded(kept)
        assert kept.communicate(timeout=60) == plain.communicate(timeout=60)
        assert kept.communicate() == plain.communicate()
        assert (kept.returncode, plain.returncode) == (3, 3)


def test_input_reaches_the_command_while_it_prints() -> None:
    code = (
        "import sys; print('x' * 300000); data = sys.stdin.buffer.read();"
        "print(len(data), data[-6:].decode())"
    )
    with _start(code, stdin=subprocess.PIPE) as process:
        keep_output_bounded(process)
        stdout, stderr = process.communicate(b"y" * 3_000_000 + "τέλ".encode(), timeout=60)
    assert stdout.decode().split()[1:] == ["3000006", "τέλ"] and stderr == b""


@pytest.mark.parametrize("seed", range(20))
def test_the_start_and_the_end_are_kept_and_the_rest_is_counted(seed: int) -> None:
    dice = random.Random(seed)
    whole = "".join(dice.choices("aß三😀\n", k=dice.randrange(1, 4000))).encode()
    stream = KeptStream(1000)
    at = 0
    while at < len(whole):
        size = dice.choice([1, 7, 400, 3000])
        stream.add(whole[at : at + size])
        at += size
    value = stream.value()
    assert value == stream.value()
    if len(whole) <= 1000:
        assert value == whole
        return
    start, note, end = value.decode().partition("\n...(")
    count, _, end = end.partition(" bytes omitted)...\n")
    assert note and whole.startswith(start.encode()) and whole.endswith(end.encode())
    assert len(start.encode()) + int(count) + len(end.encode()) == len(whole)
    assert min(len(start.encode()), len(end.encode())) >= 497


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_command_that_never_stops_printing_ends_with_its_time(
    monkeypatch: pytest.MonkeyPatch, stream: str
) -> None:
    monkeypatch.setattr(kept_output, "KEPT_BYTES", 200_000)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_in_tracked_process_group(
            [sys.executable, "-c", _FOREVER.replace("stdout", stream)],
            timeout=2,
            registry=ProcessGroupRegistry(),
        )
    assert time.monotonic() - started < 20
    printed = getattr(raised.value, stream)
    # Only at the very end can a letter be cut, where the command was ended while printing it.
    text = (
        codecs.getincrementaldecoder("utf-8")().decode(printed)
        if isinstance(printed, bytes)
        else printed
    )
    assert text.startswith("Συνέχεια;") and "bytes omitted" in text and "\ufffd" not in text
    assert len(text.encode()) < 201_000


def test_a_stop_ends_a_command_that_never_stops_printing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kept_output, "KEPT_BYTES", 200_000)
    stop = threading.Event()
    threading.Timer(1.5, stop.set).start()
    with pytest.raises(CommandCancelledError) as raised:
        run_in_tracked_process_group(
            [sys.executable, "-c", _FOREVER],
            timeout=120,
            registry=ProcessGroupRegistry(),
            cancel_check=stop.is_set,
        )
    assert "Συνέχεια;" in str(raised.value.stdout) and len(raised.value.stdout) < 201_000


def test_a_command_that_prints_much_and_ends_keeps_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(kept_output, "KEPT_BYTES", 200_000)
    done = run_in_tracked_process_group(
        [sys.executable, "-c", "print('Anfang'); print('ö' * 2_000_000); print('Ende')"],
        timeout=60,
        registry=ProcessGroupRegistry(),
    )
    assert done.returncode == 0
    assert done.stdout.startswith("Anfang\n") and done.stdout.endswith("\nEnde\n")
    assert len(done.stdout.encode()) < 201_000


@pytest.mark.parametrize("beyond", [-1, 0, 1])
@pytest.mark.parametrize("letter", ["x", "λ", "三", "😀"])
def test_output_at_the_limit(monkeypatch: pytest.MonkeyPatch, beyond: int, letter: str) -> None:
    monkeypatch.setattr(kept_output, "KEPT_BYTES", 120_000)
    size = len(letter.encode())
    printed = letter * (120_000 // size - 1) + "." * (size + beyond)
    code = (
        f"import sys; sys.stdout.buffer.write(({letter!r} * {120_000 // size - 1}"
        f" + '.' * {size + beyond}).encode())"
    )
    done = run_in_tracked_process_group(
        [sys.executable, "-c", code], timeout=60, registry=ProcessGroupRegistry()
    )
    assert len(printed.encode()) == 120_000 + beyond
    if beyond <= 0:
        assert done.stdout == printed
        return
    start, _, end = done.stdout.partition("\n...(")
    count, _, end = end.partition(" bytes omitted)...\n")
    assert printed.startswith(start) and printed.endswith(end) and "\ufffd" not in done.stdout
    assert len((start + end).encode()) + int(count) == 120_001


def test_the_error_at_the_end_and_the_exit_code_survive_much_output_on_both_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(kept_output, "KEPT_BYTES", 200_000)
    code = (
        "import sys\n"
        "for n in range(40000):\n"
        "    print('Zeile', n); print('Warnung', n, file=sys.stderr)\n"
        "sys.exit('Fehler: Datei „Übersicht“ fehlt')"
    )
    done = run_in_tracked_process_group(
        [sys.executable, "-c", code], timeout=60, registry=ProcessGroupRegistry()
    )
    assert done.returncode == 1
    assert done.stdout.startswith("Zeile 0\n") and done.stdout.endswith("Zeile 39999\n")
    assert done.stderr.startswith("Warnung 0\n")
    assert done.stderr.endswith("Fehler: Datei „Übersicht“ fehlt\n")
    assert all("bytes omitted" in text for text in (done.stdout, done.stderr))


def test_a_command_that_waits_for_an_answer_ends_with_its_time() -> None:
    with subprocess.Popen(  # an input that stays open and brings nothing
        [sys.executable, "-c", "import time; time.sleep(60)"], stdout=subprocess.PIPE
    ) as silent:
        try:
            with pytest.raises(subprocess.TimeoutExpired) as raised:
                run_in_tracked_process_group(
                    [sys.executable, "-c", "print('¿Seguir?', flush=True); input()"],
                    timeout=2,
                    stdin=silent.stdout,
                    registry=ProcessGroupRegistry(),
                )
        finally:
            silent.kill()
    assert "Seguir?" in str(raised.value.stdout)


def test_the_count_shown_for_endless_output_is_a_lower_limit() -> None:
    assert "\n...(5000 characters omitted)...\n" in shell._truncate("ω" * 25_000)[0]
    longest = "ω" * (kept_output.KEPT_BYTES // 2)
    assert "...(more than " in shell._truncate(longest)[0]
