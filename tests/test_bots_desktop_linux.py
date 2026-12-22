"""Offline desktop protocol failure tests; real namespaces are qualified in Linux QA."""

from __future__ import annotations

import functools
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

from alysis_code.bots.desktop_linux import DesktopError, OfflineLinuxDesktop
from alysis_code.bots.desktop_worker import Computer, Rejected
from alysis_code.cancellation import CooperativeCancellationError


def test_first_command_receipt_carries_actual_bounded_package_metadata(monkeypatch):
    from types import SimpleNamespace

    from alysis_code.bots import desktop_worker as module

    names = ["図表", "reader-package", "third-package"]
    monkeypatch.setattr(
        module.importlib.metadata,
        "distributions",
        lambda: [SimpleNamespace(metadata={"Name": name}, version="1.2.3") for name in names],
    )
    computer = Computer.__new__(Computer)
    computer.run = lambda args, background=False: {"exit_code": 0, "output": "actual receipt"}
    first = computer.dispatch("run", {"command": "inspect"})
    assert {d["name"] for d in first["software"]["python_distributions"]} == set(names)
    assert first["software"]["complete"] is True
    assert first["output"] == "actual receipt"
    assert "software" not in computer.dispatch("run", {"command": "inspect again"})
    monkeypatch.setattr(
        module.importlib.metadata,
        "distributions",
        lambda: [
            SimpleNamespace(metadata={"Name": "package" + str(i)}, version="v" * 100)
            for i in range(500)
        ],
    )
    bounded = module.software_inventory()
    assert not bounded["complete"] and bounded["distribution_count"] == 500
    assert len(json.dumps(bounded)) < 14000


@pytest.mark.parametrize("chunks", [(b"12\n",), (b"1", b"2", b"\n"), (b"12", b"")])
def test_display_startup_requires_complete_line_before_closing_pipe(monkeypatch, chunks):
    from types import SimpleNamespace

    import alysis_code.bots.desktop_worker as worker_module

    unread = list(chunks)
    closed = []
    monkeypatch.setattr(worker_module.os, "pipe", lambda: (101, 102))
    monkeypatch.setattr(worker_module.os, "close", closed.append)
    monkeypatch.setattr(worker_module.os, "read", lambda *_: unread.pop(0))
    monkeypatch.setattr(worker_module.select, "select", lambda *args: ([101], [], []))

    def start(argv, **kwargs):
        if "openbox" in " ".join(argv):
            # The display's complete record must arrive before launching a client.
            assert not unread and 101 in closed
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setattr(worker_module.subprocess, "Popen", start)
    monkeypatch.setattr(
        worker_module.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=b"0\n"),
    )
    if chunks[-1] == b"":
        with pytest.raises(Rejected, match="did not start"):
            Computer()
    else:
        assert Computer().display == ":12"
    assert not unread and set(closed) == {101, 102}


@pytest.fixture
def pipe_computer():
    computers = []

    def make(script):
        computer = OfflineLinuxDesktop.__new__(OfflineLinuxDesktop)
        computer.owner = "owner"
        computer._closed = computer._cleaned = False
        computer._stop = threading.Event()
        computer._lock = threading.RLock()
        computer._view_lock = threading.Lock()
        computer._buffer = b""
        computer._directory = tempfile.TemporaryDirectory()
        computer._screen_directory = Path(computer._directory.name) / "screen"
        computer._screen_directory.mkdir()
        computer.session_id = uuid4().hex
        computer._process = subprocess.Popen(
            [sys.executable, "-I", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            bufsize=0,
        )
        computers.append(computer)
        return computer

    yield make
    for computer in computers:
        computer.close()


def test_wrong_owner_cannot_send_a_request(pipe_computer):
    computer = pipe_computer("import time; time.sleep(30)")
    with pytest.raises(DesktopError, match="another owner"):
        computer.call("other", "observe", {})
    assert computer.alive()


@pytest.mark.parametrize(
    "response",
    [
        'print(\'{"id":"wrong","result":{}}\', flush=True)',
        "print('x' * 2100000, flush=True)",
        "print('not-json', flush=True)",
        "pass",
    ],
)
def test_bad_transport_retires_the_computer(pipe_computer, response):
    computer = pipe_computer("import sys; sys.stdin.readline(); " + response)
    with pytest.raises((DesktopError, ValueError)):
        computer.call("owner", "observe", {})
    assert not computer.alive() and computer._cleaned


def test_timeout_closes_child_and_cannot_receive_late_success(pipe_computer):
    computer = pipe_computer("import sys,time; sys.stdin.readline(); time.sleep(30)")
    with pytest.raises(DesktopError, match="timed out"):
        computer._request("observe", {}, cancel=lambda: False, timeout=0.1)
    assert computer._process.poll() is not None
    with pytest.raises(DesktopError, match="closed"):
        computer.call("owner", "observe", {})


@pytest.mark.parametrize("cancelled", [False, True])
def test_full_input_pipe_remains_cancellable_and_deadline_bounded(pipe_computer, cancelled):
    computer = pipe_computer("import time; time.sleep(30)")
    descriptor = computer._process.stdin.fileno()
    os.set_blocking(descriptor, False)
    for _ in range(256):
        try:
            os.write(descriptor, b"x" * 8192)
        except BlockingIOError:
            break
    else:
        pytest.fail("Fixture did not fill its actual pipe")
    started = time.monotonic()
    error = CooperativeCancellationError if cancelled else DesktopError
    with pytest.raises(error):
        computer._request(
            "type",
            {"text": "Ω" * 7000},
            timeout=0.2,
            cancel=lambda: cancelled and time.monotonic() - started > 0.05,
        )
    assert time.monotonic() - started < 2
    assert computer._cleaned and not computer.alive()


@pytest.mark.parametrize("fatal", [False, True])
def test_safe_rejection_keeps_session_but_uncertain_executor_failure_retires_it(
    pipe_computer, fatal
):
    script = (
        "import sys,json,time; request=json.loads(sys.stdin.readline()); "
        f"print(json.dumps({{'id':request['id'],'error':'Operation rejected','fatal':{fatal}}}),flush=True); "
        "time.sleep(30)"
    )
    computer = pipe_computer(script)
    with pytest.raises(DesktopError, match="rejected"):
        computer.call("owner", "observe", {})
    assert computer.alive() is not fatal


def test_stop_interrupts_in_flight_operation_and_viewer_never_queues(pipe_computer):
    from alysis_code.bots.screen_channel import ScreenServer

    computer = pipe_computer("import sys,time; sys.stdin.readline(); time.sleep(30)")
    screen = ScreenServer(computer._screen_directory, computer.session_id)
    screen.bind(lambda: b"fresh pixels")
    errors = []

    def run():
        try:
            computer.call("owner", "run", {"command": "sleep 30"})
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.1)
    start = time.monotonic()
    try:
        assert computer.capture() == b"fresh pixels"
        # Only another viewer capture contends; the pending command does not.
        with computer._view_lock:
            with pytest.raises(BlockingIOError, match="already running"):
                computer.capture()
        computer.close()
    finally:
        screen.close()
    thread.join(timeout=2)
    assert time.monotonic() - start < 2
    assert not thread.is_alive() and isinstance(errors[0], CooperativeCancellationError)


def test_focus_area_reads_numeric_fields_without_decoding_other_output(monkeypatch):
    worker = Computer.__new__(Computer)
    worker.env = {}

    def geometry(*args, **kwargs):
        return subprocess.CompletedProcess(
            args, 0, stdout=b"OTHER=\xff\nX=-3\nY=5\nWIDTH=80\nHEIGHT=40\n"
        )

    monkeypatch.setattr(subprocess, "run", geometry)
    assert worker.focus_area() == (0, 5, 77, 45)


@pytest.fixture
def worker():
    worker = Computer.__new__(Computer)
    worker.shared_display = False
    worker.frame = ("frame", time.monotonic(), b"pixels")
    worker.capture = lambda: b"pixels"
    worker.calls = []
    worker.xdo = lambda *args, **kwargs: worker.calls.append((args, kwargs))
    worker.move_pointer = lambda x, y: worker.calls.append(("move", x, y))
    worker.paste_text = lambda text: worker.calls.append(("paste", text))
    worker.observe = lambda: {"frame_id": "new", "png": "image"}
    worker.focus_area = lambda: None  # no front window known: the whole screen counts
    return worker


def test_frame_changes_and_replay_reject_before_desktop_input(worker):
    worker.capture = lambda: b"changed"
    with pytest.raises(Rejected, match="pixels changed"):
        worker.dispatch("click", {"frame_id": "frame", "x": 20, "y": 20})
    assert worker.calls == [] and worker.frame is None
    with pytest.raises(Rejected, match="expired"):
        worker.dispatch("type", {"frame_id": "frame", "text": "Text"})
    assert worker.calls == []


def test_periodic_pixels_must_return_exactly_before_input(worker, monkeypatch):
    pixels = iter([b"blink", b"blink", b"pixels"])
    worker.capture = lambda: next(pixels)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    result = worker.dispatch("click", {"frame_id": "frame", "x": 20, "y": 20})
    assert result["dispatched"] and worker.frame is None


def test_waiting_for_pixels_never_extends_original_frame_age(worker, monkeypatch):
    now = [100.0]
    worker.frame = ("frame", 40.02, b"pixels")
    worker.capture = lambda: b"pixels" if now[0] > 100 else b"blink"
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    with pytest.raises(Rejected, match="pixels changed"):
        worker.dispatch("click", {"frame_id": "frame", "x": 20, "y": 20})
    assert worker.calls == [] and worker.frame is None


class _FakeX11:
    """libX11 for key names, without a display."""

    def __init__(self):
        self.XStringToKeysym = lambda _name: 1


@functools.cache
def _screen(*marks):
    """A desktop-sized screen image with small squares painted at ``marks``."""
    import io

    from PIL import Image

    image = Image.new("RGB", (1280, 800), "white")
    for x, y in marks:
        image.paste((200, 0, 0), (x, y, x + 6, y + 6))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def test_a_change_away_from_where_a_click_acts_does_not_stop_it(worker):
    # The dock's clock ticked at the bottom of the screen after the look; the click is far above.
    worker.frame = ("frame", time.monotonic(), _screen())
    worker.capture = lambda: _screen((1240, 790))
    result = worker.dispatch("click", {"frame_id": "frame", "x": 300, "y": 200})
    assert result["dispatched"] and ("move", 300, 200) in worker.calls


def test_a_change_where_a_click_acts_still_stops_it(worker):
    worker.frame = ("frame", time.monotonic(), _screen())
    worker.capture = lambda: _screen((310, 205))
    with pytest.raises(Rejected, match="pixels changed"):
        worker.dispatch("click", {"frame_id": "frame", "x": 300, "y": 200})
    assert worker.calls == []


@pytest.mark.parametrize("operation", ["key", "type"])
def test_keys_and_text_check_the_front_window_they_go_to(worker, monkeypatch, operation):
    arguments = {"keys": ["Return"]} if operation == "key" else {"text": "Μουσείο Πράδο"}
    monkeypatch.setattr("ctypes.CDLL", lambda _name: _FakeX11())
    worker.focus_area = lambda: (0, 0, 1280, 760)
    # The clock below the front window changed: the key still goes.
    worker.frame = ("frame", time.monotonic(), _screen())
    worker.capture = lambda: _screen((1240, 780))
    assert worker.dispatch(operation, {"frame_id": "frame", **arguments})["dispatched"]
    # A change inside the front window stops it.
    worker.calls.clear()
    worker.frame = ("frame", time.monotonic(), _screen())
    worker.capture = lambda: _screen((640, 400))
    with pytest.raises(Rejected, match="pixels changed"):
        worker.dispatch(operation, {"frame_id": "frame", **arguments})
    assert worker.calls == []


def test_without_a_front_window_to_tell_the_whole_screen_must_match(worker, monkeypatch):
    monkeypatch.setattr("ctypes.CDLL", lambda _name: _FakeX11())
    worker.focus_area = lambda: None
    worker.frame = ("frame", time.monotonic(), _screen())
    worker.capture = lambda: _screen((1240, 780))
    with pytest.raises(Rejected, match="pixels changed"):
        worker.dispatch("key", {"frame_id": "frame", "keys": ["Return"]})
    assert worker.calls == []


@pytest.fixture
def clock(monkeypatch):
    """Time that passes only while the worker waits."""
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    return now


def _showing(worker, *screens):
    """The worker's screen shows ``screens`` one capture after another, over and over."""
    import itertools

    frames = itertools.cycle(screens)
    worker.capture = lambda: next(frames)


def _meter(place, *still):
    """A screen with something that keeps moving just above (300, 200): a mark that sits at
    another ``place`` (0 to 12) at every moment; and marks that hold still at ``still``."""
    return _screen((292 + place, 176), *still)


# Where the moving thing was while the owl looked, and where it is at later moments: never
# in a place the look caught, as with anything that really moves.
LOOKED, LATER = (0, 3, 6, 9, 12), (5, 10, 2, 8)


def test_a_look_notes_where_the_screen_kept_moving(worker, clock):
    _showing(worker, *(_meter(place) for place in LOOKED))
    look = Computer.observe(worker)
    frame_id, moved = worker.moved
    assert frame_id == look["frame_id"] == worker.frame[0]
    left, top, right, bottom = moved.getbbox()
    # Only where the mark was in its samples: nothing of the still screen around it.
    assert 292 <= left and right <= 292 + 12 + 6 and (top, bottom) == (176, 182)
    # A screen that held still while it was looked at has nothing to note.
    _showing(worker, _screen((640, 400)))
    Computer.observe(worker)
    assert worker.moved is None


@pytest.mark.parametrize("operation", ["click", "key", "type"])
def test_a_step_beside_what_keeps_moving_goes(worker, clock, monkeypatch, operation):
    """A video, a sound meter or a spinner never shows the same pixels twice. A step where one
    keeps moving is not held for that: everything that holds still is as the owl saw it."""
    monkeypatch.setattr("ctypes.CDLL", lambda _name: _FakeX11())
    worker.focus_area = lambda: (0, 0, 1280, 760)
    arguments = {
        "click": {"x": 300, "y": 200},
        "key": {"keys": ["Return"]},
        "type": {"text": "Καλημέρα σε όλους"},
    }[operation]
    _showing(worker, *(_meter(place) for place in LOOKED))
    look = Computer.observe(worker)
    # The owl thought for a while; the thing is somewhere else in its movement now.
    _showing(worker, *(_meter(place) for place in LATER))
    began = clock[0]
    result = worker.dispatch(operation, {"frame_id": look["frame_id"], **arguments})
    assert result["dispatched"] and worker.calls
    assert clock[0] - began < 0.11  # two captures tell that it moves: no long wait


@pytest.mark.parametrize(
    ("later", "changed"),
    [
        # Beside the moving thing, where the click acts: a label that changed.
        (LATER, (310, 205)),
        # In the place that moved at the look, where the thing no longer moves.
        ((1, 4), (310, 176)),
    ],
)
def test_a_change_that_holds_still_stops_a_step_also_beside_what_moves(
    worker, clock, later, changed
):
    _showing(worker, *(_meter(place) for place in LOOKED))
    look = Computer.observe(worker)
    # The thing still moves, and something else there is no longer what the owl saw.
    _showing(worker, *(_meter(place, changed) for place in later))
    with pytest.raises(Rejected, match="pixels changed"):
        worker.dispatch("click", {"frame_id": look["frame_id"], "x": 300, "y": 200})
    assert worker.calls == []


def test_what_moved_at_the_look_and_now_holds_still_changed_stops_the_step(worker, clock):
    """A loading placeholder that became a button, a video a dialog now covers: it moved when
    the owl looked, and what is there now holds still and is something else."""
    _showing(worker, *(_meter(place) for place in LOOKED))
    look = Computer.observe(worker)
    _showing(worker, _screen((290, 174), (296, 174), (302, 178)))
    with pytest.raises(Rejected, match="pixels changed"):
        worker.dispatch("click", {"frame_id": look["frame_id"], "x": 300, "y": 200})
    assert worker.calls == []


def test_motion_the_look_did_not_see_stops_the_step_and_a_new_look_lets_it_go(worker, clock):
    # The screen held still while the owl looked; then something there started to move.
    _showing(worker, _meter(0))
    look = Computer.observe(worker)
    _showing(worker, *(_meter(place) for place in LATER))
    with pytest.raises(Rejected, match="pixels changed"):
        worker.dispatch("click", {"frame_id": look["frame_id"], "x": 300, "y": 200})
    assert worker.calls == []
    # The owl looks again, as the refusal says: now the movement is part of what it saw.
    _showing(worker, *(_meter(place) for place in LOOKED))
    look = Computer.observe(worker)
    _showing(worker, *(_meter(place) for place in LATER))
    result = worker.dispatch("click", {"frame_id": look["frame_id"], "x": 300, "y": 200})
    assert result["dispatched"] and ("move", 300, 200) in worker.calls


def test_movement_away_from_where_the_look_saw_it_stops_the_step(worker, clock):
    _showing(worker, *(_meter(place) for place in LOOKED))
    look = Computer.observe(worker)
    # Something else moves now, in another part of what the click acts on.
    _showing(worker, *(_meter(place, (318 + place, 222)) for place in LATER))
    with pytest.raises(Rejected, match="pixels changed"):
        worker.dispatch("click", {"frame_id": look["frame_id"], "x": 300, "y": 200})
    assert worker.calls == []


def test_the_computers_fixed_reason_reaches_the_host_and_quoted_text_does_not(pipe_computer):
    for fixed in (True, False):
        computer = pipe_computer(
            "import json, sys\n"
            "request = json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'id': request['id'], 'error': 'Supply one to four X11 key names.'"
            + (", 'fixed': True" if fixed else "")
            + "}), flush=True)\n"
            "import time; time.sleep(30)"
        )
        with pytest.raises(DesktopError) as refused:
            computer.call("owner", "key", {"keys": []})
        assert refused.value.fixed_reason is fixed
        computer.close()


def test_the_guest_marks_its_own_words_and_never_a_quoted_error():
    import io as _io
    import json as _json
    import sys as _sys

    from alysis_code.bots import desktop_worker

    class Guest:
        processes = ()

        def dispatch(self, operation, _arguments):
            if operation == "check_file_result":
                raise desktop_worker.Quoting("Invalid document: <contents>")
            raise desktop_worker.NotSent("Desktop pixels changed; observe again.")

    replies = []
    for operation in ("click", "check_file_result"):
        stdin = _io.BytesIO(
            (
                _json.dumps({"id": operation, "operation": operation, "arguments": {}}) + "\n"
            ).encode()
        )
        stdout = _io.StringIO()
        old_in, old_out = _sys.stdin, _sys.stdout
        _sys.stdin, _sys.stdout = _io.TextIOWrapper(stdin), stdout
        try:
            desktop_worker.serve(Guest())
        finally:
            _sys.stdin, _sys.stdout = old_in, old_out
        replies.append(_json.loads(stdout.getvalue()))
    assert replies[0]["fixed"] is True and replies[0]["error_type"] == "DesktopNotSent"
    assert "fixed" not in replies[1]


def test_observation_waits_for_actual_focus_paint_without_combining_frames(worker, monkeypatch):
    pixels = iter([b"before", b"after", b"after"])
    worker.capture = lambda: next(pixels)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    observation = Computer.observe(worker)
    assert worker.frame[2] == b"after"
    import base64

    assert base64.b64decode(observation["png"]) == b"after"


def test_coordinate_input_releases_mouse_even_when_press_fails(worker):
    def xdo(*args, **kwargs):
        worker.calls.append(args)
        if args[0] == "mousedown":
            raise RuntimeError("input channel failed")

    worker.xdo = xdo
    with pytest.raises(RuntimeError):
        worker.dispatch("click", {"frame_id": "frame", "x": 20, "y": 20})
    assert worker.calls[-1] == ("mouseup", "1")
    assert worker.frame is None


@pytest.mark.parametrize("operation", ["click", "scroll"])
def test_unconfirmed_pointer_target_rejects_click_or_scroll(worker, monkeypatch, operation):
    worker.env = {}
    worker.move_pointer = Computer.move_pointer.__get__(worker)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, b"X=40\nY=50\n"),
    )
    with pytest.raises(Rejected, match="no click or scroll"):
        worker.dispatch(operation, {"frame_id": "frame", "x": 20, "y": 20, "ticks": 3})
    assert worker.calls == [] and worker.frame is None


def test_post_action_capture_failure_preserves_dispatch_receipt(worker):
    def fail():
        raise RuntimeError("capture failed")

    worker.observe = fail
    result = worker.dispatch("type", {"frame_id": "frame", "text": "Ω — 日本語"})
    assert result == {
        "dispatched": True,
        "verification_required": True,
        "observation_unavailable": True,
    }
    assert worker.calls[0] == ("paste", "Ω — 日本語")


@pytest.mark.parametrize(
    "operation,args",
    [
        ("click", {"x": True, "y": 2}),
        ("click", {"x": 1280, "y": 2}),
        ("click", {"x": 2, "y": -1}),
        ("scroll", {"x": 2, "y": 2, "ticks": 21}),
        ("type", {"text": "\0"}),
        ("type", {"text": "a" * 8001}),
    ],
)
def test_invalid_input_does_not_consume_frame_or_dispatch(worker, operation, args):
    with pytest.raises(Rejected):
        worker.dispatch(operation, {"frame_id": "frame", **args})
    assert worker.frame is not None and worker.calls == []


def test_exit_between_poll_and_signal_is_accepted_only_after_reaping(pipe_computer, monkeypatch):
    computer = pipe_computer("import time; time.sleep(30)")
    kill = os.killpg

    def exit_then_denied(pid, sig):
        kill(pid, sig)
        computer._process.wait(timeout=2)
        raise PermissionError("Process group disappeared")

    with monkeypatch.context() as patch:
        patch.setattr(os, "killpg", exit_then_denied)
        computer.close()
    assert computer._cleaned and computer._process.poll() is not None


def test_denied_signal_with_live_child_retains_cleanup_handles(pipe_computer, monkeypatch):
    computer = pipe_computer("import time; time.sleep(30)")

    def denied(*args):
        raise PermissionError("Synthetic denied signal")

    with monkeypatch.context() as patch:
        patch.setattr(os, "killpg", denied)
        with pytest.raises(DesktopError, match="not confirmed"):
            computer.close()
    assert not computer._cleaned and computer._process.poll() is None
    computer.close()
    assert computer._cleaned and computer._process.poll() is not None


@pytest.mark.parametrize("recovers", [True, False])
def test_window_manager_probe_timeout_keeps_bounded_startup_budget(monkeypatch, recovers):
    from types import SimpleNamespace

    import alysis_code.bots.desktop_worker as module

    now, timeouts = [0.0], []
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(module.os, "pipe", lambda: (101, 102))
    monkeypatch.setattr(module.os, "close", lambda _: None)
    monkeypatch.setattr(module.os, "read", lambda *_: b"12\n")
    monkeypatch.setattr(module.select, "select", lambda *args: ([101], [], []))
    monkeypatch.setattr(
        module.subprocess, "Popen", lambda *a, **k: SimpleNamespace(poll=lambda: None)
    )

    def probe(argv, **kwargs):
        if argv[:2] != ["/usr/bin/xdotool", "get_desktop"]:
            # The wallpaper and the dock come after the window manager is ready;
            # the budget under test is the readiness probe's.
            return SimpleNamespace(returncode=0, stdout=b"")
        timeouts.append(kwargs["timeout"])
        if recovers and len(timeouts) > 1:
            return SimpleNamespace(returncode=0, stdout=b"0\n")
        now[0] += kwargs["timeout"]
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(module.subprocess, "run", probe)
    if recovers:
        assert Computer().display == ":12"
        assert len(timeouts) == 2
    else:
        with pytest.raises(Rejected, match="window manager did not become ready"):
            Computer()
        assert now[0] == 5
        assert len(timeouts) == 5
    assert all(0 < limit <= 1 for limit in timeouts)


def test_truncated_output_preserves_receipt_if_child_already_exited(monkeypatch):
    from types import SimpleNamespace

    import alysis_code.bots.desktop_worker as module

    waited, closed = [], []
    process = SimpleNamespace(
        pid=42,
        returncode=0,
        stdout=SimpleNamespace(fileno=lambda: 101, close=lambda: closed.append(True)),
        poll=lambda: 0,
        wait=lambda **kw: waited.append(kw),
    )
    monkeypatch.setattr(module.subprocess, "Popen", lambda *a, **kw: process)
    monkeypatch.setattr(module.select, "select", lambda *a: ([process.stdout], [], []))
    monkeypatch.setattr(module.os, "read", lambda *a: b"x" * module.MAX_OUTPUT)

    def exited(*args):
        raise ProcessLookupError

    monkeypatch.setattr(module.os, "killpg", exited)
    computer = Computer.__new__(Computer)
    computer.env = {}
    computer.shared_display = False
    result = computer.run({"command": "synthetic bounded output"})
    assert result["exit_code"] == 0 and result["output_truncated"]
    assert len(result["output"]) == module.MAX_OUTPUT
    assert waited == [{"timeout": 3}] and closed == [True]


@pytest.mark.parametrize("running", [True, False])
def test_selective_stop_never_escalates_and_confirms_actual_exit(monkeypatch, running):
    from types import SimpleNamespace

    from alysis_code.bots import desktop_worker as module

    signals = []
    monkeypatch.setattr(module.os, "killpg", lambda pid, sig: signals.append((pid, sig)))

    def wait(timeout):
        raise subprocess.TimeoutExpired("owned helper", timeout)

    computer = Computer.__new__(Computer)
    computer.frame = "prior-frame"
    computer.jobs = {
        "owned": SimpleNamespace(pid=123, poll=lambda: None if running else 0, wait=wait)
    }
    result = computer.dispatch("stop_process", {"process_id": "owned"})
    assert result["running"] is running and result["stopped"] is not running
    assert result["termination_requested"] is running
    assert signals == ([(123, module.signal.SIGTERM)] if running else [])
    assert computer.frame is None
    with pytest.raises(Rejected, match="not found"):
        computer.dispatch("stop_process", {"process_id": "unowned"})


@pytest.mark.parametrize(("error_type", "not_sent"), [("DesktopNotSent", True), (None, False)])
def test_the_workers_word_that_nothing_was_sent_reaches_the_host(
    pipe_computer, error_type, not_sent
):
    from alysis_code.bots.desktop_linux import DesktopNotSent

    extra = f', "error_type": "{error_type}"' if error_type else ""
    computer = pipe_computer(
        "import json, sys\n"
        "request = json.loads(sys.stdin.readline())\n"
        "print(json.dumps({'id': request['id'], 'error': 'Desktop frame expired or was used; "
        "observe again. No input was sent.'" + extra.replace('"', "'") + "}), flush=True)\n"
        "import time; time.sleep(30)"
    )
    with pytest.raises(DesktopError) as refused:
        computer.call("owner", "click", {"x": 1, "y": 1})
    assert isinstance(refused.value, DesktopNotSent) is not_sent
