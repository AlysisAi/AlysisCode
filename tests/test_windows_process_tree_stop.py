"""Stopping a preview's process tree on Windows when parent ids were given to newer processes.

Windows keeps a process's parent id after that parent has ended and hands the id to a new
process. The table of parent ids can then point at a newer process, or go round in a circle.
These tests give the stop code a made-up process table; no real process is touched.
"""

from __future__ import annotations

import _thread
import ctypes
import threading

import pytest

from alysis_code import durable_service_manager as dsm


def test_a_circle_of_parent_ids_is_walked_once():
    # 100 is the preview, 101 its Python. 50 started 100, but 50's own parent ended and its id went to 100.
    children = {100: [50, 101], 50: [100]}
    starts = {50: 10, 100: 20, 101: 21}
    assert dsm._process_tree_order(100, children, starts.get) == [100, 101]


def test_a_process_older_than_its_listed_parent_is_not_its_child():
    children = {100: [7, 101], 101: [102, 8]}
    starts = {7: 1, 8: 15, 100: 20, 101: 21, 102: 22}
    assert dsm._process_tree_order(100, children, starts.get) == [100, 101, 102]


def test_a_process_listed_as_its_own_parent_ends_the_walk():
    assert dsm._process_tree_order(0, {0: [0, 4], 4: [0]}, lambda _pid: None) == [0, 4]


def test_a_start_that_cant_be_read_keeps_the_child():
    children = {100: [101], 101: [102]}
    assert dsm._process_tree_order(100, children, {100: 20, 102: 22}.get) == [100, 101, 102]


class _Kernel32:
    """The kernel32 calls the stop makes, over a made-up table of pid: (parent pid, start)."""

    def __init__(self, table: dict[int, tuple[int, int]]) -> None:
        self.table = table
        self.rows: list[tuple[int, int]] = []
        self.stopped: list[int] = []
        self.CreateToolhelp32Snapshot = self._call(lambda _flags, _pid: 1234)
        self.Process32FirstW = self._call(self._first)
        self.Process32NextW = self._call(
            lambda _snapshot, entry: self._fill(entry) if self.rows else False
        )
        self.OpenProcess = self._call(
            lambda _access, _inherit, pid: pid if pid in self.table else 0
        )
        self.GetProcessTimes = self._call(self._times)
        self.TerminateProcess = self._call(
            lambda handle, _code: self.stopped.append(handle) or True
        )
        self.CloseHandle = self._call(lambda _handle: True)

    @staticmethod
    def _call(body):
        class Function:
            def __call__(self, *args):
                return body(*args)

        return Function()

    def _fill(self, entry) -> bool:
        pid, parent = self.rows.pop(0)
        entry._obj.th32ProcessID = pid
        entry._obj.th32ParentProcessID = parent
        return True

    def _first(self, _snapshot, entry) -> bool:
        self.rows = [(pid, parent) for pid, (parent, _start) in self.table.items()]
        return self._fill(entry)

    def _times(self, handle, creation, *_rest) -> bool:
        creation._obj.dwLowDateTime = self.table[handle][1]
        creation._obj.dwHighDateTime = 0
        return True


def test_the_stop_ends_and_leaves_the_older_parent_alone_when_parent_ids_form_a_circle(monkeypatch):
    kernel32 = _Kernel32({50: (100, 10), 100: (50, 20), 101: (100, 21), 7: (4, 1)})
    monkeypatch.setattr(
        ctypes, "WinDLL", lambda _name, use_last_error=False: kernel32, raising=False
    )
    # Without the repair the walk goes round in circles until memory runs out: stop it early instead.
    watchdog = threading.Timer(2.0, _thread.interrupt_main)
    watchdog.start()
    try:
        dsm._terminate_windows_process_tree(pid=100, timeout_s=1)
    except KeyboardInterrupt:
        pytest.fail("the stop went round in circles")
    finally:
        watchdog.cancel()
    assert kernel32.stopped == [101, 100]
