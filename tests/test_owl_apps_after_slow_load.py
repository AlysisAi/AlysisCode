"""A chat whose connected apps were slow to list gets them before its next turn, and find_apps
reads a phrase that names apps among other words."""

import json
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from alysis_code import hub_apps
from alysis_code.acp.agent import _attach_missing_owl_apps, _fetch_missing_owl_apps
from alysis_code.acp.owl_connections import OwlConnections
from alysis_code.agent.session import create_session
from alysis_code.cli_impl.commands import welcome
from alysis_code.config import AppConfig
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_owl_reload import setup
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace  # noqa: F401 (fixture)
from tests.test_plugin_hub import _listing

ACCOUNTS = [
    {
        "app": "gmail",
        "id": "ca_mail",
        "label": "Αλληλογραφία",
        "status": "active",
        "selected": True,
    },
    {"app": "notion", "id": "ca_notes", "status": "active", "selected": True},
]


def _tools(app: str, connection: str) -> dict:
    listing = _listing(app, tested=True)
    send = {"name": f"{app.upper()}_SEND", "description": "Αποστολή", "hints": {}}
    send["input_schema"] = {"type": "object", "properties": {}}
    return {**listing, "tools": [*listing["tools"], send], "connection_id": connection}


@pytest.fixture
def broker(monkeypatch):
    """The account's broker on this machine, each app's tool list as slow as its delay."""
    delays: dict[str, float] = {}
    reads: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path.split("/")
            if path[1:] == ["connections"]:
                body = {"schema_version": 1, "connections": ACCOUNTS, "account_selection": 1}
            else:
                connection = path[2]
                app = next(row["app"] for row in ACCOUNTS if row["id"] == connection)
                reads.append(app)
                time.sleep(delays.get(app, 0))
                body = _tools(app, connection)
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except OSError:
                pass  # The engine stopped waiting for this answer.

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(
        hub_apps.HubAppsClient,
        "from_saved_account",
        lambda **kw: hub_apps.HubAppsClient("slk_test", url=url, **kw),
    )
    monkeypatch.setattr(hub_apps, "_tools_cache", {})
    # The engine's own limit for one app's tool list, shortened so the test stays quick.
    monkeypatch.setattr(hub_apps, "_LOAD_TIMEOUT_S", 0.4)
    try:
        yield SimpleNamespace(delays=delays, reads=reads)
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def chat(monkeypatch):
    """A chat's own tool inputs, and the app tools a rebuild gives it."""
    session = SimpleNamespace(host_tool_inputs={"connector_mcp": []}, mode="review", tools={})

    def rebuild(*, session, mode):
        assert mode == session.mode
        session.tools = {
            c["catalog_id"]: [t["name"] for t in c["tools"]]
            for c in session.host_tool_inputs["connector_mcp"]
        }

    monkeypatch.setattr(welcome, "_rebuild_session_tools_for_mode", rebuild)
    return session


def _turn(cards):
    cards.begin(None)
    cards.before_turn()
    cards.await_missing()


def test_a_tool_list_slower_than_the_limit_leaves_only_that_app_out(broker):
    broker.delays["gmail"] = 1.5
    catalogs, status = hub_apps.load_hub_catalogs()
    assert [c["catalog_id"] for c in catalogs] == ["notion"]
    assert status["failed"] == ["gmail"]
    assert hub_apps.missing_hub_apps(status)


@pytest.mark.parametrize(
    ("status", "missing"),
    [
        ({"loaded": 1, "failed": ["gmail"]}, True),
        ({"loaded": 0, "error": "offline"}, True),
        ({"loaded": 0, "error": "provider_unavailable"}, True),
        ({"loaded": 0, "error": "signed_out"}, False),
        ({"loaded": 0, "error": "connections_limit"}, False),
        ({"loaded": 2}, False),
        (None, False),
    ],
)
def test_only_a_load_that_can_work_later_counts_as_missing(status, missing):
    assert hub_apps.missing_hub_apps(status) is missing


def test_the_chat_gets_the_app_bound_as_at_its_start_and_keeps_the_ones_it_has(broker, chat):
    broker.delays["gmail"] = 1.5
    opening, status = hub_apps.load_hub_catalogs()
    chat.host_tool_inputs["connector_mcp"] = [*opening]
    cards = OwlConnections()
    cards.fetch_missing = lambda: _fetch_missing_owl_apps(chat, frozenset())
    cards.attach_missing = lambda fetched: _attach_missing_owl_apps(chat, fetched)
    cards.opened(hub_apps.missing_hub_apps(status))
    broker.delays["gmail"] = 0
    broker.reads.clear()

    _turn(cards)
    inputs = chat.host_tool_inputs["connector_mcp"]
    assert [c["catalog_id"] for c in inputs] == ["notion", "gmail"]
    assert inputs[0] is opening[0]  # The app it had keeps its binding.
    assert chat.tools["gmail"] == ["GMAIL_READ", "GMAIL_SEND"]
    assert broker.reads == ["gmail"] and chat.owl_apps_generation == 1

    # Each action needs the approval it needs in a chat that loaded the app at its start.
    hub_apps._tools_cache.clear()
    fresh, _ = hub_apps.load_hub_catalogs()
    assert inputs[1] == next(c for c in fresh if c["catalog_id"] == "gmail")
    assert {t["name"]: t["effect"] for t in inputs[1]["tools"]}["GMAIL_SEND"] != "read"

    # A chat with all its apps never loads them again.
    broker.reads.clear()
    _turn(cards)
    assert not broker.reads and chat.owl_apps_generation == 1


def test_an_app_added_in_a_chat_that_only_reads_can_write_once_the_mode_changes(broker, tmp_path):
    session = create_session(
        cfg=AppConfig(model="test-model"),
        root=tmp_path,
        mode="readonly",
        yes=False,
        max_steps=None,
        no_log=True,
        client_override=_Model("ok"),
        connector_mcp=[],
    )

    def gmail():
        return sorted(name for name in session.tools if "gmail" in name)

    with closing(session):
        fetched = _fetch_missing_owl_apps(session, frozenset())
        assert not _attach_missing_owl_apps(session, fetched)
        assert gmail() == ["mcp__hub_gmail__read"]
        welcome._rebuild_session_tools_for_mode(session=session, mode="review")
        assert gmail() == ["mcp__hub_gmail__read", "mcp__hub_gmail__send"]


def test_an_app_the_chat_leaves_out_or_an_account_it_already_has_stays_as_it_is(broker, chat):
    notes = {**_tools("notion", "ca_old"), "plugin_id": "hub.notion", "catalog_id": "notion"}
    chat.host_tool_inputs["connector_mcp"] = [notes]
    fetched = _fetch_missing_owl_apps(chat, frozenset({"gmail"}))
    assert not _attach_missing_owl_apps(chat, fetched)
    assert chat.host_tool_inputs["connector_mcp"] == [notes]
    assert not broker.reads and not hasattr(chat, "owl_apps_generation")


def test_a_load_that_keeps_failing_waits_longer_each_time():
    loads = []
    now = [0.0]
    cards = OwlConnections()
    cards.clock = lambda: now[0]
    cards.attach_missing = lambda _fetched: len(loads) < 4
    cards.fetch_missing = lambda: loads.append(now[0]) or ([], {})
    cards.opened(True)
    for _ in range(40):
        _turn(cards)
        now[0] += 30
    # At once, then after 2, 4 and 8 minutes, when the apps came; never again after that.
    assert loads == [0, 120, 360, 840]


def test_a_chat_that_opened_with_its_apps_does_not_load_them_again():
    loads = []
    cards = OwlConnections()
    cards.fetch_missing = lambda: loads.append(1)
    cards.opened(False)
    _turn(cards)
    _turn(cards)
    assert not loads


def test_a_load_that_breaks_counts_as_one_that_failed(monkeypatch):
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    cards = OwlConnections()
    now = [0.0]
    cards.clock = lambda: now[0]
    loads = []

    def breaks():
        loads.append(now[0])
        raise RuntimeError("δίκτυο")

    cards.fetch_missing = breaks
    cards.opened(True)
    for _ in range(3):
        _turn(cards)
        now[0] += 60
    assert loads == [0, 120]


class _Seeing(_Model):
    """A model that notes which apps' tools each request names."""

    def __init__(self):
        super().__init__("Εντάξει.")
        self.apps = []

    def chat(self, *, messages, tools=None, **kwargs):
        sent = json.dumps([messages, tools], ensure_ascii=False).lower()
        self.apps.append({app for app in ("gmail", "notion") if f"hub {app} (2)" in sent})
        return super().chat(messages=messages)


@pytest.fixture
def owls(workspace, broker, monkeypatch):  # noqa: F811 - the fixture imported above
    """A real engine whose first chat opened without Gmail."""
    model = _Seeing()
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        params = setup(host)
        params["_meta"]["alysis"]["apps"] = True
        broker.delays["gmail"] = 1.5
        created = host.call("session/new", params)
        assert created["_meta"]["alysis"]["apps"] == {"loaded": 1}
        yield SimpleNamespace(host=host, model=model, chat=created["sessionId"], params=params)


def test_an_owl_chat_whose_apps_were_slow_to_list_has_them_on_its_next_turn(owls, broker):
    broker.delays["gmail"] = 0
    broker.reads.clear()
    owls.host.call("session/prompt", _owl_prompt(owls.chat, "one", "Ποια email θέλουν απάντηση;"))
    owls.host.call("session/prompt", _owl_prompt(owls.chat, "two", "Και από χθες;"))
    assert owls.model.apps == [{"gmail", "notion"}] * 2
    # The first turn read only the app that was missing; the second read nothing.
    assert broker.reads == ["gmail"]


def test_while_a_chat_waits_for_its_apps_stop_and_other_chats_are_answered(
    owls, broker, monkeypatch
):
    monkeypatch.setattr(hub_apps, "_LOAD_TIMEOUT_S", 6)
    broker.delays["gmail"] = 3
    host = owls.host
    other = host.call("session/new", host.setup(""))["sessionId"]
    broker.reads.clear()
    prompt = host.request("session/prompt", _owl_prompt(owls.chat, "one", "Τι νέα;"))
    started = time.monotonic()
    assert host.ask(other, "Was ist neu?")["stopReason"] == "end_turn"
    line = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": owls.chat}}
    host._to_agent.write(json.dumps(line) + "\n")
    host._to_agent.flush()
    assert host.answer(prompt)["result"]["stopReason"] == "cancelled"
    assert time.monotonic() - started < 2.5
    assert len(owls.model.apps) == 1  # The stopped turn asked the model nothing.

    # What came after the Stop joins the next turn, and isn't read a second time.
    host.call("session/prompt", _owl_prompt(owls.chat, "two", "Και τώρα;"))
    assert owls.model.apps[-1] == {"gmail", "notion"}
    assert broker.reads == ["gmail"]


DIRECTORY = [
    {"id": "hub.gmail", "catalog_id": "gmail", "name": "Gmail"},
    {"id": "hub.outlook", "catalog_id": "outlook", "name": "Outlook"},
    {"id": "hub.bigmailer", "catalog_id": "bigmailer", "name": "BigMailer"},
    {"id": "hub.imerologio", "catalog_id": "imerologio", "name": "Ημερολόγιο"},
    {"id": "hub.kailendar", "catalog_id": "kailendar", "name": "कैलेंडर"},
    {"id": "hub.patithin", "catalog_id": "patithin", "name": "ปฏิทิน"},
]


class Directory:
    """The account's app directory, matching a query as the broker does: a part of a name."""

    def __init__(self):
        self.queries = []
        self.failing = set()

    def catalog(self, query):
        self.queries.append(query)
        if query in self.failing:
            raise hub_apps.HubAppsError("offline")
        wanted = query.lower()
        return {
            "apps": [
                a for a in DIRECTORY if wanted in a["name"].lower() or wanted in a["catalog_id"]
            ]
        }


@pytest.fixture
def directory(monkeypatch):
    client = Directory()
    monkeypatch.setattr(hub_apps.HubAppsClient, "from_saved_account", lambda **kw: client)
    cards = OwlConnections()
    cards.begin(lambda frame: pytest.fail("A search never shows a card."))
    return client, cards


def test_a_phrase_finds_the_apps_its_words_name_best_match_first(directory):
    client, cards = directory
    found = cards.search_tool().run({"query": "email inbox Gmail Outlook mail"})
    assert found == {
        "apps": [
            {"id": "gmail", "name": "Gmail"},
            {"id": "outlook", "name": "Outlook"},
            {"id": "bigmailer", "name": "BigMailer"},
        ],
        "partial": False,
    }
    assert client.queries[0] == "email inbox Gmail Outlook mail"
    assert sorted(client.queries[1:]) == ["email", "gmail", "inbox", "mail", "outlook"]


def test_a_phrase_in_another_language_finds_its_app(directory):
    client, cards = directory
    found = cards.search({"query": "Το ΗΜΕΡΟΛΌΓΙΟ μου"})
    assert found == {"apps": [{"id": "imerologio", "name": "Ημερολόγιο"}], "partial": False}


@pytest.mark.parametrize(
    ("query", "word", "app"),
    [("मेरा कैलेंडर", "कैलेंडर", "kailendar"), ("ปฏิทิน ของฉัน", "ปฏิทิน", "patithin")],
)
def test_a_word_keeps_the_marks_its_letters_carry(directory, query, word, app):
    client, cards = directory
    assert [row["id"] for row in cards.search({"query": query})["apps"]] == [app]
    assert word in client.queries


def test_a_name_found_whole_is_looked_up_once(directory):
    client, cards = directory
    assert cards.search({"query": "Gmail"})["apps"][0] == {"id": "gmail", "name": "Gmail"}
    assert client.queries == ["Gmail"]


def test_a_word_that_could_not_be_looked_up_marks_the_list_partial(directory):
    client, cards = directory
    client.failing = {"outlook"}
    found = cards.search({"query": "gmail or outlook"})
    assert found == {
        "apps": [{"id": "gmail", "name": "Gmail"}, {"id": "bigmailer", "name": "BigMailer"}],
        "partial": True,
    }


def test_a_desktop_app_named_in_a_phrase_is_found_and_covers_its_catalog_twin(directory):
    _, cards = directory
    cards.desktop = {"alysis.google_gmail": ("Gmail", ("google_gmail", "gmail"))}
    found = cards.search({"query": "my email in gmail"})
    assert found["apps"][0] == {"id": "alysis.google_gmail", "name": "Gmail"}
    assert "gmail" not in [app["id"] for app in found["apps"]]
