"""The computer host: each owl's own computer, held by one turn at a time, saved when idle."""

import base64
import json
import threading
import types
from uuid import uuid4

import pytest

from alysis_code.bots.desktop_linux import DesktopError
from alysis_code.owl_computer.host import TOOL_NAMES, Busy, NoTurn, OwlComputers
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


def test_an_engine_that_sends_few_of_its_tools_up_front_still_offers_opening_a_page(host):
    """An engine may send only each server's first tools with every request, sharing a small budget
    among the servers a host mounted (agent/tool_discovery.py). The computer's first tools are the
    ones to look at its screen, open and read a page, and act on it, however many servers share."""
    from types import SimpleNamespace

    from alysis_code.agent.tool_discovery import _fit_up_front

    _, _, computers = host
    names = [tool["function"]["name"] for tool in computers.tools()]
    # The order leaves nothing out and adds nothing.
    assert len(names) == len(set(names)) and set(names) <= set(TOOL_NAMES)
    assert {"computer_observe", "browser_navigate", "computer_check_file"} <= set(names)

    def mounted(server, tools):
        return {
            f"mcp__{server}__{name}": SimpleNamespace(
                parameters={},
                description="",
                metadata={"tool_type": "mcp", "schema_up_front": True, "mcp_server_id": server},
            )
            for name in tools
        }

    for others in (0, 1, 3):
        tools = mounted("computer", names)
        for index in range(others):
            tools |= mounted(f"server{index}", [f"tool{n}" for n in range(12)])
        _fit_up_front(tools, limit=20, schema_chars=10**6, compact_owl_catalog=True)
        sent = {
            name.removeprefix("mcp__computer__")
            for name, tool in tools.items()
            if name.startswith("mcp__computer__") and tool.metadata["schema_up_front"]
        }
        assert {
            "computer_observe",
            "browser_navigate",
            "browser_observe",
            "browser_click",
            "browser_type",
        } <= sent, (others, sorted(sent))


def test_its_receipts_say_the_computer_stays_on_after_the_reply_until_it_is_stopped(host):
    # The old runtime closed every application before the reply, and its receipts said so; here
    # a reply closes nothing, so an owl may say a page it opened is still open.
    _, clock, computers = host
    turn = computers.begin_turn("owl")
    receipt = run(computers, turn, "write σημειώσεις.txt γεια")
    computers.end_turn(turn.id)
    assert receipt["applications_retained_after_task"] is True
    assert "stays on after your reply" in receipt["lifetime"]
    assert "closes its applications" in receipt["lifetime"]
    assert "Task completion or Stop closes all applications" not in receipt["lifetime"]
    assert computers.status("owl")["state"] == "running"

    computers.factory.browser = lambda owl, cancel: types.SimpleNamespace(
        lifetime="Cloud browser closes at task completion."
    )
    browser = computers.browsers.factory("owl", lambda: False)
    assert "stays open after your reply" in browser.lifetime
    assert "closes its tabs" in browser.lifetime


def test_a_computer_stopped_after_its_owl_went_idle_lets_go_of_its_browser_too(host):
    """Its browser held the session as the desktop did: kept, the owl's next session found its own
    browser busy with the stopped one, and every browser step of the next request was refused."""
    guest, clock, computers = host
    order = []
    release_browser, release_desktop = computers.browsers.release, computers.desktops.release

    def browser_released(task_id, *, cancelled, waiting=False):
        order.append(("browser", task_id, cancelled))
        return release_browser(task_id, cancelled=cancelled, waiting=waiting)

    def desktop_released(task_id, *, cancelled, waiting=False):
        order.append(("desktop", task_id, cancelled))
        return release_desktop(task_id, cancelled=cancelled, waiting=waiting)

    computers.browsers.release, computers.desktops.release = browser_released, desktop_released
    turn = computers.begin_turn("owl")
    run(computers, turn, "write keep.txt yes")
    session = turn.session
    computers.end_turn(turn.id, cancelled=True)
    clock.now += 10_000
    assert computers.reap_idle() == ["owl"]
    assert order == [("browser", session, False), ("desktop", session, False)]

    # A browser that fails to let go still leaves the desktop saved and stopped.
    order.clear()
    turn = computers.begin_turn("owl")
    run(computers, turn, "echo again")
    computers.end_turn(turn.id)

    def browser_fails(task_id, *, cancelled, waiting=False):
        order.append(("browser", task_id, cancelled))
        raise DesktopError("The browser could not be closed.")

    computers.browsers.release = browser_fails
    with pytest.raises(DesktopError):
        computers.stop("owl")
    assert [part for part, _, _ in order] == ["browser", "desktop"]
    assert guest.running() == []


def test_typing_goes_up_front_with_the_key_that_sends_it_however_many_servers_share(host):
    """A typing step's result says to press Enter with the key tool to send what it entered: an
    engine that sends only a few of the computer's tools up front sends the key with the typing,
    so the owl can always send the text it entered."""
    from types import SimpleNamespace

    from alysis_code.agent.tool_discovery import _fit_up_front
    from alysis_code.person_request import tool_up_front_with

    _, _, computers = host
    listed = computers.tools()
    pairs = {
        tool["function"]["name"]: tool_up_front_with({"_meta": tool.get("_meta")})
        for tool in listed
    }
    assert pairs["browser_type"] == ("browser_key",)
    assert pairs["computer_type"] == ("computer_key",)

    def mounted(server, tools):
        return {
            f"mcp__{server}__{name}": SimpleNamespace(
                parameters={},
                description="",
                metadata={
                    "tool_type": "mcp",
                    "schema_up_front": True,
                    "mcp_server_id": server,
                    "host_mcp_tool": name,
                    "up_front_with": pairs.get(name, ()) if server == "computer" else (),
                },
            )
            for name in tools
        }

    for others, computer_last in [(n, last) for n in (1, 3, 4, 6) for last in (False, True)]:
        # The host's order decides who takes the budget's last places: the computer mounted
        # first or after every other server.
        servers = [
            mounted(f"server{index}", [f"tool{n}" for n in range(12)]) for index in range(others)
        ]
        computer = mounted("computer", list(pairs))
        tools = {}
        for part in [*servers, computer] if computer_last else [computer, *servers]:
            tools |= part
        report = _fit_up_front(tools, limit=20, schema_chars=10**6, compact_owl_catalog=True)
        assert sum(entry["up_front"] for entry in report) <= 20
        sent = {
            name.removeprefix("mcp__computer__")
            for name, tool in tools.items()
            if name.startswith("mcp__computer__") and tool.metadata["schema_up_front"]
        }
        for typing, keys in pairs.items():
            if typing in sent:
                assert set(keys) <= sent, (others, computer_last, sorted(sent))
        # Its look and open tools lead whatever share it gets: the last in the host's order
        # takes no remainder.
        first = ["computer_observe", "browser_navigate", "browser_observe"]
        assert set(first[: 2 if computer_last and others == 6 else 3]) <= sent


@pytest.mark.parametrize("asking", [0, 2], ids=["none", "two that ask to go up front"])
def test_an_owl_with_a_computer_always_sees_how_to_run_a_command_there(host, asking):
    """The host's agents server has the command tool of the owl's computer among dozens of others.
    It goes with every request, also beside tools that ask to, so an owl needs no search to know
    that it can list a folder without opening a window."""
    from types import SimpleNamespace

    from alysis_code.agent.tool_discovery import install_tool_discovery
    from alysis_code.person_request import tool_up_front_with

    _, _, computers = host

    def mounted(server, name, **marks):
        metadata = {
            "tool_type": "mcp",
            "schema_up_front": True,
            "mcp_server_id": server,
            "host_mcp_tool": name,
            **marks,
        }
        return SimpleNamespace(
            parameters={}, description="", metadata=metadata, as_openai_tool=lambda: {}
        )

    agents = [f"tool{index}" for index in range(30)] + ["list_bots", "coordinate_bots", "vm_exec"]
    tools = {
        f"mcp__agents__{name}": mounted("agents", name, up_front=name in agents[:asking])
        for name in agents
    }
    for tool in computers.tools():
        name = tool["function"]["name"]
        tools[f"mcp__computer__{name}"] = mounted(
            "computer", name, up_front_with=tool_up_front_with({"_meta": tool.get("_meta")})
        )
    install_tool_discovery(tools, compact_owl_catalog=True)

    in_view = {
        tool.metadata.get("host_mcp_tool")
        for tool in tools.values()
        if tool.metadata.get("schema_up_front")
    }
    assert {"vm_exec", "list_bots", "coordinate_bots", "computer_observe"} <= in_view


@pytest.mark.parametrize("query", ["Öffnungszeiten Pergamonmuseum", "故宫 开放时间"])
def test_once_a_submission_may_have_gone_through_no_other_is_sent_in_that_turn(host, query):
    from alysis_code.bots.browser_tools import BrowserNotSent
    from alysis_code.bots.desktop_linux import DesktopNotSent
    from alysis_code.ide.managed_browser import BrowserError

    _, _, computers = host
    sent = []
    submits = {"effects": [], "form": {"submits": True, "method": "get"}}
    stays = {"effects": [], "form": None}

    def browser_call(task, name, arguments, token, **options):
        page = submits if arguments.get("node") == 12 else stays
        options["review_action"](name, arguments, {"website_effects": page})
        sent.append((name, arguments.get("node")))
        if name == "browser_type" and arguments.get("submit") and len(sent) == 1:
            raise BrowserError("The page did not finish in time.")
        return {"action": {"name": name, "dispatched": True}}

    computers.browsers.call = browser_call
    desktop_keys = []
    computers.desktops.call = lambda task, name, arguments, token, **options: (
        desktop_keys.append(arguments) or {"dispatched": True}
    )
    turn = computers.begin_turn("owl")
    typing = {"source_id": "s1", "node": 4, "text": query, "submit": True}
    with pytest.raises(BrowserError):
        computers.call_in_turn(turn.id, "browser_type", typing)
    # The search may have gone out. The form's button (by the page's structure), Enter in the
    # element the page put in the field's place, and the desktop's Return all send nothing.
    for name, arguments, refusal in (
        ("browser_click", {"source_id": "s2", "node": 12}, BrowserNotSent),
        ("browser_key", {"source_id": "s2", "node": 7, "key": "Enter"}, BrowserNotSent),
        ("computer_key", {"source_id": "f1", "keys": ["Return"]}, DesktopNotSent),
    ):
        with pytest.raises(refusal):
            computers.call_in_turn(turn.id, name, arguments)
    # A click that sends no form, and typing that sends nothing, still go through.
    computers.call_in_turn(turn.id, "browser_click", {"source_id": "s2", "node": 3})
    computers.call_in_turn(turn.id, "browser_type", {"source_id": "s2", "node": 7, "text": query})
    assert sent == [("browser_type", 4), ("browser_click", 3), ("browser_type", 7)]
    assert desktop_keys == []
    computers.end_turn(turn.id)

    # The next turn sends again.
    later = computers.begin_turn("owl")
    computers.call_in_turn(later.id, "browser_click", {"source_id": "s3", "node": 12})
    computers.call_in_turn(later.id, "computer_key", {"source_id": "f2", "keys": ["Return"]})
    assert sent[-1] == ("browser_click", 12) and desktop_keys == [
        {"source_id": "f2", "keys": ["Return"]}
    ]


def test_a_submission_refused_before_anything_was_sent_leaves_the_next_one_free(host):
    from alysis_code.bots.browser_tools import BrowserNotSent

    _, _, computers = host
    sent = []

    def browser_call(task, name, arguments, token, **options):
        options["review_action"](name, arguments, {"website_effects": {"form": {"submits": True}}})
        if not sent:
            sent.append("refused")
            raise BrowserNotSent("The page changed during action review. No input was sent.")
        sent.append(name)
        return {"action": {"name": name, "dispatched": True}}

    computers.browsers.call = browser_call
    turn = computers.begin_turn("owl")
    with pytest.raises(BrowserNotSent):
        computers.call_in_turn(turn.id, "browser_click", {"source_id": "s1", "node": 12})
    computers.call_in_turn(turn.id, "browser_click", {"source_id": "s2", "node": 12})
    assert sent == ["refused", "browser_click"]
