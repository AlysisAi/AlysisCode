"""An Owl connection prompt belongs to the request that asked for it."""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from types import SimpleNamespace

import pytest

from alysis_code import hub_apps
from alysis_code.acp.owl_connections import OwlConnections
from alysis_code.agent_loop import create_session
from alysis_code.bots.owl_system import OwlProfile, owl_system_prompt
from alysis_code.config import AppConfig
from alysis_code.llm.types import LLMResponse, ToolCall

REQUEST = {"app": "Planner", "benefit": "Read the schedule."}


class _Script:
    """A model that gives the next reply and keeps what it was shown."""

    model, temperature = "test-model", 0.2

    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def chat(self, *, messages, **_):
        self.seen.append(list(messages))
        return self.replies.pop(0)


class Directory:
    def __init__(self):
        self.started = Event()
        self.ready = Event()
        self.ready.set()
        self.active = False
        self.lookups = 0

    def catalog(self, query):
        self.lookups += 1
        self.started.set()
        assert self.ready.wait(6)
        return {"apps": [{"name": "Planner", "catalog_id": "planner", "id": "hub.planner"}]}

    def connections(self):
        row = {"app": "planner", "id": "ca_planner", "selected": True, "status": "active"}
        return {"connections": [row] if self.active else [], "account_selection": 1}

    def connect(self, app_id):
        pytest.fail("A suggestion must never start sign-in.")


@pytest.fixture()
def directory(monkeypatch):
    client = Directory()
    monkeypatch.setattr(hub_apps.HubAppsClient, "from_saved_account", lambda **kwargs: client)
    return client


@pytest.mark.parametrize("reason", ["ambiguous", "unsupported", "unselected", "unreadable"])
def test_an_active_row_alone_cannot_confirm_owl_access(directory, reason):
    cards = OwlConnections()
    frames = []
    cards.begin(frames.append)
    row = {"app": "planner", "id": "ca_1", "selected": reason != "unselected", "status": "active"}
    rows = [row, {**row, "id": "ca_2"}] if reason == "ambiguous" else [row]
    directory.connections = lambda: {
        "connections": rows,
        "account_selection": int(reason != "unsupported"),
    }
    cards.refresh = lambda *_: False
    result = cards.check({**REQUEST, "check_only": reason != "unreadable"})
    assert result["status"] == "unavailable"
    assert not frames


def test_completed_sign_in_needs_tools_for_that_account(directory):
    cards = OwlConnections()
    frames, attempts = [], []

    def publish(frame):
        frames.append(frame)
        if frame["stage"] == "card":
            directory.active = True
            assert cards.command({**frame, "type": "connect.completed"}) == {"accepted": True}

    def refresh(app, account):
        attempts.append((app, account))
        return False

    cards.refresh = refresh
    cards.begin(publish)
    assert cards.check(REQUEST)["status"] == "unavailable"
    assert attempts == [("planner", "ca_planner")]
    assert frames[-1]["status"] == "failed"
    assert "answer" not in frames[-1]


@pytest.mark.parametrize("state", ["offline", "switched", "disconnected", "available"])
def test_refresh_drops_stale_bindings_without_switching_accounts(monkeypatch, state):
    from alysis_code.acp.agent import _refresh_owl_apps
    from alysis_code.cli_impl.commands import welcome

    pinned = {"plugin_id": "alysis.notes"}
    old = {
        "catalog_id": "github",
        "plugin_id": "hub.github",
        "connection_id": "ca_old",
        "tools": [{"readOnly": True}],
    }
    other = {**old, "connection_id": "ca_other"}
    session = SimpleNamespace(
        host_tool_inputs={"connector_mcp": [pinned, old]}, mode="review", tools={"old": True}
    )
    refreshed = {"available": [old], "switched": [other]}.get(state, [])
    status = {"error": "offline"} if state == "offline" else {"loaded": len(refreshed)}
    seen = []

    def load(*, exclude, refresh_bindings):
        assert refresh_bindings == {"github": "ca_old"}
        seen.append(exclude)
        return refreshed, status

    def rebuild(*, session, mode):
        assert mode == "review"
        session.tools = {
            row["plugin_id"]: True for row in session.host_tool_inputs["connector_mcp"]
        }

    monkeypatch.setattr(hub_apps, "load_hub_catalogs", load)
    monkeypatch.setattr(welcome, "_rebuild_session_tools_for_mode", rebuild)
    exclude = frozenset({"calendar"})
    loaded = _refresh_owl_apps(session, exclude, "github", "ca_old")
    assert loaded is (state == "available")
    assert seen == [exclude]
    assert session.host_tool_inputs["connector_mcp"] == (
        [pinned, old] if state == "available" else [pinned]
    )
    assert ("hub.github" in session.tools) is loaded
    assert "old" not in session.tools
    assert session.owl_apps_generation == 1


def test_new_request_can_revisit_a_dismissed_app_without_repeating_the_offer(directory):
    cards = OwlConnections()
    events = []

    def choose(frame):
        events.append(frame)
        if frame["stage"] == "card":
            assert cards.command({"type": "connect.dismiss", "requestId": frame["requestId"]}) == {
                "accepted": True
            }

    cards.begin(choose)
    assert cards.check(REQUEST) == {"status": "dismissed"}
    assert cards.check({**REQUEST, "benefit": "Read meetings."}) == {"status": "dismissed"}
    assert [event["stage"] for event in events] == ["card", "resolution"]
    cards.begin(choose)
    assert cards.check(REQUEST) == {"status": "dismissed"}
    assert [event["stage"] for event in events] == ["card", "resolution"] * 2
    assert events[0]["requestId"] != events[2]["requestId"]


@pytest.mark.parametrize("connected", [False, True])
def test_slow_catalog_cannot_prompt_or_refresh_on_a_new_turn(directory, connected):
    cards = OwlConnections()
    previous, current, refreshes = [], [], []
    cards.refresh = lambda *_: refreshes.append(True)
    cards.begin(previous.append)
    directory.ready.clear()
    directory.active = connected
    with ThreadPoolExecutor(max_workers=1) as pool:
        stale = pool.submit(cards.check, REQUEST)
        try:
            assert directory.started.wait(4)
            cards.cancel()
            cards.begin(current.append)
            directory.ready.set()
            assert stale.result(timeout=3) == {"status": "canceled"}
            assert previous == current == refreshes == []
        finally:
            directory.ready.set()
            cards.cancel()


def test_superseded_connection_cannot_close_a_new_prompt(directory):
    cards = OwlConnections()
    previous, current = Queue(), Queue()
    cards.begin(previous.put)
    with ThreadPoolExecutor(max_workers=2) as pool:
        prior = pool.submit(cards.check, REQUEST)
        try:
            old = previous.get(timeout=3)
            cards.begin(current.put)
            assert prior.result(timeout=3) == {"status": "canceled"}
            later = pool.submit(cards.check, REQUEST)
            new = current.get(timeout=3)
            assert new["requestId"] != old["requestId"]
            assert not cards.command({"type": "connect.start", "requestId": old["requestId"]})[
                "accepted"
            ]
            assert cards.command({"type": "connect.dismiss", "requestId": new["requestId"]})[
                "accepted"
            ]
            assert later.result(timeout=3) == {"status": "dismissed"}
            assert current.get(timeout=3)["status"] == "dismissed"
            assert current.empty()
        finally:
            cards.cancel()


def test_planning_a_routine_does_not_authorize_setup_or_account_access():
    prompt = owl_system_prompt(OwlProfile("night", "Night"))
    assert "For a proposal or example" in prompt
    assert "without accessing accounts or saving anything" in prompt
    assert "Lead with the local time and days" in prompt
    assert "Skip time conversions and setup details unless asked" in prompt
    assert "wait for their choice before saving" in prompt
    assert "no review was requested" in prompt
    assert "only if the person asks again" in prompt
    assert "a connection option" in OwlConnections().tool().description


@pytest.mark.parametrize("connected", [True, False])
def test_an_explicit_status_check_never_offers_sign_in_or_refreshes_tools(directory, connected):
    cards = OwlConnections()
    directory.active = connected
    frames, refreshes = [], []
    cards.refresh = lambda *_: refreshes.append(True)

    def publish(frame):
        frames.append(frame)
        if frame["stage"] == "card":
            cards.command({"type": "connect.dismiss", "requestId": frame["requestId"]})

    cards.begin(publish)
    result = cards.check({**REQUEST, "check_only": True})
    assert result == {"status": "connected" if connected else "notConnected"}
    assert not frames and not refreshes and directory.lookups == 1
    assert "error" in cards.check({**REQUEST, "check_only": "yes"})
    assert directory.lookups == 1


def test_owl_finds_allowed_apps_without_connecting_or_disclosing_accounts(directory):
    cards = OwlConnections()
    frames = []
    cards.begin(frames.append)
    cards.exclude = frozenset({"excluded"})
    directory.catalog = lambda query: {
        "apps": [
            {"id": "hub.excluded", "catalog_id": "excluded", "name": "Private"},
            {"id": "hub.plan", "catalog_id": "plan", "name": "Πλάνο", "key": "hidden"},
        ]
    }
    assert cards.search_tool().run({"query": "Πλάνο"}) == {
        "apps": [{"id": "plan", "name": "Πλάνο"}],
        "partial": False,
    }
    assert cards.check({**REQUEST, "app": "excluded"})["status"] == "unavailable"
    assert not frames
    cards.begin(None)
    assert cards.search({"query": "Πλάνο"})["status"] == "canceled"


def test_a_turn_runs_every_tool_an_owl_is_given(directory, tmp_path):
    """An owl's own tool may share a name with an optional desktop tool that is off here."""
    from alysis_code.acp.owl_decisions import OwlQuestions
    from alysis_code.acp.owl_files import OwlFileTools
    from alysis_code.tools.availability import unavailable_tool_result

    cards = OwlConnections()
    cards.begin(lambda frame: None)
    directory.catalog = lambda query: {
        "apps": [{"id": "hub.plan", "catalog_id": "plan", "name": "Πλάνο"}]
    }
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=3,
        no_log=True,
        api_key_override="override-key",
    )
    try:
        given = {**OwlFileTools().tools(), "connect_owl_app": cards.tool()}
        given["ask_owl_question"] = OwlQuestions().tool()
        given["find_apps"] = cards.search_tool()
        marks = session.tool_availability_snapshot
        assert unavailable_tool_result("find_apps", availability=marks) is not None
        for name, tool in given.items():
            off = unavailable_tool_result(name, availability=marks) is not None
            assert not off or tool.metadata.get("host_owned") is True, name
        session.tools.update(given)
        client = _Script(
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="tc1", name="find_apps", arguments={"query": "Πλάνο"})],
                raw={},
            ),
            LLMResponse(content="Βρήκα το Πλάνο.", tool_calls=[], raw={}),
        )
        session.client = client
        assert session.run_turn("Ποια εφαρμογή έχει το πλάνο;") == 0
    finally:
        session.close()
    [answer] = [m for m in client.seen[-1] if m.get("role") == "tool"]
    assert '"id":"plan"' in answer["content"]
    assert "tool_unavailable" not in answer["content"]


@pytest.mark.parametrize("read_only", [True, False])
def test_refresh_reports_only_tools_available_in_the_current_mode(monkeypatch, read_only):
    from alysis_code.acp.agent import _refresh_owl_apps
    from alysis_code.cli_impl.commands import welcome

    catalog = {
        "catalog_id": "planner",
        "plugin_id": "hub.planner",
        "connection_id": "ca_work",
        "tools": [{"readOnly": read_only}],
    }
    session = SimpleNamespace(host_tool_inputs={}, mode="readonly")
    monkeypatch.setattr(hub_apps, "load_hub_catalogs", lambda **kw: ([catalog], {"loaded": 1}))
    monkeypatch.setattr(welcome, "_rebuild_session_tools_for_mode", lambda **kw: None)
    assert _refresh_owl_apps(session, frozenset(), "planner", "ca_work") is read_only


def test_catalog_limit_is_actionable_without_exposing_service_text(directory):
    cards = OwlConnections()

    def over_limit(_app):
        raise hub_apps.HubAppsError("connections_limit", "private provider detail")

    directory.connect = over_limit

    def choose(frame):
        if frame["stage"] != "card":
            return
        command = {"type": "connect.start", "requestId": frame["requestId"]}
        assert cards.command(command) == {"accepted": False, "reason": "connections_limit"}
        cards.command({**command, "type": "connect.dismiss"})

    cards.begin(choose)
    assert cards.check(REQUEST) == {"status": "dismissed"}


def test_only_eligible_desktop_apps_are_offered_and_duplicates_are_not_guessed(directory):
    from alysis_code.acp.owl_connections import desktop_directory

    entries = [
        {"id": "alysis.linear", "name": "Linear", "aliases": ["linear"]},
        {"id": "alysis.teams", "name": "Teams", "aliases": ["microsoft_teams"]},
        {"id": "custom.other", "name": "Other", "aliases": ["linear"]},
    ]
    cards = OwlConnections()
    cards.begin(lambda event: pytest.fail(str(event)))
    cards.desktop = desktop_directory(entries, frozenset({"microsoft_teams"}))
    assert list(cards.desktop) == ["alysis.linear"]
    directory.catalog = lambda query: {
        "apps": [{"name": "Linear", "catalog_id": "linear", "id": "hub.linear"}]
    }
    assert cards.search({"query": "Linear"})["apps"] == [{"id": "alysis.linear", "name": "Linear"}]
    assert cards.check({**REQUEST, "app": "Linear", "check_only": True}) == {
        "status": "notConnected"
    }
    cards.desktop_ready = lambda plugin: plugin == "alysis.linear"
    assert cards.check({**REQUEST, "app": "alysis.linear"}) == {"status": "connected"}
    entries[1]["aliases"].append("linear")
    cards.desktop = desktop_directory(entries, frozenset())
    assert cards.check({**REQUEST, "app": "linear"})["status"] == "unavailable"


def test_catalog_account_is_rechecked_before_a_desktop_offer(directory):
    cards = OwlConnections()
    cards.begin(lambda event: pytest.fail(str(event)))
    cards.desktop = {"alysis.notion": ("Notes", ("planner",))}
    cards.hub_loaded = lambda app: app == "planner"
    cards.refresh = lambda app, account: app == "planner" and account == "ca_planner"
    directory.active = True
    assert cards.check(REQUEST)["status"] == "connected"
    directory.active = False
    assert cards.check({**REQUEST, "check_only": True}) == {"status": "notConnected"}
    assert cards.check(REQUEST)["status"] == "unavailable"
