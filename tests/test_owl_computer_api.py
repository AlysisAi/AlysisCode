"""The computer host's loopback API, its MCP server and its start: who may do what, and how
the owl's model sees its tools."""

import io
import json
import threading
import urllib.error
import urllib.request

import pytest

from alysis_code.owl_computer.api import ComputerHostServer, grant_token
from alysis_code.owl_computer.host import OwlComputers
from alysis_code.owl_computer.mcp_server import (
    IMAGE_INPUT_META,
    READ_ONLY,
    ComputerHostClient,
    Server,
)
from alysis_code.owl_computer.service import read_bootstrap, serve
from tests._owl_computer_fakes import Clock, Guest

TOKEN = "t" * 40


@pytest.fixture
def api(tmp_path):
    guest = Guest()
    computers = OwlComputers(guest, tmp_path / "host", clock=Clock(), idle_check_seconds=None)
    server = ComputerHostServer(computers, TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield guest, computers, server
    server.shutdown()
    server.server_close()
    computers.close()


def call(server, method, path, body=None, token=TOKEN, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    request = urllib.request.Request(server.url + path, data=data, method=method)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            payload = response.read()
            kind = response.headers.get("Content-Type", "")
            return response.status, json.loads(payload) if kind.startswith(
                "application/json"
            ) else payload
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_nothing_is_answered_without_the_hosts_token_or_a_grant(api):
    _, _, server = api
    assert call(server, "GET", "/v1/status", token=None)[0] == 401
    assert call(server, "GET", "/v1/status", token="x" * 40)[0] == 401
    status, body = call(server, "GET", "/v1/status")
    assert status == 200 and body["protocol"] == 1


def test_a_grant_calls_tools_only_on_its_own_owl_and_never_in_another_conversations_turn(api):
    guest, _, server = api
    mine = call(server, "POST", "/v1/owls/research%20owl/grants")[1]
    other = call(server, "POST", "/v1/owls/research%20owl/grants")[1]
    elsewhere = call(server, "POST", "/v1/owls/writer/grants")[1]

    def run(text):
        return {"name": "computer_run", "arguments": {"command": text, "timeout": 5}}

    # No turn holds the computer: the owl host manages who uses it, and the call just runs.
    status, body = call(server, "POST", "/v1/call", run("write a.txt Ω"), token=mine["token"])
    assert status == 200 and body["result"]["exit_code"] == 0

    turn = call(server, "POST", "/v1/owls/research%20owl/turns", {"grant": mine["grant"]})[1]
    assert call(server, "POST", "/v1/call", run("echo mine"), token=mine["token"])[0] == 200
    status, body = call(server, "POST", "/v1/call", run("echo other"), token=other["token"])
    assert status == 409 and body["error"]["code"] == "busy"
    # Another owl's grant reaches only that owl's own computer.
    assert (
        call(server, "POST", "/v1/call", run("cat a.txt"), token=elsewhere["token"])[1]["result"][
            "stdout"
        ]
        == ""
    )
    # A grant never reaches what only the host may do.
    for method, path in [
        ("GET", "/v1/status"),
        ("POST", "/v1/owls/research%20owl/stop"),
        ("POST", "/v1/owls/research%20owl/turns"),
        ("GET", "/v1/owls/research%20owl/files"),
        ("DELETE", "/v1/owls/research%20owl"),
    ]:
        assert call(server, method, path, token=mine["token"])[0] == 403
    assert guest.commands == [
        ("research owl", "write a.txt Ω"),
        ("research owl", "echo mine"),
        ("writer", "cat a.txt"),
    ]

    call(server, "DELETE", f"/v1/turns/{turn['turn']}")
    assert call(server, "POST", "/v1/call", run("echo other"), token=other["token"])[0] == 200
    call(server, "DELETE", f"/v1/grants/{mine['grant']}")
    assert call(server, "POST", "/v1/call", run("echo"), token=mine["token"])[0] == 401


def test_the_owner_can_seal_a_grant_itself_and_nobody_else_can(api):
    _, _, server = api
    grant_id = "c" * 32
    token = grant_token(TOKEN, "Κουκουβάγια", grant_id)
    body = {"name": "computer_run", "arguments": {"command": "echo sealed", "timeout": 5}}
    status, answer = call(server, "POST", "/v1/call", body, token=token)
    assert status == 200 and answer["result"]["stdout"] == "echo sealed"
    # The same seal names the owl: it cannot be moved to another owl or made without the key.
    forged = grant_token("x" * 40, "Κουκουβάγια", grant_id)
    moved = token.replace(token.split(".")[1], grant_token(TOKEN, "other", grant_id).split(".")[1])
    for bad in (forged, moved, "g1.." + grant_id + ".", token + "x"):
        assert call(server, "POST", "/v1/call", body, token=bad)[0] == 401
    # The holder a turn names is the grant's id.
    call(
        server,
        "POST",
        "/v1/owls/%CE%9A%CE%BF%CF%85%CE%BA%CE%BF%CF%85%CE%B2%CE%AC%CE%B3%CE%B9%CE%B1/turns",
        {"grant": "d" * 32},
    )
    assert call(server, "POST", "/v1/call", body, token=token)[1]["error"]["code"] == "busy"


def test_the_host_runs_a_command_for_the_turn_and_hands_files_both_ways(api):
    _, computers, server = api
    turn = call(server, "POST", "/v1/owls/owl/turns")[1]["turn"]
    status, body = call(
        server, "POST", "/v1/owls/owl/run", {"command": "write out.txt done", "timeout": 5}
    )
    assert status == 200 and body["result"]["exit_code"] == 0

    status, record = call(
        server, "POST", "/v1/owls/owl/files?name=brief.txt", raw=b"from the person"
    )
    assert status == 200 and record["origin"] == "host"
    status, files = call(server, "GET", "/v1/owls/owl/files")
    assert [item["name"] for item in files["files"]] == ["brief.txt"]
    status, data = call(server, "GET", f"/v1/owls/owl/files/{record['id']}")
    assert data == b"from the person"

    status, body = call(server, "POST", "/v1/owls/owl/run", {"command": 7})
    assert status == 400
    call(server, "DELETE", f"/v1/turns/{turn}")
    status, body = call(server, "POST", "/v1/owls/owl/run", {"command": "echo late", "timeout": 5})
    assert status == 200 and body["result"]["stdout"] == "echo late"


def test_a_refusal_of_the_computer_reaches_the_caller_in_its_own_words(api):
    _, _, server = api
    grant = call(server, "POST", "/v1/owls/owl/grants")[1]
    call(server, "POST", "/v1/owls/owl/turns", {"grant": grant["grant"]})
    status, body = call(
        server,
        "POST",
        "/v1/call",
        {"name": "computer_click", "arguments": {"source_id": "old", "x": 1, "y": 1}},
        token=grant["token"],
    )
    assert status == 422 and body["error"]["code"] == "refused"
    assert "observe" in body["error"]["message"].lower()


# MCP ----------------------------------------------------------------------------------------


class Recorder(io.StringIO):
    def messages(self):
        return [json.loads(line) for line in self.getvalue().splitlines() if line]


def mcp(server, token, lines, **options):
    out = Recorder()
    mcp_server = Server(ComputerHostClient(server.url, token), out=out, **options)
    mcp_server.run((json.dumps(line) for line in lines), finish_calls=True)
    return {message.get("id"): message for message in out.messages()}


def test_the_mcp_server_lists_the_computer_tools_and_leaves_out_what_the_host_asks(api):
    _, _, server = api
    grant = call(server, "POST", "/v1/owls/owl/grants")[1]
    answers = mcp(
        server,
        grant["token"],
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ],
        leave_out=["computer_run"],
    )
    assert answers[1]["result"]["protocolVersion"] == "2025-03-26"
    names = {tool["name"] for tool in answers[2]["result"]["tools"]}
    assert "computer_observe" in names and "computer_run" not in names
    observe = next(t for t in answers[2]["result"]["tools"] if t["name"] == "computer_observe")
    assert observe["inputSchema"]["type"] == "object"
    assert observe["annotations"] == {"readOnlyHint": True}
    marked = {t["name"] for t in answers[2]["result"]["tools"] if t.get("annotations")}
    # Only tools that look are marked; anything that clicks, types, navigates or saves is not.
    assert marked <= READ_ONLY
    assert not marked & {"computer_click", "computer_type", "browser_navigate", "browser_click"}
    # What acts only inside the owl's own computer says so (person_request.py); website input
    # doesn't.
    inside = {
        t["name"]
        for t in answers[2]["result"]["tools"]
        if t.get("_meta") == {"alysis": {"ownComputer": True}}
    }
    assert "computer_observe" in inside
    # Pointer and keyboard input can land in the browser's window on the one desktop.
    assert not inside & {"computer_click", "computer_type", "computer_key", "computer_scroll"}
    if "browser_click" in names:
        assert "browser_navigate" in inside
        assert not inside & {"browser_click", "browser_type", "browser_fill", "browser_upload"}


def test_a_screenshot_reaches_the_model_as_an_image_and_a_refusal_as_an_error(api):
    _, _, server = api
    grant = call(server, "POST", "/v1/owls/owl/grants")[1]
    call(server, "POST", "/v1/owls/owl/turns", {"grant": grant["grant"]})
    answers = mcp(
        server,
        grant["token"],
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "computer_observe", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "computer_click",
                    "arguments": {"source_id": "stale", "x": 3, "y": 4},
                    "_meta": {IMAGE_INPUT_META: True},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "computer_run", "arguments": {}},
            },
        ],
        leave_out=["computer_run"],
    )
    content = answers[1]["result"]["content"]
    assert content[0]["type"] == "image" and content[0]["mimeType"] == "image/png"
    assert json.loads(content[1]["text"])["source_id"]
    assert answers[2]["result"]["isError"] is True
    assert answers[3]["error"]["code"] == -32602


def test_the_mcp_server_talks_only_to_this_devices_loopback():
    for url in ["http://example.com:1", "https://127.0.0.1:1", "http://10.0.0.2:1"]:
        with pytest.raises(ValueError):
            ComputerHostClient(url, TOKEN)


# Start ----------------------------------------------------------------------------------


def test_a_bad_bootstrap_is_refused_with_a_code_and_a_good_one_answers_ready(tmp_path, monkeypatch):
    # Any test machine: the budget is checked against this device's cores and memory.
    monkeypatch.setattr("alysis_code.bots.local_resources.host_resources", lambda: (8, 16384))
    out = io.StringIO()
    with pytest.raises(ValueError):
        serve(io.BytesIO(b'{"token": "short"}\n'), out, provider_for=lambda *_: Guest())
    assert json.loads(out.getvalue()) == {"type": "error", "protocol": 1, "code": "settings"}

    bootstrap = {
        "directory": str(tmp_path / "host"),
        "token": TOKEN,
        "bundle": str(tmp_path / "image"),
        "resources": {"cpu_budget": 2, "memory_mib": 3072},
    }
    reader, writer = _pipe()
    out = io.StringIO()
    ready = threading.Event()
    thread = threading.Thread(
        target=serve,
        args=(reader, out),
        kwargs={"provider_for": lambda *_: Guest(), "ready": ready},
        daemon=True,
    )
    writer.write((json.dumps(bootstrap) + "\n").encode())
    writer.flush()
    thread.start()
    assert ready.wait(10)
    answer = json.loads(out.getvalue())
    assert answer["type"] == "ready" and answer["url"].startswith("http://127.0.0.1:")
    writer.close()  # the owner goes away: the host stops
    thread.join(10)
    assert not thread.is_alive()


def test_bootstrap_fields_are_checked(tmp_path):
    good = {"directory": str(tmp_path / "data"), "token": TOKEN, "bundle": str(tmp_path / "image")}
    assert read_bootstrap((json.dumps(good) + "\n").encode()).idle_seconds == 300
    never = {**good, "idle_seconds": None}
    assert read_bootstrap((json.dumps(never) + "\n").encode()).idle_seconds is None
    for bad in [
        {**good, "extra": 1},
        {**good, "directory": "relative"},
        {**good, "idle_seconds": -1},
        {**good, "token": "short"},
    ]:
        with pytest.raises(ValueError):
            read_bootstrap((json.dumps(bad) + "\n").encode())


def _pipe():
    import os

    read_fd, write_fd = os.pipe()
    return os.fdopen(read_fd, "rb", buffering=0), os.fdopen(write_fd, "wb", buffering=0)


def test_an_unexpected_failure_reaches_the_caller_as_one_plain_sentence_and_the_owner_log_whole(
    api, capsys, monkeypatch
):
    from alysis_code.bots import diagnostics

    _, computers, server = api
    recorded = []
    monkeypatch.setattr(
        diagnostics, "record", lambda event, error=None, **facts: recorded.append((event, error))
    )
    grant = call(server, "POST", "/v1/owls/owl/grants")[1]

    def broken(*_args, **_kwargs):
        raise RuntimeError("guest socket C:\\Users\\Γιώργος\\secret closed")

    monkeypatch.setattr(computers, "call", broken)
    status, body = call(
        server,
        "POST",
        "/v1/call",
        {"name": "computer_observe", "arguments": {}},
        token=grant["token"],
    )
    assert status == 500
    assert body["error"] == {
        "code": "internal",
        "message": "The owl's computer could not do that. Nothing more is known here.",
    }
    errors = capsys.readouterr().err
    assert "POST /v1/call failed" in errors and "RuntimeError" in errors
    assert [event for event, _ in recorded] == ["computer_host_request_failed"]


def test_requests_on_one_kept_connection_never_read_each_others_bodies(api):
    import http.client

    _, _, server = api
    host, port = server.url.removeprefix("http://").split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=10)
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
    try:
        # Neither route reads its body; the next request on the connection must still be read whole.
        for path in ("/v1/owls/owl/start", "/v1/owls/owl/viewers", "/v1/owls/owl/grants"):
            connection.request(
                "POST", path, body=json.dumps({"ignored": "Ω" * 10}), headers=headers
            )
            response = connection.getresponse()
            body = json.loads(response.read())
            assert response.status in {200, 422}, (path, body)
        connection.request("GET", "/v1/status", headers=headers)
        response = connection.getresponse()
        assert response.status == 200 and json.loads(response.read())["protocol"] == 1
    finally:
        connection.close()
