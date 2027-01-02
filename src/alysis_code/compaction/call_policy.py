"""Scope turn-owned admission to actual compaction provider operations."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from typing import Any

from ..llm.types import LLMError

ProviderCallPolicy = Callable[[Any], AbstractContextManager[None]]
_policy: ContextVar[ProviderCallPolicy | None] = ContextVar(
    "compaction_provider_call_policy", default=None
)
_runner: ContextVar[Callable[..., Any] | None] = ContextVar(
    "compaction_provider_call_runner", default=None
)


_cancellation: ContextVar[Any | None] = ContextVar(
    "compaction_provider_call_cancellation", default=None
)


@contextmanager
def compaction_provider_policy(
    policy: ProviderCallPolicy, *, cancellation_token: Any | None = None
) -> Iterator[None]:
    token = _policy.set(policy)
    cancellation = _cancellation.set(cancellation_token)
    try:
        yield
    finally:
        _cancellation.reset(cancellation)
        _policy.reset(token)


def compaction_cancellation_options(client: Any) -> dict[str, Any]:
    """What lets Stop end a summary request in flight, as it ends any other request.

    A client that does not declare the argument is called as before, like the main call.
    """
    token = _cancellation.get()
    if token is None:
        return {}
    try:
        parameters = inspect.signature(client.chat).parameters
    except (TypeError, ValueError):
        parameters = None
    if (
        parameters is not None
        and "cancellation_token" not in parameters
        and not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    ):
        return {}
    return {"cancellation_token": token}


@contextmanager
def compaction_provider_call(client: Any) -> Iterator[None]:
    """Leave local planning free of request admission and timeout mutation."""
    policy = _policy.get()
    if policy is None:
        yield
    else:
        with policy(client):
            yield


class SummaryAbandoned(LLMError):
    """Whoever asked for the summary gave up on it. That says nothing about the provider."""


@contextmanager
def compaction_call_runner(runner: Callable[..., Any]) -> Iterator[None]:
    """Let the caller make each provider request of a compaction, to be able to walk away from it.

    A request it gives up on raises ``SummaryAbandoned``.
    """
    token = _runner.set(runner)
    try:
        yield
    finally:
        _runner.reset(token)


def run_compaction_call(call: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    runner = _runner.get()
    return call(*args, **kwargs) if runner is None else runner(call, *args, **kwargs)
