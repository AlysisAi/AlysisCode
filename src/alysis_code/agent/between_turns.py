"""Shorten a long chat once its answer is out, so that the next message doesn't wait for it.

The compaction is the one a turn makes, started a little earlier. It has the chat only while no
turn does: whoever needs the chat calls ``stop`` (or ``paused``) first. That abandons the request to
the model, and returns when the chat is either as it was or shortened, never in between.
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, InvalidStateError, wait
from contextlib import contextmanager, suppress
from contextvars import copy_context
from typing import Any

from ..cancellation import EventCancellationToken

# A line that waits its turn, or a quick "thanks", is here before this. It finds the chat free, and
# no summary is paid for and thrown away.
QUIET_SECONDS = 2.0


class ShortenBetweenTurns:
    """The compaction of one chat between its turns."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held = 0
        self._run: _Run | None = None

    def start(self, session: Any) -> None:
        """Begin when the chat is near the size where its next turn would have to."""
        if (
            getattr(session, "conversation_compactor", None) is None
            or getattr(session, "subagent_depth", 0) != 0
            or getattr(session, "one_shot_execution", False)
        ):
            return
        with self._lock:
            if self._held or (self._run is not None and self._run.is_alive()):
                return
            self._run = _Run(session)
            self._run.start()

    def stop(self) -> None:
        """Leave the chat to the caller."""
        with self._lock:
            run = self._run
        if run is not None:
            run.stop()

    def close(self) -> None:
        """Stop for good."""
        with self._lock:
            self._held += 1
        self.stop()

    @contextmanager
    def paused(self) -> Iterator[None]:
        """Stop, and don't start again before the caller is done with the chat."""
        self.close()
        try:
            yield
        finally:
            with self._lock:
                self._held -= 1


class _Run(threading.Thread):
    def __init__(self, session: Any) -> None:
        super().__init__(name="alysis-shorten-between-turns", daemon=True)
        self._session = session
        self._cancelled = threading.Event()
        self._stopped: Future[None] = Future()

    def stop(self) -> None:
        # The request sees the event and drops its connection; the wait for it ends either way.
        self._cancelled.set()
        with suppress(InvalidStateError):
            self._stopped.set_result(None)
        self.join()

    def run(self) -> None:
        if self._cancelled.wait(QUIET_SECONDS):
            return
        # Imported here: a host's process starts without the engine behind a chat.
        from ..compaction.owl_history import before_owl_turn

        session = self._session
        undo = before_owl_turn(session)
        try:
            self._shorten(session)
        except Exception as error:  # noqa: BLE001 - the next turn does it, as it would have
            if undo is not None:
                undo()
            session.store.append(
                "compaction_warning",
                {"warning": "between_turns_compaction_failed", "error": type(error).__name__},
            )

    def _shorten(self, session: Any) -> None:
        """What a turn does before a request to the model (``turn/core.py``)."""
        from ..compaction.call_policy import compaction_call_runner
        from ..llm.base import effective_tools_for_client
        from .plan_wiring import plan_after_compaction

        before = len(session.messages)
        session.refresh_compactor_calibration_filters()
        with compaction_call_runner(self._request):
            messages, changed = session.conversation_compactor.maybe_compact(
                messages=session.messages,
                tool_list=effective_tools_for_client(session.client, session.tool_list),
                main_model=session.client.model,
                cache_policy=getattr(session.client, "prompt_cache_policy_metadata", None),
                between_turns=True,
            )
        if not changed:
            return
        session.messages = messages
        plan_after_compaction(session)
        session.invalidate_request_context(reason="conversation_compacted")
        if session.read_ledger is not None:
            session.read_ledger.reset()
        if session.hook_dispatcher is not None:
            cwd, active_workdir_relpath = session._hook_runtime_context()
            session._safe_dispatch_hooks(
                lambda: session.hook_dispatcher.fire_pre_compact(
                    cwd=cwd,
                    active_workdir_relpath=active_workdir_relpath,
                    trigger="compaction_applied",
                    message_count=before,
                    payload={
                        "pre_compact_message_count": before,
                        "post_compact_message_count": len(messages),
                    },
                )
            )

    def _request(self, call: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Make a request to the model that ``stop`` doesn't have to wait for."""
        from ..compaction.call_policy import SummaryAbandoned

        if self._cancelled.is_set():
            raise SummaryAbandoned("The chat was needed before it was shortened.")
        if _takes_cancellation(call):
            kwargs["cancellation_token"] = EventCancellationToken(self._cancelled)
        answer: Future[Any] = Future()
        context = copy_context()

        def request() -> None:
            try:
                result = context.run(call, *args, **kwargs)
            except BaseException as error:  # noqa: BLE001 - raised where the answer is read
                answer.set_exception(error)
            else:
                answer.set_result(result)

        threading.Thread(target=request, name="alysis-shorten-request", daemon=True).start()
        wait((answer, self._stopped), return_when=FIRST_COMPLETED)
        if self._cancelled.is_set() and (not answer.done() or answer.exception() is not None):
            raise SummaryAbandoned("The chat was needed before it was shortened.")
        return answer.result()


def _takes_cancellation(call: Callable[..., Any]) -> bool:
    try:
        parameters = inspect.signature(call).parameters
    except (TypeError, ValueError):
        return False
    return "cancellation_token" in parameters
