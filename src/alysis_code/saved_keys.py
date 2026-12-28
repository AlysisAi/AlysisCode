"""The API keys a person saved, encrypted on this computer.

Two places hold saved keys:

* ``saved_keys.json``: the protected store. A key saved for a provider goes there, encrypted like the
  subscription and app sign-ins (``mcp/token_store.py``: the system's keyring, Windows' own
  protection, or a key file only this user can read).
* ``credentials.json``: the plain file earlier versions wrote, still read, because an earlier
  version on the same computer still writes it. It also names the keys the protected store
  holds, under ``protected_keys``: each name with an id that changes whenever its key does, never
  anything made from the key. So a program that watches this one file sees every change.

A plain key wins over a protected one of the same name: saving a key here removes its plain copy,
so a plain copy that is there was written later, by an earlier version.

Two stay in ``credentials.json``, which only this user can read, because every version on the
computer shares them: the Alysis account's own sign-in, and the one general key that ``alysis
config set-api-key`` saves without naming a provider (``api_key``). ``alysis profile set-key``
saves a key in the protected store.

Nothing is moved on its own. ``protect_plain_keys`` copies the plain keys into the protected
store when a person asks for it, checks every copy, and leaves the plain file as it is unless it
is also asked to remove what was copied.
"""

from __future__ import annotations

import logging
import os
import secrets
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_io import system_reason
from .config_errors import ConfigError

STORE_VERSION = 1
PLAIN_FIELD = "profile_keys"
PROTECTED_FIELD = "protected_keys"
# The list above was lost and the store could not be opened to rebuild it: every key it holds counts.
UNLISTED_FIELD = "protected_keys_unlisted"

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

LoadCredentials = Callable[[], dict[str, Any]]
SaveCredentials = Callable[[dict[str, Any]], None]


class SavedKeysLocked(ConfigError):
    """The protected store is there and this computer can't open it."""


@dataclass(frozen=True)
class ProtectedKeys:
    """What ``protect_plain_keys`` did, by name. Never holds a key."""

    protected: tuple[str, ...]
    removed_from_plain: tuple[str, ...]


# What the store held when it was last opened, and the file it was: opening it can ask the
# system's keyring, and the keys are asked for many times in a run.
_CACHE_LOCK = threading.Lock()
_cache: tuple[tuple[str, int, int, int], dict[str, str]] | None = None
_warned: set[str] = set()


def plain_keys(credentials: Mapping[str, Any]) -> dict[str, str]:
    """The keys in the plain file, by profile."""
    return _keys_in(credentials.get(PLAIN_FIELD))


def protected_names(credentials: Mapping[str, Any]) -> dict[str, str]:
    """The profiles whose keys the protected store holds, each with its change id."""
    return _keys_in(credentials.get(PROTECTED_FIELD))


def list_stored_keys(store: Path, credentials: dict[str, Any]) -> None:
    """Name the keys the store itself holds, in a plain file that lost its list.

    A store that can't be opened now, such as one behind a locked keyring, is listed when it can.
    """
    try:
        held = _open(store)
    except SavedKeysLocked as error:
        _warn_once(error)
        credentials[UNLISTED_FIELD] = True
        return
    credentials.pop(UNLISTED_FIELD, None)
    for name in sorted(held.keys() - protected_names(credentials).keys()):
        _mark(credentials, name)


def _load_listed(store: Path, load: LoadCredentials) -> dict[str, Any]:
    credentials = load()
    if credentials.get(UNLISTED_FIELD):
        list_stored_keys(store, credentials)
    return credentials


def read_keys(store: Path, credentials: Mapping[str, Any]) -> dict[str, str]:
    """Every saved key, by profile.

    A protected store this computer can't open leaves its keys out rather than taking the others
    with it: the account's sign-in and every plain key still work. ``locked_names`` says which.
    """
    keys = plain_keys(credentials)
    unlisted = bool(credentials.get(UNLISTED_FIELD))
    wanted = protected_names(credentials).keys() - keys.keys()
    if wanted or unlisted:
        try:
            held = _open(store)
        except SavedKeysLocked as error:
            _warn_once(error)
            held = {}
        if unlisted:
            wanted = held.keys() - keys.keys()
        keys.update((name, held[name]) for name in sorted(wanted) if name in held)
    return keys


def locked_names(store: Path, credentials: Mapping[str, Any]) -> tuple[str, ...]:
    """The profiles whose saved key can't be read on this computer any more."""
    wanted = protected_names(credentials).keys() - plain_keys(credentials).keys()
    if not wanted:
        return ()
    try:
        held = _open(store)
    except SavedKeysLocked:
        held = {}
    return tuple(sorted(wanted - held.keys()))


def save_key(
    store: Path, name: str, key: str, *, load: LoadCredentials, save: SaveCredentials
) -> None:
    """Save one profile's key in the protected store, in place of any it had."""
    with locked(store):
        credentials = _load_listed(store, load)
        _write(store, {**_kept(store, credentials), name: key})
        credentials.pop(UNLISTED_FIELD, None)  # Whatever could not be opened is set aside by now.
        _mark(credentials, name)
        _drop_plain(credentials, name)
        save(credentials)


def save_plain_key(
    store: Path, name: str, key: str, *, load: LoadCredentials, save: SaveCredentials
) -> None:
    """Save a key every version on the computer shares, in the plain file."""
    with locked(store):
        credentials = load()
        credentials[PLAIN_FIELD] = dict(sorted({**plain_keys(credentials), name: key}.items()))
        save(credentials)


def remove_key(store: Path, name: str, *, load: LoadCredentials, save: SaveCredentials) -> bool:
    """Forget one profile's key wherever it is saved; whether there was one."""
    with locked(store):
        credentials = _load_listed(store, load)
        names = protected_names(credentials)
        had_plain = name in plain_keys(credentials)
        if name in names:
            # First what makes the key count as saved: from then on nothing reads it, even when
            # the store itself can't be opened to take it out.
            _unmark(credentials, name)
        if had_plain:
            _drop_plain(credentials, name)
        if not had_plain and name not in names:
            return False
        save(credentials)
        if name in names:
            try:
                held = _open(store)
            except SavedKeysLocked as error:
                _warn_once(error)
            else:
                _write(store, {other: held[other] for other in held if other != name})
        return True


def rename_key(
    store: Path, old: str, new: str, *, load: LoadCredentials, save: SaveCredentials
) -> bool:
    """Move one profile's saved key to the profile's new name; whether there was one."""
    with locked(store):
        credentials = _load_listed(store, load)
        plain = plain_keys(credentials)
        if old in plain:
            key = plain[old]
            _drop_plain(credentials, old)
            credentials[PLAIN_FIELD] = dict(sorted({**plain_keys(credentials), new: key}.items()))
            _unmark(credentials, old)
            _unmark(credentials, new)
            save(credentials)
            return True
        if old not in protected_names(credentials):
            return False
        held = _open(store)
        if old not in held:
            return False
        _write(store, {**{name: key for name, key in held.items() if name != old}, new: held[old]})
        _unmark(credentials, old)
        _drop_plain(credentials, new)
        _mark(credentials, new)
        save(credentials)
        return True


def protect_plain_keys(
    store: Path,
    *,
    load: LoadCredentials,
    save: SaveCredentials,
    shared: frozenset[str],
    remove_plain: bool = False,
) -> ProtectedKeys:
    """Copy the plain keys into the protected store, checking each; run only when asked.

    ``shared`` names the keys every version on the computer reads from the plain file: those stay
    there. With ``remove_plain``, a plain key goes only once the store holds that very key.
    """
    with locked(store):
        credentials = _load_listed(store, load)
        plain = {n: k for n, k in plain_keys(credentials).items() if n not in shared}
        if not plain:
            return ProtectedKeys((), ())
        # Both writes check themselves before anything plain is touched.
        _write(store, {**_kept(store, credentials), **plain})
        credentials.pop(UNLISTED_FIELD, None)
        for name in plain:
            _mark(credentials, name)
        removed: list[str] = []
        if remove_plain:
            held = _open(store)
            for name, key in plain.items():
                if held.get(name) == key:
                    _drop_plain(credentials, name)
                    removed.append(name)
        save(credentials)
        return ProtectedKeys(tuple(sorted(plain)), tuple(sorted(removed)))


def _keys_in(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    found: dict[str, str] = {}
    for name, value in raw.items():
        profile = str(name or "").strip().lower()
        text = str(value or "").strip()
        if profile and text:
            found[profile] = text
    return found


def _mark(credentials: dict[str, Any], name: str) -> None:
    names = {**protected_names(credentials), name: secrets.token_hex(8)}
    credentials[PROTECTED_FIELD] = dict(sorted(names.items()))


def _unmark(credentials: dict[str, Any], name: str) -> None:
    _drop(credentials, PROTECTED_FIELD, name)


def _drop_plain(credentials: dict[str, Any], name: str) -> None:
    _drop(credentials, PLAIN_FIELD, name)


def _drop(credentials: dict[str, Any], field: str, name: str) -> None:
    raw = credentials.get(field)
    if not isinstance(raw, dict):
        return
    kept = {key: value for key, value in raw.items() if str(key or "").strip().lower() != name}
    if kept:
        credentials[field] = kept
    else:
        credentials.pop(field, None)


def _kept(store: Path, credentials: Mapping[str, Any]) -> dict[str, str]:
    """The keys a new write keeps: the ones the store holds that still count as saved.

    A store this computer can't open any more is set aside, never deleted, so a key can always be
    saved again.
    """
    names = protected_names(credentials)
    try:
        held = _open(store)
    except SavedKeysLocked as error:
        _warn_once(error)
        _set_aside(store)
        return {}
    return {name: key for name, key in held.items() if name in names}


def _set_aside(store: Path) -> None:
    from .mcp.token_store import set_aside_damaged_store

    try:
        # With its key file, if that is what is damaged: left there, no key could be saved again.
        set_aside_damaged_store(store)
    except OSError as error:
        raise ConfigError(_with_reason("The saved keys could not be written", error)) from error


def _open(store: Path) -> dict[str, str]:
    """The keys in the protected store. Raises SavedKeysLocked when it can't be opened."""
    global _cache
    from .mcp.token_store import load_token_payload_result

    try:
        stat = store.stat()
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise SavedKeysLocked("The saved keys could not be read.") from error
    stamp = (os.fspath(store), stat.st_mtime_ns, stat.st_size, stat.st_ino)
    with _CACHE_LOCK:
        if _cache is not None and _cache[0] == stamp:
            return dict(_cache[1])
    try:
        result = load_token_payload_result(store)
    except Exception as error:  # noqa: BLE001 - keyrings fail in many ways; none may leak a value
        raise SavedKeysLocked("The saved keys could not be unlocked on this computer.") from error
    payload = result.payload
    if (
        result.legacy_plaintext
        or payload.get("version") != STORE_VERSION
        or not isinstance(payload.get("keys"), dict)
    ):
        raise SavedKeysLocked("The saved keys could not be read.")
    keys = _keys_in(payload["keys"])
    with _CACHE_LOCK:
        _cache = (stamp, dict(keys))
    return keys


def _write(store: Path, keys: Mapping[str, str]) -> None:
    """Replace the protected store, and read it back: nothing else changes until it matches."""
    global _cache
    from .mcp.token_store import save_token_payload

    with _CACHE_LOCK:
        _cache = None
    try:
        save_token_payload(store, {"version": STORE_VERSION, "keys": dict(sorted(keys.items()))})
        written = _open(store)
    except ConfigError:
        raise
    except Exception as error:  # noqa: BLE001 - as above
        raise ConfigError(
            _with_reason("The key could not be saved in this computer's protected store", error)
        ) from error
    if written != dict(keys):
        raise ConfigError("The key could not be saved in this computer's protected store.")


def _with_reason(what: str, error: BaseException) -> str:
    """``what``, with the system's reason when a file could not be written, never the key's value."""
    reason = system_reason(error)
    return f"{what}: {reason}." if reason else f"{what}."


def _warn_once(error: SavedKeysLocked) -> None:
    text = str(error)
    if text not in _warned:
        _warned.add(text)
        logger.warning("%s cause=%s", text, type(error.__cause__).__name__)


@contextmanager
def locked(store: Path) -> Iterator[None]:
    """One change of the saved keys at a time, across every process on this computer."""
    from .provider_auth.base import ProviderAuthError
    from .provider_auth.store import _locked_provider_store

    try:
        with _locked_provider_store(store):
            yield
    except ProviderAuthError as error:
        raise ConfigError("The saved keys are busy or can't be written. Try again.") from error


__all__ = [
    "ProtectedKeys",
    "SavedKeysLocked",
    "locked",
    "locked_names",
    "plain_keys",
    "protect_plain_keys",
    "protected_names",
    "read_keys",
    "remove_key",
    "rename_key",
    "save_key",
    "save_plain_key",
]
