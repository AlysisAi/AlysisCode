from __future__ import annotations

import json
import os
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

import alysis_code.macos_process_tree as process_tree_mod
import alysis_code.terminal_ownership as ownership_mod
from alysis_code.host_programs import host_program
from alysis_code.terminal_ownership import TerminalOwnershipLedger


def _tracked_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    child_pid: int = 4242,
) -> tuple[TerminalOwnershipLedger, Path, dict[str, object]]:
    owner_pid = os.getpid()

    def token(pid: int) -> str | None:
        return {owner_pid: "owner-token", child_pid: "child-token"}.get(pid)

    monkeypatch.setattr(ownership_mod, "_pid_start_token", token)
    ledger = TerminalOwnershipLedger(tmp_path)
    handle = ledger.track(
        child_pid=child_pid,
        termination_mode="direct",
        posix_pgid=None,
    )
    assert handle is not None
    payload = json.loads(handle.record_path.read_text(encoding="utf-8"))
    return ledger, handle.record_path, payload


def test_track_and_release_write_a_strict_private_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ledger, record, payload = _tracked_record(monkeypatch, tmp_path)

    assert payload["owner_pid"] == os.getpid()
    assert payload["child_pid"] == 4242
    assert payload["owner_start_token"] == "owner-token"
    assert payload["child_start_token"] == "child-token"
    if os.name != "nt":
        assert record.stat().st_mode & 0o777 == 0o600

    ledger.release(ownership_mod.TerminalOwnershipHandle(record))
    assert not record.exists()


def test_scavenger_preserves_records_owned_by_a_live_exact_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ledger, record, _payload = _tracked_record(monkeypatch, tmp_path)
    monkeypatch.setattr(ownership_mod, "_process_state", lambda _pid, _token: "matching")
    monkeypatch.setattr(
        ownership_mod,
        "_terminate_owned_process",
        lambda _payload: pytest.fail("live owner must not be terminated"),
    )

    results = ledger.scavenge_stale()

    assert [result.action for result in results] == ["preserved"]
    assert record.exists()


def test_scavenger_terminates_only_exact_child_of_dead_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ledger, record, payload = _tracked_record(monkeypatch, tmp_path)
    states = {
        int(payload["owner_pid"]): "dead",
        int(payload["child_pid"]): "matching",
    }
    monkeypatch.setattr(
        ownership_mod,
        "_process_state",
        lambda pid, _token: states[int(pid)],
    )
    terminated: list[int] = []
    monkeypatch.setattr(
        ownership_mod,
        "_terminate_owned_process",
        lambda candidate: terminated.append(int(candidate["child_pid"])) or True,
    )

    results = ledger.scavenge_stale()

    assert terminated == [4242]
    assert [result.action for result in results] == ["terminated"]
    assert not record.exists()


def test_scavenger_keeps_owned_record_after_transient_termination_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ledger, record, payload = _tracked_record(monkeypatch, tmp_path)
    states = {
        int(payload["owner_pid"]): "dead",
        int(payload["child_pid"]): "matching",
    }
    monkeypatch.setattr(
        ownership_mod,
        "_process_state",
        lambda pid, _token: states[int(pid)],
    )
    outcomes = iter((False, True))
    monkeypatch.setattr(
        ownership_mod,
        "_terminate_owned_process",
        lambda _payload: next(outcomes),
    )

    first_results = ledger.scavenge_stale()

    assert [result.action for result in first_results] == ["refused"]
    assert record.exists()

    retry_results = ledger.scavenge_stale()

    assert [result.action for result in retry_results] == ["terminated"]
    assert not record.exists()


def test_scavenger_accepts_confirmed_exit_between_dispatch_and_signal(monkeypatch, tmp_path):
    ledger, record, _ = _tracked_record(monkeypatch, tmp_path)
    states = iter(("dead", "matching", "dead"))
    monkeypatch.setattr(ownership_mod, "_process_state", lambda *_: next(states))
    monkeypatch.setattr(os, "kill", lambda *_: pytest.fail("exited process must not be signalled"))
    results = ledger.scavenge_stale()
    assert [result.action for result in results] == ["terminated"]
    assert not record.exists()


@pytest.mark.parametrize(
    "exists_after,expected", [(False, "dead"), (True, "unknown"), (None, "unknown")]
)
def test_identity_query_race_requires_confirmed_absence(monkeypatch, exists_after, expected):
    existence = iter((True, exists_after))
    monkeypatch.setattr(ownership_mod, "_pid_exists", lambda _: next(existence))
    monkeypatch.setattr(ownership_mod, "_pid_start_token", lambda _: None)
    assert ownership_mod._process_state(4242, "creation-token") == expected


def test_scavenger_keeps_record_when_child_identity_is_temporarily_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ledger, record, payload = _tracked_record(monkeypatch, tmp_path)
    states = {
        int(payload["owner_pid"]): "dead",
        int(payload["child_pid"]): "unknown",
    }
    monkeypatch.setattr(
        ownership_mod,
        "_process_state",
        lambda pid, _token: states[int(pid)],
    )
    monkeypatch.setattr(
        ownership_mod,
        "_terminate_owned_process",
        lambda _payload: pytest.fail("an unverifiable PID must never be signalled"),
    )

    results = ledger.scavenge_stale()

    assert [result.action for result in results] == ["refused"]
    assert record.exists()


def test_scavenger_refuses_recycled_child_pid_without_signalling(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ledger, record, payload = _tracked_record(monkeypatch, tmp_path)
    states = {
        int(payload["owner_pid"]): "dead",
        int(payload["child_pid"]): "reused",
    }
    monkeypatch.setattr(
        ownership_mod,
        "_process_state",
        lambda pid, _token: states[int(pid)],
    )
    monkeypatch.setattr(
        ownership_mod,
        "_terminate_owned_process",
        lambda _payload: pytest.fail("recycled PID must never be signalled"),
    )

    results = ledger.scavenge_stale()

    assert [result.action for result in results] == ["refused"]
    assert not record.exists()


def test_windows_taskkill_nonzero_is_success_when_exact_identity_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    identity_checks: list[tuple[int, str]] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 128)

    def state(pid: int, token: str) -> ownership_mod._ProcessState:
        identity_checks.append((pid, token))
        return "dead"

    monkeypatch.setattr(ownership_mod.subprocess, "run", run)
    monkeypatch.setattr(ownership_mod, "_process_state", state)

    terminated = ownership_mod._terminate_windows_process_tree(4242, "windows:123")

    assert terminated is True
    assert commands == [[host_program("taskkill"), "/PID", "4242", "/T", "/F"]]
    assert identity_checks == [(4242, "windows:123")]


def test_windows_taskkill_zero_does_not_consume_still_live_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity_checks: list[tuple[int, str]] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, 0)

    def state(pid: int, token: str) -> ownership_mod._ProcessState:
        identity_checks.append((pid, token))
        return "matching"

    monkeypatch.setattr(ownership_mod.subprocess, "run", run)
    monkeypatch.setattr(ownership_mod, "_process_state", state)
    monkeypatch.setattr(ownership_mod, "_TERMINATION_CONFIRM_TIMEOUT_S", 0.0)

    terminated = ownership_mod._terminate_windows_process_tree(4242, "windows:123")

    assert terminated is False
    assert identity_checks == [(4242, "windows:123")]


def test_next_process_scavenges_background_tree_after_hard_owner_exit(tmp_path: Path) -> None:
    ownership_dir = tmp_path / "owners"
    child_code = "import time; time.sleep(60)"
    child_command = (
        subprocess.list2cmdline([sys.executable, "-c", child_code])
        if os.name == "nt"
        else shlex.join([sys.executable, "-c", child_code])
    )
    helper = "\n".join(
        (
            "import os, sys",
            "from pathlib import Path",
            "from alysis_code.background_runner import HostBackgroundRunner",
            "from alysis_code.sandbox_settings import ShellSandboxSettings",
            "from alysis_code.terminal_manager import TerminalManager",
            "from alysis_code.terminal_ownership import TerminalOwnershipLedger",
            "ledger = TerminalOwnershipLedger(Path(sys.argv[1]))",
            "manager = TerminalManager(runner=HostBackgroundRunner(), settings=ShellSandboxSettings(), ownership_ledger=ledger)",
            "manager.start(cmd=sys.argv[2], cwd=Path.cwd(), root=Path.cwd())",
            "os._exit(0)",
        )
    )
    completed = subprocess.run(
        [sys.executable, "-c", helper, os.fspath(ownership_dir), child_command],
        check=False,
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert completed.returncode == 0, completed.stderr
    deadline = time.monotonic() + 5.0
    records: list[Path] = []
    while time.monotonic() < deadline:
        records = list(ownership_dir.glob("*.json"))
        if records:
            break
        time.sleep(0.02)
    assert len(records) == 1
    payload = json.loads(records[0].read_text(encoding="utf-8"))

    try:
        results = TerminalOwnershipLedger(ownership_dir).scavenge_stale()
        assert [result.action for result in results] == ["terminated"]
        assert not records[0].exists()
    finally:
        # If an assertion fails before scavenging, still use the exact recorded identity and never
        # leave the test child running on the developer machine.
        if records[0].exists():
            ownership_mod._terminate_owned_process(payload)
            records[0].unlink(missing_ok=True)


class _MacKernel:
    """What macOS answers about an engine and the launcher it leaves behind (XNU sources).

    An exited process that nobody has reaped still answers kill(), is described by
    proc_pidinfo() only on request, has no process group, and makes killpg() fail with EPERM.
    """

    launcher = 2**22 + 1  # Above every real PID, so never the test's own process group.

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.engine = os.getpid()
        self.status = {self.engine: 2, self.launcher: 2}
        self.group_signals: list[int] = []
        # How many more group signals find the launcher unreaped; None is "until told".
        self.reaped_after: int | None = None
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(process_tree_mod, "_libproc", lambda: self)
        for name in ("kill", "killpg", "getpgid"):
            monkeypatch.setattr(os, name, getattr(self, name))

    def engine_dies(self) -> None:
        # The gate's end of file ends the launcher with it.
        del self.status[self.engine]
        self.status[self.launcher] = 5

    def proc_pidinfo(self, pid, _flavor, include_exited, buffer, size) -> int:
        status = self.status.get(pid)
        if status is None or (status == 5 and not include_exited):
            return 0
        info = buffer._obj
        info.pid, info.ppid, info.status, info.start_sec = pid, 1, status, 1000 + pid
        return size

    def proc_listchildpids(self, *_args) -> int:
        return 0

    def kill(self, pid: int, _signum: int) -> None:
        if pid not in self.status:
            raise ProcessLookupError(pid)

    def getpgid(self, pid: int) -> int:
        if self.status.get(pid, 5) == 5:
            raise ProcessLookupError(pid)
        return pid

    def killpg(self, pgid: int, signum: int) -> None:
        self.group_signals.append(signum)
        if self.reaped_after is not None:
            if self.reaped_after == 0:
                self.status.pop(pgid, None)
            self.reaped_after -= 1
        if pgid not in self.status:
            raise ProcessLookupError(pgid)
        if self.status[pgid] == 5:
            raise PermissionError(pgid)


@pytest.fixture
def abandoned_mac_launch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    if os.name == "nt":
        pytest.skip("process groups")
    scratch = Path(tempfile.mkdtemp(prefix=f"alysis-seatbelt-{secrets.token_hex(16)}-")).resolve()
    kernel = _MacKernel(monkeypatch)

    class PolicyOwner:
        def __init__(self, path: Path) -> None:
            assert path == scratch

        def terminate(self) -> bool:
            return True

    monkeypatch.setattr(ownership_mod, "MacSandboxOwner", PolicyOwner)
    ledger = TerminalOwnershipLedger(tmp_path)
    assert ledger.track(
        child_pid=None,
        termination_mode="resource",
        posix_pgid=None,
        cleanup_kind="seatbelt-scratch",
        cleanup_id=ownership_mod.seatbelt_scratch_cleanup_id(scratch),
    )
    assert ledger.track(
        child_pid=kernel.launcher, termination_mode="process_group", posix_pgid=kernel.launcher
    )
    kernel.engine_dies()
    try:
        yield kernel, ledger, scratch
    finally:
        if scratch.exists():
            scratch.rmdir()


@pytest.mark.parametrize("reaped_after", [0, 1, 3])
def test_launcher_that_exited_but_is_not_reaped_yet_is_recovered(
    abandoned_mac_launch, reaped_after
):
    kernel, ledger, scratch = abandoned_mac_launch
    kernel.reaped_after = reaped_after

    results = ledger.scavenge_stale()

    assert [result.action for result in results] == ["terminated", "terminated"]
    assert signal.SIGKILL not in kernel.group_signals
    assert not scratch.exists()
    assert not list(ledger.state_dir.iterdir())


def test_launcher_that_is_never_reaped_keeps_its_records_for_the_next_pass(
    abandoned_mac_launch, monkeypatch
):
    kernel, ledger, scratch = abandoned_mac_launch
    monkeypatch.setattr(ownership_mod, "_TERMINATION_CONFIRM_TIMEOUT_S", 0.0)

    assert [result.action for result in ledger.scavenge_stale()] == ["refused", "refused"]
    assert scratch.exists()

    del kernel.status[kernel.launcher]
    assert [result.action for result in ledger.scavenge_stale()] == ["absent", "terminated"]
    assert not scratch.exists()
    assert not list(ledger.state_dir.iterdir())


def test_last_group_member_exiting_during_termination_is_not_an_error(
    abandoned_mac_launch, monkeypatch
):
    kernel, _ledger, _scratch = abandoned_mac_launch
    kernel.status[kernel.launcher] = 2
    signal_group = kernel.killpg

    def killpg(pgid: int, signum: int) -> None:
        signal_group(pgid, signum)
        kernel.status[pgid] = 5
        kernel.reaped_after = 2

    monkeypatch.setattr(os, "killpg", killpg)
    assert ownership_mod._terminate_posix_group(kernel.launcher)
    assert signal.SIGKILL not in kernel.group_signals


def test_default_ownership_dir_follows_isolated_data_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALYSIS_TERMINAL_OWNERSHIP_DIR", raising=False)
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(tmp_path / "data"))

    ledger = TerminalOwnershipLedger()

    assert ledger.state_dir == (tmp_path / "data" / "terminal-processes").resolve()
