"""How long a request may stay silent before it is taken for lost.

Silence has two causes that look the same: a connection that died, and a model that is still
working. A model on the person's own computer can need many minutes to load and to read a long
request, and some services send nothing at all while a model thinks or writes a tool call.

A wait that was too short once is too short again, and the model starts over each time it is asked.
So each time the silence outlasts the wait, the next request waits longer, for as long as the
client lives. When the same request is then answered within the wait that ran out, the model was
never slow: the first one was lost, and the client goes back to that wait. A person who chose the
time in the settings keeps it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from ipaddress import ip_address
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..provider_url import is_loopback_endpoint
from ..transport_retry import iter_exception_chain
from .provider_defaults import DEFAULT_LLM_NO_PROGRESS_SECONDS, DEFAULT_LLM_TIMEOUT_SECONDS
from .types import LLMStreamNoProgressError

# What a model on this computer or in the same network gets from the start. Its server
# closes the connection when it ends, so a long silence there is work.
LOCAL_ANSWER_WAIT_SECONDS = 900.0
LONGEST_ANSWER_WAIT_SECONDS = 1800.0
# A far or slow network needs seconds to connect; one that needs more than this is not there.
LONGEST_CONNECT_WAIT_SECONDS = 30.0
_GROWTH = 5
# Events that hold no answer show that the service is there, so its wait starts long already.
_NO_PROGRESS_GROWTH = 2
_ANSWERED_ATTRIBUTE = "_answered_from"
_WAITS = ("timeout_s", "stream_no_progress_timeout_s")
_LONGEST_ATTRIBUTE = "longest_answer_wait_s"


def bind_answer_wait(client: Any, cfg: Any, *, base_url: str | None) -> None:
    """Let ``client`` wait longer than the default for a model that needs it.

    Not when the person, or a caller that wants an early end, chose a time of their own.
    """
    wait = getattr(client, "timeout_s", None)
    if wait is None or float(wait) < DEFAULT_LLM_TIMEOUT_SECONDS or _wait_was_chosen(cfg):
        setattr(client, _LONGEST_ATTRIBUTE, None)
        return
    setattr(client, _LONGEST_ATTRIBUTE, LONGEST_ANSWER_WAIT_SECONDS)
    if is_own_network_endpoint(base_url):
        for name in _WAITS:
            wait = getattr(client, name, None)
            if wait is not None:
                setattr(client, name, max(float(wait), LOCAL_ANSWER_WAIT_SECONDS))


def _wait_was_chosen(cfg: Any) -> bool:
    from ..config import resolve_llm_timeout_s

    return (
        resolve_llm_timeout_s(cfg) != DEFAULT_LLM_TIMEOUT_SECONDS
        or getattr(cfg, "llm_stream_no_progress_timeout_s", DEFAULT_LLM_NO_PROGRESS_SECONDS)
        != DEFAULT_LLM_NO_PROGRESS_SECONDS
    )


def is_own_network_endpoint(base_url: str | None) -> bool:
    """Whether the address is this computer or, by its number, one in the same private network."""
    if is_loopback_endpoint(base_url):
        return True
    try:
        host = urlsplit(str(base_url or "").strip()).hostname or ""
        address = ip_address(host)
    except ValueError:
        return False
    return address.is_private and not address.is_unspecified


def wait_longer_after(client: Any, error: BaseException) -> bool:
    """Lengthen the wait of ``client`` when ``error`` says that it ran out. True when it did."""
    connect_wait = getattr(client, "connect_wait_s", None)
    if connect_wait is not None and any(
        isinstance(item, httpx.ConnectTimeout) for item in iter_exception_chain(error)
    ):
        client.connect_wait_s = min(LONGEST_CONNECT_WAIT_SECONDS, float(connect_wait) * _GROWTH)
        return client.connect_wait_s > connect_wait
    longest = getattr(client, _LONGEST_ATTRIBUTE, None)
    name = _wait_that_ran_out(error)
    if longest is None or name is None:
        return False
    wait = getattr(client, name, None)
    if wait is None or float(wait) >= longest:
        return False
    growth = _GROWTH if name == "timeout_s" else _NO_PROGRESS_GROWTH
    # Both waits end the same silence, so a longer one alone would change nothing.
    for each in _WAITS:
        current = getattr(client, each, None)
        if current is not None:
            setattr(client, each, max(float(current), min(longest, float(wait) * growth)))
    return True


class StreamProgress:
    """Ends a stream that only says it is still there.

    Such signs of life keep the connection from ever being silent, so without this a service
    whose model hangs would be waited for without end.
    """

    def __init__(
        self, limit_s: float, *, unseen_limit_s: float | None = None, clock: Any = None
    ) -> None:
        self.limit_s = limit_s
        self._unseen_limit_s = max(limit_s, unseen_limit_s or 0.0)
        self._clock: Callable[[], float] = clock or monotonic
        self._last = self._clock()
        # The service said that the model works on something it does not show.
        self.works_unseen = False

    @classmethod
    def of(cls, client: Any) -> StreamProgress:
        return cls(
            client.stream_no_progress_timeout_s,
            unseen_limit_s=getattr(client, _LONGEST_ATTRIBUTE, None),
            clock=getattr(client, "_stream_progress_clock", None),
        )

    def note(self) -> None:
        self._last = self._clock()

    def watch(self, chunks: Iterable[bytes]) -> Iterator[bytes]:
        for chunk in chunks:
            yield chunk
            # Only now is it known whether this chunk held anything: after a long silence it
            # can be the answer.
            self.check()

    def check(self) -> None:
        limit_s = self._unseen_limit_s if self.works_unseen else self.limit_s
        if self._clock() - self._last >= limit_s:
            raise LLMStreamNoProgressError(
                f"LLM stream produced no meaningful payload within {limit_s:g}s."
            )


def current_waits(client: Any) -> dict[str, float]:
    """The waits of ``client``, to go back to with ``forget_longer_wait``."""
    waits = {name: getattr(client, name, None) for name in _WAITS}
    return {name: float(wait) for name, wait in waits.items() if wait is not None}


def forget_longer_wait(client: Any, before: dict[str, float], answered_in: float) -> None:
    """Go back to the waits from ``before`` when they were long enough for this answer."""
    if answered_in < min(before.values()):
        for name, wait in before.items():
            setattr(client, name, wait)


def note_answer(client: Any) -> None:
    """Remember that the address of ``client`` can be reached."""
    setattr(client, _ANSWERED_ATTRIBUTE, getattr(client, "base_url", None))


def has_answered(client: Any) -> bool:
    """Whether ``client`` has had an answer from the address it uses now."""
    address = getattr(client, "base_url", None)
    return address is not None and getattr(client, _ANSWERED_ATTRIBUTE, None) == address


def request_timeout(wait: float | httpx.Timeout) -> httpx.Timeout:
    """The limits for one request that may stay silent for ``wait``."""
    if isinstance(wait, httpx.Timeout):
        return wait
    return httpx.Timeout(wait, connect=min(wait, LONGEST_CONNECT_WAIT_SECONDS))


def _wait_that_ran_out(error: BaseException) -> str | None:
    for item in iter_exception_chain(error):
        if isinstance(item, LLMStreamNoProgressError):
            return "stream_no_progress_timeout_s"
        if isinstance(item, httpx.ReadTimeout):
            return "timeout_s"
    return None
