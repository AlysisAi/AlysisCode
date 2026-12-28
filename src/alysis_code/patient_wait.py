"""Limits that tell a slow computer from a step that is stuck.

A fixed limit measures the computer as much as the work. When other programs use
the whole processor, a file step that needs one second can take a minute, and a
30-second limit ends it although nothing is wrong. These limits look at what the
step's processes got done instead:

* it goes on for as long as they make progress,
* it ends when they made none for ``quiet_s`` seconds,
* it ends when they have used ``quiet_s`` seconds of processor time (``busy_s`` for
  work that may need more) and are past ``quiet_s`` seconds on the clock, so an
  endless loop ends as it always did,
* and it ends after ``longest_s`` seconds whatever happens.

Nothing gets less time than a fixed limit of ``quiet_s`` seconds gave it. When the
progress can't be measured, the limit is just that.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

# Waiting costs a little processor time as well: a launcher that looks every few
# milliseconds whether its program has ended uses under 1% of one core. Work that
# gets less than this in ``quiet_s`` seconds is not told apart from waiting.
_WORKED_CPU_S = 0.25
# A program that is paged out makes its progress in page faults, not in processor time.
_WORKED_PAGE_FAULTS = 256


@dataclass(frozen=True)
class PatientLimit:
    quiet_s: float
    longest_s: float
    busy_s: float | None = None


# One read or one prepared change of a file, run by the fixed worker.
FILE_WORK = PatientLimit(quiet_s=30, longest_s=300)
# One Office file turned into pages or worked out by the Office program.
OFFICE_CONVERSION = PatientLimit(quiet_s=90, longest_s=600)


@dataclass(frozen=True)
class WorkDone:
    """What a step's processes have done up to now."""

    cpu_s: float
    transferred: int = 0
    page_faults: int = 0
    # Any value that differs once a process was added or has ended.
    processes: Hashable = 0


class PatientTimeout(subprocess.TimeoutExpired):
    """``subprocess.TimeoutExpired`` that says which limit ended the wait."""

    def __init__(self, cmd: Any, timeout: float, why: str, output: Any = None, stderr: Any = None):
        super().__init__(cmd, timeout, output=output, stderr=stderr)
        self.why = why

    def __str__(self) -> str:
        return f"The step was stopped: {self.why}."


class ProgressWatch:
    """Answers, while a step runs, whether it is time to stop it."""

    def __init__(
        self,
        limit: PatientLimit,
        measure: Callable[[], WorkDone],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self._measure = measure
        self._clock = clock
        self._interval = limit.quiet_s / 15
        self._last_look = clock()
        self._watched = 0.0
        self._quiet = 0.0
        self._cpu_used = 0.0
        self._previous: WorkDone | None = None
        # Compared with the state at the last progress, so that slow but steady
        # work adds up instead of being too little each time.
        self._mark: WorkDone | None = None

    def verdict(self) -> str | None:
        """Why the step has to stop, or None while it may go on."""
        now = self._clock()
        elapsed = now - self._last_look
        if elapsed < self._interval:
            return None
        self._last_look = now
        # A computer that slept, or was too busy to run this check, did not
        # watch the step during that time and can't call it quiet.
        elapsed = min(elapsed, 2 * self._interval)
        self._watched += elapsed
        self._quiet += elapsed
        try:
            current = self._measure()
        except Exception:  # noqa: BLE001 - unmeasurable work gets the plain limit
            current = None
        if current is not None:
            before = self._previous.cpu_s if self._previous is not None else 0.0
            self._cpu_used += max(0.0, current.cpu_s - before)
            self._previous = current
            if self._mark is None or self._moved(self._mark, current):
                self._mark = current
                self._quiet = 0.0
                report_progress()
        if self._quiet >= self.limit.quiet_s:
            return f"it made no progress for {self.limit.quiet_s:g} seconds"
        busy_s = self.limit.quiet_s if self.limit.busy_s is None else self.limit.busy_s
        if self._watched >= self.limit.quiet_s and self._cpu_used >= busy_s:
            return (
                f"it did not finish with {busy_s:g} seconds of processor time, "
                "which is all one step gets"
            )
        return None

    @staticmethod
    def _moved(mark: WorkDone, current: WorkDone) -> bool:
        return (
            current.processes != mark.processes
            or current.transferred > mark.transferred
            or current.cpu_s - mark.cpu_s >= _WORKED_CPU_S
            or current.page_faults - mark.page_faults >= _WORKED_PAGE_FAULTS
        )


def process_tree_work(pid: int, *, descendants: bool = True) -> WorkDone:
    """What ``pid`` and the processes it started have done, as the system counts it.

    Finding the started ones goes through every process of the computer. Without
    ``descendants`` that is left out, for a program that starts none.
    """
    import psutil

    leader = psutil.Process(pid)
    cpu = 0.0
    transferred = 0
    seen = []
    for process in (leader, *(leader.children(recursive=True) if descendants else ())):
        try:
            with process.oneshot():
                times = process.cpu_times()
                seen.append((process.pid, process.create_time()))
        except psutil.Error:
            continue
        cpu += times.user + times.system
        try:
            counters = process.io_counters()
        except (psutil.Error, AttributeError):  # not counted on macOS
            continue
        # Linux also counts what came from memory instead of the disk.
        transferred += getattr(counters, "read_chars", counters.read_bytes)
        transferred += getattr(counters, "write_chars", counters.write_bytes)
    if not seen:
        raise psutil.NoSuchProcess(pid)
    return WorkDone(cpu_s=cpu, transferred=transferred, processes=frozenset(seen))


_limit: ContextVar[PatientLimit | None] = ContextVar("patient_limit", default=None)
_stop_check: ContextVar[Callable[[], bool] | None] = ContextVar("patient_stop_check", default=None)


def current_limit() -> PatientLimit | None:
    return _limit.get()


@contextmanager
def patiently(limit: PatientLimit | None) -> Iterator[None]:
    """Apply ``limit`` to the command that is run inside, on top of its own timeout."""
    token = _limit.set(limit)
    try:
        yield
    finally:
        _limit.reset(token)


def stop_requested() -> bool:
    check = _stop_check.get()
    return check is not None and check()


@contextmanager
def stopping_with(check: Callable[[], bool] | None) -> Iterator[None]:
    """Let the small helper programs that prepare a command end when it is stopped."""
    token = _stop_check.set(check)
    try:
        yield
    finally:
        _stop_check.reset(token)


_progress_listener: ContextVar[Callable[[], None] | None] = ContextVar(
    "patient_progress_listener", default=None
)


def report_progress() -> None:
    """Tell whoever waits for the whole job that one of its steps got somewhere."""
    listener = _progress_listener.get()
    if listener is not None:
        listener()


@contextmanager
def reporting_progress_to(listener: Callable[[], None]) -> Iterator[None]:
    token = _progress_listener.set(listener)
    try:
        yield
    finally:
        _progress_listener.reset(token)
