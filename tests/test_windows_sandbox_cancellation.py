"""Windows runner cancellation contract using a bounded trusted host helper.

The fixture speaks the runner's stdin protocol, but does not invoke native
containment. Original native job/descendant cancellation needs installed tests.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from alysis_code import command_text
from alysis_code import windows_mxc as mxc
from alysis_code import windows_sandbox as native
from alysis_code.process_reaping import (
    CommandCancelledError,
    CommandCleanupError,
    PreparationTimeout,
)
from alysis_code.sandbox_runner import LazyShellRunner
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.tools.shell import ShellError, shell_run
from alysis_code.windows_mxc import WindowsMxcRunner

_HELPER = """
import json, os, pathlib, sys, time
request = json.load(sys.stdin)
assert request['nonce'] == 'request-sent-once'
sys.stdout.buffer.write('partial caf\\u00e9\\n'.encode('utf-8'))
sys.stdout.buffer.flush()
sys.stderr.buffer.write(b'partial stderr \\x87\\n')
sys.stderr.buffer.flush()
pathlib.Path('ready').write_text(str(os.getpid()))
if request['cmd'] == 'unacknowledged-exit':
    sys.exit(125)
events = request.get('lifecycle')
if events:
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.SetEvent.argtypes = [wintypes.HANDLE]
    kernel.SetEvent.restype = wintypes.BOOL
    until = time.monotonic() + (0.25 if request['cmd'] == 'complete' else 30)
    while time.monotonic() < until:
        status = kernel.WaitForSingleObject(events['cancel'], 10)
        if status == 0xffffffff:
            raise ctypes.WinError(ctypes.get_last_error())
        if status == 0:
            if not kernel.SetEvent(events['complete']):
                raise ctypes.WinError(ctypes.get_last_error())
            sys.exit(125)
    if not kernel.SetEvent(events['complete']):
        raise ctypes.WinError(ctypes.get_last_error())
else:
    time.sleep(0.25 if request['cmd'] == 'complete' else 30)
sys.stdout.buffer.write(b'complete\\n')
sys.stdout.buffer.flush()
"""


@pytest.fixture(params=[native.WindowsNativeRunner, WindowsMxcRunner], ids=["native", "mxc"])
def runner(request, monkeypatch: pytest.MonkeyPatch):
    runner_type = request.param

    def prepare(self, *, root, cwd, cmd):
        # A Windows venv launcher spawns another process. Private duplicated
        # handles must reach this fixture itself, just like the real native exe.
        executable = getattr(sys, "_base_executable", None) or sys.executable
        return [executable, "-u", "-c", _HELPER], json.dumps(
            {"nonce": "request-sent-once", "cmd": cmd}
        ).encode()

    monkeypatch.setattr(runner_type, "_prepare", prepare)
    # Bytes that aren't UTF-8 are read in the console's code page, which differs by
    # computer. Here it is the Greek one, where the helper's 0x87 is a letter.
    monkeypatch.setattr(command_text, "legacy_output_encoding", lambda: "cp737")
    # This portable fixture exercises the helper stdin/cancellation protocol.
    # Writable MXC additionally owns native Windows Git reservation handles,
    # which are outside this synthetic helper's contract.
    return runner_type(ShellSandboxSettings(filesystem_access="read-only"))


@pytest.fixture
def processes(monkeypatch: pytest.MonkeyPatch):
    original = subprocess.Popen
    spawned = []

    def spawn(*args, **kwargs):
        child = original(*args, **kwargs)
        spawned.append(child)
        return child

    monkeypatch.setattr(native.subprocess, "Popen", spawn)
    yield spawned
    for child in spawned:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=5)


def test_sliced_wait_sends_one_complete_request_and_keeps_output(runner, processes, tmp_path):
    result = runner.run(
        root=tmp_path, cwd=tmp_path, cmd="complete", timeout_s=5, cancel_check=lambda: False
    )
    assert result.returncode == 0
    assert result.stdout == "partial caf\u00e9\ncomplete\n"
    assert result.stderr == "partial stderr \u0398\n"
    assert len(processes) == 1 and processes[0].poll() == 0
    assert int((tmp_path / "ready").read_text()) == processes[0].pid


def test_lazy_runner_cancellation_reports_decoded_partial_output(runner, processes, tmp_path):
    with pytest.raises(ShellError) as caught:
        shell_run(
            root=tmp_path,
            cmd="wait",
            runner=LazyShellRunner(lambda: runner),
            timeout_s=5,
            cancel_check=lambda: (tmp_path / "ready").exists(),
        )
    payload = caught.value.result_payload
    assert payload is not None and payload["cancelled"] is True
    assert payload["cmd"] == "wait"
    assert payload["stdout"] == "partial caf\u00e9\n"
    assert payload["stderr"] == "partial stderr \u0398\n"
    assert isinstance(caught.value.__cause__, CommandCancelledError)
    assert caught.value.__cause__.cmd == "wait"
    assert len(processes) == 1 and processes[0].poll() is not None


def _limit_counts_from_ready(monkeypatch, runner, folder):
    """A short limit must not depend on how fast this computer starts the helper."""
    monkeypatch.setattr(type(runner), "_begun_file", lambda self: folder / "ready")


def test_timeout_with_cancellation_enabled_reaps_helper_and_keeps_output(
    runner, processes, tmp_path, monkeypatch
):
    _limit_counts_from_ready(monkeypatch, runner, tmp_path)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        runner.run(root=tmp_path, cwd=tmp_path, cmd="wait", timeout_s=1, cancel_check=lambda: False)
    assert caught.value.timeout == 1
    assert caught.value.stdout == "partial caf\u00e9\n"
    assert caught.value.stderr == "partial stderr \u0398\n"
    assert len(processes) == 1 and processes[0].poll() is not None


def test_callback_exception_reaps_the_original_helper(runner, processes, tmp_path):
    class ProbeFailed(Exception):
        pass

    def check():
        if (tmp_path / "ready").exists():
            raise ProbeFailed("cancel probe failed")
        return False

    with pytest.raises(ProbeFailed, match="cancel probe failed"):
        runner.run(root=tmp_path, cwd=tmp_path, cmd="wait", timeout_s=5, cancel_check=check)
    assert len(processes) == 1 and processes[0].poll() is not None


class _SlowHelper(WindowsMxcRunner):
    """MXC with a stand-in helper that needs a while before the shell reaches the command.

    Like the real one it has other processes beside it before that: Windows starts a
    console host for it at once. They are no sign that the command runs.
    """

    def __init__(self, setup_s, command, scratch):
        super().__init__(ShellSandboxSettings(filesystem_access="workspace-write"))
        self.scratch = scratch
        python = getattr(sys, "_base_executable", None) or sys.executable
        script = (
            "import pathlib, subprocess, sys, time\nsys.stdin.buffer.read()\n"
            # Ends with this helper, whose end closes its input.
            "beside = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'],"
            " stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"time.sleep({setup_s})\npathlib.Path({str(scratch / 'begun')!r}).touch()\n{command}\n"
        )
        self.argv = [python, "-u", "-c", script]

    def _prepare(self, **_):
        return self.argv, b"{}"

    def _execution_context(self, argv, request):
        return "stand-in"

    def run(self, **kwargs):
        # The scratch folder is made here; the leases on the project are not the subject.
        token = mxc._command_scratch.set(self.scratch)
        try:
            return native.WindowsNativeRunner.run(self, **kwargs)
        finally:
            mxc._command_scratch.reset(token)


@pytest.fixture
def slow_helper(tmp_path):
    scratch = tmp_path / "πρόχειρα"
    scratch.mkdir()
    return lambda setup_s, command: _SlowHelper(setup_s, command, scratch)


@pytest.mark.parametrize("cancel_check", [None, lambda: False], ids=["plain", "stoppable"])
def test_setting_up_the_sandbox_does_not_use_up_the_commands_time(
    slow_helper, tmp_path, cancel_check
):
    runner = slow_helper(5, "time.sleep(0.5); print(ascii('έτοιμο'))")
    result = runner.run(
        root=tmp_path, cwd=tmp_path, cmd="slow start", timeout_s=4, cancel_check=cancel_check
    )
    assert result.returncode == 0 and result.stdout.strip() == ascii("έτοιμο")


def test_a_silent_command_still_ends_at_its_own_limit(slow_helper, processes, tmp_path):
    runner = slow_helper(2, "time.sleep(60)")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        runner.run(root=tmp_path, cwd=tmp_path, cmd="silent", timeout_s=2)
    assert not isinstance(caught.value, PreparationTimeout) and caught.value.timeout == 2
    assert time.monotonic() - started < 25
    assert processes[0].poll() is not None


def test_a_sandbox_that_never_gets_ready_ends_and_says_so(
    slow_helper, processes, monkeypatch, tmp_path
):
    runner = slow_helper(60, "pass")
    monkeypatch.setattr(native, "_SANDBOX_SETUP_S", 3)
    with pytest.raises(ShellError, match="may not have run"):
        shell_run(root=tmp_path, cmd="never", runner=LazyShellRunner(lambda: runner), timeout_s=1)
    assert processes[0].poll() is not None


def test_stop_works_while_the_sandbox_is_set_up(slow_helper, processes, tmp_path):
    runner = slow_helper(60, "open('ran', 'w')")
    stop_at = time.monotonic() + 2
    with pytest.raises(CommandCancelledError):
        runner.run(
            root=tmp_path,
            cwd=tmp_path,
            cmd="stopped",
            timeout_s=30,
            cancel_check=lambda: time.monotonic() >= stop_at,
        )
    assert time.monotonic() - stop_at < 15
    assert processes[0].poll() is not None and not (tmp_path / "ran").exists()


@pytest.mark.skipif(os.name != "nt", reason="requires Windows job accounting")
@pytest.mark.parametrize(
    "descendant,counts_available", [(False, True), (True, True), (True, False)]
)
def test_file_worker_timeout_observes_owned_job_before_drain(
    tmp_path, processes, monkeypatch, descendant, counts_available
):
    from alysis_code._windows_sandbox_job import WindowsSandboxJob

    executable = getattr(sys, "_base_executable", None) or sys.executable
    script = "import subprocess, sys, time\nsys.stdin.buffer.read()\n"
    if descendant:
        script += (
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "print('private fixture output', flush=True)\n"
        )
    script += "time.sleep(30)"
    runner = WindowsMxcRunner(ShellSandboxSettings(filesystem_access="read-only"))
    argv = [executable, "-u", "-c", script]
    monkeypatch.setattr(runner, "_prepare", lambda **kwargs: (argv, b"{}"))
    if not counts_available:
        original = WindowsSandboxJob.process_counts
        calls = 0

        def counts(job):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("accounting unavailable")
            return original(job)

        monkeypatch.setattr(WindowsSandboxJob, "process_counts", counts)

    with pytest.raises(subprocess.TimeoutExpired) as caught:
        runner.run_file_worker(
            root=tmp_path, arguments=["private request"], timeout_s=3, cancel_check=lambda: False
        )
    error = caught.value
    assert error.cmd == argv and error.timeout == 3
    assert error.stdout == ("private fixture output\r\n" if descendant else "")
    assert "private" not in str(error)
    assert "File operation outcome unknown" in str(error)
    assert ("before cleanup" in str(error)) is counts_available
    if counts_available:
        # Windows may add a console host of its own to the job, so there can be more.
        total, active = error.job_counts
        assert total == active >= (2 if descendant else 1)
    assert len(processes) == 1 and processes[0].poll() is not None


def test_cancellation_before_first_request_write_never_starts_work(runner, processes, tmp_path):
    checks = 0

    def cancel():
        nonlocal checks
        checks += 1
        return checks == 3

    with pytest.raises(CommandCancelledError):
        runner.run(root=tmp_path, cwd=tmp_path, cmd="wait", timeout_s=5, cancel_check=cancel)
    assert not (tmp_path / "ready").exists()
    assert len(processes) == 1 and processes[0].poll() is not None


@pytest.mark.parametrize("before_prepare", [True, False], ids=["before-prepare", "before-spawn"])
def test_already_cancelled_command_never_launches(
    runner, processes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before_prepare: bool
):
    prepared = []
    original_prepare = type(runner)._prepare

    def prepare(self, **kwargs):
        prepared.append(True)
        return original_prepare(self, **kwargs)

    monkeypatch.setattr(type(runner), "_prepare", prepare)
    with pytest.raises(CommandCancelledError) as caught:
        runner.run(
            root=tmp_path,
            cwd=tmp_path,
            cmd="must not execute",
            timeout_s=5,
            cancel_check=lambda: before_prepare or bool(prepared),
        )
    assert caught.value.cmd == "must not execute"
    assert bool(prepared) is not before_prepare
    assert processes == []


@pytest.mark.skipif(os.name != "nt", reason="Windows lifetime job contract")
def test_job_assignment_failure_never_delivers_the_workload(
    runner, processes, tmp_path, monkeypatch
):
    if runner._uses_native_lifecycle():
        pytest.skip("Native cancellation uses private events; covered separately")
    from alysis_code import _windows_sandbox_job as jobs

    class UnavailableJob:
        def __init__(self, process):
            raise OSError("synthetic assignment failure")

    monkeypatch.setattr(jobs, "WindowsSandboxJob", UnavailableJob)
    with pytest.raises(OSError, match="synthetic assignment failure"):
        runner.run(root=tmp_path, cwd=tmp_path, cmd="wait", timeout_s=5)
    assert not (tmp_path / "ready").exists()
    assert len(processes) == 1 and processes[0].poll() is not None


@pytest.mark.skipif(os.name != "nt", reason="Windows lifetime job contract")
def test_failed_drain_reaps_helper_without_acknowledging_cancellation(
    runner, processes, tmp_path, monkeypatch
):
    from alysis_code import _windows_sandbox_job as jobs

    class FailedDrainJob(jobs.WindowsSandboxJob):
        def terminate_and_drain(self):
            raise OSError("synthetic observation failure")

    if runner._uses_native_lifecycle():
        from alysis_code._windows_native_lifecycle import WindowsNativeLifecycle

        def fail_verify(self):
            raise OSError("synthetic observation failure")

        monkeypatch.setattr(WindowsNativeLifecycle, "verify", fail_verify)
    else:
        monkeypatch.setattr(jobs, "WindowsSandboxJob", FailedDrainJob)
    with pytest.raises(CommandCleanupError, match="cleanup could not be confirmed") as caught:
        runner.run(
            root=tmp_path,
            cwd=tmp_path,
            cmd="wait",
            timeout_s=5,
            cancel_check=lambda: (tmp_path / "ready").exists(),
        )
    assert isinstance(caught.value.__cause__, OSError)
    assert caught.value.stdout == "partial caf\u00e9\n"
    assert caught.value.stderr == "partial stderr \u0398\n"
    assert len(processes) == 1 and processes[0].poll() is not None


@pytest.mark.skipif(os.name != "nt", reason="Windows native private event protocol")
def test_native_helper_exit_without_completion_signal_is_not_cleanup_proof(
    runner, processes, tmp_path
):
    if not runner._uses_native_lifecycle():
        pytest.skip("MXC uses the engine-owned observer job")
    with pytest.raises(CommandCleanupError) as caught:
        runner.run(root=tmp_path, cwd=tmp_path, cmd="unacknowledged-exit", timeout_s=5)
    assert caught.value.stdout == "partial caf\u00e9\n"
    assert caught.value.stderr == "partial stderr \u0398\n"
    assert len(processes) == 1 and processes[0].poll() == 125


@pytest.mark.skipif(os.name != "nt", reason="Windows native private event protocol")
def test_native_lifecycle_setup_failure_never_delivers_the_workload(
    runner, processes, tmp_path, monkeypatch
):
    if not runner._uses_native_lifecycle():
        pytest.skip("MXC uses the engine-owned observer job")
    from alysis_code._windows_native_lifecycle import WindowsNativeLifecycle

    def unavailable(self, process, request):
        raise OSError("synthetic lifecycle setup failure")

    monkeypatch.setattr(WindowsNativeLifecycle, "__init__", unavailable)
    with pytest.raises(OSError, match="synthetic lifecycle setup failure"):
        runner.run(root=tmp_path, cwd=tmp_path, cmd="wait", timeout_s=5)
    assert not (tmp_path / "ready").exists()
    assert len(processes) == 1 and processes[0].poll() is not None


@pytest.mark.skipif(os.name != "nt", reason="Windows lifetime job contract")
@pytest.mark.parametrize("timeout", [False, True], ids=["cancelled", "timed-out"])
def test_failed_drain_surfaces_output_without_acknowledging_cleanup(
    runner, processes, tmp_path, monkeypatch, timeout
):
    from alysis_code import _windows_sandbox_job as jobs

    class FailedDrainJob(jobs.WindowsSandboxJob):
        def terminate_and_drain(self):
            raise OSError("synthetic observation failure")

    if runner._uses_native_lifecycle():
        from alysis_code._windows_native_lifecycle import WindowsNativeLifecycle

        def fail_verify(self):
            raise OSError("synthetic observation failure")

        monkeypatch.setattr(WindowsNativeLifecycle, "verify", fail_verify)
    else:
        monkeypatch.setattr(jobs, "WindowsSandboxJob", FailedDrainJob)
    _limit_counts_from_ready(monkeypatch, runner, tmp_path)
    with pytest.raises(ShellError) as caught:
        shell_run(
            root=tmp_path,
            cmd="wait",
            runner=LazyShellRunner(lambda: runner),
            timeout_s=1 if timeout else 5,
            cancel_check=lambda: not timeout and (tmp_path / "ready").exists(),
        )
    payload = caught.value.result_payload
    assert payload is not None
    assert payload["cancelled"] is False and payload["cleanup_confirmed"] is False
    assert "cleanup could not be confirmed" in payload["error"]
    assert payload["stdout"] == "partial caf\u00e9\n"
    assert payload["stderr"] == "partial stderr \u0398\n"
    assert payload["cmd"] == "wait"
    assert payload["cwd"] == str(tmp_path.resolve())
    assert isinstance(caught.value.__cause__, CommandCleanupError)
    assert isinstance(caught.value.__cause__.__cause__, OSError)
    assert len(processes) == 1 and processes[0].poll() is not None


@pytest.mark.parametrize("command", ["python -c pass", "python3 -c pass"])
def test_cleanup_failure_payload_is_bounded_on_explicit_commands(tmp_path, command):
    calls = []

    class FailedCleanupRunner:
        def run(self, **kwargs):
            calls.append(kwargs["cmd"])
            raise CommandCleanupError(
                kwargs["cmd"], stdout="x" * 20_001, stderr="partial caf\u00e9"
            )

    with pytest.raises(ShellError) as caught:
        shell_run(root=tmp_path, cmd=command, runner=FailedCleanupRunner())
    payload = caught.value.result_payload
    assert payload is not None
    assert payload["cancelled"] is False and payload["cleanup_confirmed"] is False
    # Bounded, with the start and the end of the output, where the error is.
    assert payload["stdout"].count("x") == 20_000
    assert payload["stdout"].startswith("x" * 10_000) and payload["stdout"].endswith("x" * 10_000)
    assert "characters omitted" in payload["stdout"]
    assert payload["stderr"] == "partial caf\u00e9"
    assert payload["truncated"] is True
    assert payload["cmd"] == command
    assert calls == [command]
