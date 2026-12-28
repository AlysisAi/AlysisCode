from __future__ import annotations

import errno
import logging
import random
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx

from ..cancellation import CooperativeCancellationError
from ..failure_category import (
    is_provider_throttling_error,
    provider_unavailable_retry_reason,
)
from ..provider_url import known_provider_key_from_base_url
from ..transport_retry import (
    RETRY_REASON_TRANSPORT_CONNECTION_DROP,
    connection_drop_budget_exhausted,
    connection_drop_delay_seconds,
    connection_drop_retry_budget,
    is_connection_drop_error,
    mark_transport_connection_failure,
)
from .answer_wait import (
    current_waits,
    forget_longer_wait,
    has_answered,
    note_answer,
    wait_longer_after,
)
from .http_cancellation import raise_if_cancelled
from .network_presence import network_is_missing
from .provider_defaults import (
    DEFAULT_PROVIDER_CONCURRENCY_CAPS as DEFAULT_PROVIDER_CONCURRENCY_CAPS,
)
from .provider_defaults import (
    DEFAULT_PROVIDER_RETRY_BASE_DELAY_SECONDS as DEFAULT_PROVIDER_RETRY_BASE_DELAY_SECONDS,
)
from .provider_defaults import (
    DEFAULT_PROVIDER_RETRY_MAX_DELAY_SECONDS as DEFAULT_PROVIDER_RETRY_MAX_DELAY_SECONDS,
)
from .provider_defaults import (
    DEFAULT_PROVIDER_RETRY_MAX_RETRIES as DEFAULT_PROVIDER_RETRY_MAX_RETRIES,
)
from .provider_defaults import (
    DEFAULT_PROVIDER_RETRY_WALL_CLOCK_CAP_SECONDS as DEFAULT_PROVIDER_RETRY_WALL_CLOCK_CAP_SECONDS,
)
from .rate_limit_metadata import HARD_QUOTA_CODES, MAX_RETRY_SECONDS, bounded_seconds
from .types import (
    LLMMalformedReplyError,
    LLMStreamInterruptedError,
    LLMStreamNoProgressError,
)

T = TypeVar("T")

_LOGGER = logging.getLogger(__name__)
_JITTER_RATIO = 0.25
MALFORMED_REPLY_MAX_RETRIES = 2
_PACED_SPREAD = 0.5
_OWL_RATE_LIMIT_DELAYS = (1.0, 4.0)
# Owls and tasks wait for their turn under the hosted account's own request limits, which free up
# by themselves. Without a stated time the gateway asks for five seconds, and the spread keeps
# those that wait together from all returning at the same moment.
_REQUEST_LIMIT_DELAY = 5.0
_REQUEST_LIMIT_SPREAD = 2.0
_REQUEST_LIMIT_MAX_WAIT = 60.0
_OWL_PROVIDER_RETRY: ContextVar[bool] = ContextVar("owl_provider_retry", default=False)


@contextmanager
def owl_provider_retry_scope(enabled: bool) -> Iterator[None]:
    token = _OWL_PROVIDER_RETRY.set(enabled)
    try:
        yield
    finally:
        _OWL_PROVIDER_RETRY.reset(token)


_QWEN_CANONICAL_KEY = "qwen"
_QWEN_PROVIDER_ALIASES = frozenset(
    {
        "aliyun",
        "aliyuncs",
        "dashscope",
        "dashscopechat",
        "qwen",
        "qwen2",
        "qwen25",
        "qwen3",
        "qwen35",
        "qwenmax",
        "tongyi",
    }
)
_GENERIC_HOST_PARTS = frozenset(
    {
        "api",
        "ai",
        "chat",
        "coding",
        "compatible",
        "com",
        "cn",
        "intl",
        "mode",
        "v1",
        "v1beta",
        "www",
    }
)
_KNOWN_TRANSPORT_PROVIDER_KEYS = frozenset(
    {
        "qwen",
        "openrouter",
        "openai",
        "azure",
        "deepseek",
        "gemini",
        "mistral",
        "nvidia",
        "zai_coding_plan",
        "xai",
    }
)
_SEMAPHORE_LOCK = threading.Lock()
_SEMAPHORES: dict[tuple[str, int], _ProviderAdmissionGate] = {}


class _ProviderAdmissionGate:
    """A concurrency gate that an interactive cancellation can wake.

    ``threading.Semaphore.acquire`` cannot wait on a cancellation event at the
    same time. A condition gives each token a one-shot wake subscription, so a
    saturated provider cap remains interruptible without imposing a timeout or
    changing the cap's fairness semantics. Minimal legacy tokens without a
    subscription use bounded observations solely to notice cancellation; the
    wait has no overall time limit.
    """

    def __init__(self, permits: int) -> None:
        self._condition = threading.Condition()
        self._available = permits

    def acquire(self, cancellation_token: Any | None = None) -> None:
        subscribe = getattr(cancellation_token, "subscribe", None)

        def _wake() -> None:
            with self._condition:
                self._condition.notify_all()

        unsubscribe = subscribe(_wake) if callable(subscribe) else None
        has_subscription = callable(unsubscribe)
        try:
            with self._condition:
                while self._available <= 0:
                    raise_if_cancelled(cancellation_token)
                    self._condition.wait(
                        timeout=None if cancellation_token is None or has_subscription else 0.1
                    )
                raise_if_cancelled(cancellation_token)
                self._available -= 1
        finally:
            if callable(unsubscribe):
                unsubscribe()

    def release(self) -> None:
        with self._condition:
            self._available += 1
            self._condition.notify()


@dataclass(frozen=True)
class ProviderRetrySettings:
    max_retries: int = DEFAULT_PROVIDER_RETRY_MAX_RETRIES
    base_delay_seconds: float = DEFAULT_PROVIDER_RETRY_BASE_DELAY_SECONDS
    max_delay_seconds: float = DEFAULT_PROVIDER_RETRY_MAX_DELAY_SECONDS
    # Optional control-plane calls can prefer immediate caller-level fallback
    # over every retry class, including the separate connection-drop budget.
    disable_retries: bool = False


def canonical_provider_key(provider_key: str | None) -> str | None:
    normalized = _normalize_provider_key(provider_key)
    if not normalized:
        return None
    tokens = _provider_tokens(normalized)
    if tokens & _QWEN_PROVIDER_ALIASES:
        return _QWEN_CANONICAL_KEY
    return normalized


def best_effort_provider_key(*, base_url: str | None, model: str | None) -> str | None:
    url_key = _provider_key_from_base_url(base_url)
    if url_key in _KNOWN_TRANSPORT_PROVIDER_KEYS:
        return url_key
    model_key = _provider_key_from_model(model)
    if model_key is not None:
        return model_key
    return url_key


def resolve_provider_retry_settings(cfg: object | None) -> ProviderRetrySettings:
    return ProviderRetrySettings(
        max_retries=_coerce_non_negative_int(
            getattr(cfg, "provider_retry_max_retries", DEFAULT_PROVIDER_RETRY_MAX_RETRIES),
            default=DEFAULT_PROVIDER_RETRY_MAX_RETRIES,
        ),
        base_delay_seconds=_coerce_positive_float(
            getattr(
                cfg,
                "provider_retry_base_delay_seconds",
                DEFAULT_PROVIDER_RETRY_BASE_DELAY_SECONDS,
            ),
            default=DEFAULT_PROVIDER_RETRY_BASE_DELAY_SECONDS,
        ),
        max_delay_seconds=_coerce_positive_float(
            getattr(
                cfg,
                "provider_retry_max_delay_seconds",
                DEFAULT_PROVIDER_RETRY_MAX_DELAY_SECONDS,
            ),
            default=DEFAULT_PROVIDER_RETRY_MAX_DELAY_SECONDS,
        ),
    )


def provider_retry_snapshot_values(cfg: object | None) -> dict[str, Any]:
    """The provider retry policy as the session enforces it, for the snapshot.

    Both budgets are recorded because a failure report cannot otherwise say
    which one governed it: every retryable class gets the general budget, and
    a connection dropped mid-response gets ``max(general, dedicated)`` (see
    ``transport_retry.connection_drop_retry_budget``). The value recorded for
    connection drops is that effective maximum.
    """
    settings = resolve_provider_retry_settings(cfg)
    return {
        "provider_retry_max_retries": settings.max_retries,
        "connection_drop_retry_max_retries": connection_drop_retry_budget(settings.max_retries),
        "provider_retry_wall_clock_cap_seconds": DEFAULT_PROVIDER_RETRY_WALL_CLOCK_CAP_SECONDS,
        "provider_retry_wall_clock_cap_starts_at": "first_failure",
    }


def resolve_provider_concurrency_cap(
    provider_concurrency_caps: Mapping[str, int | None] | None,
    provider_key: str | None,
) -> int | None:
    canonical_key = canonical_provider_key(provider_key)
    if canonical_key is None:
        return None
    caps = provider_concurrency_caps or DEFAULT_PROVIDER_CONCURRENCY_CAPS
    exact_found, exact_cap = _lookup_cap(caps, canonical_key)
    if exact_found:
        return exact_cap

    alias_caps: list[int] = []
    for raw_key, raw_cap in caps.items():
        if canonical_provider_key(str(raw_key)) != canonical_key:
            continue
        cap = _coerce_cap(raw_cap)
        if cap is not None:
            alias_caps.append(cap)
    if alias_caps:
        return min(alias_caps)
    return None


def run_provider_limited_call(
    *,
    call: Callable[[], T],
    provider_key: str | None,
    provider_concurrency_caps: Mapping[str, int | None] | None = None,
    retry_settings: ProviderRetrySettings | None = None,
    operation: str,
    sleep_fn: Callable[[float], None] | None = None,
    random_fn: Callable[[], float] | None = None,
    on_retry: Callable[[int, str, float], None] | None = None,
    on_retry_event: Callable[[dict[str, object]], None] | None = None,
    retry_deadline_allows: Callable[[float], bool] | None = None,
    retry_wall_clock_cap_seconds: float | None = DEFAULT_PROVIDER_RETRY_WALL_CLOCK_CAP_SECONDS,
    clock_fn: Callable[[], float] | None = None,
    cancellation_token: Any | None = None,
    client: Any | None = None,
) -> T:
    """Run ``call`` under the provider concurrency cap, retrying transient failures.

    Retry budgets: every retryable class gets ``retry_settings.max_retries``
    (the general budget, default 6). A connection dropped mid-response gets
    ``max(general, DEFAULT_CONNECTION_DROP_MAX_RETRIES)``. Both maxima are
    recorded in the config snapshot (``provider_retry_snapshot_values``).

    A throttled answer that names its wait is asked again after that wait for as
    long as ``retry_wall_clock_cap_seconds`` allows, without using that budget,
    unless the budget was set below the default.

    ``retry_wall_clock_cap_seconds`` bounds how long the throttled,
    no-progress, unavailable, truncated-stream and connection-drop classes may
    keep retrying. It applies by default, so every adapter is bounded; pass
    ``None`` for no window. Its window opens at the call's first failure, not at the start
    of the first attempt: a request that failed after 900 s still gets its
    retry, while fast failures keep retrying only until the window closes. A
    retry may start only if it would begin, after its backoff, inside the
    window. An attempt already in flight when the window closes is never
    interrupted; the cap is consulted only once that attempt has failed.

    A hosted account at its own limit of requests is no failure of the provider: the person's
    other tasks and owls have every place, and one gets free when one of them ends. A task waits
    for that as long as the gateway answers so, whatever the window; a deadline of the turn and
    Stop still end it. An owl waits until the window closes. Neither uses up a budget.

    ``client`` is the client the request is for. It waits longer after a silence that outlasted
    its wait (``answer_wait``), and once it has had an answer, a connection that can't be made is
    a network that went away, so it is tried until that window closes.

    The exception that finally escapes carries the attempts made and the
    retries started (``provider_attempt_counts``), so a caller can report what
    happened instead of assuming that retries took place.
    """
    settings = retry_settings or ProviderRetrySettings()
    canonical_key = canonical_provider_key(provider_key)
    cap = resolve_provider_concurrency_cap(provider_concurrency_caps, canonical_key)
    semaphore = _semaphore_for(canonical_key, cap) if canonical_key and cap else None
    sleep = sleep_fn or time.sleep
    jitter = random_fn or random.random
    clock = clock_fn or time.monotonic
    retry_started_at = clock()
    # Opened by the first failure (see the docstring). ``retry_started_at``
    # stays the call's start and only feeds the observer's ``elapsed_ms``.
    cap_window_started_at: float | None = None
    retries_used = 0
    # Waits a provider named itself don't count against the retry budget.
    named_waits = 0
    named_wait_seconds = 0.0
    refused_before = False
    # Waits under the account's own request limits, or for room on Alysis's servers, which no
    # retry budget counts.
    limit_waits = 0
    network_waits = 0
    named_limit = ""
    waits_before = current_waits(client) if client is not None else {}

    while True:
        raise_if_cancelled(cancellation_token)
        if semaphore is not None:
            semaphore.acquire(cancellation_token)
        try:
            raise_if_cancelled(cancellation_token)
            asked_at = clock() if waits_before else 0.0
            result = call()
            # Close the small race between a provider's final transport check
            # and returning control to the turn. A cancellation already
            # published for this attempt still owns the outcome.
            raise_if_cancelled(cancellation_token)
            if client is not None:
                note_answer(client)
                if waits_before:
                    forget_longer_wait(client, waits_before, clock() - asked_at)
            return result
        except CooperativeCancellationError:
            # Cancellation is terminal, and protected transports have already
            # removed exception chains that could retain request material.
            raise
        except Exception as exc:
            raise_if_cancelled(cancellation_token)
            _tag_provider_attempt_counts(exc, retries_started=retries_used)
            if client is not None:
                wait_longer_after(client, exc)
            if settings.disable_retries:
                raise
            owl = _OWL_PROVIDER_RETRY.get()
            retry_reason = None if owl else _provider_retry_reason(exc)
            # A connection dropped mid-response gets a budget of its own. It is
            # the one failure class that costs nothing to retry -- the body
            # never arrived, so no work is repeated -- and costs the whole task
            # to give up on. Observed deterministically: regex-chess died at
            # its first LLM call, the same way, in two consecutive trials.
            #
            # Every other reason keeps the configured budget untouched, and a
            # campaign that already raised max_retries keeps its larger value.
            connection_setup = _is_pre_send_connect_failure(exc)
            connection_drop = not connection_setup and is_connection_drop_error(
                exc, match_text=not owl
            )
            retries_allowed = (
                connection_drop_retry_budget(settings.max_retries)
                if connection_drop
                else settings.max_retries
            )
            if isinstance(exc, LLMMalformedReplyError):
                # A damaged answer is one bad moment or a service that always answers so.
                # Neither gets better with time, and each new answer costs the person usage.
                retries_allowed = min(retries_allowed, MALFORMED_REPLY_MAX_RETRIES)
            owl_throttled = False
            request_limit: str | None = None
            own_limit = False
            if owl:
                from ..owls_recovery import permanent_rejection, throttled, transient_transport

                if permanent_rejection(exc):
                    raise
                if not connection_setup:
                    # Nothing was sent when no connection could be made, so that keeps the budget
                    # every chat has: a laptop that wakes or changes network needs seconds.
                    retries_allowed = min(retries_allowed, len(_OWL_RATE_LIMIT_DELAYS))
                owl_throttled = throttled(exc)
                if owl_throttled:
                    retry_reason = "provider_throttled"
                elif isinstance(exc, LLMStreamNoProgressError):
                    retry_reason = "provider_no_progress"
                elif isinstance(exc, LLMStreamInterruptedError):
                    retry_reason = exc.retry_reason
                elif (
                    connection_drop
                    or transient_transport(exc)
                    or any(
                        isinstance(item, OSError) and item.errno in _TRANSIENT_TRANSPORT_ERRNOS
                        for item in _iter_exception_chain(exc)
                    )
                ):
                    retry_reason = "provider_unavailable"
            if owl_throttled or retry_reason == "provider_throttled":
                from .openai_compat import (
                    alysis_capacity_busy,
                    alysis_plan_limit_message,
                    alysis_request_limit,
                )

                # A used-up plan answers the same until its window moves on or the
                # person acts, so asking again would only keep them waiting for it.
                if alysis_plan_limit_message(exc):
                    raise
                if owl_throttled:
                    request_limit = alysis_request_limit(exc)
                    if request_limit is None and alysis_capacity_busy(exc):
                        # Alysis's servers have no room for a moment. The owl waits as it does for
                        # its turn, but this is no limit of the account's, so none is named.
                        request_limit = named_limit = ""
                elif retries_allowed >= DEFAULT_PROVIDER_RETRY_MAX_RETRIES:
                    # A smaller budget someone chose is a decision to give up sooner. The gateway's
                    # short pause after a refusal names no limit; it is about the one before it.
                    limit = alysis_request_limit(exc)
                    request_limit = (named_limit if limit == "" else limit) or None
                    own_limit = request_limit is not None
            if retry_reason is None or _is_provider_call_non_retryable(exc):
                raise
            minimum_wait = bounded_seconds(getattr(exc, "provider_retry_after", 0))
            # A busy provider that says when to ask again is asked again then, until the time for
            # retries is over. Growing pauses would let every free moment go by: other chats on the
            # same account take it, and this one gives up although each of them moves on.
            paced = (
                retry_reason == "provider_throttled"
                and not owl
                and not own_limit
                and minimum_wait > 0
                # A smaller budget someone chose is a decision to give up sooner.
                and retries_allowed >= DEFAULT_PROVIDER_RETRY_MAX_RETRIES
                and retry_wall_clock_cap_seconds is not None
                and named_wait_seconds < retry_wall_clock_cap_seconds
            )
            budget_used = retries_used - named_waits - limit_waits - network_waits
            no_network = connection_setup and network_is_missing(
                exc, getattr(client, "base_url", None)
            )
            network_gone = (
                connection_setup
                and (no_network or has_answered(client))
                # A smaller budget someone chose is a decision to give up sooner.
                and retries_allowed >= DEFAULT_PROVIDER_RETRY_MAX_RETRIES
                and retry_wall_clock_cap_seconds is not None
            )
            if request_limit is not None and settings.max_retries > 0:
                limit_waits += 1
                # The gateway's short pause after a refusal is still about the limit it named.
                named_limit = request_limit or named_limit
                # Such a pause can also be the answer that ends the wait, so the failure itself
                # says which limit the call waited at.
                _tag_waited_request_limit(exc, named_limit)
            elif (
                not paced
                and not network_gone
                and connection_drop_budget_exhausted(budget_used, retries_allowed)
            ):
                if connection_drop:
                    # Still a genuine error -- nothing was accomplished -- but
                    # a named one, so a campaign can tell a dead route from a
                    # model that failed the task on its merits.
                    mark_transport_connection_failure(exc)
                raise
            if request_limit is not None:
                wait_seconds = _REQUEST_LIMIT_DELAY
            elif owl_throttled:
                wait_seconds = _OWL_RATE_LIMIT_DELAYS[budget_used] * (0.8 + 0.4 * jitter())
            elif connection_drop:
                retry_reason = RETRY_REASON_TRANSPORT_CONNECTION_DROP
                wait_seconds = connection_drop_delay_seconds(budget_used, jitter_sample=jitter())
            elif paced:
                wait_seconds = max(minimum_wait, settings.base_delay_seconds)
                if named_waits:
                    # Spread out, so waiting chats don't keep asking in the same moment.
                    wait_seconds *= 1 + _PACED_SPREAD * jitter()
            else:
                wait_seconds = _retry_delay_seconds(
                    settings,
                    network_waits if network_gone and no_network else budget_used,
                    jitter,
                    connection_setup=connection_setup,
                )
                if network_gone and no_network:
                    # The usual retries stay for the first moments after the network is back.
                    network_waits += 1
            cap_seconds = None if own_limit else retry_wall_clock_cap_seconds
            if own_limit:
                # Time spent waiting for the person's own tasks is none the provider was given.
                cap_window_started_at = None
            elif cap_seconds is None and request_limit is not None:
                # No attempt budget counts these waits, so they always end with a window.
                cap_seconds = DEFAULT_PROVIDER_RETRY_WALL_CLOCK_CAP_SECONDS
            failed_at = clock() if cap_seconds is not None else None
            # The first refusal after a request that ran for minutes opens its own window: that
            # request's time says nothing about how long the account stays busy.
            if cap_window_started_at is None or (paced and not refused_before):
                cap_window_started_at = failed_at
            refused_before = paced
            # Never shorten the server's minimum delay to fit our retry cap.
            # Return the timing to the caller if the wait exceeds this turn's budget.
            max_wait = settings.max_delay_seconds
            if own_limit:
                max_wait = max(max_wait, _REQUEST_LIMIT_MAX_WAIT)
            if owl:
                from ..owls_recovery import minimum_delay

                minimum_wait = minimum_delay(exc)
                max_wait = min(max_wait, 20.0 if request_limit is None else _REQUEST_LIMIT_MAX_WAIT)
                wait_seconds = min(wait_seconds, max_wait)
            if minimum_wait >= MAX_RETRY_SECONDS or minimum_wait > max_wait:
                raise
            if request_limit is None:
                wait_seconds = max(wait_seconds, minimum_wait)
            else:
                wait_seconds = (minimum_wait or wait_seconds) + _REQUEST_LIMIT_SPREAD * jitter()
            if _retry_wall_clock_cap_blocks(
                retry_reason=retry_reason,
                cap_window_started_at=cap_window_started_at,
                now=failed_at,
                wait_seconds=wait_seconds,
                cap_seconds=cap_seconds,
            ):
                _LOGGER.info(
                    "provider_retry_wall_clock_cap_blocked",
                    extra={
                        "operation": operation,
                        "provider_key": canonical_key,
                        "retry_attempt": retries_used + 1,
                        "wait_seconds": wait_seconds,
                        "retry_reason": retry_reason,
                    },
                )
                raise
            if retry_deadline_allows is not None and not retry_deadline_allows(wait_seconds):
                _LOGGER.info(
                    "provider_retry_deadline_blocked",
                    extra={
                        "operation": operation,
                        "provider_key": canonical_key,
                        "retry_attempt": retries_used + 1,
                        "wait_seconds": wait_seconds,
                        "retry_reason": retry_reason,
                    },
                )
                raise
            if on_retry is not None:
                try:
                    on_retry(retries_used + 1, retry_reason, wait_seconds)
                except Exception:  # noqa: BLE001 - observers must not change retry behavior.
                    _LOGGER.debug("provider_retry_observer_failed", exc_info=True)
            if on_retry_event is not None:
                try:
                    on_retry_event(
                        {
                            "provider": canonical_key or "unknown",
                            "attempt": retries_used + 2,
                            "reason": retry_reason,
                            "delay_ms": round(wait_seconds * 1000),
                            "failure_phase": (
                                "connection_setup" if connection_setup else "provider_request"
                            ),
                            "elapsed_ms": max(
                                0,
                                int((clock() - retry_started_at) * 1000),
                            ),
                            **(
                                {"request_limit": named_limit}
                                if request_limit is not None and named_limit
                                else {}
                            ),
                            **({"no_network": True} if no_network else {}),
                        }
                    )
                except Exception:  # noqa: BLE001 - observers cannot change retries.
                    _LOGGER.debug("provider_retry_event_observer_failed", exc_info=True)
            _LOGGER.info(
                f"{retry_reason}, retrying",
                extra={
                    "operation": operation,
                    "provider_key": canonical_key,
                    "retry_attempt": retries_used + 1,
                    "wait_seconds": wait_seconds,
                },
            )
        finally:
            if semaphore is not None:
                semaphore.release()
        retries_used += 1
        if paced:
            named_waits += 1
            named_wait_seconds += wait_seconds
        raise_if_cancelled(cancellation_token)
        if sleep_fn is not None:
            # Injected sleepers are an intentional test/host compatibility
            # boundary. They retain ownership of how time advances, with
            # cancellation checked on both sides.
            sleep(wait_seconds)
        else:
            subscribe = getattr(cancellation_token, "subscribe", None)
            if callable(subscribe):
                wake = threading.Event()
                unsubscribe = subscribe(wake.set)
                try:
                    wake.wait(wait_seconds)
                finally:
                    if callable(unsubscribe):
                        unsubscribe()
            else:
                wait_for_cancel = getattr(cancellation_token, "wait", None)
                if callable(wait_for_cancel):
                    wait_for_cancel(wait_seconds)
                else:
                    sleep(wait_seconds)
        raise_if_cancelled(cancellation_token)


def _retry_wall_clock_cap_blocks(
    *,
    retry_reason: str,
    cap_window_started_at: float | None,
    now: float | None,
    wait_seconds: float,
    cap_seconds: float | None,
) -> bool:
    """Whether the wall-clock cap forbids starting another attempt.

    The window runs for ``cap_seconds`` from ``cap_window_started_at`` (the
    call's first failure). A retry is allowed only if it would start, after
    its backoff, inside that window.
    """
    if (
        retry_reason
        not in {
            "provider_no_progress",
            "provider_unavailable",
            "provider_stream_truncated",
            "provider_stream_interrupted",
            "provider_throttled",
            # The larger connection-drop budget is still subject to any
            # wall-clock cap a caller set. A route that caps retry time meant
            # it, and a bigger attempt budget must not quietly escape it.
            RETRY_REASON_TRANSPORT_CONNECTION_DROP,
        }
        or cap_seconds is None
    ):
        return False
    try:
        cap = float(cap_seconds)
    except (TypeError, ValueError):
        return False
    if cap <= 0:
        return True
    if cap_window_started_at is None or now is None:
        return False
    elapsed = max(0.0, float(now) - float(cap_window_started_at))
    return elapsed + max(0.0, float(wait_seconds)) > cap


def _provider_retry_reason(exc: Exception) -> str | None:
    if isinstance(exc, LLMStreamNoProgressError):
        return "provider_no_progress"
    if isinstance(exc, LLMStreamInterruptedError):
        return exc.retry_reason
    if is_provider_throttling_error(exc):
        return "provider_throttled"
    if any(isinstance(item, httpx.ConnectTimeout) for item in _iter_exception_chain(exc)):
        return "provider_unavailable"
    transport_reason = _transient_transport_retry_reason(exc)
    if transport_reason is not None:
        return transport_reason
    return provider_unavailable_retry_reason(exc)


_TRANSIENT_TRANSPORT_ERRNOS = {
    value
    for value in (
        getattr(socket, "EAI_AGAIN", None),
        getattr(socket, "EAI_FAIL", None),
        getattr(socket, "EAI_NONAME", None),
        getattr(errno, "ECONNABORTED", None),
        getattr(errno, "ECONNREFUSED", None),
        getattr(errno, "ECONNRESET", None),
        getattr(errno, "EHOSTUNREACH", None),
        getattr(errno, "ENETUNREACH", None),
        getattr(errno, "ETIMEDOUT", None),
    )
    if value is not None
}
_TRANSIENT_TRANSPORT_MARKERS = (
    "connection aborted",
    "connection refused",
    "connection reset",
    "getaddrinfo failed",
    "handshake operation timed out",
    "name or service not known",
    "name resolution",
    "network is unreachable",
    "nodename nor servname",
    "temporary failure in name resolution",
    "timed out",
)


def _is_pre_send_connect_failure(exc: BaseException) -> bool:
    # Trust the transport's typed phase, never text like "connection reset":
    # that can also describe a response lost after the provider accepted work.
    for item in _iter_exception_chain(exc):
        if isinstance(item, httpx.RequestError):
            return isinstance(item, (httpx.ConnectError, httpx.ConnectTimeout))
    return False


def _transient_transport_retry_reason(exc: BaseException) -> str | None:
    for item in _iter_exception_chain(exc):
        if isinstance(item, (socket.timeout, TimeoutError)):
            return "provider_unavailable"
        if isinstance(item, ssl.SSLError) and _has_transient_transport_marker(item):
            return "provider_unavailable"
        if isinstance(
            item,
            (ConnectionAbortedError, ConnectionRefusedError, ConnectionResetError),
        ):
            return "provider_unavailable"
        if isinstance(item, OSError):
            if getattr(item, "errno", None) in _TRANSIENT_TRANSPORT_ERRNOS:
                return "provider_unavailable"
            if _has_transient_transport_marker(item):
                return "provider_unavailable"
    return None


def _iter_exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        cause = current.__cause__
        context = current.__context__
        current = cause if cause is not None else context
    return chain


def _has_transient_transport_marker(exc: BaseException) -> bool:
    message = str(exc or "").casefold()
    return any(marker in message for marker in _TRANSIENT_TRANSPORT_MARKERS)


PROVIDER_NON_RETRYABLE_ATTR = "_provider_call_non_retryable"


def mark_provider_call_non_retryable(exc: BaseException) -> None:
    """Tag an exception so :func:`run_provider_limited_call` will not retry it.

    Some failures match the retryable heuristics by message (e.g. an httpx read
    timeout contains "timed out") yet an immediate retry with the same budget is
    pointless — it will fail the same way and only double the dead air. A caller
    that knows a failure is not worth retrying marks it here so the retry loop
    skips it while still retrying genuinely transient failures.
    """
    try:
        setattr(exc, PROVIDER_NON_RETRYABLE_ATTR, True)
    except Exception:  # noqa: BLE001 - never let tagging crash the caller
        pass


def _is_provider_call_non_retryable(exc: BaseException) -> bool:
    for cause in _iter_exception_chain(exc):
        code = getattr(cause, "provider_error_code", None)
        if getattr(cause, PROVIDER_NON_RETRYABLE_ATTR, False) or (
            type(code) is str and code in HARD_QUOTA_CODES
        ):
            return True
    return False


class StreamedOutput:
    """What one streamed call has shown, and whether the call may still be asked again.

    Asking again after output was shown would double it, unless the surface can erase that
    output: the ``stream_restart`` attribute of the text callback, called right before the retry.
    """

    def __init__(self, on_text_delta: Callable[[str], Any] | None) -> None:
        self.shown = False
        self._restart = getattr(on_text_delta, "stream_restart", None)
        self.erasable = callable(self._restart)

    def emit(
        self, callback: Callable[[str], Any] | None, delta: str, *, visible: bool = True
    ) -> None:
        # Not ``visible``: only telemetry gets it, so nobody would see it twice.
        if delta and visible:
            self.shown = True
        if callback is None:
            return
        try:
            callback(delta)
        except Exception as exc:
            # A failure on this side of the connection: asking the provider again can't repair it.
            mark_provider_call_non_retryable(exc)
            raise

    def settle_failure(self, error: BaseException) -> None:
        if self.shown and not self.erasable:
            mark_provider_call_non_retryable(error)

    def erase_before_retry(self) -> None:
        if not (self.shown and self.erasable):
            return
        self.shown = False
        try:
            self._restart()
        except Exception:  # noqa: BLE001 - rendering must not change the retry
            _LOGGER.debug("stream_restart_hook_failed", exc_info=True)


PROVIDER_ATTEMPT_COUNT_ATTR = "_provider_attempt_count"
PROVIDER_RETRY_COUNT_ATTR = "_provider_retry_count"


def _tag_provider_attempt_counts(exc: BaseException, *, retries_started: int) -> None:
    """Stamp a failure with the attempts made and the retries started so far.

    Re-stamped on every failure, so the exception that finally escapes the
    retry loop carries the final numbers. Never raises.
    """
    try:
        setattr(exc, PROVIDER_ATTEMPT_COUNT_ATTR, int(retries_started) + 1)
        setattr(exc, PROVIDER_RETRY_COUNT_ATTR, int(retries_started))
    except Exception:  # noqa: BLE001 - never let tagging crash the caller
        pass


def provider_attempt_counts(exc: BaseException | None) -> tuple[int, int] | None:
    """``(attempts, retries)`` a provider call really made before it failed.

    Walks the cause/context chain because callers often re-raise the provider
    error wrapped. ``None`` means the failure never went through
    :func:`run_provider_limited_call`, which is not the same as zero retries.
    """
    if exc is None:
        return None
    for item in _iter_exception_chain(exc):
        attempts = getattr(item, PROVIDER_ATTEMPT_COUNT_ATTR, None)
        retries = getattr(item, PROVIDER_RETRY_COUNT_ATTR, None)
        if type(attempts) is int and type(retries) is int:
            return attempts, retries
    return None


PROVIDER_WAITED_LIMIT_ATTR = "_provider_waited_request_limit"
_REQUEST_LIMITS = ("minute", "at_once")


def _tag_waited_request_limit(exc: BaseException, limit: str) -> None:
    if limit not in _REQUEST_LIMITS:
        return
    try:
        setattr(exc, PROVIDER_WAITED_LIMIT_ATTR, limit)
    except Exception:  # noqa: BLE001 - never let tagging crash the caller
        pass


def waited_request_limit(exc: BaseException) -> str:
    """The hosted account's request limit, ``"minute"`` or ``"at_once"``, that a call waited at
    until this failure ended the wait. ``""`` for a failure that ended no such wait."""
    limit = getattr(exc, PROVIDER_WAITED_LIMIT_ATTR, "")
    return limit if limit in _REQUEST_LIMITS else ""


def single_retry_is_worthwhile(exc: BaseException) -> bool:
    """Whether one more attempt at the same call could plausibly succeed.

    Only transport-class failures qualify: timeouts, resets, refused
    connections, and transient SSL/OS errors. A rejection — bad credentials,
    exhausted quota, a malformed request — fails identically on the second
    attempt and only spends another round trip. Failures the provider layer has
    already given up on are never retried again on top of that.

    Exposed for callers outside this module that run their own bounded retry,
    so the transient classification stays defined in exactly one place.
    """

    if _is_provider_call_non_retryable(exc):
        return False
    # A connection dropped mid-body is transient too, but its signatures
    # ("peer closed connection", "incomplete chunked read") are absent from
    # _TRANSIENT_TRANSPORT_MARKERS, which only knows socket-level failures.
    # Without this, a caller running its own bounded retry silently declined
    # to retry the one failure most worth retrying.
    if is_connection_drop_error(exc):
        return True
    return _transient_transport_retry_reason(exc) is not None


def reset_provider_limit_state_for_tests() -> None:
    with _SEMAPHORE_LOCK:
        _SEMAPHORES.clear()


def qwen_provider_aliases() -> tuple[str, ...]:
    return tuple(sorted(_QWEN_PROVIDER_ALIASES))


def _semaphore_for(provider_key: str, cap: int) -> _ProviderAdmissionGate:
    key = (provider_key, cap)
    with _SEMAPHORE_LOCK:
        semaphore = _SEMAPHORES.get(key)
        if semaphore is None:
            semaphore = _ProviderAdmissionGate(cap)
            _SEMAPHORES[key] = semaphore
        return semaphore


def _retry_delay_seconds(
    settings: ProviderRetrySettings,
    retry_index: int,
    random_fn: Callable[[], float],
    *,
    connection_setup: bool = False,
) -> float:
    base = max(settings.base_delay_seconds, 0.0)
    max_delay = max(settings.max_delay_seconds, base)
    if connection_setup:
        # Nothing was sent, so retry quickly, but leave a returning network
        # several seconds: 0.2, 0.4, 0.8, 1.6, 3.2, 6.4.
        base = min(base, 0.2)
        max_delay = min(max_delay, 8.0)
    raw_delay = min(max_delay, base * (2**retry_index))
    jitter_sample = min(max(float(random_fn()), 0.0), 1.0)
    jitter_offset = (jitter_sample - 0.5) * 2.0 * _JITTER_RATIO * raw_delay
    return max(0.0, min(max_delay, raw_delay + jitter_offset))


def _lookup_cap(
    caps: Mapping[str, int | None],
    key: str,
) -> tuple[bool, int | None]:
    for raw_key, raw_cap in caps.items():
        if _normalize_provider_key(str(raw_key)) == key:
            return True, _coerce_cap(raw_cap)
    return False, None


def _coerce_cap(raw: int | None) -> int | None:
    try:
        cap = int(raw if raw is not None else 0)
    except (TypeError, ValueError):
        return None
    return cap if cap > 0 else None


def _coerce_non_negative_int(raw: object, *, default: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def _coerce_positive_float(raw: object, *, default: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _provider_key_from_model(model: str | None) -> str | None:
    raw_model = str(model or "").strip()
    normalized = _normalize_provider_key(raw_model)
    if not normalized:
        return None
    canonical = canonical_provider_key(normalized)
    if canonical is not None and canonical != normalized:
        return canonical
    if "/" in raw_model:
        prefix = raw_model.split("/", 1)[0]
        return canonical_provider_key(prefix) or _normalize_provider_key(prefix)
    return None


def _provider_key_from_base_url(base_url: str | None) -> str | None:
    raw = str(base_url or "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        hostname = (parts.hostname or "").rstrip(".").casefold()
    except ValueError:
        return None
    if not hostname:
        return None
    known_provider = known_provider_key_from_base_url(raw)
    if known_provider:
        return known_provider
    canonical = canonical_provider_key(hostname)
    if canonical is not None and canonical != hostname:
        return canonical
    host_parts = [part for part in hostname.replace("-", ".").split(".") if part]
    for part in host_parts:
        canonical_part = canonical_provider_key(part)
        if canonical_part is not None and canonical_part != part:
            return canonical_part
    for part in reversed(host_parts):
        if part not in _GENERIC_HOST_PARTS:
            return canonical_provider_key(part) or part
    return hostname


def _normalize_provider_key(provider_key: str | None) -> str | None:
    normalized = str(provider_key or "").strip().casefold()
    if not normalized:
        return None
    return "".join(char if char.isalnum() else "_" for char in normalized).strip("_") or None


def _provider_tokens(provider_key: str) -> set[str]:
    ordered_tokens = [
        token
        for token in provider_key.replace("-", "_").replace("/", "_").replace(".", "_").split("_")
        if token
    ]
    tokens = set(ordered_tokens)
    compact = "".join(ordered_tokens)
    if compact:
        tokens.add(compact)
    return tokens
