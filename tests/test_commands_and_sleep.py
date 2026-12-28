"""A computer that sleeps during a command: the command's time limit counts the time it was awake."""

import subprocess

import pytest

import alysis_code.process_reaping as process_reaping
from alysis_code.process_reaping import communicate_until_cancelled


class Computer:
    """A command that needs ``work_s`` seconds, on a clock that goes on during sleep."""

    args = ["command"]
    pid = 1

    def __init__(self, work_s, sleeps):
        self.now = 1000.0
        self.worked = 0.0
        self.work_s = work_s
        self.sleeps = dict(sleeps)

    def monotonic(self):
        return self.now

    def poll(self):
        return None

    def communicate(self, input=None, timeout=None):
        self.now += timeout
        self.worked += timeout
        for begins in [at for at in self.sleeps if at <= self.worked]:
            self.now += self.sleeps.pop(begins)
        if self.worked >= self.work_s:
            return "done", ""
        raise subprocess.TimeoutExpired(self.args, timeout)


def run(monkeypatch, computer, timeout):
    monkeypatch.setattr(process_reaping, "time", computer)
    return communicate_until_cancelled(computer, timeout=timeout, cancel_check=lambda: False)


@pytest.mark.parametrize("sleeps", [{}, {20: 600}, {20: 9 * 3600}, {5: 600, 40: 30}])
def test_a_command_gets_its_whole_time_when_the_computer_sleeps(monkeypatch, sleeps):
    assert run(monkeypatch, Computer(90, sleeps), 120) == ("done", "")


def test_a_command_that_takes_too_long_still_ends_after_a_sleep(monkeypatch):
    computer = Computer(500, {20: 600})
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        run(monkeypatch, computer, 120)
    assert caught.value.timeout == 120
    assert computer.worked == pytest.approx(120, abs=1)
