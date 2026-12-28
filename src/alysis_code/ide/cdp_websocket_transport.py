"""Bounded, concurrent WebSocket transport for Chromium DevTools Protocol.

The managed browser launches Chromium's DevTools endpoint on loopback.  This
module is the production transport for that endpoint.  It deliberately owns a
single reader thread because CDP replies and events share one WebSocket and may
arrive in any order.

Navigation installs a persistent Fetch-domain guard at both request and
response stages. No HTTP(S) request is continued until the caller's URL policy
accepts its current URL, including requests started after page load by script
or an input action. Malformed protocol traffic, an unknown response id, queue
overflow during interception, timeout, and cancellation all fail closed.

A caller whose browser sends every connection through a proxy that validates
its destination may navigate without that guard (``pause_requests=False``):
pages, frames and popups are tracked the same way, but no request or response
is paused, so the browser sends them as it would for a person.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import math
import queue
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol, TypeAlias
from urllib.parse import quote, urlsplit

from .managed_browser import (
    BrowserCancelledError,
    BrowserDependencyError,
    BrowserDestinationUnresolvedError,
    BrowserDialogOpenError,
    BrowserDownloadRequiredError,
    BrowserError,
    BrowserLaunchError,
    BrowserLimitError,
    BrowserPageCrashedError,
    BrowserPageUnavailableError,
    BrowserPageUnreachableError,
    BrowserSecurityError,
    BrowserTimeoutError,
    BrowserValidationError,
    CancelCheck,
    CdpTransport,
    CdpTransportFactory,
    cdp_frame_url,
)

__all__ = [
    "CdpCommandError",
    "WebSocketCdpTransport",
    "WebSocketCdpTransportFactory",
    "validate_cdp_websocket_url",
]

_MAX_MESSAGE_BYTES = 8 * 1024 * 1024
# Chromium Fetch includes the same upload body as escaped text AND base64.
# Only explicitly registered file-upload sessions can admit that envelope;
# retained/queued protocol data still has the original 8 MiB ceiling.
_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
_MAX_UPLOAD_ENVELOPE = 8 * _MAX_UPLOAD_BYTES + _MAX_MESSAGE_BYTES
_MAX_EVENT_BYTES = 16 * 1024 * 1024
_MAX_EVENT_COUNT = 512
_MAX_EVENT_DRAIN = 2_000
_MAX_METHOD_CHARS = 256
_MAX_SESSION_ID_CHARS = 256
_MAX_RESPONSE_ID = (1 << 53) - 1
_MAX_PENDING_CALLS = 256
# Frames from other sites, popups and workers a browser may have under guard at one time. A page
# full of embedded content reaches dozens; nothing a person browses comes near this many.
_MAX_GUARDED_TARGETS = 256
# How many of them have their guard installed side by side; the rest wait their turn, still
# paused by the browser, so a page that starts many at once only takes a moment longer.
_ATTACHMENT_WORKERS = 8
# Targets that went away, remembered for the commands and events still in flight for them. A
# whole page's targets can go at once, several pages in a row.
_MAX_DETACHED_SESSIONS = 4 * _MAX_GUARDED_TARGETS
# The head of a command's answer as Chromium writes it: its id, then its result. An answer larger
# than a frame may be is refused for its command alone by this head, never parsed.
_RESPONSE_HEAD_RE = re.compile(rb'\{"id":([1-9][0-9]{0,15}),"result":')


class _OversizedResponse(Exception):
    """A command's answer larger than the control limit: refused for that command alone (a page
    can make an answer as large as it likes, as a very long page's accessibility tree)."""

    def __init__(self, request_id: int) -> None:
        super().__init__(request_id)
        self.request_id = request_id


# A dialog's message and default prompt text kept for its page (characters).
_DIALOG_TEXT_MAX_CHARS = 4_096
_DIALOG_URL_MAX_CHARS = 8_192
_READER_POLL_SECONDS = 0.2
_WAIT_POLL_SECONDS = 0.05
# A committed page whose load event is late is returned as still loading: after this long
# past its DOMContentLoaded, or this close to the navigation deadline.
_LOAD_GRACE_AFTER_READY_SECONDS = 5.0
_LOAD_WAIT_MARGIN_SECONDS = 0.25
# A website that has answered nothing this close to the navigation deadline is given up: the
# browser is told to stop, which leaves the page that was open, its other tabs and the guard as
# they were. (At most this share of the whole deadline, for a short one.)
_STOP_MARGIN_SECONDS = 2.0
_STOP_MARGIN_SHARE = 0.25
# Commands the browser carries out itself for a page whose own process has ended.
_ANSWERED_WITHOUT_ITS_PAGE = frozenset({"Page.close", "Page.navigate", "Page.stopLoading"})
# How long the browser itself has to answer after one of its pages did not: a page whose script
# never ends answers nothing, while the browser and its other pages work as before.
_BROWSER_ANSWER_SECONDS = 5.0
# A page asked to be left that answers nothing for this long has its running script stopped.
_LEFT_PAGE_ANSWER_SECONDS = 3.0
# Documents that frames start before Page.navigate has answered and named its own frame.
_EARLY_DOCUMENT_EVENTS = 64
_DEVTOOLS_PATH_RE = re.compile(r"^/devtools/browser/[A-Za-z0-9._-]{1,160}$")
_METHOD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,255}$")


# JSON-RPC "method not found": the target type does not implement that CDP domain.
_CDP_METHOD_NOT_FOUND = -32601
# Target types whose requests the browser makes for the document that owns them.
_LOADS_THROUGH_ITS_DOCUMENT = frozenset({"worker", "worklet"})
# JSON-RPC "invalid params": for Fetch.continue*, the paused request no longer exists.
_CDP_INVALID_PARAMS = -32602


class _RequestRefused(Exception):
    """A paused request was refused and failed in the page; the browser connection is fine."""


class CdpCommandError(BrowserError):
    """A CDP command returned an error object.

    Chromium's error text is intentionally not reflected because it may contain
    page-controlled data.  ``code`` is retained when it is a bounded integer.
    """

    def __init__(self, method: str, code: int | None = None) -> None:
        self.method = method
        self.code = code
        suffix = f" (code {code})" if code is not None else ""
        super().__init__(f"Browser CDP command failed: {method}{suffix}.")


class _WebSocketConnection(Protocol):
    def send(self, message: str | bytes) -> None: ...

    def recv(self, timeout: float | None = None, *, decode: bool | None = None) -> str | bytes: ...

    def close(self) -> None: ...


_Connector: TypeAlias = Callable[..., _WebSocketConnection]


@dataclass(slots=True)
class _PendingCall:
    event: threading.Event
    session_id: str | None = None
    method: str = ""
    # A read that must not wait behind a JavaScript dialog (see yielding_to_dialogs).
    yields_to_dialog: bool = False
    response: Mapping[str, Any] | None = None
    error: BrowserError | None = None


@dataclass(slots=True)
class _OutboundMessage:
    encoded: str
    sent: threading.Event
    error: BrowserError | None = None


@dataclass(frozen=True, slots=True)
class _QueuedEvent:
    payload: Mapping[str, Any]
    size_bytes: int
    session_id: str | None


class _NavigatedDocument:
    """The document a navigation ends on: the one Page.navigate committed, or the newest
    one that took its place in the same frame while the navigation was still waiting.

    A page may replace itself before it finishes: a redirect written in the page, a hop
    through a consent or sign-in address. The first document then never becomes ready or
    loads. The one to wait for is its replacement, which loads under the same guard."""

    def __init__(self) -> None:
        self._frame_id: str | None = None
        self._first: str | None = None
        self._seen_first = False
        self._early: deque[tuple[str, str]] = deque(maxlen=_EARLY_DOCUMENT_EVENTS)
        self.loader_id: str | None = None

    def started(self, frame_id: str, loader_id: str) -> None:
        """A frame started a document, in the order the browser reported them."""
        if self._first is None:
            self._early.append((frame_id, loader_id))
        elif frame_id == self._frame_id:
            if loader_id == self._first:
                self._seen_first = True
            elif self._seen_first:
                # Only a document started after the committed one replaces it; an earlier
                # one belongs to the page this navigation left.
                self.loader_id = loader_id

    def committed(self, frame_id: object, loader_id: str) -> None:
        """Page.navigate answered: the frame it navigated and the document it committed."""
        if self._first is not None:
            return
        self._frame_id = frame_id if isinstance(frame_id, str) and frame_id else None
        self._first = self.loader_id = loader_id
        early = tuple(self._early)
        self._early.clear()
        for item in early:
            self.started(*item)


@dataclass(frozen=True, slots=True)
class _InterceptionPolicy:
    authorize_url: Callable[[str], str]
    timeout: float
    # Whether every request and response of the session is paused for ``authorize_url``.
    pause_requests: bool = True


def validate_cdp_websocket_url(websocket_url: str) -> str:
    """Accept only an uncredentialed ``ws://`` URL on a literal loopback IP."""

    if not isinstance(websocket_url, str) or not websocket_url:
        raise BrowserValidationError("Browser DevTools WebSocket URL is invalid.")
    if len(websocket_url) > 512 or any(char.isspace() for char in websocket_url):
        raise BrowserValidationError("Browser DevTools WebSocket URL is invalid.")
    try:
        parsed = urlsplit(websocket_url)
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise BrowserValidationError("Browser DevTools WebSocket URL is invalid.") from exc
    if (
        parsed.scheme != "ws"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or host is None
        or port is None
        or not 1 <= port <= 65_535
        or not _DEVTOOLS_PATH_RE.fullmatch(parsed.path)
    ):
        raise BrowserSecurityError("Browser DevTools WebSocket endpoint is not trusted.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise BrowserSecurityError(
            "Browser DevTools WebSocket endpoint must use a literal loopback address."
        ) from exc
    if not address.is_loopback:
        raise BrowserSecurityError("Browser DevTools WebSocket endpoint must be loopback-only.")
    return websocket_url


class WebSocketCdpTransportFactory(CdpTransportFactory):
    """Create :class:`WebSocketCdpTransport` instances with ``websockets``.

    ``connector`` is injectable for deterministic tests.  The default is the
    maintained synchronous client from the ``websockets`` package.  Proxying and
    compression are disabled for the private loopback connection.
    """

    def __init__(
        self,
        *,
        connector: _Connector | None = None,
        max_event_count: int = _MAX_EVENT_COUNT,
        max_event_bytes: int = _MAX_EVENT_BYTES,
        max_upload_bytes: int = 0,
    ) -> None:
        if not 1 <= max_event_count <= _MAX_EVENT_COUNT:
            raise BrowserValidationError("Browser CDP event count limit is invalid.")
        if not _MAX_MESSAGE_BYTES <= max_event_bytes <= _MAX_EVENT_BYTES:
            raise BrowserValidationError("Browser CDP event byte limit is invalid.")
        if type(max_upload_bytes) is not int or not 0 <= max_upload_bytes <= _MAX_UPLOAD_BYTES:
            raise BrowserValidationError("Browser upload capacity is invalid.")
        self._max_upload_bytes = max_upload_bytes
        self._connector = connector
        self._max_event_count = max_event_count
        self._max_event_bytes = max_event_bytes

    def connect(
        self,
        websocket_url: str,
        *,
        timeout: float,
        cancel: CancelCheck = None,
    ) -> CdpTransport:
        endpoint = validate_cdp_websocket_url(websocket_url)
        call_timeout = _validated_timeout(timeout)
        _check_cancel(cancel)
        connector = self._connector or _default_connector()
        finished = threading.Event()
        abandoned = threading.Event()
        outcome_lock = threading.Lock()
        outcome: dict[str, Any] = {}

        def open_connection() -> None:
            connection: _WebSocketConnection | None = None
            try:
                connection = connector(
                    endpoint,
                    open_timeout=call_timeout,
                    close_timeout=min(call_timeout, 2.0),
                    ping_interval=20.0,
                    ping_timeout=min(call_timeout, 10.0),
                    max_size=_MAX_MESSAGE_BYTES + 8 * self._max_upload_bytes,
                    max_queue=(2, 1),
                    compression=None,
                    proxy=None,
                )
                with outcome_lock:
                    if abandoned.is_set():
                        _close_connection_async(connection)
                    else:
                        outcome["connection"] = connection
            except BaseException as exc:  # noqa: BLE001 - normalized below
                with outcome_lock:
                    outcome["error"] = exc
            finally:
                finished.set()

        worker = threading.Thread(
            target=open_connection,
            name="alysis-cdp-connect",
            daemon=True,
        )
        worker.start()
        deadline = time.monotonic() + call_timeout
        while not finished.wait(
            timeout=min(_WAIT_POLL_SECONDS, max(0.0, deadline - time.monotonic()))
        ):
            if cancel is not None and cancel():
                with outcome_lock:
                    abandoned.set()
                    late_connection = outcome.pop("connection", None)
                if late_connection is not None:
                    _close_connection_async(late_connection)
                raise BrowserCancelledError("Browser WebSocket connection was cancelled.")
            if time.monotonic() >= deadline:
                with outcome_lock:
                    abandoned.set()
                    late_connection = outcome.pop("connection", None)
                if late_connection is not None:
                    _close_connection_async(late_connection)
                raise BrowserTimeoutError("Browser WebSocket connection timed out.")
        with outcome_lock:
            connection = outcome.get("connection")
        if cancel is not None and cancel():
            with outcome_lock:
                abandoned.set()
            if connection is not None:
                _close_connection_async(connection)
            raise BrowserCancelledError("Browser WebSocket connection was cancelled.")
        if connection is None:
            raise BrowserLaunchError(
                "Browser DevTools WebSocket connection failed."
            ) from outcome.get("error")
        return WebSocketCdpTransport(
            connection,
            max_event_count=self._max_event_count,
            max_event_bytes=self._max_event_bytes,
            max_upload_bytes=self._max_upload_bytes,
        )


class WebSocketCdpTransport(CdpTransport):
    """Thread-safe, bounded CDP request/reply and event multiplexer."""

    def __init__(
        self,
        connection: _WebSocketConnection,
        *,
        max_event_count: int = _MAX_EVENT_COUNT,
        max_event_bytes: int = _MAX_EVENT_BYTES,
        max_upload_bytes: int = 0,
    ) -> None:
        if not 1 <= max_event_count <= _MAX_EVENT_COUNT:
            raise BrowserValidationError("Browser CDP event count limit is invalid.")
        if not _MAX_MESSAGE_BYTES <= max_event_bytes <= _MAX_EVENT_BYTES:
            raise BrowserValidationError("Browser CDP event byte limit is invalid.")
        if type(max_upload_bytes) is not int or not 0 <= max_upload_bytes <= _MAX_UPLOAD_BYTES:
            raise BrowserValidationError("Browser upload capacity is invalid.")
        self._max_upload_bytes = max_upload_bytes
        self._connection = connection
        self._max_event_count = max_event_count
        self._max_event_bytes = max_event_bytes
        self._lock = threading.RLock()
        self._event_changed = threading.Condition(self._lock)
        self._navigation_lock = threading.Lock()
        self._pending: dict[int, _PendingCall] = {}
        self._outbound: queue.Queue[_OutboundMessage] = queue.Queue(maxsize=_MAX_PENDING_CALLS)
        self._interception_events: queue.Queue[_QueuedEvent] = queue.Queue(maxsize=max_event_count)
        self._interception_event_bytes = 0
        self._interception_policies: dict[str, _InterceptionPolicy] = {}
        # Publish child page handles only after interception is installed. Keep
        # lineage separate from policies, which are refreshed on navigation.
        self._guarded_children: dict[str, tuple[str, str, str]] = {}
        self._page_watch_root: str | None = None
        self._page_watch_existing: set[str] = set()
        self._attachment_workers: set[threading.Thread] = set()
        self._attachment_backlog: deque[tuple[Mapping[str, Any], str, _InterceptionPolicy]] = (
            deque()
        )
        # The session each guarded target was attached under, from the moment its guard
        # starts. A target that goes away takes its own frames and workers with it, and the
        # browser reports only the outermost one. A new tab is attached under no page, so it
        # has no entry and outlives the tab that opened it.
        self._attached_parents: dict[str, str] = {}
        self._child_pages: set[str] = set()
        # Teardown is observed by the reader before the interception pump may
        # process it. Retain a bounded set for commands/events already in flight.
        self._detached_sessions: deque[str] = deque(maxlen=_MAX_DETACHED_SESSIONS)
        self._crashed_sessions: set[str] = set()
        self._detached_response_ids: deque[int] = deque(maxlen=_MAX_PENDING_CALLS)
        self._events: deque[_QueuedEvent] = deque()
        self._event_bytes = 0
        self._dropped_events = 0
        # Of those, the browser's own (downloads): pages report far more than anyone reads, and
        # what they lose says nothing about a download.
        self._dropped_browser_events = 0
        self._navigation_drop_generation = 0
        self._next_id = 1
        self._terminal_error: BrowserError | None = None
        self._upload_allowances: dict[str, int] = {}
        # The JavaScript dialog each page session shows, from the browser's own events.
        self._open_dialogs: dict[str, dict[str, Any]] = {}
        self._dialog_yield = threading.local()
        self._closed = False
        self._reader = threading.Thread(
            target=self._reader_loop,
            name="alysis-cdp-reader",
            daemon=True,
        )
        self._writer = threading.Thread(
            target=self._writer_loop,
            name="alysis-cdp-writer",
            daemon=True,
        )
        self._interceptor = threading.Thread(
            target=self._interceptor_loop,
            name="alysis-cdp-interceptor",
            daemon=True,
        )
        self._reader.start()
        self._writer.start()
        self._interceptor.start()

    @property
    def healthy(self) -> bool:
        with self._lock:
            return not self._closed and self._terminal_error is None

    @property
    def dropped_event_count(self) -> int:
        with self._lock:
            return self._dropped_events

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float,
        cancel: CancelCheck = None,
        stop_script_after: float | None = None,
    ) -> Mapping[str, Any]:
        """Send one command and wait for its answer.

        A page that does not answer in time fails this command alone (BrowserTimeoutError, its
        late answer ignored) while the browser still answers; a browser that does not answer
        ends the connection. ``stop_script_after``: a page that is about to be left and is still
        silent after this many seconds has its running script stopped, so that it can go."""
        normalized_method = _validated_method(method)
        normalized_session = _validated_session_id(session_id)
        call_timeout = _validated_timeout(timeout)
        _check_cancel(cancel)
        deadline = time.monotonic() + call_timeout
        yields = bool(getattr(self._dialog_yield, "active", False))
        with self._lock:
            self._raise_if_unavailable_locked()
            if normalized_session in self._detached_sessions:
                raise BrowserPageUnavailableError("The browser page has detached.")
            if (
                normalized_session in self._crashed_sessions
                and normalized_method not in _ANSWERED_WITHOUT_ITS_PAGE
            ):
                raise _page_crashed()
            if yields and normalized_session in self._open_dialogs:
                raise _dialog_error(self._open_dialogs[normalized_session])
            if len(self._pending) >= _MAX_PENDING_CALLS:
                raise BrowserLimitError("Browser CDP pending command capacity was exhausted.")
            request_id = self._next_request_id_locked()
            pending = _PendingCall(
                event=threading.Event(),
                session_id=normalized_session,
                method=normalized_method,
                yields_to_dialog=yields,
            )
            self._pending[request_id] = pending
        message: dict[str, Any] = {
            "id": request_id,
            "method": normalized_method,
            "params": dict(params or {}),
        }
        if normalized_session is not None:
            message["sessionId"] = normalized_session
        try:
            encoded = _encode_message(message)
        except BaseException:
            with self._lock:
                self._pending.pop(request_id, None)
            raise
        outbound = _OutboundMessage(encoded=encoded, sent=threading.Event())
        try:
            self._outbound.put_nowait(outbound)
        except queue.Full as exc:
            with self._lock:
                self._pending.pop(request_id, None)
            raise BrowserLimitError("Browser CDP outbound command capacity was exhausted.") from exc

        while not outbound.sent.wait(
            timeout=min(_WAIT_POLL_SECONDS, max(0.0, deadline - time.monotonic()))
        ):
            if pending.event.is_set():
                break
            if cancel is not None and cancel():
                error = BrowserCancelledError("Browser CDP command was cancelled.")
                self._fail_transport(error)
                raise error
            if time.monotonic() >= deadline:
                error = BrowserTimeoutError("Browser CDP command timed out.")
                self._fail_transport(error)
                raise error
        if outbound.error is not None:
            raise outbound.error
        stop_script_at = (
            time.monotonic() + stop_script_after
            if stop_script_after is not None and normalized_session is not None
            else math.inf
        )
        while not pending.event.wait(
            timeout=min(_WAIT_POLL_SECONDS, max(0.0, deadline - time.monotonic()))
        ):
            if cancel is not None and cancel():
                error = BrowserCancelledError("Browser CDP command was cancelled.")
                self._fail_transport(error)
                raise error
            if time.monotonic() >= deadline:
                if normalized_session is not None:
                    self._give_up_page_command(request_id, waited=call_timeout)
                    if pending.event.is_set():
                        break
                    raise BrowserTimeoutError("The browser page did not answer in time.")
                error = BrowserTimeoutError("Browser CDP command timed out.")
                self._fail_transport(error)
                raise error
            if time.monotonic() >= stop_script_at:
                stop_script_at = math.inf
                with contextlib.suppress(CdpCommandError, BrowserPageUnavailableError):
                    self.call(
                        "Runtime.terminateExecution",
                        session_id=normalized_session,
                        timeout=_BROWSER_ANSWER_SECONDS,
                    )
        if pending.error is not None:
            raise pending.error
        response = pending.response
        if response is None:
            error = BrowserSecurityError("Browser CDP response was missing.")
            self._fail_transport(error)
            raise error
        error_payload = response.get("error")
        if error_payload is not None:
            code: int | None = None
            if isinstance(error_payload, Mapping):
                candidate = error_payload.get("code")
                if (
                    isinstance(candidate, int)
                    and not isinstance(candidate, bool)
                    and abs(candidate) <= 1_000_000
                ):
                    code = candidate
            raise CdpCommandError(normalized_method, code)
        result = response.get("result", {})
        if not isinstance(result, Mapping):
            error = BrowserSecurityError("Browser CDP result was invalid.")
            self._fail_transport(error)
            raise error
        return dict(result)

    def _give_up_page_command(self, request_id: int, *, waited: float) -> None:
        """Forget a command its page did not answer, once the browser has proved it still works.
        The browser's own silence ends the connection, as for any browser command."""
        self.call("Browser.getVersion", timeout=min(_BROWSER_ANSWER_SECONDS, max(1.0, waited)))
        with self._lock:
            if self._pending.pop(request_id, None) is not None:
                self._detached_response_ids.append(request_id)

    def guarded_navigate(
        self,
        url: str,
        *,
        session_id: str,
        authorize_url: Callable[[str], str],
        timeout: float,
        cancel: CancelCheck = None,
        root_target_id: str | None = None,
        pause_requests: bool = True,
    ) -> Mapping[str, Any]:
        normalized_session = _validated_session_id(session_id)
        if normalized_session is None:
            raise BrowserValidationError("Browser CDP session id is required for navigation.")
        if not isinstance(url, str) or not url:
            raise BrowserValidationError("Browser navigation URL is invalid.")
        if not callable(authorize_url):
            raise BrowserValidationError("Browser navigation URL policy is invalid.")
        if not isinstance(pause_requests, bool):
            raise BrowserValidationError("Browser request guard choice is invalid.")
        call_timeout = _validated_timeout(timeout)
        _check_cancel(cancel)
        if not self._navigation_lock.acquire(blocking=False):
            raise BrowserSecurityError("Another guarded browser navigation is already running.")
        deadline = time.monotonic() + call_timeout
        navigation_done = threading.Event()
        navigation_outcome: dict[str, Any] = {}
        navigation_started = False
        guarded_before = False
        try:
            initial_url = _authorize(authorize_url, url)
            policy = _InterceptionPolicy(
                authorize_url=authorize_url,
                timeout=min(call_timeout, 30.0),
                pause_requests=pause_requests,
            )
            with self._lock:
                self._raise_if_unavailable_locked()
                guarded_before = normalized_session in self._interception_policies
                self._interception_policies[normalized_session] = policy

            def main_frame() -> Mapping[str, Any]:
                tree = self.call(
                    "Page.getFrameTree",
                    {},
                    session_id=normalized_session,
                    timeout=_remaining(deadline),
                    cancel=cancel,
                ).get("frameTree")
                frame = tree.get("frame") if isinstance(tree, Mapping) else None
                if not isinstance(frame, Mapping):
                    raise BrowserSecurityError("Browser did not report its main frame.")
                return frame

            with self._lock:
                crashed = normalized_session in self._crashed_sessions
            if crashed:
                # A crashed page answers nothing until it shows something again: a blank page
                # first, so that the guard below is in place before the website opens.
                self.call(
                    "Page.navigate",
                    {"url": "about:blank"},
                    session_id=normalized_session,
                    timeout=_remaining(deadline),
                    cancel=cancel,
                )

            # A page that shows a dialog already answers none of these until it is answered.
            with self.yielding_to_dialogs():
                self.call(
                    "Target.setAutoAttach",
                    {
                        "autoAttach": True,
                        "waitForDebuggerOnStart": True,
                        "flatten": True,
                    },
                    session_id=normalized_session,
                    timeout=_remaining(deadline),
                    cancel=cancel,
                    stop_script_after=_LEFT_PAGE_ANSWER_SECONDS,
                )
                self.call(
                    "Page.setLifecycleEventsEnabled",
                    {"enabled": True},
                    session_id=normalized_session,
                    timeout=_remaining(deadline),
                    cancel=cancel,
                    stop_script_after=_LEFT_PAGE_ANSWER_SECONDS,
                )
                if pause_requests:
                    self.call(
                        "Fetch.enable",
                        {
                            "patterns": [
                                {"urlPattern": "*", "requestStage": "Request"},
                                {"urlPattern": "*", "requestStage": "Response"},
                            ],
                            "handleAuthRequests": False,
                        },
                        session_id=normalized_session,
                        timeout=_remaining(deadline),
                        cancel=cancel,
                        stop_script_after=_LEFT_PAGE_ANSWER_SECONDS,
                    )
                with self._lock:
                    drop_generation = self._navigation_drop_generation
                if root_target_id is not None and self._page_watch_root is None:
                    # Page-scoped auto-attach covers workers/frames, not new tabs.
                    # This transport belongs to one private browser process. Watch
                    # page creation at the browser endpoint before page code runs.
                    targets = self.call(
                        "Target.getTargets",
                        {"filter": [{"type": "page"}, {"exclude": True}]},
                        timeout=_remaining(deadline),
                        cancel=cancel,
                    )
                    infos = targets.get("targetInfos")
                    if (
                        not isinstance(infos, list)
                        or len(infos) > 8
                        or any(
                            not isinstance(info, Mapping)
                            or info.get("url") not in ("", "about:blank")
                            for info in infos
                        )
                    ):
                        raise BrowserSecurityError(
                            "Browser page guard requires a fresh private browser."
                        )
                    with self._lock:
                        self._page_watch_existing = {info["targetId"] for info in infos}
                        if root_target_id not in self._page_watch_existing:
                            raise BrowserSecurityError("Browser root target is unavailable.")
                        self._page_watch_root = normalized_session
                    self.call(
                        "Target.setAutoAttach",
                        {
                            "autoAttach": True,
                            "waitForDebuggerOnStart": True,
                            "flatten": True,
                            "filter": [{"type": "page"}, {"exclude": True}],
                        },
                        timeout=_remaining(deadline),
                        cancel=cancel,
                    )

                # A move to a section of the current document has no new loader or load event.
                # Save the browser's own frame and loader before asking it to move.
                previous = main_frame() if "#" in initial_url else None

            def navigate() -> None:
                try:
                    # A page with a dialog open, or that asks before it is left (unsaved
                    # changes), goes nowhere until that is answered: the caller hears of the
                    # dialog instead of waiting for it. The browser goes on once it is answered,
                    # under the guard installed above.
                    with self.yielding_to_dialogs():
                        navigation_outcome["result"] = self.call(
                            "Page.navigate",
                            {"url": initial_url},
                            session_id=normalized_session,
                            timeout=_remaining(deadline),
                            cancel=cancel,
                        )
                except BaseException as exc:  # noqa: BLE001 - delivered to caller below
                    navigation_outcome["error"] = exc
                finally:
                    navigation_done.set()

            threading.Thread(
                target=navigate,
                name="alysis-cdp-navigate",
                daemon=True,
            ).start()
            navigation_started = True
            loaded_loader_ids: set[str] = set()
            ready_at: dict[str, float] = {}
            document = _NavigatedDocument()
            committed: dict[str, Any] | None = None
            stop_margin = min(_STOP_MARGIN_SECONDS, call_timeout * _STOP_MARGIN_SHARE)
            stopped = False
            while True:
                if (
                    not stopped
                    and not navigation_done.is_set()
                    and deadline - time.monotonic() <= stop_margin
                ):
                    stopped = True
                    self.call(
                        "Page.stopLoading",
                        {},
                        session_id=normalized_session,
                        timeout=_remaining(deadline),
                        cancel=cancel,
                    )
                with self._lock:
                    dialog = normalized_session in self._open_dialogs
                if committed is not None and (
                    deadline - time.monotonic() <= _LOAD_WAIT_MARGIN_SECONDS
                    or time.monotonic() - ready_at.get(committed["loaderId"], math.inf)
                    >= _LOAD_GRACE_AFTER_READY_SECONDS
                    # A page that shows a dialog loads nothing more until it is answered.
                    or dialog
                ):
                    # The document committed under the guard installed above, and that guard
                    # stays installed for everything it loads later. Only its load event is
                    # late (busy pages keep loading ads, trackers or challenges, or wait for an
                    # answer to their dialog), so hand back the page as still loading instead
                    # of closing the browser.
                    return {**committed, "loadEventPending": True}
                _check_cancel_and_deadline(cancel, deadline, self)
                with self._lock:
                    if self._navigation_drop_generation != drop_generation:
                        error = BrowserSecurityError(
                            "Browser lifecycle events overflowed during guarded navigation."
                        )
                        self._fail_transport(error)
                        raise error
                event = self._take_navigation_event(
                    normalized_session,
                    timeout=min(_WAIT_POLL_SECONDS, _remaining(deadline)),
                )
                if event is not None:
                    method = event.get("method")
                    if method == "Page.lifecycleEvent":
                        params = event.get("params")
                        if isinstance(params, Mapping) and params.get("name") in (
                            "init",
                            "load",
                            "DOMContentLoaded",
                        ):
                            loader_id = params.get("loaderId")
                            if isinstance(loader_id, str) and loader_id:
                                if params.get("name") == "load":
                                    loaded_loader_ids.add(loader_id)
                                elif params.get("name") == "DOMContentLoaded":
                                    ready_at.setdefault(loader_id, time.monotonic())
                                else:
                                    frame_id = params.get("frameId")
                                    if isinstance(frame_id, str) and frame_id:
                                        document.started(frame_id, loader_id)
                if navigation_done.is_set():
                    navigation_error = navigation_outcome.get("error")
                    if navigation_error is not None:
                        if isinstance(navigation_error, BaseException):
                            raise navigation_error
                        raise BrowserLaunchError("Browser navigation failed.")
                    result = navigation_outcome.get("result")
                    if not isinstance(result, Mapping):
                        error = BrowserSecurityError("Browser navigation result was invalid.")
                        self._fail_transport(error)
                        raise error
                    if result.get("isDownload") is True:
                        raise BrowserDownloadRequiredError(
                            "This address starts a download, not a page. No file was saved."
                        )
                    error_text = result.get("errorText")
                    if error_text:
                        # Page.navigate finished: Chromium shows its own error page under the
                        # guard installed above, so nothing about interception is ambiguous.
                        # One that was stopped keeps showing the page it had.
                        if stopped:
                            raise BrowserPageUnreachableError("net::ERR_TIMED_OUT")
                        raise BrowserPageUnreachableError(str(error_text))
                    loader_id = result.get("loaderId")
                    if "loaderId" not in result and previous is not None:
                        current = main_frame()
                        # Chrome serializes Unicode as UTF-8 escapes. Leave reserved
                        # delimiters and existing escapes intact for the exact check.
                        encoded_url = quote(initial_url, safe=":/?#[]@!$&'()*+,;=%")
                        if (
                            isinstance(result.get("frameId"), str)
                            and result["frameId"]
                            and previous.get("id") == result["frameId"] == current.get("id")
                            and isinstance(previous.get("loaderId"), str)
                            and previous["loaderId"]
                            and previous["loaderId"] == current.get("loaderId")
                            and previous.get("url") == current.get("url")
                            and cdp_frame_url(current) in (initial_url, encoded_url)
                        ):
                            return dict(result)
                    if not isinstance(loader_id, str) or not loader_id:
                        error = BrowserSecurityError(
                            "Browser navigation did not provide a trusted document loader id."
                        )
                        self._fail_transport(error)
                        raise error
                    # The page may have replaced the committed document already; what the
                    # caller gets, and what its load is awaited for, is the newest one.
                    document.committed(result.get("frameId"), loader_id)
                    current = {**result, "loaderId": document.loader_id}
                    if document.loader_id in loaded_loader_ids:
                        return current
                    committed = current
        except BrowserCancelledError as exc:
            self._fail_transport(exc)
            raise
        except BrowserTimeoutError as exc:
            # A page that was guarded already and did not even answer that it may be left stays
            # as it is, under the same guard.
            if navigation_started or not guarded_before:
                self._fail_transport(exc)
            raise
        except (
            BrowserDialogOpenError,
            BrowserDownloadRequiredError,
            BrowserPageUnreachableError,
        ):
            # Page.navigate has completed and interception remains installed.
            # Keep the originating document so its download control is usable, and keep
            # the browser after a network error page. A dialog holds the page as it is.
            raise
        except BrowserPageCrashedError as exc:
            # The guard belongs to the browser and outlives the page's own process.
            if not navigation_started and not guarded_before:
                self._fail_transport(exc)
            raise
        except BrowserError as exc:
            # A setup or navigation failure can leave lifecycle/interception
            # state ambiguous. Never allow the transport to continue without
            # a proven persistent guard.
            self._fail_transport(exc)
            raise
        finally:
            if navigation_started and not navigation_done.is_set():
                # Never leave a Page.navigate command running after its guarded
                # operation returned.  Its late reply would otherwise race a
                # future operation and leave interception state ambiguous.
                self._fail_transport(BrowserLaunchError("Browser navigation did not stop cleanly."))
            self._navigation_lock.release()

    def drain_events(
        self,
        *,
        session_id: str,
        max_events: int,
        timeout: float,
        cancel: CancelCheck = None,
    ) -> Sequence[Mapping[str, Any]]:
        normalized_session = _validated_session_id(session_id)
        if normalized_session is None:
            raise BrowserValidationError("Browser CDP session id is required.")
        return self._drain_events(
            normalized_session, max_events=max_events, timeout=timeout, cancel=cancel
        )

    def drain_browser_events(self, *, max_events: int, timeout: float, cancel: CancelCheck = None):
        """Browser-level events on this executor-owned connection only."""
        return self._drain_events(None, max_events=max_events, timeout=timeout, cancel=cancel)

    def _drain_events(self, normalized_session, *, max_events, timeout, cancel):
        if (
            isinstance(max_events, bool)
            or not isinstance(max_events, int)
            or not 1 <= max_events <= _MAX_EVENT_DRAIN
        ):
            raise BrowserValidationError("Browser CDP event limit is invalid.")
        call_timeout = _validated_timeout(timeout)
        deadline = time.monotonic() + call_timeout
        output: list[Mapping[str, Any]] = []
        with self._event_changed:
            while True:
                self._raise_if_unavailable_locked()
                dropped = (
                    self._dropped_browser_events
                    if normalized_session is None
                    else self._dropped_events
                )
                if dropped and len(output) < max_events:
                    output.append(
                        {
                            "method": "Alysis.eventsDropped",
                            "params": {"count": dropped},
                            "sessionId": normalized_session,
                        }
                    )
                    if normalized_session is None:
                        self._dropped_browser_events = 0
                    else:
                        self._dropped_events = 0
                if len(output) < max_events:
                    retained: deque[_QueuedEvent] = deque()
                    while self._events:
                        item = self._events.popleft()
                        if item.session_id == normalized_session and len(output) < max_events:
                            output.append(item.payload)
                            self._event_bytes -= item.size_bytes
                        else:
                            retained.append(item)
                    self._events = retained
                if output or time.monotonic() >= deadline:
                    return output
                if cancel is not None and cancel():
                    raise BrowserCancelledError("Browser event read was cancelled.")
                self._event_changed.wait(
                    timeout=min(_WAIT_POLL_SECONDS, max(0.0, deadline - time.monotonic()))
                )

    def close(self, *, timeout: float) -> None:
        close_timeout = _validated_timeout(timeout)
        self._fail_transport(BrowserLaunchError("Browser DevTools WebSocket was closed."))
        _close_connection_bounded(self._connection, close_timeout)
        if threading.current_thread() is not self._reader:
            self._reader.join(timeout=close_timeout)
        if threading.current_thread() is not self._writer:
            self._writer.join(timeout=close_timeout)
        if threading.current_thread() is not self._interceptor:
            self._interceptor.join(timeout=close_timeout)
        with self._lock:
            workers = tuple(self._attachment_workers)
        deadline = time.monotonic() + close_timeout
        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(timeout=max(0, deadline - time.monotonic()))

    def _writer_loop(self) -> None:
        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                outbound = self._outbound.get(timeout=_READER_POLL_SECONDS)
            except queue.Empty:
                continue
            with self._lock:
                if self._closed:
                    outbound.error = self._terminal_error or BrowserLaunchError(
                        "Browser DevTools WebSocket is closed."
                    )
                    outbound.sent.set()
                    continue
            try:
                self._connection.send(outbound.encoded)
            except BaseException:  # noqa: BLE001 - normalized below
                error = BrowserLaunchError("Browser DevTools WebSocket send failed.")
                outbound.error = error
                outbound.sent.set()
                self._fail_transport(error)
                return
            outbound.sent.set()

    def allow_file_upload(self, session_id: str, size: int) -> None:
        """Trusted executor registration after validating/staging an owned file."""
        sid = _validated_session_id(session_id)
        if type(size) is not int or not 0 <= size <= _MAX_UPLOAD_BYTES:
            raise BrowserValidationError("Browser upload allowance is invalid.")
        with self._lock:
            self._raise_if_unavailable_locked()
            if sid not in self._interception_policies:
                raise BrowserSecurityError("Upload requires an installed website policy.")
            if size > self._max_upload_bytes:
                raise BrowserLimitError(
                    "Upload exceeds this browser transport’s configured capacity."
                )
            self._upload_allowances[sid] = max(size, self._upload_allowances.get(sid, 0))

    def _reader_loop(self) -> None:
        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                raw = self._connection.recv(timeout=_READER_POLL_SECONDS, decode=False)
            except TimeoutError:
                continue
            except BaseException:  # noqa: BLE001 - normalized below
                with self._lock:
                    if self._closed:
                        return
                error = BrowserLaunchError("Browser DevTools WebSocket receive failed.")
                self._fail_transport(error)
                _close_connection_async(self._connection)
                return
            try:
                with self._lock:
                    allowances = dict(self._upload_allowances)
                try:
                    payload, size_bytes = _decode_message(raw, upload_allowances=allowances)
                except _OversizedResponse as oversized:
                    self._refuse_answer(oversized.request_id)
                    continue
                self._route_message(payload, size_bytes=size_bytes)
            except BrowserError as exc:
                self._fail_transport(exc)
                _close_connection_async(self._connection)
                return
            except BaseException:  # noqa: BLE001 - decoder bugs fail closed
                error = BrowserSecurityError("Browser CDP message was invalid.")
                self._fail_transport(error)
                _close_connection_async(self._connection)
                return

    def _interceptor_loop(self) -> None:
        """Continue every policy-approved request for the transport lifetime."""

        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                item = self._interception_events.get(timeout=_READER_POLL_SECONDS)
            except queue.Empty:
                continue
            with self._lock:
                self._interception_event_bytes -= item.size_bytes
                if self._interception_event_bytes < 0:
                    error = BrowserSecurityError(
                        "Browser request interception accounting failed closed."
                    )
                    self._interception_event_bytes = 0
                    self._fail_transport(error)
                    return
            session_id = item.session_id
            if session_id is None:
                error = BrowserSecurityError("Browser intercepted request had no session id.")
                self._fail_transport(error)
                return
            with self._lock:
                policy = self._interception_policies.get(session_id)
                detached = self._gone_locked(session_id)
            if detached and (
                # Nothing is left to guard for a target that went away with its page or frame.
                policy is None
                or item.payload.get("method") in {"Fetch.requestPaused", "Fetch.authRequired"}
            ):
                continue
            if policy is None:
                error = BrowserSecurityError("Browser request interception policy was unavailable.")
                self._fail_transport(error)
                return
            try:
                method = item.payload.get("method")
                if method == "Target.attachedToTarget":
                    self._start_attachment_guard(
                        item.payload,
                        parent_session_id=session_id,
                        policy=policy,
                    )
                    continue
                if method == "Target.detachedFromTarget":
                    self._forget_detached_target(item.payload)
                    continue
                if method == "Fetch.authRequired":
                    raise BrowserSecurityError(
                        "Browser authentication challenge was blocked during navigation."
                    )
                if method != "Fetch.requestPaused":
                    raise BrowserSecurityError("Browser interception event was invalid.")
                _continue_paused_request(
                    self,
                    item.payload,
                    session_id=session_id,
                    authorize_url=policy.authorize_url,
                    deadline=time.monotonic() + policy.timeout,
                    cancel=None,
                )
            except _RequestRefused:
                # A request whose destination could not be checked (slow or failing DNS, often
                # an ad or tracker host) was refused in the page; keep serving the others.
                continue
            except BrowserError as exc:
                with self._lock:
                    detached = self._gone_locked(session_id)
                if isinstance(exc, (CdpCommandError, BrowserPageUnavailableError)) and detached:
                    continue
                self._fail_transport(exc)
                return
            except BaseException as exc:  # noqa: BLE001 - policy broker fails closed
                error = BrowserSecurityError("Browser request interception failed closed.")
                self._fail_transport(error)
                _close_connection_async(self._connection)
                _ = exc
                return

    def _start_attachment_guard(self, event, *, parent_session_id, policy) -> None:
        # Runtime.runIfWaitingForDebugger can await the first intercepted
        # document request. The interception pump must remain free to approve
        # that request while a bounded worker installs and resumes the target.
        #
        # A page may start any number of frames and workers in the same moment. Each one waits,
        # paused by the browser, until its guard is in place, so the ones beyond the workers at
        # hand simply wait for the next free worker.
        item = (event, parent_session_id, policy)
        with self._lock:
            self._raise_if_unavailable_locked()
            if len(self._attachment_workers) >= _ATTACHMENT_WORKERS:
                if len(self._attachment_backlog) >= _MAX_GUARDED_TARGETS:
                    raise BrowserSecurityError("Browser attached-target limit reached.")
                self._attachment_backlog.append(item)
                return
            worker = threading.Thread(
                target=self._attachment_worker,
                args=(item,),
                name="alysis-cdp-attachment",
                daemon=True,
            )
            self._attachment_workers.add(worker)
            worker.start()

    def _attachment_worker(self, item) -> None:
        """Guard one attached target, then the ones that waited meanwhile, oldest first."""
        try:
            while True:
                self._guard_one_attached_target(*item)
                with self._lock:
                    if self._closed:
                        self._attachment_backlog.clear()
                    if not self._attachment_backlog:
                        # Leaving and finding nothing left are one step, so a target that
                        # arrives now either finds this worker still at work or starts one.
                        self._attachment_workers.discard(threading.current_thread())
                        return
                    item = self._attachment_backlog.popleft()
        finally:
            with self._lock:
                self._attachment_workers.discard(threading.current_thread())

    def _guard_one_attached_target(self, event, parent_session_id, policy) -> None:
        try:
            self._guard_attached_target(event, parent_session_id=parent_session_id, policy=policy)
        except BrowserError as exc:
            params = event.get("params", {})
            child = params.get("sessionId") if isinstance(params, Mapping) else None
            with self._lock:
                gone = self._gone_locked(child) or self._gone_locked(event.get("sessionId"))
            if not (isinstance(exc, (CdpCommandError, BrowserPageUnavailableError)) and gone):
                self._fail_transport(exc)
        except BaseException:
            self._fail_transport(BrowserSecurityError("Browser attachment guard failed closed."))

    def _gone_locked(self, session_id: Any) -> bool:
        """Whether this session, or a target it was attached under, has gone away."""
        for _ in range(len(self._attached_parents) + 1):
            if not isinstance(session_id, str):
                return False
            if session_id in self._detached_sessions:
                return True
            session_id = self._attached_parents.get(session_id)
        return False

    def _family_locked(self, session_id: str) -> set[str]:
        """The session and every target attached under it, however deep."""
        family = {session_id}
        grew = True
        while grew:
            grew = False
            for child, parent in self._attached_parents.items():
                if parent in family and child not in family:
                    family.add(child)
                    grew = True
        return family

    def _guard_attached_target(
        self,
        event: Mapping[str, Any],
        *,
        parent_session_id: str,
        policy: _InterceptionPolicy,
    ) -> None:
        """Install the same guard before a popup/worker child is resumed."""

        params = event.get("params")
        if not isinstance(params, Mapping):
            raise BrowserSecurityError("Browser attached-target event was invalid.")
        child_session_id = params.get("sessionId")
        info = params.get("targetInfo")
        if not isinstance(info, Mapping):
            raise BrowserSecurityError("Browser attached-target metadata was invalid.")
        target_id, target_type = info.get("targetId"), info.get("type")
        if not isinstance(target_id, str) or not target_id or len(target_id) > 256:
            raise BrowserSecurityError("Browser attached-target identity was invalid.")
        waiting = params.get("waitingForDebugger")
        # Initial blank targets were present before any navigation, and the
        # root already has its manually attached, guarded session. Do not add a
        # second Fetch interceptor for that same page.
        if target_id in self._page_watch_existing:
            if waiting is True:
                raise BrowserSecurityError("Initial browser page unexpectedly paused.")
            return
        # The browser announces a target that was already running without pausing it: a
        # service worker a site left running, when the site is opened again, in another tab or
        # after another site. Where every request is paused for a check, the target has run
        # unchecked and the guard fails closed. Where requests are not paused there is nothing
        # to put in place before it runs, so it is followed from here like any other.
        if (
            not isinstance(child_session_id, str)
            or not child_session_id
            or len(child_session_id) > _MAX_SESSION_ID_CHARS
            or type(waiting) is not bool
            or (policy.pause_requests and not waiting)
            or child_session_id == parent_session_id
        ):
            raise BrowserSecurityError("Browser attached target was not safely paused.")
        # The page or frame it was attached under; none for a new tab, which the browser
        # announces on its own and which is only listed with the first page.
        under = event.get("sessionId")
        under = under if isinstance(under, str) and under else None
        with self._lock:
            self._raise_if_unavailable_locked()
            if self._gone_locked(child_session_id) or self._gone_locked(under):
                # It ended, or its page or frame went away, while it waited for its guard.
                return
            if len(self._interception_policies) >= _MAX_GUARDED_TARGETS:
                raise BrowserSecurityError("Browser attached-target limit reached.")
            if target_type == "page" and len(self._child_pages) >= 7:
                raise BrowserSecurityError("Browser page limit reached (8 pages).")
            if target_type == "page":
                self._child_pages.add(child_session_id)
            self._interception_policies[child_session_id] = policy
            if under is not None:
                self._attached_parents[child_session_id] = under
        deadline = time.monotonic() + policy.timeout
        try:
            self.call(
                "Target.setAutoAttach",
                {
                    "autoAttach": True,
                    "waitForDebuggerOnStart": True,
                    "flatten": True,
                },
                session_id=child_session_id,
                timeout=_remaining(deadline),
            )
        except CdpCommandError as exc:
            # A kind of target that cannot start frames or workers of its own (a worklet, such
            # as a page's audio processing) has no Target domain ("method not found"): there
            # is nothing under it to follow. Any other failure still fails closed.
            if exc.code != _CDP_METHOD_NOT_FOUND:
                raise
        try:
            if policy.pause_requests:
                self.call(
                    "Fetch.enable",
                    {
                        "patterns": [
                            {"urlPattern": "*", "requestStage": "Request"},
                            {"urlPattern": "*", "requestStage": "Response"},
                        ],
                        "handleAuthRequests": False,
                    },
                    session_id=child_session_id,
                    timeout=_remaining(deadline),
                )
        except CdpCommandError as exc:
            # Chromium has no Fetch domain on dedicated worker and worklet targets ("method not
            # found"): a dedicated worker's requests, and the scripts a worklet is made of (it
            # can make no request itself), are loaded for the owning document and pause on
            # that document's already guarded session. Every other target type, or any other
            # failure, still fails closed.
            if not (
                target_type in _LOADS_THROUGH_ITS_DOCUMENT and exc.code == _CDP_METHOD_NOT_FOUND
            ):
                raise
        if target_type == "iframe":
            # A frame from another site reports its JavaScript dialogs only with page events on.
            # Without them a dialog it opens (also while loading) is never seen, and a read of
            # that frame waits for an answer the blocked frame never gives.
            self.call("Page.enable", {}, session_id=child_session_id, timeout=_remaining(deadline))
        if waiting:
            self.call(
                "Runtime.runIfWaitingForDebugger",
                {},
                session_id=child_session_id,
                timeout=_remaining(deadline),
            )
        with self._lock:
            self._raise_if_unavailable_locked()
            if (
                child_session_id in self._interception_policies
                and child_session_id not in self._detached_sessions
            ):
                self._guarded_children[child_session_id] = (
                    parent_session_id,
                    target_id,
                    str(target_type),
                )

    def guarded_page_sessions(self, *, session_id: str) -> Mapping[str, str]:
        """Ready page descendants of a caller's root session, never workers."""
        with self._lock:
            self._raise_if_unavailable_locked()
            descendants = {session_id}
            for _ in range(len(self._guarded_children)):
                descendants.update(
                    child
                    for child, (parent, _, _) in self._guarded_children.items()
                    if parent in descendants
                )
            return {
                target: child
                for child, (_, target, kind) in self._guarded_children.items()
                if child in descendants and kind == "page" and child not in self._detached_sessions
            }

    def guarded_frame_sessions(self, *, session_id: str) -> Mapping[str, str]:
        """Ready out-of-process iframe descendants of a page session: frame id -> session.

        An out-of-process iframe's target id is its frame id. Nested iframes are included;
        frames inside another page (a popup) belong to that page, and detached frames are
        left out."""
        with self._lock:
            self._raise_if_unavailable_locked()
            descendants = {session_id}
            for _ in range(len(self._guarded_children)):
                descendants.update(
                    child
                    for child, (parent, _, kind) in self._guarded_children.items()
                    if parent in descendants and kind == "iframe"
                )
            return {
                target: child
                for child, (_, target, kind) in self._guarded_children.items()
                if child in descendants
                and kind == "iframe"
                and child not in self._detached_sessions
            }

    def open_dialog(self, *, session_id: str) -> Mapping[str, Any] | None:
        """The JavaScript dialog the session's page shows (type, message, default prompt, and
        the frame that shows it: url and frame_id, None when unknown), as the browser's own
        events reported it; None when it shows none. Sends nothing."""
        normalized = _validated_session_id(session_id)
        with self._lock:
            self._raise_if_unavailable_locked()
            found = self._open_dialogs.get(normalized) if normalized is not None else None
            return dict(found) if found is not None else None

    @contextmanager
    def yielding_to_dialogs(self) -> Iterator[None]:
        """Within this block, this thread's commands to a page that shows, or opens, a
        JavaScript dialog fail at once with BrowserDialogOpenError, and the connection stays
        healthy. Without it they would wait for an answer that a page blocked by a dialog never
        gives by itself, until a timeout ends the connection. For reads only: input that opens
        a dialog must keep waiting while its caller answers the dialog."""
        previous = getattr(self._dialog_yield, "active", False)
        self._dialog_yield.active = True
        try:
            yield
        finally:
            self._dialog_yield.active = previous

    def _forget_detached_target(self, event: Mapping[str, Any]) -> None:
        params = event.get("params")
        if not isinstance(params, Mapping):
            raise BrowserSecurityError("Browser detached-target event was invalid.")
        child_session_id = params.get("sessionId")
        if not isinstance(child_session_id, str) or not child_session_id:
            raise BrowserSecurityError("Browser detached-target event was invalid.")
        with self._lock:
            # The browser reports only the target that went away; the frames and workers
            # attached under it went with it and are forgotten with it.
            for gone in self._family_locked(child_session_id):
                # The browser-level page watcher outlives its initial tab. Keep
                # that policy for future sibling tabs until the transport closes.
                if gone != self._page_watch_root:
                    self._interception_policies.pop(gone, None)
                self._guarded_children.pop(gone, None)
                self._child_pages.discard(gone)
                self._attached_parents.pop(gone, None)

    def _refuse_answer(self, request_id: int) -> None:
        """Fail one command whose answer was larger than the control limit, unread: the browser
        and every other command go on. An answer to no command still fails closed."""
        with self._lock:
            pending = self._pending.pop(request_id, None)
            if pending is None:
                if request_id in self._detached_response_ids:
                    self._detached_response_ids.remove(request_id)
                    return
                raise BrowserSecurityError("Browser CDP response id was unknown or duplicated.")
            pending.error = BrowserLimitError(
                f"The browser's answer to {pending.method} was larger than the "
                f"{_MAX_MESSAGE_BYTES // (1024 * 1024)} MiB control limit, so it was not read."
            )
            pending.event.set()

    def _route_message(self, payload: Mapping[str, Any], *, size_bytes: int) -> None:
        if "id" in payload:
            if "method" in payload:
                raise BrowserSecurityError("Browser CDP response shape was invalid.")
            request_id = payload.get("id")
            if (
                isinstance(request_id, bool)
                or not isinstance(request_id, int)
                or not 1 <= request_id <= _MAX_RESPONSE_ID
            ):
                raise BrowserSecurityError("Browser CDP response id was invalid.")
            with self._lock:
                pending = self._pending.pop(request_id, None)
                if pending is None:
                    if request_id in self._detached_response_ids:
                        self._detached_response_ids.remove(request_id)
                        return
                    raise BrowserSecurityError("Browser CDP response id was unknown or duplicated.")
                pending.response = payload
                if (
                    pending.method == "Page.handleJavaScriptDialog"
                    and "error" not in payload
                    and pending.session_id is not None
                ):
                    # Answered: the page works again before its closing event arrives.
                    self._open_dialogs.pop(pending.session_id, None)
                pending.event.set()
            return

        method = payload.get("method")
        params = payload.get("params", {})
        session_id = payload.get("sessionId")
        if not isinstance(method, str) or not _METHOD_RE.fullmatch(method):
            raise BrowserSecurityError("Browser CDP event method was invalid.")
        if not isinstance(params, Mapping):
            raise BrowserSecurityError("Browser CDP event params were invalid.")
        if session_id is not None and (
            not isinstance(session_id, str)
            or not session_id
            or len(session_id) > _MAX_SESSION_ID_CHARS
            or any(ord(char) < 0x20 for char in session_id)
        ):
            raise BrowserSecurityError("Browser CDP event session id was invalid.")
        queued = _QueuedEvent(payload=payload, size_bytes=size_bytes, session_id=session_id)
        if method in {"Page.javascriptDialogOpening", "Page.javascriptDialogClosed"} and session_id:
            self._track_dialog(method, params, session_id)
        if (
            method in {"Inspector.targetCrashed", "Inspector.targetReloadedAfterCrash"}
            and session_id
        ):
            self._track_crash(method, session_id)
        if method == "Target.detachedFromTarget" and isinstance(params.get("sessionId"), str):
            with self._lock:
                self._crashed_sessions.discard(params["sessionId"])
                self._open_dialogs.pop(params["sessionId"], None)
        if method in {
            "Fetch.authRequired",
            "Fetch.requestPaused",
            "Target.attachedToTarget",
            "Target.detachedFromTarget",
        }:
            with self._lock:
                if (
                    session_id is None
                    and self._page_watch_root
                    and method in {"Target.attachedToTarget", "Target.detachedFromTarget"}
                ):
                    session_id = self._page_watch_root
                    queued = _QueuedEvent(
                        payload=payload, size_bytes=size_bytes, session_id=session_id
                    )
                guarded = session_id is not None and session_id in self._interception_policies
                if method == "Target.detachedFromTarget" and isinstance(params, Mapping):
                    detached = params.get("sessionId")
                    guarded = guarded or (
                        isinstance(detached, str) and detached in self._interception_policies
                    )
                    if (
                        guarded
                        and isinstance(detached, str)
                        and 0 < len(detached) <= _MAX_SESSION_ID_CHARS
                        and detached not in self._detached_sessions
                    ):
                        # Also a target whose guard has not started yet (it can end as soon as
                        # it starts): its guard then finds it gone instead of commanding it.
                        # The frames and workers attached under it went away with it; the
                        # browser sends no event of their own for them.
                        family = self._family_locked(detached)
                        for gone in family:
                            if gone not in self._detached_sessions:
                                self._detached_sessions.append(gone)
                            self._open_dialogs.pop(gone, None)
                        # Chromium can drop a command reply when its target
                        # disappears. Wake only these targets' callers now;
                        # letting them time out would poison healthy siblings.
                        for request_id, pending in tuple(self._pending.items()):
                            if pending.session_id in family:
                                self._pending.pop(request_id)
                                self._detached_response_ids.append(request_id)
                                pending.error = BrowserPageUnavailableError(
                                    "The browser page detached while a command was pending; input may have been sent."
                                )
                                pending.event.set()
            if guarded:
                with self._lock:
                    if (
                        size_bytes > self._max_event_bytes
                        or self._interception_event_bytes + size_bytes > self._max_event_bytes
                    ):
                        raise BrowserSecurityError(
                            "Browser request interception byte budget overflowed."
                        )
                    try:
                        self._interception_events.put_nowait(queued)
                    except queue.Full as exc:
                        raise BrowserSecurityError(
                            "Browser request interception queue overflowed."
                        ) from exc
                    self._interception_event_bytes += size_bytes
                return
        with self._event_changed:
            while self._events and (
                len(self._events) >= self._max_event_count
                or self._event_bytes + size_bytes > self._max_event_bytes
            ):
                removed = self._events.popleft()
                self._event_bytes -= removed.size_bytes
                self._dropped_events += 1
                if removed.session_id is None:
                    self._dropped_browser_events += 1
                # Routine diagnostic events are deliberately lossy. Request
                # interception has its own fail-closed queue; navigation only
                # depends on lifecycle events in this general queue.
                if removed.payload.get("method") == "Page.lifecycleEvent":
                    self._navigation_drop_generation += 1
            if size_bytes > self._max_event_bytes:
                self._dropped_events += 1
                if session_id is None:
                    self._dropped_browser_events += 1
                if queued.payload.get("method") == "Page.lifecycleEvent":
                    self._navigation_drop_generation += 1
            else:
                self._events.append(queued)
                self._event_bytes += size_bytes
            self._event_changed.notify_all()

    def _track_crash(self, method: str, session_id: str) -> None:
        """Note a page (or a frame with a process of its own) whose process ended, or that shows
        something again. The browser holds commands to a crashed page until then, so whoever
        waits for one is told at once."""
        with self._lock:
            if method == "Inspector.targetReloadedAfterCrash":
                self._crashed_sessions.discard(session_id)
                return
            self._crashed_sessions.add(session_id)
            self._open_dialogs.pop(session_id, None)
            for request_id, pending in tuple(self._pending.items()):
                if (
                    pending.session_id == session_id
                    and pending.method not in _ANSWERED_WITHOUT_ITS_PAGE
                ):
                    self._pending.pop(request_id)
                    self._detached_response_ids.append(request_id)
                    pending.error = _page_crashed()
                    pending.event.set()

    def _track_dialog(self, method: str, params: Mapping[str, Any], session_id: str) -> None:
        """Note a page's dialog opening or closing. Reads waiting on that page (inside
        yielding_to_dialogs) are released at once with the dialog; their late replies are
        ignored when the page answers them after the dialog."""
        with self._lock:
            if method == "Page.javascriptDialogClosed":
                self._open_dialogs.pop(session_id, None)
                return
            if (
                session_id not in self._open_dialogs
                and len(self._open_dialogs) >= _MAX_PENDING_CALLS
            ):
                raise BrowserSecurityError("Browser dialog tracking exceeded its limit.")
            # The frame that shows it: the browser names it (frameId, url); a frame from another
            # site has its own session, whose target id is that frame's id.
            child = self._guarded_children.get(session_id)
            frame_id = params.get("frameId")
            if not isinstance(frame_id, str) or not frame_id:
                frame_id = child[1] if child is not None and child[2] == "iframe" else None
            details = {
                "type": str(params.get("type") or "alert")[:32],
                "message": str(params.get("message") or "")[:_DIALOG_TEXT_MAX_CHARS],
                "default_prompt": str(params.get("defaultPrompt") or "")[:_DIALOG_TEXT_MAX_CHARS],
                "url": str(params.get("url") or "")[:_DIALOG_URL_MAX_CHARS] or None,
                "frame_id": frame_id[:256] if frame_id else None,
            }
            self._open_dialogs[session_id] = details
            for request_id, pending in tuple(self._pending.items()):
                if pending.session_id == session_id and pending.yields_to_dialog:
                    self._pending.pop(request_id)
                    self._detached_response_ids.append(request_id)
                    pending.error = _dialog_error(details)
                    pending.event.set()

    def _take_navigation_event(
        self,
        session_id: str,
        *,
        timeout: float,
    ) -> Mapping[str, Any] | None:
        wanted = {"Page.lifecycleEvent"}
        deadline = time.monotonic() + max(0.0, timeout)
        with self._event_changed:
            while True:
                self._raise_if_unavailable_locked()
                for index, item in enumerate(self._events):
                    if item.session_id == session_id and item.payload.get("method") in wanted:
                        del self._events[index]
                        self._event_bytes -= item.size_bytes
                        return item.payload
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._event_changed.wait(timeout=min(_WAIT_POLL_SECONDS, remaining))

    def _next_request_id_locked(self) -> int:
        if self._next_id > _MAX_RESPONSE_ID:
            raise BrowserSecurityError("Browser CDP request id space was exhausted.")
        request_id = self._next_id
        self._next_id += 1
        return request_id

    @property
    def failure(self) -> BrowserError | None:
        """Why the connection failed, if it did (fixed messages, no page data)."""
        with self._lock:
            return self._terminal_error

    def _raise_if_unavailable_locked(self) -> None:
        if self._terminal_error is not None:
            raise self._terminal_error
        if self._closed:
            raise BrowserLaunchError("Browser DevTools WebSocket is closed.")

    def _fail_transport(self, error: BrowserError) -> None:
        should_close = False
        with self._event_changed:
            if self._terminal_error is None:
                self._terminal_error = error
                should_close = True
            self._closed = True
            pending = tuple(self._pending.values())
            self._pending.clear()
            for item in pending:
                item.error = self._terminal_error
                item.event.set()
            while True:
                try:
                    outbound = self._outbound.get_nowait()
                except queue.Empty:
                    break
                outbound.error = self._terminal_error
                outbound.sent.set()
            self._event_changed.notify_all()
        if should_close:
            _close_connection_async(self._connection)


def _continue_paused_request(
    transport: WebSocketCdpTransport,
    event: Mapping[str, Any],
    *,
    session_id: str,
    authorize_url: Callable[[str], str],
    deadline: float,
    cancel: CancelCheck,
) -> str:
    params = event.get("params")
    if not isinstance(params, Mapping):
        error = BrowserSecurityError("Browser paused request was invalid.")
        transport._fail_transport(error)
        raise error
    request_id = params.get("requestId")
    request = params.get("request")
    if (
        not isinstance(request_id, str)
        or not request_id
        or len(request_id) > 256
        or not isinstance(request, Mapping)
    ):
        error = BrowserSecurityError("Browser paused request was invalid.")
        transport._fail_transport(error)
        raise error
    candidate = request.get("url")
    if not isinstance(candidate, str) or not candidate:
        error = BrowserSecurityError("Browser paused request URL was invalid.")
        transport._fail_transport(error)
        raise error
    response_stage = "responseStatusCode" in params or "responseErrorReason" in params
    try:
        authorized = _authorize(authorize_url, candidate)
    except BaseException as exc:
        try:
            transport.call(
                "Fetch.failRequest",
                {"requestId": request_id, "errorReason": "BlockedByClient"},
                session_id=session_id,
                timeout=_remaining(deadline),
                cancel=cancel,
            )
        except BrowserError:
            transport._fail_transport(
                BrowserSecurityError("Browser rejected request could not be failed safely.")
            )
            failed_safely = False
        else:
            failed_safely = True
        # An unresolved destination is refused quietly only when the request really failed.
        if failed_safely and isinstance(exc, BrowserDestinationUnresolvedError):
            raise _RequestRefused() from exc
        if isinstance(exc, BrowserError):
            raise exc
        raise BrowserSecurityError("Browser request URL policy failed closed.") from exc
    method, continue_params = (
        ("Fetch.continueResponse", {"requestId": request_id})
        if response_stage
        else ("Fetch.continueRequest", {"requestId": request_id})
    )
    if not response_stage and authorized != candidate:
        continue_params["url"] = authorized
    try:
        transport.call(
            method,
            continue_params,
            session_id=session_id,
            timeout=_remaining(deadline),
            cancel=cancel,
        )
    except CdpCommandError as exc:
        # "Invalid InterceptionId": the page cancelled this request (an aborted fetch, a
        # replaced image, a navigation) after it paused. Nothing was let through, so the
        # browser keeps going; any other refusal still fails closed.
        if exc.code != _CDP_INVALID_PARAMS:
            raise
        return "Gone"
    return "Response" if response_stage else "Request"


def _page_crashed() -> BrowserPageCrashedError:
    return BrowserPageCrashedError("The browser page crashed; input may have been sent.")


def _dialog_error(details: Mapping[str, Any]) -> BrowserDialogOpenError:
    return BrowserDialogOpenError(
        details["type"], details["message"], details.get("url"), details.get("frame_id")
    )


def _default_connector() -> _Connector:
    try:
        from websockets.sync.client import connect
    except ImportError as exc:  # pragma: no cover - installation contract
        raise BrowserDependencyError(
            "Managed browser automation requires the websockets package."
        ) from exc
    return connect


def _encode_message(payload: Mapping[str, Any]) -> str:
    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as exc:
        raise BrowserValidationError("Browser CDP command was not valid bounded JSON.") from exc
    if len(encoded) > _MAX_MESSAGE_BYTES:
        raise BrowserValidationError("Browser CDP command exceeded the 8 MiB limit.")
    return encoded.decode("utf-8")


def _refuse_oversized_response(encoded: bytes) -> None:
    """Raise ``_OversizedResponse`` when an oversized frame is a command's answer, read from its
    head alone; any other oversized frame is left to fail closed."""
    head = _RESPONSE_HEAD_RE.match(encoded, 0, 64)
    if head is not None:
        raise _OversizedResponse(int(head.group(1)))


def _decode_message(raw: str | bytes, *, upload_allowances=None) -> tuple[Mapping[str, Any], int]:
    if isinstance(raw, str):
        try:
            encoded = raw.encode("utf-8")
        except UnicodeError as exc:
            raise BrowserSecurityError("Browser CDP frame was not valid UTF-8.") from exc
    elif isinstance(raw, bytes):
        encoded = raw
    else:
        raise BrowserSecurityError("Browser CDP frame type was invalid.")
    if not encoded or len(encoded) > (
        _MAX_UPLOAD_ENVELOPE if upload_allowances else _MAX_MESSAGE_BYTES
    ):
        _refuse_oversized_response(encoded)
        raise BrowserSecurityError("Browser CDP frame exceeded its bounded allowance.")

    def reject_constant(value: str) -> None:
        raise ValueError(f"unsupported JSON constant: {value}")

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON object key")
            result[key] = value
        return result

    try:
        payload = json.loads(
            encoded,
            parse_constant=reject_constant,
            object_pairs_hook=unique_object,
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise BrowserSecurityError("Browser CDP frame was not valid JSON.") from exc
    if not isinstance(payload, Mapping):
        raise BrowserSecurityError("Browser CDP message was not an object.")
    allowance = (upload_allowances or {}).get(payload.get("sessionId"), 0)
    params = payload.get("params")
    request = params.get("request") if isinstance(params, dict) else None
    upload_event = payload.get("method") in {
        "Fetch.requestPaused",
        "Network.requestWillBeSent",
    } and isinstance(request, dict)
    if len(encoded) > _MAX_MESSAGE_BYTES and not (allowance and upload_event):
        _refuse_oversized_response(encoded)
        raise BrowserSecurityError("Browser CDP frame exceeded the 8 MiB limit.")
    if upload_event:
        # Neither URL authorization nor diagnostics needs file body copies.
        # Validate their bounds before discarding; do not strip URLs or headers.
        post = request.pop("postData", None)
        entries = request.pop("postDataEntries", None)
        limit = max(allowance, _MAX_MESSAGE_BYTES)
        if post is not None and (not isinstance(post, str) or len(post) > limit):
            raise BrowserSecurityError("Browser upload body exceeded its registered allowance.")
        if entries is not None:
            if not isinstance(entries, list) or len(entries) > 1000:
                raise BrowserSecurityError("Browser upload entries are invalid.")
            total = 0
            for entry in entries:
                if (
                    not isinstance(entry, dict)
                    or set(entry) - {"bytes"}
                    or not isinstance(entry.get("bytes", ""), str)
                ):
                    raise BrowserSecurityError("Browser upload entry is invalid.")
                total += len(entry.get("bytes", ""))
            if total > 4 * ((limit + 2) // 3):
                raise BrowserSecurityError("Browser upload entries exceeded their allowance.")
        del post, entries
    try:
        decoded_size = len(
            json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
                "utf-8"
            )
        )
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise BrowserSecurityError("Browser CDP decoded message was invalid.") from exc
    if decoded_size > _MAX_MESSAGE_BYTES:
        raise BrowserSecurityError("Browser CDP decoded message exceeded the 8 MiB limit.")
    return payload, decoded_size


def _validated_method(method: str) -> str:
    if (
        not isinstance(method, str)
        or len(method) > _MAX_METHOD_CHARS
        or not _METHOD_RE.fullmatch(method)
    ):
        raise BrowserValidationError("Browser CDP method is invalid.")
    return method


def _validated_session_id(session_id: str | None) -> str | None:
    if session_id is None:
        return None
    if (
        not isinstance(session_id, str)
        or not session_id
        or len(session_id) > _MAX_SESSION_ID_CHARS
        or any(ord(char) < 0x20 for char in session_id)
    ):
        raise BrowserValidationError("Browser CDP session id is invalid.")
    return session_id


def _validated_timeout(timeout: float) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not math.isfinite(float(timeout))
        or not 0.05 <= float(timeout) <= 300.0
    ):
        raise BrowserValidationError("Browser CDP timeout is invalid.")
    return float(timeout)


def _authorize(authorize_url: Callable[[str], str], candidate: str) -> str:
    try:
        authorized = authorize_url(candidate)
    except BrowserError:
        raise
    except BaseException as exc:  # noqa: BLE001 - policy failure must fail closed
        raise BrowserSecurityError("Browser request URL policy failed closed.") from exc
    if not isinstance(authorized, str) or not authorized:
        raise BrowserSecurityError("Browser request URL policy returned an invalid URL.")
    return authorized


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining < 0.05:
        raise BrowserTimeoutError("Browser CDP operation timed out.")
    return remaining


def _check_cancel(cancel: CancelCheck) -> None:
    if cancel is not None and cancel():
        raise BrowserCancelledError("Browser operation was cancelled.")


def _check_cancel_and_deadline(
    cancel: CancelCheck,
    deadline: float,
    transport: WebSocketCdpTransport,
) -> None:
    if cancel is not None and cancel():
        error = BrowserCancelledError("Browser navigation was cancelled.")
        transport._fail_transport(error)
        raise error
    if time.monotonic() >= deadline:
        error = BrowserTimeoutError("Browser navigation timed out.")
        transport._fail_transport(error)
        raise error


def _close_connection_async(connection: _WebSocketConnection) -> None:
    threading.Thread(
        target=_close_connection_safely,
        args=(connection,),
        name="alysis-cdp-close",
        daemon=True,
    ).start()


def _close_connection_bounded(connection: _WebSocketConnection, timeout: float) -> None:
    worker = threading.Thread(
        target=_close_connection_safely,
        args=(connection,),
        name="alysis-cdp-close",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=timeout)


def _close_connection_safely(connection: _WebSocketConnection) -> None:
    try:
        connection.close()
    except BaseException:  # noqa: BLE001 - cleanup must not mask the original failure
        return
