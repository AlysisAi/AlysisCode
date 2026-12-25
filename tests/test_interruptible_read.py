from __future__ import annotations

import contextvars
import threading

import pytest

from alysis_code.cancellation import (
    CooperativeCancellationError,
    EventCancellationToken,
    InteractiveCancellationToken,
    run_interruptible_read,
)


def test_a_read_returns_its_result_and_raises_its_own_error():
    token = EventCancellationToken(threading.Event())
    where = contextvars.ContextVar("where", default="")
    where.set("the turn's context")
    assert run_interruptible_read(where.get, token) == "the turn's context"
    assert run_interruptible_read(lambda: "no token", None) == "no token"

    def fail():
        raise TimeoutError("the site's")

    with pytest.raises(TimeoutError, match="the site's"):
        run_interruptible_read(fail, token)


@pytest.mark.parametrize("already", [True, False])
def test_a_cancelled_read_ends_without_waiting_for_the_site(already):
    started, release = threading.Event(), threading.Event()
    token = InteractiveCancellationToken()
    if already:
        token.cancel()
    else:
        threading.Thread(
            target=lambda: started.wait(10) and token.cancel_nonblocking(), daemon=True
        ).start()

    def read():
        started.set()
        release.wait(60)

    try:
        with pytest.raises((CooperativeCancellationError, KeyboardInterrupt)):
            run_interruptible_read(read, token)
        assert started.is_set() is not already
    finally:
        release.set()
