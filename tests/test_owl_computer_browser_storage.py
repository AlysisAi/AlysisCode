"""An owl's website storage (sign-ins, cookies, passed human checks) through the computer host:
kept when its computer's session completes, there again in its next browser, its own only."""

import errno
import os
import sys
from pathlib import Path

import pytest

from alysis_code.bots import diagnostics
from alysis_code.owl_computer.browser_storage import FOLDER, KEY, OwlBrowserStorage
from alysis_code.owl_computer.host import OwlComputers
from alysis_code.owl_computer.state import HostState
from tests._owl_computer_fakes import Clock, Guest


@pytest.fixture
def host(tmp_path):
    guest, clock = Guest(), Clock()
    computers = OwlComputers(
        guest, tmp_path / "host", idle_seconds=300, clock=clock, idle_check_seconds=None
    )
    yield guest, clock, computers, tmp_path / "host"
    computers.close()


def begin(computers, owl):
    """A turn of the owl that has opened its computer (and so its browser)."""
    turn = computers.begin_turn(owl)
    computers.call_in_turn(turn.id, "computer_run", {"command": "echo hi", "timeout": 10})
    return turn


def idle_out(clock, computers):
    clock.now += 300
    return computers.reap_idle()


def test_a_completed_session_leaves_its_sign_ins_for_the_owls_next_browser(host):
    guest, clock, computers, _ = host
    turn = begin(computers, "owl")
    guest.visit("owl", "news.example.gr", "σύνδεση")
    guest.visit("owl", "shop.example.cn", "cf_clearance")
    computers.end_turn(turn.id)
    assert idle_out(clock, computers) == ["owl"]
    assert guest.running() == []

    begin(computers, "owl")
    assert guest.browser_of("owl") == {
        "news.example.gr": "σύνδεση",
        "shop.example.cn": "cf_clearance",
    }
    # The image keeps the profile only for a browser told its storage is kept.
    assert all(start["persistent"] is True for start in guest.browser_starts.values())


def test_the_newest_session_decides_what_the_next_browser_starts_from(host):
    guest, clock, computers, _ = host
    turn = begin(computers, "owl")
    guest.visit("owl", "first.example", "old")
    computers.end_turn(turn.id)
    idle_out(clock, computers)

    later = begin(computers, "owl")
    guest.browser_of("owl").pop("first.example")  # the site signed the owl out
    guest.visit("owl", "second.example", "new")
    computers.end_turn(later.id)
    computers.stop("owl")

    begin(computers, "owl")
    assert guest.browser_of("owl") == {"second.example": "new"}


def test_each_owl_starts_from_its_own_storage_and_it_goes_with_the_owl(host):
    guest, clock, computers, directory = host
    for owl in ("owl-a", "owl-b"):
        turn = begin(computers, owl)
        guest.visit(owl, f"{owl}.example", owl)
        computers.end_turn(turn.id)
    assert sorted(idle_out(clock, computers)) == ["owl-a", "owl-b"]

    begin(computers, "owl-b")
    assert guest.browser_of("owl-b") == {"owl-b.example": "owl-b"}

    computers.delete("owl-a")
    kept = sorted(path.name for path in (directory / FOLDER).iterdir())
    assert len(kept) == 2 and "key" in kept  # the key, and owl-b's storage only

    begin(computers, "owl-a")
    assert guest.browser_of("owl-a") == {}


def test_storage_is_sealed_on_disk_for_its_owl_and_damaged_storage_never_blocks_browsing(
    host,
):
    guest, clock, computers, directory = host
    turn = begin(computers, "owl-a")
    guest.visit("owl-a", "bank.example", "session-secret")
    computers.end_turn(turn.id)
    idle_out(clock, computers)

    folder = directory / FOLDER
    (sealed,) = [path for path in folder.iterdir() if path.name != "key"]
    assert b"session-secret" not in sealed.read_bytes()
    if sys.platform != "win32":
        assert (folder / "key").stat().st_mode & 0o077 == 0

    # Another owl's file in this owl's place does not open: the owl browses from empty.
    storage = OwlBrowserStorage(directory, computers.state)
    other = storage._path("owl-b")
    other.write_bytes(sealed.read_bytes())
    begin(computers, "owl-b")
    assert guest.browser_of("owl-b") == {}

    sealed.write_bytes(b"AOB1" + b"\0" * 40)
    computers.stop("owl-b", force=True)
    begin(computers, "owl-a")
    assert guest.browser_of("owl-a") == {}


def test_the_key_stays_the_same_for_the_next_host_on_this_folder(tmp_path):
    guest, clock = Guest(), Clock()
    first = OwlComputers(
        guest, tmp_path / "host", idle_seconds=300, clock=clock, idle_check_seconds=None
    )
    turn = begin(first, "owl")
    guest.visit("owl", "kept.example", "Ja")
    first.end_turn(turn.id)
    clock.now += 300
    first.reap_idle()
    first.close()

    again = OwlComputers(
        guest, tmp_path / "host", idle_seconds=300, clock=clock, idle_check_seconds=None
    )
    try:
        begin(again, "owl")
        assert guest.browser_of("owl") == {"kept.example": "Ja"}
    finally:
        again.close()


def test_a_session_that_is_not_running_cannot_leave_storage(tmp_path):
    from alysis_code.bots.object_storage import ObjectStorageError
    from alysis_code.owl_computer.state import HostState

    state = HostState(tmp_path)
    storage = OwlBrowserStorage(tmp_path, state)
    session = state.begin("owl")
    with pytest.raises(ObjectStorageError):
        storage.stage("local", "other-owl", session, b"{}")
    state.end(session, "completed")
    with pytest.raises(ObjectStorageError):
        storage.stage("local", "owl", session, b"{}")
    assert storage.current("local", "owl") is None


@pytest.fixture
def recorded(monkeypatch):
    events = []
    monkeypatch.setattr(
        diagnostics, "record", lambda event, error=None, **facts: events.append(event)
    )
    return events


def _full_disk(replace):
    def refused(source, destination):
        if Path(destination).parent.name == FOLDER:
            raise OSError(errno.ENOSPC, "No space left on device")
        replace(source, destination)

    return refused


@pytest.mark.parametrize("fault", ["in the way", "full disk"])
def test_storage_the_disk_wont_take_keeps_the_sessions_workspace_and_the_last_storage(
    host, recorded, fault
):
    guest, clock, computers, directory = host
    turn = begin(computers, "owl")
    computers.call_in_turn(turn.id, "computer_run", {"command": "write a.txt first", "timeout": 10})
    guest.visit("owl", "kept.example", "old")
    computers.end_turn(turn.id)
    computers.stop("owl")

    turn = begin(computers, "owl")
    computers.call_in_turn(
        turn.id, "computer_run", {"command": "write b.txt second", "timeout": 10}
    )
    guest.visit("owl", "kept.example", "new")
    computers.end_turn(turn.id)
    in_the_way = OwlBrowserStorage(directory, computers.state)._path("owl").with_suffix(".partial")
    with pytest.MonkeyPatch.context() as patch:
        if fault == "in the way":
            in_the_way.mkdir()  # writing the storage there fails
        else:
            patch.setattr(os, "replace", _full_disk(os.replace))
        # The computer is deleted before its storage is kept: its files are saved all the same.
        computers.stop("owl")
    assert "browser_state_not_saved" in recorded
    if fault == "in the way":
        in_the_way.rmdir()

    turn = begin(computers, "owl")
    ran = computers.call_in_turn(turn.id, "computer_run", {"command": "cat b.txt", "timeout": 10})
    assert ran["stdout"] == "second"
    assert guest.browser_of("owl") == {"kept.example": "old"}


def test_storage_the_disk_wont_give_back_never_blocks_browsing(host, recorded):
    guest, clock, computers, directory = host
    OwlBrowserStorage(directory, computers.state)._path("owl").mkdir()
    begin(computers, "owl")
    assert guest.browser_of("owl") == {}
    assert recorded == ["browser_state_not_restored"]


def test_hosts_that_start_together_share_one_key_and_never_see_it_half_written(
    tmp_path, monkeypatch
):
    state = HostState(tmp_path)
    key = tmp_path / FOLDER / KEY
    real_urandom, chosen, others = os.urandom, [], []

    def urandom(size):
        if size == 32 and not chosen:
            chosen.append(size)
            # The first host is choosing its key: there is no key yet that another host could
            # read short, and a second host starts at this very moment.
            assert not key.exists()
            others.append(OwlBrowserStorage(tmp_path, state))
        return real_urandom(size)

    monkeypatch.setattr(os, "urandom", urandom)
    first = OwlBrowserStorage(tmp_path, state)
    monkeypatch.undo()
    (second,) = others
    assert [path.name for path in (tmp_path / FOLDER).iterdir()] == [KEY]
    assert len(key.read_bytes()) == 32

    first.stage("local", "owl", state.begin("owl"), b"signed in")
    assert second.current("local", "owl") == b"signed in"
    # A host that starts later uses the key that is there.
    assert OwlBrowserStorage(tmp_path, state).current("local", "owl") == b"signed in"
    assert len(key.read_bytes()) == 32


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_the_storage_folder_and_its_files_are_its_users_alone(tmp_path):
    folder = tmp_path / FOLDER
    folder.mkdir()
    os.chmod(folder, 0o755)  # made looser by something before this host
    state = HostState(tmp_path)
    storage = OwlBrowserStorage(tmp_path, state)
    storage.stage("local", "owl", state.begin("owl"), b"signed in")
    assert folder.stat().st_mode & 0o777 == 0o700
    assert (folder / KEY).stat().st_mode & 0o777 == 0o600
    assert storage._path("owl").stat().st_mode & 0o777 == 0o600


def _two_owls_with_storage(directory):
    guest, clock = Guest(), Clock()
    computers = OwlComputers(
        guest, directory, idle_seconds=300, clock=clock, idle_check_seconds=None
    )
    for owl in ("owl-a", "owl-b"):
        turn = begin(computers, owl)
        guest.visit(owl, f"{owl}.example", owl)
        computers.end_turn(turn.id)
        computers.stop(owl)
    return computers


def test_forgetting_an_owl_also_removes_a_save_of_its_storage_cut_short(tmp_path):
    computers = _two_owls_with_storage(tmp_path / "host")
    try:
        storage = computers.browser_storage
        storage._path("owl-a").with_suffix(".partial").write_bytes(b"cut short by a crash")
        computers.delete("owl-a")
        kept = sorted(path.name for path in (tmp_path / "host" / FOLDER).iterdir())
        assert kept == sorted([KEY, storage._path("owl-b").name])
    finally:
        computers.close()


def test_a_host_without_the_browser_still_removes_a_forgotten_owls_storage(tmp_path):
    _two_owls_with_storage(tmp_path / "host").close()
    computers = OwlComputers(Guest(), tmp_path / "host", idle_check_seconds=None, browser=False)
    try:
        computers.delete("owl-a")
    finally:
        computers.close()
    storage = OwlBrowserStorage(tmp_path / "host", HostState(tmp_path / "host"))
    kept = sorted(path.name for path in (tmp_path / "host" / FOLDER).iterdir())
    assert kept == sorted([KEY, storage._path("owl-b").name])  # the key serves the other owls
