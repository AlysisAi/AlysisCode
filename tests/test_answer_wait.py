"""How long a silent model is waited for, and what happens when the network goes away."""

from __future__ import annotations

import errno
import itertools
import json
import socket
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpcore
import httpx
import pytest

import alysis_code.llm.http_cancellation as http_cancellation
import alysis_code.llm.network_presence as network_presence
from alysis_code.config import AppConfig
from alysis_code.llm.answer_wait import (
    LOCAL_ANSWER_WAIT_SECONDS,
    LONGEST_ANSWER_WAIT_SECONDS,
    LONGEST_CONNECT_WAIT_SECONDS,
    bind_answer_wait,
    is_own_network_endpoint,
    note_answer,
    wait_longer_after,
)
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.factory import make_llm_client
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.openai_compat import LLMError, OpenAICompatClient
from alysis_code.llm.provider_limits import (
    ProviderRetrySettings,
    owl_provider_retry_scope,
    run_provider_limited_call,
)
from alysis_code.llm.types import LLMStreamNoProgressError
from alysis_code.profiles import ProfileSpec

REMOTE = "https://models.example.invalid/v1"


def _client(**waits: float) -> SimpleNamespace:
    return SimpleNamespace(
        base_url=REMOTE, **{"timeout_s": 60.0, "stream_no_progress_timeout_s": 240.0, **waits}
    )


def _silence() -> LLMError:
    error = LLMError("LLM request failed")
    error.__cause__ = httpx.ReadTimeout("silent")
    return error


def test_each_silence_makes_the_next_request_wait_longer_up_to_a_limit() -> None:
    client = _client()
    bind_answer_wait(client, AppConfig(), base_url=REMOTE)
    assert client.timeout_s == 60.0
    waits = []
    while wait_longer_after(client, _silence()):
        waits.append((client.timeout_s, client.stream_no_progress_timeout_s))
    assert waits == [(300.0, 300.0), (1500.0, 1500.0), (LONGEST_ANSWER_WAIT_SECONDS,) * 2]


def test_events_without_an_answer_also_lengthen_the_wait() -> None:
    client = _client()
    bind_answer_wait(client, AppConfig(), base_url=REMOTE)
    assert wait_longer_after(client, LLMStreamNoProgressError("nothing yet"))
    assert client.stream_no_progress_timeout_s == 480.0
    assert client.timeout_s >= 60.0


@pytest.mark.parametrize(
    "error", [LLMError("LLM error 500: {}"), httpx.ReadError("gone"), httpx.ConnectError("no")]
)
def test_other_failures_leave_the_wait_as_it_is(error: Exception) -> None:
    client = _client()
    bind_answer_wait(client, AppConfig(), base_url=REMOTE)
    assert not wait_longer_after(client, error)
    assert client.timeout_s == 60.0


@pytest.mark.parametrize(
    ("cfg", "waits"),
    [
        (AppConfig(llm_timeout_s=90.0), {"timeout_s": 90.0}),
        (AppConfig(), {"timeout_s": 12.0}),
    ],
)
@pytest.mark.parametrize("base_url", [REMOTE, "http://127.0.0.1:11434/v1"])
def test_a_chosen_time_is_kept(cfg: AppConfig, waits: dict[str, float], base_url: str) -> None:
    client = _client(**waits)
    bind_answer_wait(client, cfg, base_url=base_url)
    assert not wait_longer_after(client, _silence())
    assert client.timeout_s == waits["timeout_s"]


@pytest.mark.parametrize(
    ("base_url", "own"),
    [
        ("http://localhost:11434/v1", True),
        ("http://127.0.0.1:1234/v1", True),
        ("http://192.168.1.20:8000/v1", True),
        ("http://[fd00::5]:8000/v1", True),
        (REMOTE, False),
        ("https://8.8.8.8/v1", False),
        ("http://0.0.0.0/v1", False),
        ("", False),
        (None, False),
    ],
)
def test_a_model_in_the_own_network_gets_a_long_wait_at_once(
    base_url: str | None, own: bool
) -> None:
    assert is_own_network_endpoint(base_url) is own
    client = _client()
    bind_answer_wait(client, AppConfig(), base_url=base_url)
    assert client.timeout_s == (LOCAL_ANSWER_WAIT_SECONDS if own else 60.0)


def test_the_time_to_connect_grows_too() -> None:
    client = _client(connect_wait_s=2.0)
    error = LLMError("LLM request failed")
    error.__cause__ = httpx.ConnectTimeout("slow network")
    assert wait_longer_after(client, error)
    assert client.connect_wait_s == 10.0
    assert wait_longer_after(client, error)
    assert not wait_longer_after(client, error)
    assert client.connect_wait_s == LONGEST_CONNECT_WAIT_SECONDS


def test_the_factory_gives_a_local_model_the_long_wait() -> None:
    cfg = AppConfig(model="some-model", base_url="http://127.0.0.1:11434/v1")
    client = make_llm_client(cfg=cfg, api_key="none", model="some-model")
    assert client.timeout_s == LOCAL_ANSWER_WAIT_SECONDS


@pytest.mark.parametrize(("answered_in", "wait"), [(4.0, 60.0), (90.0, 300.0)])
def test_only_a_model_that_needed_it_keeps_the_longer_wait(answered_in: float, wait: float) -> None:
    client = _client()
    bind_answer_wait(client, AppConfig(), base_url=REMOTE)
    now = 0.0
    waited: list[float] = []

    def call() -> str:
        nonlocal now
        waited.append(client.timeout_s)
        if len(waited) == 1:
            now += client.timeout_s
            raise _silence()
        now += answered_in
        return "ok"

    answer = run_provider_limited_call(
        call=call,
        provider_key="openai",
        operation="lost-request",
        sleep_fn=lambda _seconds: None,
        clock_fn=lambda: now,
        client=client,
    )
    assert answer == "ok"
    assert waited == [60.0, 300.0]
    assert client.timeout_s == wait


class _Quiet(BaseHTTPRequestHandler):
    """Answers each request after ``silence`` seconds."""

    silence = 0.0
    requests = 0
    answer: dict[str, object] = {}

    def do_POST(self) -> None:
        type(self).requests += 1
        self.rfile.read(int(self.headers["Content-Length"]))
        time.sleep(self.silence)
        body = json.dumps(self.answer).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def log_message(self, *_: object) -> None:
        pass


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_a_slow_model_answers_the_second_request(
    monkeypatch: pytest.MonkeyPatch, protocol: str
) -> None:
    answer = (
        {"choices": [{"message": {"content": "έτοιμο"}, "finish_reason": "stop"}]}
        if protocol == "openai"
        else {
            "id": "m",
            "type": "message",
            "role": "assistant",
            "model": "m",
            "content": [{"type": "text", "text": "έτοιμο"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )
    handler = type("Quiet", (_Quiet,), {"silence": 0.8, "answer": answer})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr("alysis_code.llm.provider_limits._retry_delay_seconds", lambda *_, **__: 0)
    base_url = f"http://127.0.0.1:{server.server_port}"
    kind = OpenAICompatClient if protocol == "openai" else AnthropicMessagesClient
    client = kind(base_url=base_url, api_key="k", model="m", timeout_s=0.3)
    # The wait a real client starts with, made short.
    client.longest_answer_wait_s = LONGEST_ANSWER_WAIT_SECONDS
    try:
        reply = client.chat(messages=[{"role": "user", "content": "γεια"}], tools=[])
    finally:
        server.shutdown()
        server.server_close()
    assert reply.content == "έτοιμο"
    assert handler.requests == 2


def _attempts(
    client: SimpleNamespace | None,
    *,
    back_after: float,
    failure: Exception | None = None,
    on_retry_event: Callable[[dict[str, object]], None] | None = None,
) -> tuple[list[float], str | None]:
    """Requests while the server can't be reached until ``back_after``: when, and the answer."""
    now = 0.0
    attempts: list[float] = []

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def call() -> str:
        attempts.append(now)
        if now < back_after:
            raise failure or httpx.ConnectError("no connection")
        return "ok"

    try:
        answer = run_provider_limited_call(
            call=call,
            provider_key="openai",
            operation="network-gone",
            sleep_fn=sleep,
            clock_fn=lambda: now,
            random_fn=lambda: 0.5,
            on_retry_event=on_retry_event,
            client=client,
        )
    except httpx.ConnectError:
        answer = None
    return attempts, answer


@pytest.mark.parametrize("owl", [False, True])
def test_a_network_that_went_away_is_waited_for(owl: bool) -> None:
    with owl_provider_retry_scope(owl):
        _check_a_lost_network_is_waited_for()


def _check_a_lost_network_is_waited_for() -> None:
    client = _client()
    assert _attempts(client, back_after=40.0)[1] is None, "it never answered: the address is wrong"
    note_answer(client)
    attempts, answer = _attempts(client, back_after=40.0)
    assert answer == "ok"
    attempts, answer = _attempts(client, back_after=10_000.0)
    assert answer is None
    assert 100 < attempts[-1] <= 180
    client.base_url = "https://other.example.invalid/v1"
    assert _attempts(client, back_after=40.0)[1] is None, "another address has not answered yet"


def _connect_error(cause: OSError) -> httpx.ConnectError:
    error = httpx.ConnectError(str(cause))
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("cause", "route", "names", "base_url", "waits"),
    [
        (socket.gaierror(socket.EAI_AGAIN, "try again"), True, True, REMOTE, True),
        (OSError(errno.ENETUNREACH, "unreachable"), True, True, REMOTE, True),
        # Some systems call every name unknown while they have no network.
        (socket.gaierror(socket.EAI_NONAME, "unknown"), False, True, REMOTE, True),
        (socket.gaierror(socket.EAI_NONAME, "unknown"), True, True, REMOTE, False),
        # Wi-Fi without internet behind it: the network is there, but no name can be looked up.
        (socket.gaierror(socket.EAI_NONAME, "unknown"), True, False, REMOTE, True),
        (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), False, True, REMOTE, False),
        (
            OSError(errno.ENETUNREACH, "unreachable"),
            False,
            True,
            "http://localhost:11434/v1",
            False,
        ),
    ],
)
def test_a_new_chat_waits_for_a_missing_network_but_not_for_a_wrong_address(
    monkeypatch: pytest.MonkeyPatch,
    cause: OSError,
    route: bool,
    names: bool,
    base_url: str,
    waits: bool,
) -> None:
    monkeypatch.setattr(network_presence, "_has_route", lambda: route)
    monkeypatch.setattr(network_presence, "_names_resolve", lambda: names)
    client = _client()
    client.base_url = base_url
    events: list[dict[str, object]] = []
    attempts, answer = _attempts(
        client, back_after=60.0, failure=_connect_error(cause), on_retry_event=events.append
    )
    assert (answer == "ok") is waits
    assert {event.get("no_network", False) for event in events} == {waits}
    assert waits or attempts[-1] < 15


def test_a_network_that_stays_away_is_not_waited_for_without_end() -> None:
    gone = _connect_error(OSError(errno.ENETUNREACH, "unreachable"))
    attempts, answer = _attempts(_client(), back_after=10_000.0, failure=gone)
    assert answer is None
    assert 100 < attempts[-1] <= 180


def test_a_network_that_is_just_back_gets_the_usual_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcomes = [_connect_error(OSError(errno.ENETUNREACH, "unreachable"))] * 12
    outcomes += [_connect_error(socket.gaierror(socket.EAI_NONAME, "unknown"))] * 3
    monkeypatch.setattr(network_presence, "_has_route", lambda: True)
    monkeypatch.setattr(network_presence, "_names_resolve", lambda: True)

    def call() -> str:
        if outcomes:
            raise outcomes.pop(0)
        return "ok"

    answer = run_provider_limited_call(
        call=call,
        provider_key="openai",
        operation="network-back",
        sleep_fn=lambda _seconds: None,
        client=_client(),
    )
    assert answer == "ok"


def test_a_lookup_without_an_answer_is_not_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    def unanswered(*_args: object) -> None:
        release.wait(30)

    def unknown(*_args: object) -> None:
        raise socket.gaierror(socket.EAI_NONAME, "unknown")

    monkeypatch.setattr(network_presence, "_LOOKUP_SECONDS", 0.05)
    monkeypatch.setattr(network_presence.socket, "getaddrinfo", unanswered)
    started = time.monotonic()
    assert not network_presence._names_resolve()
    assert time.monotonic() - started < 5
    release.set()
    monkeypatch.setattr(network_presence, "_LOOKUP_SECONDS", 30.0)
    monkeypatch.setattr(network_presence.socket, "getaddrinfo", unknown)
    assert not network_presence._names_resolve()
    monkeypatch.setattr(network_presence.socket, "getaddrinfo", lambda *_args: [])
    assert network_presence._names_resolve()


def test_the_route_check_sends_nothing_and_knows_both_kinds_of_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []

    class _Probe:
        def __init__(self, family: int, kind: int) -> None:
            assert kind == socket.SOCK_DGRAM
            self.family = family

        def __enter__(self) -> _Probe:
            return self

        def __exit__(self, *_error: object) -> None:
            return None

        def connect(self, _address: tuple[str, int]) -> None:
            asked.append(self.family)
            if self.family not in routed:
                raise OSError(errno.ENETUNREACH, "unreachable")

    monkeypatch.setattr(network_presence.socket, "socket", _Probe)
    routed: set[int] = set()
    assert not network_presence._has_route()
    assert asked == [socket.AF_INET, socket.AF_INET6]
    routed = {socket.AF_INET6}
    assert network_presence._has_route()


class _Stream(httpx.SyncByteStream):
    def __init__(self, chunks: Iterable[bytes]) -> None:
        self.chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        return iter(self.chunks)


def _sse(event: dict[str, object]) -> bytes:
    return f"event: {event.get('type', 'message')}\ndata: {json.dumps(event)}\n\n".encode()


_PING = _sse({"type": "ping"})
_COMMENT = b": keep-alive\n\n"
_ANTHROPIC_START = [
    _sse({"type": "message_start", "message": {"content": [], "usage": {"input_tokens": 1}}}),
]
_ANTHROPIC_TEXT = [
    _sse({"type": "content_block_start", "index": 1, "content_block": {"type": "text"}}),
    _sse(
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "Γεια σου"},
        }
    ),
    _sse({"type": "content_block_stop", "index": 1}),
    _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {}}),
    _sse({"type": "message_stop"}),
]
_THINKING = _sse(
    {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "thinking", "thinking": "", "signature": ""},
    }
)
_THOUGHT = _sse({"type": "content_block_stop", "index": 0})
_GEMINI_ANSWER = _sse(
    {"candidates": [{"content": {"parts": [{"text": "Γεια σου"}]}, "finishReason": "STOP"}]}
)


def _streaming_client(kind: type, chunks: Iterable[bytes], *, seconds_each: float) -> object:
    """A client whose service sends one of ``chunks`` every ``seconds_each`` seconds."""
    now = 0.0

    def timed() -> Iterator[bytes]:
        nonlocal now
        for chunk in chunks:
            now += seconds_each
            yield chunk

    client = kind(
        base_url="https://models.example.invalid",
        api_key="k",
        model="some-model",
        timeout_s=60.0,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=_Stream(timed())
            )
        ),
        provider_retry_settings=ProviderRetrySettings(max_retries=0),
    )
    client._stream_progress_clock = lambda: now
    bind_answer_wait(client, AppConfig(), base_url=client.base_url)
    return client


def _ask(client: object) -> str:
    return client.chat(messages=[{"role": "user", "content": "γεια"}], stream=True).content  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("kind", "before", "sign_of_life"),
    [
        (AnthropicMessagesClient, [], _PING),
        (AnthropicMessagesClient, _ANTHROPIC_START, _PING),
        (AnthropicMessagesClient, [], _COMMENT),
        (GeminiGenerateContentClient, [], _COMMENT),
    ],
)
def test_a_service_that_only_says_it_is_there_is_given_up_on(
    kind: type, before: list[bytes], sign_of_life: bytes
) -> None:
    client = _streaming_client(
        kind, itertools.chain(before, itertools.repeat(sign_of_life, 1000)), seconds_each=5
    )
    with pytest.raises(LLMStreamNoProgressError):
        _ask(client)
    assert client.stream_no_progress_timeout_s == 480.0  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("kind", "chunks"),
    [
        (AnthropicMessagesClient, [*_ANTHROPIC_START, *[_PING] * 40, *_ANTHROPIC_TEXT]),
        (GeminiGenerateContentClient, [*[_COMMENT] * 40, _GEMINI_ANSWER]),
        # Minutes of thinking of which the service shows nothing.
        (
            AnthropicMessagesClient,
            [*_ANTHROPIC_START, _THINKING, *[_PING] * 200, _THOUGHT, *_ANTHROPIC_TEXT],
        ),
    ],
)
def test_a_model_that_works_behind_signs_of_life_is_not_cut(
    kind: type, chunks: list[bytes]
) -> None:
    assert _ask(_streaming_client(kind, chunks, seconds_each=5)) == "Γεια σου"


def test_hidden_thinking_is_not_waited_for_without_end() -> None:
    chunks = itertools.chain([*_ANTHROPIC_START, _THINKING], itertools.repeat(_PING, 1000))
    with pytest.raises(LLMStreamNoProgressError, match="1800s"):
        _ask(_streaming_client(AnthropicMessagesClient, chunks, seconds_each=5))


@pytest.mark.parametrize("protocol", ["anthropic_messages", "gemini_generate_content"])
def test_every_format_takes_the_chosen_limit(protocol: str) -> None:
    client = make_llm_client(
        cfg=AppConfig(llm_stream_no_progress_timeout_s=33.0),
        api_key="k",
        model="some-model",
        profile=ProfileSpec(name="own", protocol=protocol, base_url=REMOTE),
    )
    assert client.stream_no_progress_timeout_s == 33.0


def test_only_a_connection_that_leaves_the_computer_is_cut_by_a_sleep() -> None:
    class _Raw:
        def __init__(self, peer: str) -> None:
            self.peer = peer

        def getpeername(self) -> tuple[str, int]:
            return self.peer, 443

    assert http_cancellation._leaves_computer(_Raw("203.0.113.7"))  # type: ignore[arg-type]
    assert http_cancellation._leaves_computer(_Raw("2001:db8::7"))  # type: ignore[arg-type]
    assert not http_cancellation._leaves_computer(_Raw("127.0.0.1"))  # type: ignore[arg-type]
    assert not http_cancellation._leaves_computer(_Raw("::1"))  # type: ignore[arg-type]


def test_model_connections_ask_the_system_to_notice_a_dead_one() -> None:
    raw = socket.socket()
    try:
        for option in http_cancellation._keepalive_options():
            raw.setsockopt(*option)
        assert raw.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
    finally:
        raw.close()


@pytest.mark.parametrize("other_computer", [True, False])
def test_a_connection_to_another_computer_ends_soon_after_a_sleep(
    monkeypatch: pytest.MonkeyPatch, other_computer: bool
) -> None:
    monkeypatch.setattr(http_cancellation, "_leaves_computer", lambda _raw: other_computer)
    monkeypatch.setattr(http_cancellation, "_WAIT_AFTER_SLEEP_SECONDS", 0.2)
    real, looks = time.time, iter(range(10_000))
    # The wall clock jumps an hour while the request waits, as after a sleep.
    monkeypatch.setattr(
        http_cancellation.time, "time", lambda: real() + (3600 if next(looks) > 3 else 0)
    )
    ours, theirs = socket.socketpair()
    stream = http_cancellation._InterruptibleNetworkStream(None, None)  # type: ignore[arg-type]
    try:
        # A model on this computer slept with it and goes on, so its request keeps its time.
        with pytest.raises(httpcore.ReadError if other_computer else httpcore.ReadTimeout):
            stream._socket_io(ours, 10, timeout=1.0)
    finally:
        ours.close()
        theirs.close()
