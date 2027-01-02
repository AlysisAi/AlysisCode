"""A slow computer must not end a step that is still getting somewhere."""

from __future__ import annotations

import subprocess
import sys
import threading
import time

import psutil
import pytest

from alysis_code.patient_wait import (
    PatientLimit,
    PatientTimeout,
    ProgressWatch,
    WorkDone,
    patiently,
    process_tree_work,
    reporting_progress_to,
    stopping_with,
)
from alysis_code.process_reaping import (
    CommandCancelledError,
    communicate_until_cancelled,
    run_in_tracked_process_group,
    run_patiently,
)


def _watch(work, *, until: float, step: float = 0.1, limit=PatientLimit(30, 300)):
    """Drive a watch over ``work(seconds since the start)``; when and why it stopped the step."""
    now = 0.0
    watch = ProgressWatch(limit, lambda: work(now), clock=lambda: now)
    while now < until:
        now += step
        why = watch.verdict()
        if why is not None:
            return now, why
    return None


def test_a_step_that_barely_gets_the_processor_goes_on():
    # A twentieth of one core: 1.5 s of work done every 30 s.
    assert _watch(lambda t: WorkDone(cpu_s=t / 20), until=290) is None


@pytest.mark.parametrize(
    "work",
    [
        lambda t: WorkDone(cpu_s=0.01, transferred=int(t) * 4096),
        lambda t: WorkDone(cpu_s=0.01, page_faults=int(t) * 40),
        lambda t: WorkDone(cpu_s=0.01, processes=int(t / 20)),
    ],
    ids=["disk", "paging", "new-processes"],
)
def test_work_that_is_not_processor_time_counts(work):
    assert _watch(work, until=290) is None


@pytest.mark.parametrize("polling", [0.0, 0.002], ids=["asleep", "polling"])
def test_a_stuck_step_is_stopped_after_the_quiet_time(polling):
    # It worked for five seconds and then waited for something that never came.
    stopped, why = _watch(
        lambda t: WorkDone(cpu_s=min(t, 5) + polling * t, transferred=int(min(t, 5)) * 100),
        until=200,
    )
    assert 34 <= stopped <= 41
    assert "no progress for 30 seconds" in why


def test_a_step_that_gets_somewhere_tells_who_waits_for_the_whole_job():
    told = []
    with reporting_progress_to(lambda: told.append(True)):
        _watch(lambda t: WorkDone(cpu_s=min(t, 20)), until=60, limit=PatientLimit(30, 300))
        while_working = len(told)
        _watch(lambda t: WorkDone(cpu_s=0.0), until=25)
    assert while_working >= 8
    assert len(told) == while_working + 1  # The first look has nothing to compare with.


def test_an_endless_loop_ends_when_it_always_did():
    stopped, why = _watch(lambda t: WorkDone(cpu_s=t), until=200)
    assert 30 <= stopped <= 33
    assert "processor time" in why


def test_work_that_may_need_more_processor_time_gets_it():
    stopped, why = _watch(
        lambda t: WorkDone(cpu_s=t), until=200, limit=PatientLimit(10, 120, busy_s=60)
    )
    assert 60 <= stopped <= 62
    assert "60 seconds of processor time" in why


def test_more_threads_than_cores_do_not_shorten_the_limit():
    stopped, _ = _watch(lambda t: WorkDone(cpu_s=16 * t), until=200)
    assert stopped >= 30


def test_work_of_processes_that_ended_still_counts_towards_the_limit():
    # A new helper every ten seconds, each using a full core: the total never adds up
    # in the processes that are alive, and the step must still end.
    stopped, why = _watch(lambda t: WorkDone(cpu_s=t % 10, processes=int(t // 10)), until=200)
    assert stopped < 60 and "processor time" in why


def test_unmeasurable_work_gets_the_plain_limit():
    def refuse(_now):
        raise psutil.AccessDenied(1)

    stopped, why = _watch(refuse, until=200)
    assert 30 <= stopped <= 33 and "no progress" in why


def test_time_the_computer_slept_is_not_called_quiet():
    times = iter((0.0, 3.0, 6.0, 900.0))
    watch = ProgressWatch(
        PatientLimit(30, 300), lambda: WorkDone(cpu_s=0.1), clock=lambda: next(times)
    )
    assert [watch.verdict() for _ in range(3)] == [None, None, None]


_SLOW = (
    "import sys, time\nfor _ in range(8):\n sum(range(400_000)); time.sleep(0.4)\nprint('τέλος')"
)
_STUCK = "import time; print('started', flush=True); time.sleep(60)"


def _spawn(code):
    return subprocess.Popen(
        [sys.executable, "-X", "utf8", "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


@pytest.mark.parametrize("nested", [False, True], ids=["itself", "a-child"])
def test_a_slow_program_is_waited_for_and_a_stuck_one_is_not(monkeypatch, nested):
    # Any use of the processor counts here, so the test needs little of it.
    monkeypatch.setattr("alysis_code.patient_wait._WORKED_CPU_S", 0.005)
    limit = PatientLimit(quiet_s=1.5, longest_s=60)

    def program(code):
        if not nested:
            return code
        return f"import subprocess, sys; subprocess.run([sys.executable, '-X', 'utf8', '-c', {code!r}])"

    with patiently(limit):
        out, _ = communicate_until_cancelled(
            _spawn(program(_SLOW)), timeout=60, cancel_check=lambda: False
        )
    assert out.decode().strip() == "τέλος"
    child = _spawn(program(_STUCK))
    started = time.monotonic()
    try:
        with patiently(limit), pytest.raises(PatientTimeout, match="no progress"):
            communicate_until_cancelled(child, timeout=60, cancel_check=lambda: False)
    finally:
        for process in (*psutil.Process(child.pid).children(recursive=True), child):
            process.kill()
        # On Windows the error itself holds no output: it comes with the end of the program.
        out, _ = child.communicate(timeout=10)
    assert time.monotonic() - started < 30
    assert out.strip() == b"started"


def test_without_a_patient_limit_a_command_keeps_its_own_timeout():
    child = _spawn(_SLOW)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        communicate_until_cancelled(child, timeout=0.5, cancel_check=lambda: False)
    child.kill()
    child.communicate(timeout=10)
    assert not isinstance(caught.value, PatientTimeout) and caught.value.timeout == 0.5


def test_the_longest_time_ends_even_steady_work():
    # The quiet time is out of reach: how much of the processor the program gets doesn't matter.
    with pytest.raises(PatientTimeout, match="the longest it may take"):
        run_patiently(
            [sys.executable, "-c", _SLOW.replace("range(8)", "range(500)")],
            limit=PatientLimit(quiet_s=60, longest_s=3),
        )


def test_a_question_to_a_helper_program_ends_with_the_command_that_needs_it():
    pressed = threading.Event()
    threading.Timer(0.5, pressed.set).start()
    before = {child.pid for child in psutil.Process().children(recursive=True)}
    started = time.monotonic()
    with stopping_with(pressed.is_set), pytest.raises(CommandCancelledError):
        run_patiently([sys.executable, "-c", _STUCK], limit=PatientLimit(30, 60))
    assert time.monotonic() - started < 10
    assert {child.pid for child in psutil.Process().children(recursive=True)} <= before


def test_run_patiently_returns_what_the_program_said():
    done = run_patiently(
        [
            sys.executable,
            "-c",
            "import sys; print('ok'); print('no', file=sys.stderr); sys.exit(3)",
        ],
        limit=PatientLimit(30, 60),
    )
    assert (done.returncode, done.stdout.strip(), done.stderr.strip()) == (3, b"ok", b"no")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_a_stopped_worker_has_ended_with_its_children_before_the_wait_returns(tmp_path):
    late = tmp_path / "late.txt"
    child = f"import time; time.sleep(4); open({str(late)!r}, 'w').write('x')"
    code = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}])\ntime.sleep(60)"
    )
    with patiently(PatientLimit(1.5, 30)), pytest.raises(PatientTimeout) as caught:
        run_in_tracked_process_group([sys.executable, "-c", code], cancel_check=lambda: False)
    assert caught.value.cleanup_pending is False
    time.sleep(4.5)
    assert not late.exists()


def test_work_is_measured_for_the_whole_tree():
    child = _spawn(
        "import subprocess, sys; subprocess.run([sys.executable, '-c', "
        "'import time\\nwhile time.process_time() < 0.5: pass\\ntime.sleep(60)'])"
    )
    try:
        deadline = time.monotonic() + 60
        while (work := process_tree_work(child.pid)).cpu_s < 0.3:
            assert time.monotonic() < deadline
            time.sleep(0.1)
        # On Windows the python.exe of a virtual environment is one process more, which starts it.
        tree = [child.pid, *(process.pid for process in psutil.Process(child.pid).children(True))]
        assert len(work.processes) == len(tree) >= 2
    finally:
        for process in (*psutil.Process(child.pid).children(recursive=True), child):
            process.kill()
        child.communicate(timeout=10)


def test_a_program_gets_all_of_a_long_input_however_late_it_takes_it():
    # More than a pipe holds, and taken long after the first look at Stop.
    program = (
        "import sys, time; time.sleep(1); data = sys.stdin.buffer.read(); "
        "sys.stdout.buffer.write(data[::-1])"
    )
    sent = bytes(range(256)) * 8_000

    done = run_patiently([sys.executable, "-c", program], limit=PatientLimit(10, 60), input=sent)

    assert (done.returncode, done.stdout) == (0, sent[::-1])


def test_a_program_that_is_stopped_at_the_first_look_gets_no_input():
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    with pytest.raises(CommandCancelledError):
        communicate_until_cancelled(child, timeout=60, cancel_check=lambda: True, input=b"do this")
    received, _ = child.communicate(timeout=60)
    assert received.strip() == b""


def test_a_program_that_ends_without_taking_its_input_is_no_failure():
    done = run_patiently(
        [sys.executable, "-c", "print('done')"], limit=PatientLimit(10, 60), input=b"x" * 2_000_000
    )

    assert (done.returncode, done.stdout.strip()) == (0, b"done")
