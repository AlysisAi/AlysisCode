"""The gateway's list of models for an account key, shared by everything that asks for it.

Each owl's engine, each look at the account and each cloud owl asks for the same list, often in
the same moment and each in a process of its own. So one asks while the others wait for its
answer, which then serves for a few minutes. Only a list that was read is kept, never a refusal
or a failure, and it belongs to one key: after signing in again the list is asked for anew.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .atomic_io import atomic_write_json

# Models come and go rarely, and a request for one that is gone is refused anyway.
_KEEP_S = 300.0
# Nobody waits longer than this for someone else's answer, which may never come.
_WAIT_S = 3.0


@dataclass(frozen=True)
class _Known:
    at: float
    models: tuple[str, ...]
    # Models the account's plan names that the gateway didn't serve at that time.
    absent: frozenset[str] = frozenset()


_lock = threading.Lock()
_known: dict[str, _Known] = {}
_asking: dict[str, threading.Lock] = {}


def shared_model_list(
    account: tuple[str, str],
    read: Callable[[], list[str] | None],
    *,
    expected: Collection[str] = (),
) -> list[str] | None:
    """What ``read`` answers for ``account`` (gateway and key), or answered in the last minutes.

    ``expected`` are models the list should hold, such as those of the account's plan. When the
    known list lacks one that it wasn't asked about before, the plan may have changed since.
    """
    slot = hashlib.sha256("\0".join(account).encode("utf-8")).hexdigest()
    known = _recent(slot, expected)
    if known is not None:
        return list(known.models)
    started = time.time()
    with _one_at_a_time(slot):
        known = _recent(slot, expected, since=started)
        if known is not None:
            return list(known.models)
        models = read()
        if models:
            _keep(slot, _Known(time.time(), tuple(models), frozenset(expected) - set(models)))
        else:
            _forget(slot)
        return models


def forget_model_lists() -> None:
    """Ask for every list again next time."""
    with _lock:
        _known.clear()
    with suppress(OSError):
        _path().unlink()


def _path() -> Path:
    from .config import _config_dir

    return _config_dir() / "account-models.json"


def _recent(slot: str, expected: Collection[str], *, since: float | None = None) -> _Known | None:
    now = time.time()
    with _lock:
        candidates = [_known.get(slot), _saved(slot)]
    for known in candidates:
        if known is None or not 0 <= now - known.at < _KEEP_S:
            continue
        asked_just_now = since is not None and known.at >= since
        if asked_just_now or not set(expected) - set(known.models) - known.absent:
            return known
    return None


def _saved(slot: str) -> _Known | None:
    """The list another process read last."""
    try:
        saved = json.loads(_path().read_text(encoding="utf-8"))
        if saved["key"] != slot:
            return None
        return _Known(
            float(saved["at"]), tuple(map(str, saved["models"])), frozenset(saved["absent"])
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _keep(slot: str, known: _Known) -> None:
    with _lock:
        for old in [name for name, had in _known.items() if known.at - had.at >= _KEEP_S]:
            del _known[old]
        _known[slot] = known
    # A list that can't be saved still serves this process.
    with suppress(OSError):
        atomic_write_json(
            _path(),
            {
                "key": slot,
                "at": known.at,
                "models": list(known.models),
                "absent": sorted(known.absent),
            },
        )


def _forget(slot: str) -> None:
    with _lock:
        _known.pop(slot, None)
        if _saved(slot) is not None:
            with suppress(OSError):
                _path().unlink()


@contextmanager
def _one_at_a_time(slot: str) -> Iterator[None]:
    """Wait for whoever is asking for the same list, in this process or another."""
    from .file_lock import release_file_lock
    from .provider_auth.base import ProviderAuthError
    from .provider_auth.store import _acquire_file_lock

    until = time.monotonic() + _WAIT_S
    with _lock:
        turn = _asking.setdefault(slot, threading.Lock())
    mine = turn.acquire(timeout=_WAIT_S)
    try:
        # Few files, however many accounts a Cloud server holds.
        path = _path().with_name(f"account-models-{slot[:2]}.lock")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("a+b")
        except OSError:
            yield
            return
        with handle:
            try:
                _acquire_file_lock(handle, timeout=max(0.0, until - time.monotonic()))
            except ProviderAuthError:
                yield
                return
            try:
                yield
            finally:
                release_file_lock(handle)
    finally:
        if mine:
            turn.release()
