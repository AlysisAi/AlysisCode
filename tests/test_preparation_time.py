"""A launcher's set-up has a limit of its own and leaves the command's time alone."""

import subprocess
import sys
import time

import pytest

from alysis_code.process_reaping import (
    CommandCancelledError,
    Preparation,
    PreparationTimeout,
    communicate_until_cancelled,
)
from alysis_code.tools.shell import ShellError, shell_run
from alysis_code.verify_gate import _run_verify_command_once


@pytest.fixture
def launch(tmp_path):
    """Start a launcher that takes its time, then runs ``command`` in the same process."""
    children = []

    def start(setup_s, command):
        code = (
            "import pathlib, sys, time\n"
            f"time.sleep({setup_s})\npathlib.Path('started').touch()\n{command}"
        )
        child = subprocess.Popen(
            [sys.executable, "-u", "-c", code],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        children.append(child)
        return child

    yield start
    for child in children:
        child.kill()
        child.communicate()


def preparation(tmp_path, longest_s=20):
    return Preparation(started=(tmp_path / "started").exists, longest_s=longest_s)


@pytest.mark.parametrize("text", ["ready", "έτοιμο 准备好"])
def test_the_set_up_does_not_count_against_the_command(launch, tmp_path, text):
    child = launch(3, f"time.sleep(0.3); sys.stdout.buffer.write({text!r}.encode())")
    out, _ = communicate_until_cancelled(
        child, timeout=2, cancel_check=lambda: False, preparation=preparation(tmp_path)
    )
    assert out.decode() == text


def test_the_commands_own_limit_counts_from_its_start(launch, tmp_path):
    child = launch(1, "time.sleep(60)")
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        communicate_until_cancelled(
            child, timeout=1, cancel_check=lambda: False, preparation=preparation(tmp_path)
        )
    assert not isinstance(caught.value, PreparationTimeout) and caught.value.timeout == 1
    assert (tmp_path / "started").exists()


def test_a_set_up_that_never_ends_is_ended_with_its_own_reason(launch, tmp_path):
    child = launch(60, "pass")
    with pytest.raises(PreparationTimeout, match="may not have run") as caught:
        communicate_until_cancelled(
            child, timeout=60, cancel_check=lambda: False, preparation=preparation(tmp_path, 1)
        )
    assert caught.value.timeout == 1


def test_stop_is_noticed_during_the_set_up(launch, tmp_path):
    child = launch(60, "pass")
    began = time.monotonic()
    with pytest.raises(CommandCancelledError):
        communicate_until_cancelled(
            child,
            timeout=60,
            cancel_check=lambda: time.monotonic() - began > 0.5,
            preparation=preparation(tmp_path, 60),
        )
    assert time.monotonic() - began < 10


class NeverReady:
    def run(self, *, cmd, **_):
        raise PreparationTimeout(cmd, 120)


def test_the_model_is_not_told_that_the_command_took_too_long(tmp_path):
    with pytest.raises(ShellError) as caught:
        shell_run(
            root=tmp_path,
            cmd="echo γεια",
            runner=NeverReady(),
            timeout_s=20,
            timeout_guidance="Run it in the background.",
        )
    error = caught.value.result_payload["error"]
    assert "stopped after 120 seconds" in error and "may not have run" in error
    assert "background" not in error and "timed out" not in error


def test_a_check_that_could_not_start_says_so(tmp_path):
    result = _run_verify_command_once(
        command="pytest", root=tmp_path, runner=NeverReady(), runner_build_error=None, timeout_s=20
    )
    assert result.exit_code == 124
    assert "may not have run" in result.stderr and "timed out" not in result.stderr
