"""The computer host: each owl's own computer, held by one turn at a time, saved when idle."""

import base64
import json
import threading
from uuid import uuid4

import pytest

from alysis_code.bots.desktop_linux import DesktopError
from alysis_code.owl_computer.host import Busy, NoTurn, OwlComputers
from alysis_code.owl_computer.state import HostState
from tests._owl_computer_fakes import Clock, Guest


@pytest.fixture
def host(tmp_path):
    guest, clock = Guest(), Clock()
    computers = OwlComputers(
        guest, tmp_path / "host", idle_seconds=300, clock=clock, idle_check_seconds=None
    )
    yield guest, clock, computers
    computers.close()


def run(computers, turn, command):
    return computers.call_in_turn(turn.id, "computer_run", {"command": command, "timeout": 10})


def test_a_turn_works_on_its_owls_computer_and_the_owl_finds_its_files_next_time(host):
    guest, clock, computers = host
    turn = computers.begin_turn("research-owl")
    assert run(computers, turn, "write notes.txt Γεια σου, κόσμε")["exit_code"] == 0
    computers.end_turn(turn.id)
    assert computers.status("research-owl")["state"] == "running"

    clock.now += 299
    assert computers.reap_idle() == []
    clock.now += 1
    assert computers.reap_idle() == ["research-owl"]
    assert guest.running() == []
    assert computers.status("research-owl")["state"] == "off"

    again = computers.begin_turn("research-owl")
    assert run(computers, again, "cat notes.txt")["stdout"] == "Γεια σου, κόσμε"
    assert guest.created == ["research-owl", "research-owl"]


def test_two_owls_never_share_a_computer_or_wait_for_each_other(host):
    guest, _, computers = host
    first = computers.begin_turn("owl-a")
    second = computers.begin_turn("owl-b")
    run(computers, first, "write a.txt from a")
    run(computers, second, "write b.txt from b")
    assert sorted(guest.running()) == ["owl-a", "owl-b"]
    assert run(computers, first, "cat b.txt")["stdout"] == ""
    assert run(computers, second, "cat b.txt")["stdout"] == "from b"


def test_one_turn_at_a_time_holds_an_owls_computer(host):
    _, _, computers = host
    turn = computers.begin_turn("owl")
    with pytest.raises(Busy):
        computers.begin_turn("owl")
    computers.end_turn(turn.id)
    later = computers.begin_turn("owl")
    with pytest.raises(NoTurn):
        run(computers, turn, "echo ended")
    assert run(computers, later, "echo hi")["stdout"] == "echo hi"


def test_a_host_that_manages_its_owls_itself_just_calls_and_stops_when_it_chooses(tmp_path):
    guest, clock = Guest(), Clock()
    computers = OwlComputers(
        guest, tmp_path / "host", idle_seconds=None, clock=clock, idle_check_seconds=None
    )
    try:
        computers.call("owl", "computer_run", {"command": "write kept.txt Ναι", "timeout": 5})
        clock.now += 10**6
        assert computers.reap_idle() == []
        assert guest.running() == ["owl"]
        computers.stop("owl")
        assert guest.running() == []
        result = computers.call("owl", "computer_run", {"command": "cat kept.txt", "timeout": 5})
        assert result["stdout"] == "Ναι"
    finally:
        computers.close()


def test_a_call_without_a_turn_waits_for_none_and_is_refused_while_a_turn_holds(host):
    _, _, computers = host
    turn = computers.begin_turn("owl", holder="a" * 32)
    with pytest.raises(Busy):
        computers.call("owl", "computer_run", {"command": "echo", "timeout": 5}, holder="b" * 32)
    assert (
        computers.call("owl", "computer_run", {"command": "echo", "timeout": 5}, holder="a" * 32)[
            "stdout"
        ]
        == "echo"
    )
    computers.end_turn(turn.id)
    assert (
        computers.call("owl", "computer_run", {"command": "echo", "timeout": 5})["exit_code"] == 0
    )


def test_a_computer_is_never_stopped_while_a_turn_holds_it(host):
    guest, clock, computers = host
    turn = computers.begin_turn("owl")
    run(computers, turn, "write keep.txt yes")
    clock.now += 10_000
    assert computers.reap_idle() == []
    with pytest.raises(Busy):
        computers.stop("owl")
    assert guest.running() == ["owl"]
    computers.stop("owl", force=True)
    assert guest.running() == []
    with pytest.raises(NoTurn):
        run(computers, turn, "echo after")


def test_work_since_the_last_save_is_not_kept_when_the_host_stops_unexpectedly(tmp_path):
    guest = Guest()
    computers = OwlComputers(guest, tmp_path / "host", idle_check_seconds=None)
    turn = computers.begin_turn("owl")
    run(computers, turn, "write saved.txt first")
    computers.end_turn(turn.id)
    computers.stop("owl")
    turn = computers.begin_turn("owl")
    run(computers, turn, "write lost.txt second")
    # The host's process is ended: nothing is saved, and its open files and locks go with it.
    session = turn.session
    _end_process(computers)
    reopened = OwlComputers(guest, tmp_path / "host", idle_check_seconds=None)
    try:
        assert reopened.state.session(session)["status"] == "interrupted"
        again = reopened.begin_turn("owl")
        assert run(reopened, again, "cat saved.txt")["stdout"] == "first"
        assert run(reopened, again, "cat lost.txt")["stdout"] == ""
    finally:
        reopened.close()


def test_a_file_the_owl_saves_goes_on_its_shelf_and_a_shelf_file_can_be_imported(host):
    guest, _, computers = host
    turn = computers.begin_turn("owl")
    run(computers, turn, "write πρώτοι.csv n,prime")
    saved = computers.call_in_turn(turn.id, "computer_save_file", {"name": "πρώτοι.csv"})
    assert saved["saved"] is True
    [record] = computers.state.files("owl")
    assert record["name"] == "πρώτοι.csv" and record["origin"] == "computer"
    assert b"".join(computers.state.file_chunks("host", "owl", record["id"])) == b"n,prime"

    given = computers.state.save_stream(
        "host", "owl", "brief.txt", iter([b"from the person"]), 15, origin="host"
    )
    imported = computers.call_in_turn(turn.id, "computer_import_file", {"file_id": given["id"]})
    assert imported["name"] == "brief.txt"
    assert run(computers, turn, "cat brief.txt")["stdout"] == "from the person"
    assert computers.state.files("other-owl") == []


def test_wrong_arguments_are_refused_saying_which_and_why(host):
    _, _, computers = host
    turn = computers.begin_turn("owl")
    with pytest.raises(DesktopError, match="timeout"):
        computers.call_in_turn(turn.id, "computer_run", {"command": "echo", "timeout": 9999})
    with pytest.raises(DesktopError, match="no such computer tool"):
        computers.call_in_turn(turn.id, "computer_explode", {})


def test_the_person_watching_sees_the_screen_without_holding_the_computer(host):
    _, _, computers = host
    assert computers.frame("owl")["state"] == "not_running"
    computers.start("owl")
    frame = computers.frame("owl")
    assert frame["state"] == "live" and frame["image"].startswith("data:image/jpeg;base64,")
    assert computers.status("owl")["held"] is False


def test_deleting_an_owl_removes_its_computer_workspace_and_shelf(host, tmp_path):
    guest, _, computers = host
    turn = computers.begin_turn("owl")
    run(computers, turn, "write secret.txt gone")
    computers.call_in_turn(turn.id, "computer_save_file", {"name": "secret.txt"})
    computers.end_turn(turn.id)
    computers.stop("owl")
    computers.delete("owl")
    assert computers.state.files("owl") == []
    again = computers.begin_turn("owl")
    assert run(computers, again, "cat secret.txt")["stdout"] == ""


def test_a_stopped_turn_ends_its_tool_call_that_is_still_running(tmp_path):
    guest = Guest()
    entered, release = threading.Event(), threading.Event()
    original = guest.run

    def slow_run(ref, argv, *, timeout):
        if argv[4] == "request":
            request = json.loads(base64.b64decode(argv[-1]))
            if request["operation"] == "run" and request["arguments"]["command"] == "sleep":
                entered.set()
                release.wait(5)
        return original(ref, argv, timeout=timeout)

    guest.run = slow_run
    computers = OwlComputers(guest, tmp_path / "host", idle_check_seconds=None)
    try:
        turn = computers.begin_turn("owl")
        run(computers, turn, "echo warm")
        outcome = []
        worker = threading.Thread(
            target=lambda: outcome.append(_attempt(lambda: run(computers, turn, "sleep")))
        )
        worker.start()
        assert entered.wait(5)
        computers.end_turn(turn.id, cancelled=True)
        release.set()
        worker.join(5)
        assert outcome and isinstance(outcome[0], Exception)
    finally:
        release.set()
        computers.close()


def _end_process(computers):
    for computer in computers.desktops._computers.values():
        computer.executor._stop.set()
        computer.executor._lease.cleanup(clean=False)


def _attempt(action):
    try:
        return action()
    except Exception as error:  # noqa: BLE001 - the test inspects what was raised
        return error


def test_sessions_record_how_each_ended(tmp_path):
    state = HostState(tmp_path)
    session = state.begin("owl")
    assert state.task("local", session)["status"] == "running"
    state.end(session, "completed")
    assert state.task("local", session)["status"] == "completed"
    assert state.task("local", uuid4().hex)["status"] == "interrupted"
    with pytest.raises(ValueError):
        state.begin("")


def test_a_workspace_file_is_handed_over_as_a_shelf_copy_from_anywhere_in_the_workspace(host):
    guest, _, computers = host
    computers.run("owl", "write primes.csv 2,3,5,7", 10)
    computers.run("owl", "write αναφορές/σημείωση.txt Γεια", 10)
    top = computers.export("owl", "primes.csv")
    assert top["saved"] is True and top["name"] == "primes.csv"
    nested = computers.export("owl", "/workspace/αναφορές/σημείωση.txt")
    assert nested["saved"] is True
    assert b"".join(computers.state.file_chunks("host", "owl", nested["id"])) == "Γεια".encode()
    # The copy made for the save is gone; the owl's own files are untouched.
    (workspace,) = guest.workspaces.values()
    assert sorted(workspace) == ["primes.csv", "αναφορές/σημείωση.txt"]
    for outside in ("/etc/passwd", "../secret", "/workspace/../x", "/workspaces/x", ""):
        with pytest.raises(ValueError):
            computers.export("owl", outside)
    with pytest.raises(DesktopError):
        computers.export("owl", "missing/nothing.txt")


def test_the_owls_browser_is_on_its_own_computer_and_its_tools_go_there(host, tmp_path):
    _, _, computers = host
    names = [tool["function"]["name"] for tool in computers.tools()]
    assert "computer_observe" in names and "browser_navigate" in names
    calls = []

    def browser_call(task, name, arguments, token, **options):
        calls.append((task["bot_id"], name, arguments, options))
        return {"url": arguments["url"], "title": "Παράδειγμα"}

    computers.browsers.call = browser_call
    result = computers.call("owl", "browser_navigate", {"url": "https://example.org/el"})
    assert result == {"url": "https://example.org/el", "title": "Παράδειγμα"}
    ((owl, name, arguments, options),) = calls
    assert (owl, name) == ("owl", "browser_navigate")
    # The person's own request permits the owl's input there; the owl's engine reviews each step.
    assert options["input_by_request"] is True and callable(options["review_action"])
    with pytest.raises(DesktopError):
        computers.call("owl", "browser_navigate", {"url": 5})

    without = OwlComputers(Guest(), tmp_path / "no-browser", idle_check_seconds=None, browser=False)
    try:
        assert not any(tool["function"]["name"].startswith("browser_") for tool in without.tools())
        with pytest.raises(DesktopError):
            without.call("owl", "browser_navigate", {"url": "https://example.org"})
    finally:
        without.close()
