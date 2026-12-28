from __future__ import annotations

import json
import queue
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from websockets.sync.server import ServerConnection, serve

from alysis_code.ide import cdp_websocket_transport as cdp_transport
from alysis_code.ide.cdp_websocket_transport import (
    WebSocketCdpTransport,
    WebSocketCdpTransportFactory,
    validate_cdp_websocket_url,
)
from alysis_code.ide.managed_browser import (
    BrowserCancelledError,
    BrowserDialogOpenError,
    BrowserError,
    BrowserLimitError,
    BrowserPageCrashedError,
    BrowserPageUnreachableError,
    BrowserSecurityError,
    BrowserTimeoutError,
)

_CLOSED = object()


def test_global_download_events_do_not_consume_page_events():
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        download = {
            "method": "Browser.downloadProgress",
            "params": {"guid": "owned", "state": "completed"},
        }
        page = {"method": "Page.loadEventFired", "params": {}, "sessionId": "page"}
        connection.receive_json(page)
        connection.receive_json(download)
        assert transport.drain_browser_events(max_events=10, timeout=1) == [download]
        assert transport.drain_events(session_id="page", max_events=10, timeout=1) == [page]
    finally:
        transport.close(timeout=1)


class FakeWebSocket:
    def __init__(self) -> None:
        self.inbound: queue.Queue[object] = queue.Queue()
        self.outbound: queue.Queue[dict[str, Any]] = queue.Queue()
        self.closed = threading.Event()
        self.close_calls = 0

    def send(self, message: str | bytes) -> None:
        if self.closed.is_set():
            raise ConnectionError("closed")
        self.outbound.put(json.loads(message))

    def recv(self, timeout: float | None = None, *, decode: bool | None = None) -> str | bytes:
        del decode
        try:
            value = self.inbound.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError from exc
        if value is _CLOSED:
            raise ConnectionError("closed")
        assert isinstance(value, str | bytes)
        return value

    def close(self) -> None:
        self.close_calls += 1
        self.closed.set()
        self.inbound.put(_CLOSED)

    def receive_json(self, payload: dict[str, Any]) -> None:
        self.inbound.put(json.dumps(payload, separators=(",", ":")))

    def next_command(self, method: str, timeout: float = 1.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        unmatched: list[dict[str, Any]] = []
        try:
            while time.monotonic() < deadline:
                try:
                    command = self.outbound.get(timeout=min(0.05, deadline - time.monotonic()))
                except queue.Empty:
                    continue
                if command.get("method") == method:
                    return command
                unmatched.append(command)
        finally:
            for command in unmatched:
                self.outbound.put(command)
        raise AssertionError(f"CDP command {method} was not sent")

    def respond(self, command: dict[str, Any], result: dict[str, Any] | None = None) -> None:
        self.receive_json({"id": command["id"], "result": result or {}})


@pytest.mark.parametrize(
    "url",
    (
        "wss://127.0.0.1:9222/devtools/browser/id",
        "ws://localhost:9222/devtools/browser/id",
        "ws://192.168.1.4:9222/devtools/browser/id",
        "ws://127.0.0.1:9222/json/version",
        "ws://user:secret@127.0.0.1:9222/devtools/browser/id",
        "ws://127.0.0.1:9222/devtools/browser/id?token=value",
    ),
)
def test_endpoint_validation_rejects_nonliteral_or_untrusted_urls(url: str) -> None:
    with pytest.raises(BrowserSecurityError):
        validate_cdp_websocket_url(url)


@pytest.mark.parametrize(
    "url",
    (
        "ws://127.0.0.1:9222/devtools/browser/id-1",
        "ws://127.12.34.56:65535/devtools/browser/browser.1",
        "ws://[::1]:9222/devtools/browser/id_1",
    ),
)
def test_endpoint_validation_accepts_literal_loopback_urls(url: str) -> None:
    assert validate_cdp_websocket_url(url) == url


def test_factory_disables_proxy_compression_and_caps_messages() -> None:
    connection = FakeWebSocket()
    captured: dict[str, Any] = {}

    def connector(url: str, **kwargs: Any) -> FakeWebSocket:
        captured["url"] = url
        captured.update(kwargs)
        return connection

    transport = WebSocketCdpTransportFactory(connector=connector).connect(
        "ws://127.0.0.1:9222/devtools/browser/id",
        timeout=0.5,
    )
    try:
        assert captured["proxy"] is None
        assert captured["compression"] is None
        assert captured["max_size"] == 8 * 1024 * 1024
        assert captured["url"].startswith("ws://127.0.0.1:")
    finally:
        transport.close(timeout=0.2)


def test_default_websockets_adapter_round_trips_against_loopback_server() -> None:
    def handler(websocket: ServerConnection) -> None:
        command = json.loads(websocket.recv())
        websocket.send(json.dumps({"id": command["id"], "result": {"ready": True}}))

    server = serve(handler, "127.0.0.1", 0)
    server_thread = threading.Thread(target=server.serve_forever)
    server_thread.start()
    port = server.socket.getsockname()[1]
    transport = WebSocketCdpTransportFactory().connect(
        f"ws://127.0.0.1:{port}/devtools/browser/integration",
        timeout=1,
    )
    try:
        assert transport.call("Browser.getVersion", timeout=1) == {"ready": True}
    finally:
        transport.close(timeout=0.2)
        server.shutdown()
        server_thread.join(timeout=1)


@pytest.mark.parametrize("cancelled", (False, True), ids=("timeout", "cancel"))
def test_factory_interrupts_slow_connect_and_closes_late_connection(cancelled: bool) -> None:
    connection = FakeWebSocket()
    entered = threading.Event()
    release = threading.Event()
    cancel = threading.Event()

    def connector(url: str, **kwargs: Any) -> FakeWebSocket:
        del url, kwargs
        entered.set()
        release.wait(timeout=1)
        return connection

    if cancelled:
        threading.Thread(
            target=lambda: (entered.wait(timeout=1), cancel.set()),
            daemon=True,
        ).start()
    expected = BrowserCancelledError if cancelled else BrowserTimeoutError
    with pytest.raises(expected):
        WebSocketCdpTransportFactory(connector=connector).connect(
            "ws://127.0.0.1:9222/devtools/browser/id",
            timeout=0.05 if not cancelled else 1,
            cancel=cancel.is_set if cancelled else None,
        )
    release.set()
    assert connection.closed.wait(timeout=1)


def test_concurrent_calls_correlate_out_of_order_responses() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    results: dict[str, Any] = {}

    def invoke(name: str) -> None:
        results[name] = transport.call(name, timeout=1.0)

    first = threading.Thread(target=invoke, args=("Runtime.evaluate",))
    second = threading.Thread(target=invoke, args=("DOM.getDocument",))
    first.start()
    second.start()
    commands = [connection.outbound.get(timeout=1), connection.outbound.get(timeout=1)]
    for command in reversed(commands):
        connection.respond(command, {"method": command["method"]})
    first.join(timeout=1)
    second.join(timeout=1)
    try:
        assert results["Runtime.evaluate"] == {"method": "Runtime.evaluate"}
        assert results["DOM.getDocument"] == {"method": "DOM.getDocument"}
    finally:
        transport.close(timeout=0.2)


def test_unknown_and_duplicate_response_ids_fail_transport() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    connection.receive_json({"id": 999, "result": {}})
    assert connection.closed.wait(timeout=1)
    with pytest.raises(BrowserSecurityError, match="unknown or duplicated"):
        transport.call("Runtime.evaluate", timeout=0.2)


def test_duplicate_response_id_after_completed_call_fails_transport() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    result: dict[str, Any] = {}

    def call() -> None:
        result.update(transport.call("Runtime.evaluate", timeout=1))

    thread = threading.Thread(target=call)
    thread.start()
    command = connection.outbound.get(timeout=1)
    connection.respond(command, {"value": 1})
    thread.join(timeout=1)
    assert result == {"value": 1}
    connection.respond(command, {"value": 2})
    assert connection.closed.wait(timeout=1)
    with pytest.raises(BrowserSecurityError, match="unknown or duplicated"):
        transport.call("DOM.getDocument", timeout=0.2)


@pytest.mark.parametrize(
    "payload",
    (
        b'{"id":1,"id":1,"result":{}}',
        b'{"method":"Runtime.event","params":{"value":NaN}}',
        b"[]",
        b"x" * (8 * 1024 * 1024 + 1),
    ),
    ids=("duplicate-key", "non-finite", "non-object", "oversized"),
)
def test_malformed_or_oversized_frames_fail_closed(payload: bytes) -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    connection.inbound.put(payload)
    assert connection.closed.wait(timeout=1)
    with pytest.raises(BrowserSecurityError):
        transport.call("Runtime.evaluate", timeout=0.2)


def test_an_answer_too_large_to_read_fails_its_command_and_the_browser_goes_on() -> None:
    """A page can make an answer as large as it likes (a very long article's accessibility tree):
    the command that asked for it is refused, unread, and the browser and its other commands go
    on, as a refusal and not a lost browser."""
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}

    def read() -> None:
        try:
            transport.call("Accessibility.getFullAXTree", session_id="page", timeout=1)
        except BrowserError as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=read)
    thread.start()
    command = connection.next_command("Accessibility.getFullAXTree")
    name = '{"role":{"value":"StaticText"},"name":{"value":"Θεσσαλονίκη, Ελλάδα"}},'
    huge = (
        f'{{"id":{command["id"]},"result":{{"nodes":['
        + name * (8 * 1024 * 1024 // len(name.encode()) + 1)
        + '{}]},"sessionId":"page"}'
    )
    connection.inbound.put(huge.encode())
    thread.join(timeout=1)
    try:
        assert isinstance(outcome.get("error"), BrowserLimitError)
        assert transport.healthy and not connection.closed.is_set()
        after: dict[str, Any] = {}
        follow = threading.Thread(
            target=lambda: after.update(transport.call("DOM.getDocument", timeout=1))
        )
        follow.start()
        connection.respond(connection.next_command("DOM.getDocument"), {"root": {"nodeId": 1}})
        follow.join(timeout=1)
        assert after == {"root": {"nodeId": 1}}
    finally:
        transport.close(timeout=0.2)


def test_an_oversized_answer_to_no_command_still_fails_closed() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    connection.inbound.put(b'{"id":77,"result":{"x":"' + b"x" * (8 * 1024 * 1024) + b'"}}')
    assert connection.closed.wait(timeout=1)
    with pytest.raises(BrowserSecurityError, match="unknown or duplicated"):
        transport.call("Runtime.evaluate", timeout=0.2)


def test_timeout_interrupts_all_pending_calls_and_closes_connection() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    started = time.monotonic()
    with pytest.raises(BrowserTimeoutError):
        transport.call("Runtime.evaluate", timeout=0.05)
    assert time.monotonic() - started < 0.5
    assert connection.closed.wait(timeout=1)
    assert not transport.healthy
    with pytest.raises(BrowserTimeoutError):
        transport.call("DOM.getDocument", timeout=0.2)


def test_timeout_interrupts_a_blocked_socket_write() -> None:
    class BlockingSendWebSocket(FakeWebSocket):
        def __init__(self) -> None:
            super().__init__()
            self.send_entered = threading.Event()
            self.send_release = threading.Event()

        def send(self, message: str | bytes) -> None:
            self.send_entered.set()
            self.send_release.wait(timeout=1)
            if not self.closed.is_set():
                super().send(message)

        def close(self) -> None:
            self.send_release.set()
            super().close()

    connection = BlockingSendWebSocket()
    transport = WebSocketCdpTransport(connection)
    started = time.monotonic()
    with pytest.raises(BrowserTimeoutError):
        transport.call("Runtime.evaluate", timeout=0.05)
    assert connection.send_entered.is_set()
    assert time.monotonic() - started < 0.5
    assert connection.closed.wait(timeout=1)


def test_cancellation_interrupts_pending_call() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    cancelled = threading.Event()

    def cancel() -> bool:
        return cancelled.is_set()

    def trigger() -> None:
        connection.outbound.get(timeout=1)
        cancelled.set()

    threading.Thread(target=trigger, daemon=True).start()
    with pytest.raises(BrowserCancelledError):
        transport.call("Runtime.evaluate", timeout=1, cancel=cancel)
    assert connection.closed.wait(timeout=1)
    assert not transport.healthy


def test_cancellation_before_dispatch_preserves_healthy_connection() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        assert transport.healthy
        with pytest.raises(BrowserCancelledError):
            transport.call("Runtime.evaluate", timeout=1, cancel=lambda: True)
        assert transport.healthy
        assert connection.outbound.empty()
    finally:
        transport.close(timeout=0.2)
    assert not transport.healthy


def test_event_queue_is_bounded_and_reports_drops() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection, max_event_count=2)
    for index in range(3):
        connection.receive_json(
            {
                "method": "Runtime.consoleAPICalled",
                "params": {"index": index},
                "sessionId": "session-1",
            }
        )
    deadline = time.monotonic() + 1
    while transport.dropped_event_count == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    events = transport.drain_events(session_id="session-1", max_events=10, timeout=0.2)
    try:
        assert events[0] == {
            "method": "Alysis.eventsDropped",
            "params": {"count": 1},
            "sessionId": "session-1",
        }
        assert [event["params"]["index"] for event in events[1:]] == [1, 2]
    finally:
        transport.close(timeout=0.2)


def _run_guarded_navigation(
    transport: WebSocketCdpTransport,
    authorize: Callable[[str], str],
    outcome: dict[str, Any],
) -> threading.Thread:
    def run() -> None:
        try:
            outcome["result"] = transport.guarded_navigate(
                "https://example.com/",
                session_id="session-1",
                authorize_url=authorize,
                timeout=2,
            )
        except BaseException as exc:  # noqa: BLE001 - asserted by tests
            outcome["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def _pause(
    connection: FakeWebSocket,
    request_id: str,
    url: str,
    *,
    response: bool = False,
    session_id: str = "session-1",
    padding: str | None = None,
) -> None:
    params: dict[str, Any] = {
        "requestId": request_id,
        "request": {"url": url},
    }
    if response:
        params["responseStatusCode"] = 200
    if padding is not None:
        params["padding"] = padding
    connection.receive_json(
        {
            "method": "Fetch.requestPaused",
            "params": params,
            "sessionId": session_id,
        }
    )


def _enable_persistent_guard(connection: FakeWebSocket) -> dict[str, Any]:
    auto_attach = connection.next_command("Target.setAutoAttach")
    assert auto_attach["params"] == {
        "autoAttach": True,
        "waitForDebuggerOnStart": True,
        "flatten": True,
    }
    connection.respond(auto_attach)
    lifecycle = connection.next_command("Page.setLifecycleEventsEnabled")
    assert lifecycle["params"] == {"enabled": True}
    connection.respond(lifecycle)
    enable = connection.next_command("Fetch.enable")
    connection.respond(enable)
    return enable


def _emit_document_load(connection: FakeWebSocket, loader_id: str) -> None:
    connection.receive_json(
        {
            "method": "Page.lifecycleEvent",
            "params": {
                "frameId": "frame-1",
                "loaderId": loader_id,
                "name": "load",
                "timestamp": 1.0,
            },
            "sessionId": "session-1",
        }
    )


def _complete_public_navigation(
    transport: WebSocketCdpTransport,
    connection: FakeWebSocket,
    authorize: Callable[[str], str],
) -> dict[str, Any]:
    outcome: dict[str, Any] = {}
    thread = _run_guarded_navigation(transport, authorize, outcome)
    _enable_persistent_guard(connection)
    navigate = connection.next_command("Page.navigate")
    _pause(connection, "initial-request", "https://example.com/")
    connection.respond(connection.next_command("Fetch.continueRequest"))
    _pause(connection, "initial-response", "https://example.com/", response=True)
    connection.respond(connection.next_command("Fetch.continueResponse"))
    connection.respond(navigate, {"frameId": "frame-1", "loaderId": "loader-1"})
    _emit_document_load(connection, "loader-1")
    thread.join(timeout=1)
    assert thread.is_alive() is False
    assert "error" not in outcome
    return outcome["result"]


def _commit_without_load(connection: FakeWebSocket) -> None:
    _enable_persistent_guard(connection)
    navigate = connection.next_command("Page.navigate")
    _pause(connection, "initial-request", "https://example.com/")
    connection.respond(connection.next_command("Fetch.continueRequest"))
    connection.respond(navigate, {"frameId": "frame-1", "loaderId": "loader-1"})


def test_a_website_that_never_answers_is_given_up_and_the_browser_stays() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}
    try:
        thread = _run_guarded_navigation(transport, lambda url: url, outcome)
        _enable_persistent_guard(connection)
        navigate = connection.next_command("Page.navigate")
        _pause(connection, "initial-request", "https://example.com/")
        connection.respond(connection.next_command("Fetch.continueRequest"))
        stop = connection.next_command("Page.stopLoading", timeout=3)
        assert stop["sessionId"] == "session-1"
        connection.respond(stop)
        # Chromium then ends the navigation it had pending.
        connection.respond(navigate, {"frameId": "frame-1", "errorText": "net::ERR_ABORTED"})
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert isinstance(outcome["error"], BrowserPageUnreachableError)
        assert outcome["error"].net_error == "net::ERR_TIMED_OUT"
        # Its other pages, and the guard for what this one still loads, are as they were.
        assert transport.healthy and not connection.closed.is_set()
        _pause(connection, "late-request", "https://cdn.example.com/app.js")
        continued = connection.next_command("Fetch.continueRequest")
        assert continued["params"]["requestId"] == "late-request"
    finally:
        transport.close(timeout=0.2)


@pytest.mark.parametrize("asked", ["before", "on leaving"])
def test_opening_an_address_from_a_page_that_shows_a_dialog_reports_the_dialog(asked: str) -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}
    opening = {
        "method": "Page.javascriptDialogOpening",
        "params": {"type": "beforeunload", "message": "Να φύγω;", "url": "https://example.com/a"},
        "sessionId": "session-1",
    }
    try:
        if asked == "before":
            connection.receive_json(opening)
            deadline = time.monotonic() + 2
            while transport.open_dialog(session_id="session-1") is None:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            thread = _run_guarded_navigation(transport, lambda url: url, outcome)
            navigate = None
        else:
            thread = _run_guarded_navigation(transport, lambda url: url, outcome)
            _enable_persistent_guard(connection)
            navigate = connection.next_command("Page.navigate")
            connection.receive_json(opening)
        thread.join(timeout=1.5)
        assert not thread.is_alive()
        assert isinstance(outcome["error"], BrowserDialogOpenError)
        assert outcome["error"].dialog_message == "Να φύγω;"
        # The browser is as it was: the dialog can be answered, and the page then goes on.
        assert transport.healthy and not connection.closed.is_set()
        answer = threading.Thread(
            target=lambda: outcome.update(
                answered=transport.call(
                    "Page.handleJavaScriptDialog",
                    {"accept": True},
                    session_id="session-1",
                    timeout=2,
                )
            )
        )
        answer.start()
        connection.respond(connection.next_command("Page.handleJavaScriptDialog"))
        answer.join(timeout=3)
        assert outcome["answered"] == {}
        if navigate is not None:
            connection.respond(navigate, {"frameId": "frame-1", "loaderId": "loader-2"})
            time.sleep(0.05)
        assert transport.healthy
    finally:
        transport.close(timeout=0.2)


def test_a_committed_page_whose_load_event_is_late_is_returned_still_loading() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}
    try:
        thread = _run_guarded_navigation(transport, lambda url: url, outcome)
        _commit_without_load(connection)
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert outcome["result"]["loaderId"] == "loader-1"
        assert outcome["result"]["loadEventPending"] is True
        assert transport.healthy and not connection.closed.is_set()
        # The guard stays installed for what the page loads afterwards.
        _pause(connection, "late-request", "https://cdn.example.com/app.js")
        continued = connection.next_command("Fetch.continueRequest")
        assert continued["params"]["requestId"] == "late-request"
        connection.respond(continued)
    finally:
        transport.close(timeout=0.2)


def test_a_ready_page_does_not_wait_for_its_load_event_forever(monkeypatch) -> None:
    from alysis_code.ide import cdp_websocket_transport as module

    monkeypatch.setattr(module, "_LOAD_GRACE_AFTER_READY_SECONDS", 0.2)
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}
    try:
        thread = _run_guarded_navigation(transport, lambda url: url, outcome)
        _commit_without_load(connection)
        started = time.monotonic()
        connection.receive_json(
            {
                "method": "Page.lifecycleEvent",
                "params": {
                    "frameId": "frame-1",
                    "loaderId": "loader-1",
                    "name": "DOMContentLoaded",
                },
                "sessionId": "session-1",
            }
        )
        thread.join(timeout=3)
        assert outcome["result"]["loadEventPending"] is True
        assert time.monotonic() - started < 1.5  # well before the 2 s deadline
        assert transport.healthy
    finally:
        transport.close(timeout=0.2)


def _emit_lifecycle(
    connection: FakeWebSocket, name: str, loader_id: str, *, frame_id: str = "frame-1"
) -> None:
    connection.receive_json(
        {
            "method": "Page.lifecycleEvent",
            "params": {"frameId": frame_id, "loaderId": loader_id, "name": name},
            "sessionId": "session-1",
        }
    )


def _navigation_that_started(
    connection: FakeWebSocket, *, before_answer: tuple[tuple[str, str], ...] = ()
) -> None:
    """Page.navigate commits loader-1 in frame-1; ``before_answer`` are documents (frame,
    loader) the browser reports as started before that answer arrives."""
    _enable_persistent_guard(connection)
    navigate = connection.next_command("Page.navigate")
    _pause(connection, "initial-request", "https://example.com/")
    connection.respond(connection.next_command("Fetch.continueRequest"))
    for frame_id, loader_id in before_answer:
        _emit_lifecycle(connection, "init", loader_id, frame_id=frame_id)
    connection.respond(navigate, {"frameId": "frame-1", "loaderId": "loader-1"})


@pytest.mark.parametrize("replacements", [1, 3])
@pytest.mark.parametrize("first_reported_before_answer", [True, False])
def test_a_page_that_replaces_itself_is_returned_when_its_replacement_has_loaded(
    replacements: int, first_reported_before_answer: bool
) -> None:
    # A redirect written in the page: the committed document is replaced before it becomes
    # ready, so its own load never comes. The page is done when the last replacement loads.
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}
    try:
        thread = _run_guarded_navigation(transport, lambda url: url, outcome)
        first = (("frame-1", "loader-1"),)
        _navigation_that_started(
            connection, before_answer=first if first_reported_before_answer else ()
        )
        started = time.monotonic()
        if not first_reported_before_answer:
            _emit_lifecycle(connection, "init", "loader-1")
        for index in range(replacements):
            _emit_lifecycle(connection, "init", f"loader-{index + 2}")
        last = f"loader-{replacements + 1}"
        _emit_lifecycle(connection, "DOMContentLoaded", last)
        _emit_lifecycle(connection, "load", last)
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert time.monotonic() - started < 1.0  # not the 2 s the navigation may take
        assert outcome["result"]["loaderId"] == last
        assert "loadEventPending" not in outcome["result"]
        assert transport.healthy and not connection.closed.is_set()
    finally:
        transport.close(timeout=0.2)


def test_a_replacement_that_is_ready_but_slow_to_load_is_returned_still_loading(
    monkeypatch,
) -> None:
    from alysis_code.ide import cdp_websocket_transport as module

    monkeypatch.setattr(module, "_LOAD_GRACE_AFTER_READY_SECONDS", 0.2)
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}
    try:
        thread = _run_guarded_navigation(transport, lambda url: url, outcome)
        _navigation_that_started(connection)
        started = time.monotonic()
        _emit_lifecycle(connection, "init", "loader-1")
        _emit_lifecycle(connection, "DOMContentLoaded", "loader-1")
        _emit_lifecycle(connection, "init", "loader-2")
        time.sleep(0.4)  # the first document's readiness no longer counts
        assert thread.is_alive()
        _emit_lifecycle(connection, "DOMContentLoaded", "loader-2")
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert time.monotonic() - started < 1.5
        assert outcome["result"]["loaderId"] == "loader-2"
        assert outcome["result"]["loadEventPending"] is True
        assert transport.healthy
    finally:
        transport.close(timeout=0.2)


@pytest.mark.parametrize(
    ("other_frame", "other_loader", "before_answer"),
    [
        # A frame inside the page finishes: that is not the page.
        ("frame-2", "loader-9", False),
        # A document the navigated frame started before the committed one belongs to the
        # page this navigation left.
        ("frame-1", "loader-0", True),
    ],
    ids=["a-frame-inside-the-page", "the-page-that-was-left"],
)
def test_only_a_document_that_replaced_the_committed_one_stands_for_the_page(
    other_frame: str, other_loader: str, before_answer: bool
) -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}
    try:
        thread = _run_guarded_navigation(transport, lambda url: url, outcome)
        other = ((other_frame, other_loader),)
        _navigation_that_started(connection, before_answer=other if before_answer else ())
        _emit_lifecycle(connection, "init", "loader-1")
        if not before_answer:
            _emit_lifecycle(connection, "init", other_loader, frame_id=other_frame)
        _emit_lifecycle(connection, "load", other_loader, frame_id=other_frame)
        time.sleep(0.3)
        assert thread.is_alive()
        _emit_lifecycle(connection, "load", "loader-1")
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert outcome["result"]["loaderId"] == "loader-1"
        assert "loadEventPending" not in outcome["result"]
    finally:
        transport.close(timeout=0.2)


def test_a_page_that_shows_a_dialog_while_loading_is_returned_at_once() -> None:
    # A dialog blocks the page, so its load event waits for an answer: navigation hands the
    # page back as still loading right away instead of waiting out the grace or the deadline.
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}
    try:
        thread = _run_guarded_navigation(transport, lambda url: url, outcome)
        _commit_without_load(connection)
        connection.receive_json(
            {
                "method": "Page.lifecycleEvent",
                "params": {
                    "frameId": "frame-1",
                    "loaderId": "loader-1",
                    "name": "DOMContentLoaded",
                },
                "sessionId": "session-1",
            }
        )
        started = time.monotonic()
        connection.receive_json(_dialog_event("session-1", "Καλώς ήρθατε 欢迎", "alert"))
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert time.monotonic() - started < 0.5
        assert outcome["result"]["loaderId"] == "loader-1"
        assert outcome["result"]["loadEventPending"] is True
        assert transport.healthy and not connection.closed.is_set()
    finally:
        transport.close(timeout=0.2)


def test_a_frame_from_another_site_reports_its_dialogs_before_it_runs() -> None:
    from alysis_code.ide.managed_browser import BrowserDialogOpenError

    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _complete_public_navigation(transport, connection, lambda url: url)
        connection.receive_json(
            {
                "method": "Target.attachedToTarget",
                "sessionId": "session-1",
                "params": {
                    "sessionId": "pay-frame",
                    "waitingForDebugger": True,
                    "targetInfo": {"targetId": "PAY", "type": "iframe", "url": ""},
                },
            }
        )
        sent = []
        for method in ("Target.setAutoAttach", "Fetch.enable"):
            command = connection.next_command(method)
            connection.respond(command)
        # Page events are on before the frame runs, so a dialog it opens while loading is seen.
        enable = connection.next_command("Page.enable")
        sent.append(enable["sessionId"])
        connection.respond(enable)
        resume = connection.next_command("Runtime.runIfWaitingForDebugger")
        sent.append(resume["sessionId"])
        connection.respond(resume)
        assert sent == ["pay-frame", "pay-frame"]
        _until(lambda: transport.guarded_frame_sessions(session_id="session-1"))
        connection.receive_json(_dialog_event("pay-frame", "Επιβεβαίωση πληρωμής; 确认付款？"))
        _until(lambda: transport.open_dialog(session_id="pay-frame"))
        # A read of that frame fails at once instead of waiting for an answer.
        started = time.monotonic()
        with (
            pytest.raises(BrowserDialogOpenError, match="确认付款"),
            transport.yielding_to_dialogs(),
        ):
            transport.call("Accessibility.getFullAXTree", session_id="pay-frame", timeout=2)
        assert time.monotonic() - started < 0.5 and transport.healthy
    finally:
        transport.close(timeout=1)


def test_a_network_error_page_keeps_the_browser_and_its_guard() -> None:
    from alysis_code.ide.managed_browser import BrowserPageUnreachableError

    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}
    try:
        thread = _run_guarded_navigation(transport, lambda url: url, outcome)
        _enable_persistent_guard(connection)
        navigate = connection.next_command("Page.navigate")
        connection.respond(
            navigate,
            {
                "frameId": "frame-1",
                "loaderId": "l-1",
                "errorText": "net::ERR_TUNNEL_CONNECTION_FAILED",
            },
        )
        thread.join(timeout=2)
        error = outcome.get("error")
        assert isinstance(error, BrowserPageUnreachableError)
        assert error.net_error == "net::ERR_TUNNEL_CONNECTION_FAILED"
        assert "could not be reached (net::ERR_TUNNEL_CONNECTION_FAILED)" in str(error)
        assert transport.healthy and not connection.closed.is_set()
        _pause(connection, "next-request", "https://example.org/")
        continued = connection.next_command("Fetch.continueRequest")
        connection.respond(continued)
    finally:
        transport.close(timeout=0.2)


def test_unreachable_page_never_reflects_page_text() -> None:
    from alysis_code.ide.managed_browser import BrowserPageUnreachableError

    assert BrowserPageUnreachableError("<script>alert(1)</script>").net_error is None
    assert str(BrowserPageUnreachableError(None)) == "This address could not be reached."


@pytest.mark.parametrize("response_stage", [False, True])
def test_a_request_the_page_cancelled_while_paused_does_not_close_the_browser(
    response_stage: bool,
) -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _complete_public_navigation(transport, connection, lambda url: url)
        _pause(connection, "cancelled", "https://cdn.example.com/a.js", response=response_stage)
        command = connection.next_command(
            "Fetch.continueResponse" if response_stage else "Fetch.continueRequest"
        )
        connection.receive_json(
            {"id": command["id"], "error": {"code": -32602, "message": "Invalid InterceptionId."}}
        )
        _pause(connection, "next", "https://example.com/b.js")
        continued = connection.next_command("Fetch.continueRequest")
        assert continued["params"]["requestId"] == "next"
        connection.respond(continued)
        assert transport.healthy and not connection.closed.is_set()
    finally:
        transport.close(timeout=0.2)


def test_other_refusals_to_continue_still_fail_closed() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _complete_public_navigation(transport, connection, lambda url: url)
        _pause(connection, "odd", "https://cdn.example.com/a.js")
        command = connection.next_command("Fetch.continueRequest")
        connection.receive_json({"id": command["id"], "error": {"code": -32000, "message": "no"}})
        assert connection.closed.wait(timeout=1)
    finally:
        transport.close(timeout=0.2)


def test_a_navigation_that_never_commits_still_fails_closed() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}
    try:
        thread = _run_guarded_navigation(transport, lambda url: url, outcome)
        _enable_persistent_guard(connection)
        connection.next_command("Page.navigate")  # never answered
        thread.join(timeout=4)
        assert isinstance(outcome.get("error"), BrowserTimeoutError)
        assert not transport.healthy
    finally:
        transport.close(timeout=0.2)


def test_dropped_diagnostics_do_not_abort_guarded_navigation() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection, max_event_count=2)
    outcome: dict[str, Any] = {}
    thread = _run_guarded_navigation(transport, lambda url: url, outcome)
    _enable_persistent_guard(connection)
    navigate = connection.next_command("Page.navigate")
    for index in range(20):
        connection.receive_json(
            {
                "method": "Runtime.consoleAPICalled",
                "params": {"index": index},
                "sessionId": "session-1",
            }
        )
    # Interception must still authorize the request after diagnostics overflow.
    _pause(connection, "top", "https://example.com/")
    connection.respond(connection.next_command("Fetch.continueRequest"))
    connection.respond(navigate, {"frameId": "frame-1", "loaderId": "loader-1"})
    _emit_document_load(connection, "loader-1")
    thread.join(timeout=1)
    try:
        assert not thread.is_alive()
        assert outcome == {"result": {"frameId": "frame-1", "loaderId": "loader-1"}}
        assert transport.dropped_event_count > 0
        assert transport.healthy
    finally:
        transport.close(timeout=0.2)


def test_dropped_lifecycle_event_still_aborts_guarded_navigation() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection, max_event_count=1)
    outcome: dict[str, Any] = {}
    thread = _run_guarded_navigation(transport, lambda url: url, outcome)
    _enable_persistent_guard(connection)
    connection.next_command("Page.navigate")
    # Hold the consumer while the actual queue eviction path drops a load
    # event. This makes the loss deterministic regardless of thread scheduling.
    with transport._event_changed:
        transport._route_message(
            {
                "method": "Page.lifecycleEvent",
                "params": {"name": "load", "loaderId": "loader-1"},
                "sessionId": "session-1",
            },
            size_bytes=100,
        )
        transport._route_message(
            {"method": "Runtime.consoleAPICalled", "params": {}, "sessionId": "session-1"},
            size_bytes=100,
        )
    thread.join(timeout=1)
    try:
        assert not thread.is_alive()
        assert isinstance(outcome.get("error"), BrowserSecurityError)
        assert "lifecycle events overflowed" in str(outcome["error"])
        assert not transport.healthy
    finally:
        transport.close(timeout=0.2)


def test_guarded_navigation_authorizes_redirects_subresources_and_both_stages() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    authorized: list[str] = []

    def authorize(url: str) -> str:
        authorized.append(url)
        return url

    outcome: dict[str, Any] = {}
    thread = _run_guarded_navigation(transport, authorize, outcome)
    enable = _enable_persistent_guard(connection)
    assert enable["params"]["patterns"] == [
        {"urlPattern": "*", "requestStage": "Request"},
        {"urlPattern": "*", "requestStage": "Response"},
    ]
    navigate = connection.next_command("Page.navigate")

    stages = (
        ("top-request", "https://example.com/", False, "Fetch.continueRequest"),
        ("top-response", "https://example.com/", True, "Fetch.continueResponse"),
        ("redirect", "https://www.example.com/redirected", False, "Fetch.continueRequest"),
        ("asset-request", "https://cdn.example.com/app.js", False, "Fetch.continueRequest"),
        ("asset-response", "https://cdn.example.com/app.js", True, "Fetch.continueResponse"),
    )
    for request_id, url, response, expected_method in stages:
        _pause(connection, request_id, url, response=response)
        command = connection.next_command(expected_method)
        assert command["params"]["requestId"] == request_id
        connection.respond(command)

    connection.respond(navigate, {"frameId": "frame-1", "loaderId": "loader-1"})
    _emit_document_load(connection, "loader-1")
    thread.join(timeout=1)
    try:
        assert outcome == {"result": {"frameId": "frame-1", "loaderId": "loader-1"}}
        assert authorized == [
            "https://example.com/",
            "https://example.com/",
            "https://example.com/",
            "https://www.example.com/redirected",
            "https://cdn.example.com/app.js",
            "https://cdn.example.com/app.js",
        ]
    finally:
        transport.close(timeout=0.2)


def test_persistent_guard_authorizes_post_load_xhr() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    authorized: list[str] = []

    def authorize(url: str) -> str:
        authorized.append(url)
        return url

    try:
        _complete_public_navigation(transport, connection, authorize)
        _pause(connection, "post-load-xhr", "https://api.example.com/data")
        continued = connection.next_command("Fetch.continueRequest")
        assert continued["params"]["requestId"] == "post-load-xhr"
        connection.respond(continued)
        deadline = time.monotonic() + 1
        while "https://api.example.com/data" not in authorized and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "https://api.example.com/data" in authorized
        assert connection.closed.is_set() is False
    finally:
        transport.close(timeout=0.2)


@pytest.mark.parametrize(
    ("method", "params"),
    (
        ("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": 1, "y": 1}),
        ("Input.insertText", {"text": "submit"}),
    ),
    ids=("click-triggered-navigation", "type-triggered-submission"),
)
def test_persistent_guard_blocks_private_request_during_input_action(
    method: str,
    params: dict[str, Any],
) -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)

    def authorize(url: str) -> str:
        if "127.0.0.1" in url:
            raise BrowserSecurityError("private destination")
        return url

    _complete_public_navigation(transport, connection, authorize)
    outcome: dict[str, BaseException] = {}

    def input_action() -> None:
        try:
            transport.call(method, params, session_id="session-1", timeout=1)
        except BaseException as exc:  # noqa: BLE001 - asserted below
            outcome["error"] = exc

    action = threading.Thread(target=input_action)
    action.start()
    connection.next_command(method)
    _pause(connection, "private-after-input", "http://127.0.0.1/admin")
    failed = connection.next_command("Fetch.failRequest")
    assert failed["params"] == {
        "requestId": "private-after-input",
        "errorReason": "BlockedByClient",
    }
    connection.respond(failed)
    assert connection.closed.wait(timeout=1)
    action.join(timeout=1)
    assert isinstance(outcome.get("error"), BrowserSecurityError)


def test_a_request_whose_destination_cannot_be_checked_is_refused_and_the_browser_keeps_going() -> (
    None
):
    """A slow or failing DNS lookup (often an ad or tracker host) refuses that request only."""
    from alysis_code.ide.managed_browser import (
        BrowserDestinationTimeoutError,
        BrowserDestinationUnresolvedError,
    )

    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)

    def authorize(url: str) -> str:
        if "slow-dns" in url:
            raise BrowserDestinationTimeoutError("Browser destination resolution timed out.")
        if "no-dns" in url:
            raise BrowserDestinationUnresolvedError(
                "Browser destination could not be resolved safely."
            )
        return url

    _complete_public_navigation(transport, connection, authorize)
    for request_id, url in (
        ("slow", "https://slow-dns.example/t.js"),
        ("none", "https://no-dns.example/p.gif"),
    ):
        _pause(connection, request_id, url)
        failed = connection.next_command("Fetch.failRequest")
        assert failed["params"] == {"requestId": request_id, "errorReason": "BlockedByClient"}
        connection.respond(failed)
    _pause(connection, "fine", "https://example.com/app.js")
    continued = connection.next_command("Fetch.continueRequest")
    assert continued["params"]["requestId"] == "fine"
    connection.respond(continued)
    assert not connection.closed.is_set()
    assert transport.healthy and transport.failure is None
    transport.close(timeout=0.2)


def test_persistent_guard_pauses_and_guards_popup_before_resuming_it() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)

    def authorize(url: str) -> str:
        if "127.0.0.1" in url:
            raise BrowserSecurityError("private destination")
        return url

    _complete_public_navigation(transport, connection, authorize)
    connection.receive_json(
        {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": "popup-session",
                "waitingForDebugger": True,
                "targetInfo": {
                    "targetId": "popup-target",
                    "type": "page",
                    "url": "",
                },
            },
            "sessionId": "session-1",
        }
    )
    child_auto_attach = connection.next_command("Target.setAutoAttach")
    assert child_auto_attach["sessionId"] == "popup-session"
    assert child_auto_attach["params"]["waitForDebuggerOnStart"] is True
    connection.respond(child_auto_attach)
    child_fetch = connection.next_command("Fetch.enable")
    assert child_fetch["sessionId"] == "popup-session"
    assert child_fetch["params"]["patterns"] == [
        {"urlPattern": "*", "requestStage": "Request"},
        {"urlPattern": "*", "requestStage": "Response"},
    ]
    connection.respond(child_fetch)
    resume = connection.next_command("Runtime.runIfWaitingForDebugger")
    assert resume["sessionId"] == "popup-session"
    connection.respond(resume)

    _pause(
        connection,
        "private-popup-request",
        "http://127.0.0.1/private",
        session_id="popup-session",
    )
    failed = connection.next_command("Fetch.failRequest")
    assert failed["sessionId"] == "popup-session"
    assert failed["params"] == {
        "requestId": "private-popup-request",
        "errorReason": "BlockedByClient",
    }
    connection.respond(failed)
    assert connection.closed.wait(timeout=1)
    with pytest.raises(BrowserSecurityError, match="private destination"):
        transport.call("Runtime.evaluate", timeout=0.2)


class _RecordingWebSocket(FakeWebSocket):
    """Remembers the method of every command the transport sent."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[str] = []

    def send(self, message: str | bytes) -> None:
        self.sent.append(json.loads(message).get("method"))
        super().send(message)


def _navigate_without_pausing(transport, connection, url: str) -> dict[str, Any]:
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["result"] = transport.guarded_navigate(
                url,
                session_id="session-1",
                authorize_url=lambda candidate: candidate,
                timeout=2,
                pause_requests=False,
            )
        except BaseException as exc:  # noqa: BLE001 - asserted by tests
            outcome["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    connection.respond(connection.next_command("Target.setAutoAttach"))
    connection.respond(connection.next_command("Page.setLifecycleEventsEnabled"))
    # The page's requests leave on their own: the navigation is answered without any of them
    # having been paused or continued.
    connection.respond(
        connection.next_command("Page.navigate"), {"frameId": "frame-1", "loaderId": "loader-1"}
    )
    _emit_document_load(connection, "loader-1")
    thread.join(timeout=1)
    assert thread.is_alive() is False
    assert "error" not in outcome
    return outcome["result"]


@pytest.mark.parametrize(
    "url",
    (
        "https://example.com/",
        # A page in another script and an internationalized host load the same way.
        "https://xn--mxahbxey0c.example/%CE%B1%CE%BD%CE%B1%CE%B6%CE%AE%CF%84%CE%B7%CF%83%CE%B7?q=%E5%A4%A9%E6%B0%94",
    ),
)
def test_a_browser_behind_a_validating_proxy_navigates_without_pausing_any_request(url) -> None:
    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        result = _navigate_without_pausing(transport, connection, url)
        assert result["loaderId"] == "loader-1"
        assert transport.healthy
        assert not [method for method in connection.sent if method.startswith("Fetch.")]
    finally:
        transport.close(timeout=1)


@pytest.mark.parametrize("target_type", ("iframe", "page", "worker"))
def test_frames_popups_and_workers_are_still_tracked_and_resumed_without_a_request_pause(
    target_type: str,
) -> None:
    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _navigate_without_pausing(transport, connection, "https://example.com/")
        _attach_child(connection, "child-session", target_type, "https://other.example/")
        if target_type == "iframe":
            # A frame from another site still reports its dialogs before it runs.
            enable = connection.next_command("Page.enable")
            assert enable["sessionId"] == "child-session"
            connection.respond(enable)
        resume = connection.next_command("Runtime.runIfWaitingForDebugger")
        assert resume["sessionId"] == "child-session"
        connection.respond(resume)
        if target_type == "iframe":
            _until(lambda: transport.guarded_frame_sessions(session_id="session-1"))
            assert transport.guarded_frame_sessions(session_id="session-1") == {
                "child-session-target": "child-session"
            }
        if target_type == "page":
            _until(lambda: transport.guarded_page_sessions(session_id="session-1"))
            assert transport.guarded_page_sessions(session_id="session-1") == {
                "child-session-target": "child-session"
            }
        assert transport.healthy and not connection.closed.is_set()
        assert not [method for method in connection.sent if method.startswith("Fetch.")]
    finally:
        transport.close(timeout=1)


def test_the_address_given_is_still_checked_when_requests_are_not_paused() -> None:
    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)

    def authorize(url: str) -> str:
        raise BrowserSecurityError("private destination")

    try:
        with pytest.raises(BrowserSecurityError, match="private destination"):
            transport.guarded_navigate(
                "http://169.254.169.254/latest/meta-data",
                session_id="session-1",
                authorize_url=authorize,
                timeout=1,
                pause_requests=False,
            )
        assert "Page.navigate" not in connection.sent
    finally:
        transport.close(timeout=0.2)


def test_the_request_pause_choice_is_a_plain_yes_or_no() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        with pytest.raises(BrowserError):
            transport.guarded_navigate(
                "https://example.com/",
                session_id="session-1",
                authorize_url=lambda url: url,
                timeout=1,
                pause_requests="no",  # type: ignore[arg-type]
            )
    finally:
        transport.close(timeout=0.2)


def _attach_child(connection, session_id: str, target_type: str, url: str) -> None:
    connection.receive_json(
        {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": session_id,
                "waitingForDebugger": True,
                "targetInfo": {"targetId": session_id + "-target", "type": target_type, "url": url},
            },
            "sessionId": "session-1",
        }
    )
    auto_attach = connection.next_command("Target.setAutoAttach")
    assert auto_attach["sessionId"] == session_id
    connection.respond(auto_attach)


def test_dedicated_worker_without_fetch_domain_runs_under_its_documents_guard() -> None:
    """Chromium has no Fetch domain on dedicated workers; their requests pause on the page."""
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)

    def authorize(url: str) -> str:
        if "127.0.0.1" in url:
            raise BrowserSecurityError("private destination")
        return url

    try:
        _complete_public_navigation(transport, connection, authorize)
        _attach_child(connection, "worker-session", "worker", "blob:https://example.com/w")
        fetch = connection.next_command("Fetch.enable")
        assert fetch["sessionId"] == "worker-session"
        connection.receive_json(
            {"id": fetch["id"], "error": {"code": -32601, "message": "'Fetch.enable' wasn't found"}}
        )
        resume = connection.next_command("Runtime.runIfWaitingForDebugger")
        assert resume["sessionId"] == "worker-session"
        connection.respond(resume)
        # The worker's request arrives on the owning document's session and is authorized.
        _pause(connection, "worker-fetch", "https://api.example.com/data")
        continued = connection.next_command("Fetch.continueRequest")
        assert continued["params"]["requestId"] == "worker-fetch"
        connection.respond(continued)
        assert transport.healthy and not connection.closed.is_set()
        # A private destination from it is still refused and fails closed.
        _pause(connection, "worker-private", "http://127.0.0.1/admin")
        failed = connection.next_command("Fetch.failRequest")
        connection.respond(failed)
        assert connection.closed.wait(timeout=1)
    finally:
        transport.close(timeout=0.2)


@pytest.mark.parametrize(
    ("target_type", "code"),
    (("shared_worker", -32601), ("service_worker", -32601), ("worker", -32000)),
)
def test_other_children_without_a_guard_still_fail_closed(target_type: str, code: int) -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _complete_public_navigation(transport, connection, lambda url: url)
        _attach_child(connection, "child-session", target_type, "https://example.com/w.js")
        fetch = connection.next_command("Fetch.enable")
        connection.receive_json({"id": fetch["id"], "error": {"code": code, "message": "no"}})
        assert connection.closed.wait(timeout=1)
        assert not transport.healthy
    finally:
        transport.close(timeout=0.2)


def _open_page(transport, connection, pause: bool) -> None:
    """A page opened under the guard, with or without every request paused for a check."""
    if pause:
        _complete_public_navigation(transport, connection, lambda url: url)
    else:
        _navigate_without_pausing(transport, connection, "https://example.com/")


def _announce(
    connection,
    session_id: str,
    target_type: str,
    *,
    under: str = "session-1",
    waiting: bool = True,
    url: str = "https://other.example/",
) -> None:
    """The browser announces a frame, popup or worker attached under ``under``."""
    connection.receive_json(
        {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": session_id,
                "waitingForDebugger": waiting,
                "targetInfo": {"targetId": session_id + "-target", "type": target_type, "url": url},
            },
            "sessionId": under,
        }
    )


def _went_away(connection, session_id: str, *, under: str = "session-1") -> None:
    connection.receive_json(
        {
            "method": "Target.detachedFromTarget",
            "params": {"sessionId": session_id},
            "sessionId": under,
        }
    )


def _answer(connection, method: str, session_id: str) -> None:
    command = connection.next_command(method)
    assert command["sessionId"] == session_id
    connection.respond(command)


def _refuse(connection, method: str, session_id: str, code: int) -> None:
    command = connection.next_command(method)
    assert command["sessionId"] == session_id
    connection.receive_json({"id": command["id"], "error": {"code": code, "message": "no"}})


def _guard_child(
    connection, session_id: str, target_type: str, *, under: str = "session-1", pause: bool = False
) -> None:
    """A child announced paused gets its guard and is resumed."""
    _announce(connection, session_id, target_type, under=under)
    _answer(connection, "Target.setAutoAttach", session_id)
    if pause:
        _answer(connection, "Fetch.enable", session_id)
    if target_type == "iframe":
        _answer(connection, "Page.enable", session_id)
    _answer(connection, "Runtime.runIfWaitingForDebugger", session_id)


@pytest.mark.parametrize("pause", (False, True))
def test_a_worklet_runs_although_it_has_no_children_or_requests_to_guard(pause: bool) -> None:
    """A page's audio processing runs in a worklet. Chromium has neither a Target nor a Fetch
    domain on it ("method not found"): it starts no frames or workers and makes no requests."""
    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _open_page(transport, connection, pause)
        _announce(connection, "worklet-session", "worklet", url="https://example.com/call")
        _refuse(connection, "Target.setAutoAttach", "worklet-session", -32601)
        if pause:
            _refuse(connection, "Fetch.enable", "worklet-session", -32601)
        _answer(connection, "Runtime.runIfWaitingForDebugger", "worklet-session")
        # The browser and the page go on: the next worker is guarded as usual.
        _guard_child(connection, "worker-session", "worker", pause=pause)
        assert transport.healthy and not connection.closed.is_set()
    finally:
        transport.close(timeout=1)


@pytest.mark.parametrize("pause", (False, True))
def test_a_child_that_fails_to_take_its_guard_for_another_reason_still_fails_closed(
    pause: bool,
) -> None:
    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _open_page(transport, connection, pause)
        _announce(connection, "worklet-session", "worklet", url="https://example.com/call")
        _refuse(connection, "Target.setAutoAttach", "worklet-session", -32000)
        assert connection.closed.wait(timeout=1)
        assert not transport.healthy
    finally:
        transport.close(timeout=0.2)


@pytest.mark.parametrize("target_type", ("service_worker", "shared_worker", "worker", "iframe"))
def test_a_target_already_running_is_followed_where_requests_are_not_paused(
    target_type: str,
) -> None:
    """A service worker a site left running is announced unpaused when the site is opened
    again (in another tab, after another site, or from a saved profile)."""
    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _open_page(transport, connection, pause=False)
        _announce(connection, "running-session", target_type, waiting=False)
        _answer(connection, "Target.setAutoAttach", "running-session")
        if target_type == "iframe":
            _answer(connection, "Page.enable", "running-session")
            _until(lambda: transport.guarded_frame_sessions(session_id="session-1"))
        # It never paused, so it is not resumed; the next paused child still is.
        _guard_child(connection, "paused-session", "worker")
        assert connection.sent.count("Runtime.runIfWaitingForDebugger") == 1
        assert transport.healthy and not connection.closed.is_set()
    finally:
        transport.close(timeout=1)


@pytest.mark.parametrize("pause", (False, True))
def test_frames_and_workers_that_start_in_the_same_moment_wait_their_turn(pause: bool) -> None:
    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)
    count = 40
    try:
        _open_page(transport, connection, pause)
        for index in range(count):
            _announce(connection, f"child-{index}", "iframe" if index % 2 else "worker")
        # Only a few are given their guard side by side; the others wait, still paused.
        _until(lambda: connection.sent.count("Target.setAutoAttach") == 1 + 8)
        time.sleep(0.05)
        assert connection.sent.count("Target.setAutoAttach") == 1 + 8
        assert transport.healthy and not connection.closed.is_set()
        resumed: set[str] = set()
        deadline = time.monotonic() + 5
        while len(resumed) < count and time.monotonic() < deadline:
            try:
                command = connection.outbound.get(timeout=0.05)
            except queue.Empty:
                continue
            if command["method"] == "Runtime.runIfWaitingForDebugger":
                resumed.add(command["sessionId"])
            connection.respond(command)
        assert resumed == {f"child-{index}" for index in range(count)}
        _until(lambda: len(transport.guarded_frame_sessions(session_id="session-1")) == count // 2)
        assert transport.healthy and not connection.closed.is_set()
    finally:
        transport.close(timeout=1)


def test_a_target_that_ends_while_it_waits_its_turn_is_never_commanded() -> None:
    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _open_page(transport, connection, pause=False)
        for index in range(8):
            _announce(connection, f"busy-{index}", "worker")
        _until(lambda: connection.sent.count("Target.setAutoAttach") == 1 + 8)
        # Every worker is busy: this one waits, and ends before its turn comes.
        _announce(connection, "short-lived", "worker")
        _went_away(connection, "short-lived")
        _announce(connection, "after-it", "worker")
        commanded: set[str] = set()
        deadline = time.monotonic() + 5
        resumed: set[str] = set()
        while len(resumed) < 9 and time.monotonic() < deadline:
            try:
                command = connection.outbound.get(timeout=0.05)
            except queue.Empty:
                continue
            commanded.add(command["sessionId"])
            if command["method"] == "Runtime.runIfWaitingForDebugger":
                resumed.add(command["sessionId"])
            connection.respond(command)
        assert resumed == {f"busy-{index}" for index in range(8)} | {"after-it"}
        assert "short-lived" not in commanded
        assert transport.healthy and not connection.closed.is_set()
    finally:
        transport.close(timeout=1)


@pytest.mark.parametrize("pause", (False, True))
def test_what_a_frame_started_is_forgotten_when_the_frame_goes_away(pause: bool) -> None:
    """The browser reports only the frame that went away, not the workers and frames inside
    it. Page after page they once added up until the browser was closed for having too many."""
    from alysis_code.ide.managed_browser import BrowserPageUnavailableError

    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _open_page(transport, connection, pause)
        for visit in range(40):
            frame, inner, worker = f"frame-{visit}", f"inner-{visit}", f"worker-{visit}"
            _guard_child(connection, frame, "iframe", pause=pause)
            _guard_child(connection, inner, "iframe", under=frame, pause=pause)
            _guard_child(connection, worker, "worker", under=inner, pause=pause)
            _until(lambda: len(transport.guarded_frame_sessions(session_id="session-1")) == 2)
            _went_away(connection, frame)
            _until(lambda: not transport.guarded_frame_sessions(session_id="session-1"))
            # What was inside it is gone with it: nothing is sent there any more.
            for gone in (frame, inner, worker):
                with pytest.raises(BrowserPageUnavailableError):
                    transport.call("Runtime.evaluate", session_id=gone, timeout=0.2)
        assert transport.healthy and not connection.closed.is_set()
    finally:
        transport.close(timeout=1)


def test_a_frame_that_goes_away_while_its_worker_takes_its_guard_leaves_the_browser_open() -> None:
    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _open_page(transport, connection, pause=False)
        _guard_child(connection, "frame", "iframe")
        _announce(connection, "worker", "worker", under="frame")
        pending = connection.next_command("Target.setAutoAttach")
        assert pending["sessionId"] == "worker"
        # The frame goes away with the worker's first command unanswered; the browser then
        # answers that command as sent to a session it no longer has.
        _went_away(connection, "frame")
        connection.receive_json(
            {"id": pending["id"], "error": {"code": -32001, "message": "Session not found"}}
        )
        _guard_child(connection, "next-frame", "iframe")
        _until(lambda: transport.guarded_frame_sessions(session_id="session-1"))
        assert transport.guarded_frame_sessions(session_id="session-1") == {
            "next-frame-target": "next-frame"
        }
        assert transport.healthy and not connection.closed.is_set()
    finally:
        transport.close(timeout=1)


def test_a_new_tab_outlives_the_tab_that_was_open_first() -> None:
    """A new tab is announced by the browser itself, under no page: closing the first tab
    takes that tab's frames with it and leaves the new tab under guard."""
    connection = _RecordingWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}

    def navigate() -> None:
        try:
            outcome["result"] = transport.guarded_navigate(
                "https://example.com/",
                session_id="session-1",
                root_target_id="first-tab",
                authorize_url=lambda url: url,
                timeout=3,
                pause_requests=False,
            )
        except BaseException as exc:  # noqa: BLE001 - asserted below
            outcome["error"] = exc

    thread = threading.Thread(target=navigate)
    thread.start()
    try:
        connection.respond(connection.next_command("Target.setAutoAttach"))
        connection.respond(connection.next_command("Page.setLifecycleEventsEnabled"))
        connection.respond(
            connection.next_command("Target.getTargets"),
            {"targetInfos": [{"targetId": "first-tab", "type": "page", "url": "about:blank"}]},
        )
        connection.respond(connection.next_command("Target.setAutoAttach"))
        connection.respond(
            connection.next_command("Page.navigate"), {"frameId": "frame-1", "loaderId": "loader-1"}
        )
        _emit_document_load(connection, "loader-1")
        thread.join(timeout=1)
        assert "error" not in outcome and not thread.is_alive()
        _guard_child(connection, "first-tabs-frame", "iframe")
        # The browser's own announcement of a new tab carries no session.
        connection.receive_json(
            {
                "method": "Target.attachedToTarget",
                "params": {
                    "sessionId": "new-tab",
                    "waitingForDebugger": True,
                    "targetInfo": {"targetId": "new-tab-target", "type": "page", "url": ""},
                },
            }
        )
        _answer(connection, "Target.setAutoAttach", "new-tab")
        _answer(connection, "Runtime.runIfWaitingForDebugger", "new-tab")
        _until(lambda: transport.guarded_page_sessions(session_id="session-1"))
        connection.receive_json(
            {"method": "Target.detachedFromTarget", "params": {"sessionId": "session-1"}}
        )
        _guard_child(connection, "new-tabs-frame", "iframe", under="new-tab")
        _until(lambda: transport.guarded_frame_sessions(session_id="new-tab"))
        assert transport.guarded_page_sessions(session_id="session-1") == {
            "new-tab-target": "new-tab"
        }
        assert transport.guarded_frame_sessions(session_id="new-tab") == {
            "new-tabs-frame-target": "new-tabs-frame"
        }
        assert transport.healthy and not connection.closed.is_set()
    finally:
        transport.close(timeout=1)
        thread.join(timeout=1)


def test_persistent_guard_fails_closed_for_unpaused_child_target() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    _complete_public_navigation(transport, connection, lambda url: url)

    connection.receive_json(
        {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": "unsafe-child",
                "waitingForDebugger": False,
                "targetInfo": {
                    "targetId": "unsafe-target",
                    "type": "worker",
                    "url": "https://example.com/worker.js",
                },
            },
            "sessionId": "session-1",
        }
    )

    assert connection.closed.wait(timeout=1)
    with pytest.raises(BrowserSecurityError, match="not safely paused"):
        transport.call("Runtime.evaluate", timeout=0.2)


def test_persistent_guard_interception_queue_has_hard_byte_budget() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(
        connection,
        max_event_bytes=8 * 1024 * 1024,
    )
    _complete_public_navigation(transport, connection, lambda url: url)

    # Keep the broker occupied on one request while two individually valid
    # frames attempt to consume more than the aggregate interception budget.
    padding = "x" * (4 * 1024 * 1024 + 128 * 1024)
    _pause(connection, "broker-blocker", "https://example.com/one", padding=padding)
    connection.next_command("Fetch.continueRequest")
    _pause(connection, "queued-two", "https://example.com/two", padding=padding)
    _pause(connection, "queued-three", "https://example.com/three", padding=padding)

    assert connection.closed.wait(timeout=2)
    with pytest.raises(BrowserSecurityError, match="byte budget overflowed"):
        transport.call("Runtime.evaluate", timeout=0.2)


def test_guarded_navigation_fails_rejected_redirect_without_continuing_it() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)

    def authorize(url: str) -> str:
        if "127.0.0.1" in url:
            raise BrowserSecurityError("private destination")
        return url

    outcome: dict[str, Any] = {}
    thread = _run_guarded_navigation(transport, authorize, outcome)
    _enable_persistent_guard(connection)
    connection.next_command("Page.navigate")
    _pause(connection, "top", "https://example.com/")
    continued = connection.next_command("Fetch.continueRequest")
    connection.respond(continued)
    _pause(connection, "blocked", "http://127.0.0.1/secrets")
    failed = connection.next_command("Fetch.failRequest")
    assert failed["params"] == {"requestId": "blocked", "errorReason": "BlockedByClient"}
    connection.respond(failed)
    assert connection.closed.wait(timeout=1)
    thread.join(timeout=1)
    try:
        assert isinstance(outcome.get("error"), BrowserSecurityError)
        remaining = list(connection.outbound.queue)
        assert not any(
            command.get("method") == "Fetch.continueRequest"
            and command.get("params", {}).get("requestId") == "blocked"
            for command in remaining
        )
    finally:
        transport.close(timeout=0.2)


@pytest.mark.parametrize("change", ["none", "unicode", "frame", "loader", "address", "section"])
def test_fragment_navigation_without_a_new_loader_requires_the_same_document(change):
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    original = {"id": "frame-1", "loaderId": "loader-1", "url": "https://example.com/"}
    current = {**original, "urlFragment": "#details"}
    fragment = "#details"
    if change == "unicode":
        fragment = "#Τιμές"
        current["urlFragment"] = "#%CE%A4%CE%B9%CE%BC%CE%AD%CF%82"
    elif change == "frame":
        current["id"] = "frame-2"
    elif change == "loader":
        current["loaderId"] = "loader-2"
    elif change == "address":
        current["url"] += "different"
    elif change == "section":
        current["urlFragment"] = "#elsewhere"
    outcome = {}
    thread = _run_guarded_navigation(transport, lambda url: url + fragment, outcome)
    try:
        _enable_persistent_guard(connection)
        connection.respond(
            connection.next_command("Page.getFrameTree"), {"frameTree": {"frame": original}}
        )
        navigate = connection.next_command("Page.navigate")
        connection.respond(navigate, {"frameId": "frame-1"})
        connection.respond(
            connection.next_command("Page.getFrameTree"), {"frameTree": {"frame": current}}
        )
        thread.join(timeout=1)
        if change in {"none", "unicode"}:
            assert outcome == {"result": {"frameId": "frame-1"}}
        else:
            assert isinstance(outcome["error"], BrowserSecurityError)
    finally:
        transport.close(timeout=1)
        thread.join(timeout=1)


def test_stale_load_events_cannot_complete_a_new_navigation() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    # Both legacy load events and lifecycle events from an older loader may be
    # queued before the new Page.navigate command is acknowledged.
    connection.receive_json(
        {
            "method": "Page.loadEventFired",
            "params": {"timestamp": 0.5},
            "sessionId": "session-1",
        }
    )
    _emit_document_load(connection, "old-loader")
    outcome: dict[str, Any] = {}
    thread = _run_guarded_navigation(transport, lambda url: url, outcome)
    _enable_persistent_guard(connection)
    navigate = connection.next_command("Page.navigate")
    _pause(connection, "top", "https://example.com/")
    continued = connection.next_command("Fetch.continueRequest")
    connection.respond(continued)
    connection.respond(navigate, {"frameId": "frame-1", "loaderId": "new-loader"})
    time.sleep(0.1)
    assert thread.is_alive(), "stale loader event ended guarded navigation"
    _emit_document_load(connection, "new-loader")
    thread.join(timeout=1)
    try:
        assert outcome == {"result": {"frameId": "frame-1", "loaderId": "new-loader"}}
    finally:
        transport.close(timeout=0.2)


def test_large_upload_envelopes_require_registered_session_and_strip_only_body():
    from alysis_code.ide.cdp_websocket_transport import _decode_message

    size = 9 * 1024 * 1024
    frame = {
        "method": "Fetch.requestPaused",
        "sessionId": "owned",
        "params": {
            "requestId": "r",
            "request": {
                "url": "https://example.test/receive",
                "method": "POST",
                "postData": "x" * size,
            },
        },
    }
    raw = json.dumps(frame).encode()
    for allowances in ({}, {"other": size}, {"owned": size - 1}):
        with pytest.raises(BrowserSecurityError):
            _decode_message(raw, upload_allowances=allowances)
    value, retained = _decode_message(raw, upload_allowances={"owned": size})
    assert retained < 1024
    assert value["params"]["request"] == {"url": "https://example.test/receive", "method": "POST"}
    frame["method"] = "Runtime.consoleAPICalled"
    with pytest.raises(BrowserSecurityError):
        _decode_message(json.dumps(frame).encode(), upload_allowances={"owned": size})
    frame["method"] = "Fetch.requestPaused"
    frame["params"]["request"]["headers"] = {"giant": "y" * size}
    with pytest.raises(BrowserSecurityError):
        _decode_message(json.dumps(frame).encode(), upload_allowances={"owned": size})


def test_browser_level_popup_guard_processes_network_while_resume_waits():
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome = {}

    def navigate():
        try:
            outcome["result"] = transport.guarded_navigate(
                "https://example.com/",
                session_id="root",
                root_target_id="root-target",
                authorize_url=lambda url: url,
                timeout=3,
            )
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=navigate)
    thread.start()
    try:
        _enable_persistent_guard(connection)
        inventory = connection.next_command("Target.getTargets")
        connection.respond(
            inventory,
            {"targetInfos": [dict(targetId="root-target", type="page", url="about:blank")]},
        )
        watch = connection.next_command("Target.setAutoAttach")
        assert "sessionId" not in watch
        assert watch["params"]["filter"] == [{"type": "page"}, {"exclude": True}]
        connection.respond(watch)
        nav = connection.next_command("Page.navigate")
        connection.respond(nav, {"frameId": "frame-1", "loaderId": "loader-1"})
        connection.receive_json(
            {
                "method": "Page.lifecycleEvent",
                "params": {
                    "frameId": "frame-1",
                    "loaderId": "loader-1",
                    "name": "load",
                    "timestamp": 1,
                },
                "sessionId": "root",
            }
        )
        thread.join(timeout=1)
        assert "error" not in outcome
        assert not thread.is_alive()
        # Browser-level events have no parent sessionId, unlike iframe events.
        connection.receive_json(
            {
                "method": "Target.attachedToTarget",
                "params": {
                    "sessionId": "popup",
                    "waitingForDebugger": True,
                    "targetInfo": dict(targetId="popup-target", type="page", url=""),
                },
            }
        )
        connection.respond(connection.next_command("Target.setAutoAttach"))
        connection.respond(connection.next_command("Fetch.enable"))
        resume = connection.next_command("Runtime.runIfWaitingForDebugger")
        assert transport.guarded_page_sessions(session_id="root") == {}
        _pause(connection, "popup-request", "https://example.com/review", session_id="popup")
        request = connection.next_command("Fetch.continueRequest")
        assert request["sessionId"] == "popup"
        connection.respond(request)
        connection.respond(resume)
        deadline = time.monotonic() + 1
        while (
            not transport.guarded_page_sessions(session_id="root") and time.monotonic() < deadline
        ):
            time.sleep(0.005)
        assert transport.guarded_page_sessions(session_id="root") == {"popup-target": "popup"}
        assert transport.guarded_page_sessions(session_id="unrelated") == {}
        # Closing the initial tab must not disable guarding of future pages.
        connection.receive_json(
            {"method": "Target.detachedFromTarget", "params": {"sessionId": "root"}}
        )
        connection.receive_json(
            {
                "method": "Target.attachedToTarget",
                "params": {
                    "sessionId": "second",
                    "waitingForDebugger": True,
                    "targetInfo": {"targetId": "second-target", "type": "page", "url": ""},
                },
            }
        )
        child = connection.next_command("Target.setAutoAttach")
        assert child["sessionId"] == "second"
        connection.respond(child)
        connection.respond(connection.next_command("Fetch.enable"))
        resume_second = connection.next_command("Runtime.runIfWaitingForDebugger")
        connection.respond(resume_second)
        connection.receive_json(
            {"method": "Target.detachedFromTarget", "params": {"sessionId": "second"}}
        )
        connection.receive_json(
            {"method": "Target.detachedFromTarget", "params": {"sessionId": "popup"}}
        )
        deadline = time.monotonic() + 1
        while transport.guarded_page_sessions(session_id="root") and time.monotonic() < deadline:
            time.sleep(0.005)
        assert transport.guarded_page_sessions(session_id="root") == {}
    finally:
        transport.close(timeout=1)
        thread.join(timeout=1)


def _attach_test_popup(transport, connection):
    connection.receive_json(
        {
            "method": "Target.attachedToTarget",
            "sessionId": "session-1",
            "params": {
                "sessionId": "popup",
                "waitingForDebugger": True,
                "targetInfo": {"targetId": "popup-target", "type": "page", "url": ""},
            },
        }
    )
    connection.respond(connection.next_command("Target.setAutoAttach"))
    connection.respond(connection.next_command("Fetch.enable"))
    connection.respond(connection.next_command("Runtime.runIfWaitingForDebugger"))
    deadline = time.monotonic() + 1
    while (
        not transport.guarded_page_sessions(session_id="session-1") and time.monotonic() < deadline
    ):
        time.sleep(0.005)
    assert transport.guarded_page_sessions(session_id="session-1") == {"popup-target": "popup"}


@pytest.mark.parametrize("detached", [True, False])
def test_popup_fetch_command_error_only_recovers_after_confirmed_detach(detached):
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _complete_public_navigation(transport, connection, lambda url: url)
        _attach_test_popup(transport, connection)
        _pause(connection, "closing-request", "https://example.com/", session_id="popup")
        pending = connection.next_command("Fetch.continueRequest")
        if detached:
            # The interceptor is waiting for the command response, so the
            # reader must see teardown before the queued detach is processed.
            connection.receive_json(
                {
                    "method": "Target.detachedFromTarget",
                    "sessionId": "session-1",
                    "params": {"sessionId": "popup"},
                }
            )
        connection.receive_json(
            {"id": pending["id"], "error": {"code": -32001, "message": "Session closed"}}
        )
        if detached:
            # A root request behind that failed command proves the guard pump
            # continues. There must be no retry on the closed popup.
            _pause(connection, "root-still-live", "https://example.com/")
            continued = connection.next_command("Fetch.continueRequest")
            assert continued["sessionId"] == "session-1"
            assert continued["params"]["requestId"] == "root-still-live"
            connection.respond(continued)
            assert transport.healthy
            assert transport.guarded_page_sessions(session_id="session-1") == {}
        else:
            assert connection.closed.wait(1), "Live-target command failures must still fail closed"
    finally:
        transport.close(timeout=1)


def test_queued_fetch_for_detached_popup_does_not_break_sibling_guard():
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _complete_public_navigation(transport, connection, lambda url: url)
        _attach_test_popup(transport, connection)
        _pause(connection, "block-pump", "https://example.com/")
        pending = connection.next_command("Fetch.continueRequest")
        connection.receive_json(
            {
                "method": "Target.detachedFromTarget",
                "sessionId": "session-1",
                "params": {"sessionId": "popup"},
            }
        )
        _pause(connection, "closed-popup-event", "https://example.com/", session_id="popup")
        _pause(connection, "root-still-live", "https://example.com/")
        connection.respond(pending)
        continued = connection.next_command("Fetch.continueRequest")
        assert continued["sessionId"] == "session-1"
        assert continued["params"]["requestId"] == "root-still-live"
        connection.respond(continued)
        assert transport.healthy
    finally:
        transport.close(timeout=1)


@pytest.mark.parametrize("method", ["DOMSnapshot.captureSnapshot", "Input.dispatchMouseEvent"])
def test_detach_wakes_pending_page_command_without_retry_or_transport_failure(method):
    from alysis_code.ide.managed_browser import BrowserPageUnavailableError

    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome = {}
    worker = None
    try:
        _complete_public_navigation(transport, connection, lambda url: url)
        _attach_test_popup(transport, connection)

        def command():
            try:
                transport.call(method, session_id="popup", timeout=0.3)
            except BrowserError as error:
                outcome["error"] = error

        worker = threading.Thread(target=command)
        worker.start()
        pending = connection.next_command(method)
        connection.receive_json(
            {
                "method": "Target.detachedFromTarget",
                "sessionId": "session-1",
                "params": {"sessionId": "popup"},
            }
        )
        worker.join(timeout=0.2)
        assert not worker.is_alive(), "Detached page read remained blocked until timeout"
        assert isinstance(outcome.get("error"), BrowserPageUnavailableError)
        assert transport.healthy
        with pytest.raises(BrowserPageUnavailableError):
            transport.call(method, session_id="popup", timeout=0.1)
        # Chromium may still emit one late response to the retired command.
        connection.respond(pending)
        _pause(connection, "sibling-request", "https://example.com/")
        continued = connection.next_command("Fetch.continueRequest")
        connection.respond(continued)
        assert transport.healthy
        assert not any(c["method"] == method for c in list(connection.outbound.queue))
        connection.respond(pending)
        assert connection.closed.wait(1), "A duplicate retired response must still fail closed"
    finally:
        transport.close(timeout=1)
        if worker:
            worker.join(timeout=1)


def test_download_navigation_is_typed_and_keeps_persistent_guard():
    from alysis_code.ide.managed_browser import BrowserDownloadRequiredError

    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome = {}
    seen = []
    thread = _run_guarded_navigation(transport, lambda url: seen.append(url) or url, outcome)
    try:
        _enable_persistent_guard(connection)
        command = connection.next_command("Page.navigate")
        connection.respond(command, {"isDownload": True, "errorText": "net::ERR_ABORTED"})
        thread.join(2)
        assert not thread.is_alive()
        assert isinstance(outcome.get("error"), BrowserDownloadRequiredError)
        assert not connection.closed.is_set()
        _pause(connection, "after-download", "https://example.com/still-guarded")
        continued = connection.next_command("Fetch.continueRequest")
        connection.respond(continued)
        assert "https://example.com/still-guarded" in seen
    finally:
        transport.close(timeout=1)
        thread.join(2)


def _attach_guarded(
    transport: WebSocketCdpTransport,
    connection: FakeWebSocket,
    session_id: str,
    target_type: str,
    *,
    parent: str = "session-1",
) -> None:
    """A child target (iframe or page) attaches paused under ``parent`` and gets its guard."""
    connection.receive_json(
        {
            "method": "Target.attachedToTarget",
            "sessionId": parent,
            "params": {
                "sessionId": session_id,
                "waitingForDebugger": True,
                "targetInfo": {"targetId": session_id + "-target", "type": target_type, "url": ""},
            },
        }
    )
    methods = ["Target.setAutoAttach", "Fetch.enable", "Runtime.runIfWaitingForDebugger"]
    if target_type == "iframe":
        methods.insert(2, "Page.enable")  # its dialogs are reported before it runs
    for method in methods:
        command = connection.next_command(method)
        assert command["sessionId"] == session_id
        connection.respond(command)

    def ready() -> bool:
        children = {
            **transport.guarded_frame_sessions(session_id=parent),
            **transport.guarded_page_sessions(session_id=parent),
        }
        return session_id in children.values()

    _until(ready)


def test_out_of_process_frames_of_a_page_include_nested_ones_but_not_a_popups_or_detached():
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _complete_public_navigation(transport, connection, lambda url: url)
        _attach_guarded(transport, connection, "frame-a", "iframe")
        _attach_guarded(transport, connection, "frame-b", "iframe", parent="frame-a")
        _attach_guarded(transport, connection, "popup", "page")
        _attach_guarded(transport, connection, "popup-frame", "iframe", parent="popup")
        assert transport.guarded_frame_sessions(session_id="session-1") == {
            "frame-a-target": "frame-a",
            "frame-b-target": "frame-b",
        }
        assert transport.guarded_frame_sessions(session_id="popup") == {
            "popup-frame-target": "popup-frame"
        }
        connection.receive_json(
            {
                "method": "Target.detachedFromTarget",
                "sessionId": "frame-a",
                "params": {"sessionId": "frame-b"},
            }
        )
        deadline = time.monotonic() + 1
        while (
            time.monotonic() < deadline
            and len(transport.guarded_frame_sessions(session_id="session-1")) > 1
        ):
            time.sleep(0.005)
        assert transport.guarded_frame_sessions(session_id="session-1") == {
            "frame-a-target": "frame-a"
        }
        assert transport.healthy
    finally:
        transport.close(timeout=1)


def _dialog_event(session_id: str, message: str, kind: str = "alert") -> dict[str, Any]:
    return {
        "method": "Page.javascriptDialogOpening",
        "sessionId": session_id,
        "params": {
            "type": kind,
            "message": message,
            "url": "https://example.com/",
            "defaultPrompt": "",
        },
    }


def _until(condition: Callable[[], object], timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert condition()


def test_a_page_dialog_is_tracked_from_the_browsers_events_without_any_command():
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        assert transport.open_dialog(session_id="page") is None
        connection.receive_json(_dialog_event("page", "Καλώς ήρθατε! 欢迎", "confirm"))
        _until(lambda: transport.open_dialog(session_id="page"))
        # With the frame that shows it: its address, and no frame id the event did not name.
        assert transport.open_dialog(session_id="page") == {
            "type": "confirm",
            "message": "Καλώς ήρθατε! 欢迎",
            "default_prompt": "",
            "url": "https://example.com/",
            "frame_id": None,
        }
        assert transport.open_dialog(session_id="other-page") is None
        # The event still reaches readers of the page's events.
        events = transport.drain_events(session_id="page", max_events=10, timeout=0.1)
        assert [event["method"] for event in events] == ["Page.javascriptDialogOpening"]
        connection.receive_json(
            {"method": "Page.javascriptDialogClosed", "sessionId": "page", "params": {}}
        )
        _until(lambda: transport.open_dialog(session_id="page") is None)
        # A page that goes away takes its dialog with it.
        connection.receive_json(_dialog_event("gone", "Αντίο"))
        _until(lambda: transport.open_dialog(session_id="gone"))
        connection.receive_json(
            {"method": "Target.detachedFromTarget", "params": {"sessionId": "gone"}}
        )
        _until(lambda: transport.open_dialog(session_id="gone") is None)
        assert connection.outbound.empty() and transport.healthy
    finally:
        transport.close(timeout=1)


def test_a_read_waiting_on_a_page_is_released_when_the_page_opens_a_dialog():
    from alysis_code.ide.managed_browser import BrowserDialogOpenError

    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}

    def read() -> None:
        try:
            with transport.yielding_to_dialogs():
                transport.call("DOMSnapshot.captureSnapshot", session_id="page", timeout=2)
        except BrowserError as error:
            outcome["error"] = error

    worker = threading.Thread(target=read)
    try:
        worker.start()
        pending = connection.next_command("DOMSnapshot.captureSnapshot")
        started = time.monotonic()
        connection.receive_json(_dialog_event("page", "Η συνεδρία λήγει"))
        worker.join(timeout=1)
        assert not worker.is_alive() and time.monotonic() - started < 1
        error = outcome["error"]
        assert isinstance(error, BrowserDialogOpenError)
        assert (error.dialog_type, error.dialog_message) == ("alert", "Η συνεδρία λήγει")
        assert transport.healthy
        # While the dialog shows, another read fails at once and sends nothing.
        with pytest.raises(BrowserDialogOpenError), transport.yielding_to_dialogs():
            transport.call("Page.captureScreenshot", session_id="page", timeout=2)
        # The page answers the released read after its dialog: that late reply is ignored.
        connection.respond(pending)
        time.sleep(0.05)
        assert transport.healthy and connection.outbound.empty()
    finally:
        transport.close(timeout=1)
        worker.join(timeout=1)


def test_input_keeps_waiting_while_its_dialog_is_answered():
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    outcome: dict[str, Any] = {}

    def click() -> None:
        outcome["result"] = transport.call(
            "Input.dispatchMouseEvent", {"type": "mouseReleased"}, session_id="page", timeout=2
        )

    worker = threading.Thread(target=click)
    try:
        worker.start()
        pending = connection.next_command("Input.dispatchMouseEvent")
        connection.receive_json(_dialog_event("page", "Διαγραφή;", "confirm"))
        _until(lambda: transport.open_dialog(session_id="page"))
        time.sleep(0.05)
        assert worker.is_alive()  # not released: its caller answers the dialog
        answer = threading.Thread(
            target=lambda: transport.call(
                "Page.handleJavaScriptDialog", {"accept": True}, session_id="page", timeout=2
            )
        )
        answer.start()
        connection.respond(connection.next_command("Page.handleJavaScriptDialog"))
        answer.join(timeout=1)
        # Answered: the page works again before its closing event arrives.
        assert transport.open_dialog(session_id="page") is None
        connection.respond(pending)
        worker.join(timeout=1)
        assert outcome["result"] == {} and transport.healthy
    finally:
        transport.close(timeout=1)
        worker.join(timeout=1)


def _answering(connection, *, silent=(), after=None):
    """A browser that answers every command except the ``silent`` methods, until ``after`` was sent."""
    seen: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    silent = set(silent)

    def serve() -> None:
        while not connection.closed.is_set():
            try:
                command = connection.outbound.get(timeout=0.05)
            except queue.Empty:
                continue
            seen.append(command)
            if command["method"] in silent:
                held.append(command)
                continue
            connection.respond(command, {})
            if command["method"] == after:
                silent.clear()
                for late in held:
                    connection.respond(late, {})

    threading.Thread(target=serve, daemon=True).start()
    return seen, held


def test_a_page_that_never_answers_fails_its_own_command_and_keeps_the_browser() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        _, held = _answering(connection, silent={"Runtime.evaluate"})
        with pytest.raises(BrowserTimeoutError):
            transport.call("Runtime.evaluate", session_id="frozen", timeout=0.1)
        assert transport.healthy
        assert transport.call("DOM.getDocument", session_id="other", timeout=1) == {}
        # The page answers after all, much later: nobody waits for it any more.
        connection.respond(held[0], {"result": {"value": "αργά"}})
        assert transport.call("DOM.getDocument", session_id="other", timeout=1) == {}
        assert transport.healthy
    finally:
        transport.close(timeout=0.2)


def test_a_silent_browser_still_ends_the_connection(monkeypatch) -> None:
    monkeypatch.setattr(cdp_transport, "_BROWSER_ANSWER_SECONDS", 0.1)
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    with pytest.raises(BrowserTimeoutError):
        transport.call("Runtime.evaluate", session_id="page", timeout=0.1)
    assert connection.closed.wait(timeout=1)
    assert not transport.healthy


def test_leaving_a_frozen_page_stops_its_script(monkeypatch) -> None:
    monkeypatch.setattr(cdp_transport, "_LEFT_PAGE_ANSWER_SECONDS", 0.05)
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        seen, _ = _answering(
            connection,
            silent={"Target.setAutoAttach", "Page.navigate"},
            after="Runtime.terminateExecution",
        )
        with pytest.raises(BrowserSecurityError, match="loader id"):
            # It got as far as the navigation's own (here empty) answer.
            transport.guarded_navigate(
                "https://example.test/επόμενη",
                session_id="page",
                authorize_url=lambda url: url,
                timeout=3,
                pause_requests=False,
            )
        methods = [command["method"] for command in seen]
        assert methods.index("Runtime.terminateExecution") < methods.index("Page.navigate")
        assert seen[methods.index("Runtime.terminateExecution")]["sessionId"] == "page"
    finally:
        transport.close(timeout=0.2)


def test_a_crashed_page_says_so_at_once_and_opens_the_next_address() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection)
    try:
        failed: list[BaseException] = []

        def read() -> None:
            try:
                transport.call("DOM.getDocument", session_id="page", timeout=5)
            except BrowserPageCrashedError as exc:
                failed.append(exc)

        reader = threading.Thread(target=read)
        reader.start()
        waiting = connection.next_command("DOM.getDocument")
        connection.receive_json(
            {"method": "Inspector.targetCrashed", "params": {}, "sessionId": "page"}
        )
        reader.join(timeout=1)
        assert len(failed) == 1  # the one that waited is told, instead of its time running out
        with pytest.raises(BrowserPageCrashedError):
            transport.call("DOM.getDocument", session_id="page", timeout=5)
        connection.respond(waiting, {})  # held by the browser until the page reloaded
        seen, _ = _answering(connection)
        assert transport.call("DOM.getDocument", session_id="other", timeout=1) == {}
        with pytest.raises(BrowserPageCrashedError):
            # This browser never shows the page again, so nothing after the blank page is sent.
            transport._interception_policies["page"] = cdp_transport._InterceptionPolicy(
                authorize_url=lambda url: url, timeout=1, pause_requests=False
            )
            transport.guarded_navigate(
                "https://example.test/σελίδα",
                session_id="page",
                authorize_url=lambda url: url,
                timeout=1,
                pause_requests=False,
            )
        blank = [c["params"]["url"] for c in seen if c["method"] == "Page.navigate"]
        assert blank == ["about:blank"]
        connection.receive_json(
            {"method": "Inspector.targetReloadedAfterCrash", "params": {}, "sessionId": "page"}
        )
        assert transport.call("Browser.getVersion", timeout=1) == {}
        assert transport.call("DOM.getDocument", session_id="page", timeout=1) == {}
    finally:
        transport.close(timeout=0.2)


def test_events_a_busy_page_loses_are_not_a_lost_download() -> None:
    connection = FakeWebSocket()
    transport = WebSocketCdpTransport(connection, max_event_count=2)
    try:
        for index in range(5):
            connection.receive_json(
                {"method": "Page.frameNavigated", "params": {"n": index}, "sessionId": "page"}
            )
        begin = {"method": "Browser.downloadWillBegin", "params": {"guid": "1"}}
        connection.receive_json(begin)
        _wait = time.monotonic() + 1
        while transport.dropped_event_count < 4 and time.monotonic() < _wait:
            time.sleep(0.01)
        assert transport.drain_browser_events(max_events=10, timeout=0.2) == [begin]
        # The browser's own events that were lost are still reported.
        for index in range(3):
            connection.receive_json({"method": "Browser.downloadProgress", "params": {"n": index}})
        assert transport._closed is False
        time.sleep(0.05)
        first, *_ = transport.drain_browser_events(max_events=10, timeout=0.2)
        assert first["method"] == "Alysis.eventsDropped"
    finally:
        transport.close(timeout=0.2)
