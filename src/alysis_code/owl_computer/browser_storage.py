"""Each owl's website storage, kept between the working sessions of its own computer.

An owl's browser keeps what any browser keeps for the sites it visits: sign-ins, cookies, a
site's "remember this device", the answer to its cookie banner, and the proof that a site's
human check was passed. Without it, every session of the owl's computer opens an empty browser:
the owl signs in again, answers every banner again, and sites that judge a visitor by its
history treat it as a stranger every time, which is what sends it the harder human checks.

So when the owl's computer is stopped with its work saved (``host.OwlComputers.stop``, the
idle stop included), its browser's storage (the profile the computer packs once its browser has
shut down cleanly, ``cloud_browser_worker``) is kept here with its workspace, and the owl's next
browser starts from it. A stop that can't save (the computer failed, or its browser did not
shut down cleanly) keeps nothing new: the next browser starts from the last saved storage.
Computers that sleep with their memory (the Cloud) are never stopped with their work saved, so
nothing is kept here for them: their browser keeps its sign-ins while the computer sleeps, and
the browser of a new computer that replaces a lost one starts empty.

The storage stays on this host's own disk, encrypted for one owl of one owner, with a key kept
in this folder and nowhere else. The folder and its files are its user's alone. It is never in
the owl's workspace or on its shelf, so it is not handed to the person as a file. It is deleted
with its owl, also by a host that keeps no storage itself.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..atomic_io import replace_file
from ..bots import diagnostics
from ..bots.files import MAX_FILE_BYTES
from ..bots.object_storage import ObjectStorageError
from .state import RUNNING, owl_key

FOLDER = "browser-storage"
KEY = "key"
_MAGIC = b"AOB1"
_KEY_BYTES = 32
_NONCE_BYTES = 12


def _sealed(folder: Path, bot_id: str) -> Path:
    return folder / f"{owl_key(bot_id)}.bin"


def _read_key(path: Path) -> bytes:
    key = path.read_bytes()
    if len(key) != _KEY_BYTES:
        raise ValueError("The owls' browser storage key is damaged.")
    return key


def remove(directory: Path, bot_id: str) -> None:
    """Delete the owl's website storage from the host folder ``directory``, and a save of it that
    was cut short. It needs no key, so a host that keeps no storage itself (``browser=False``)
    still removes what an earlier host kept. The key stays: it serves the other owls."""
    sealed = _sealed(directory / FOLDER, bot_id)
    sealed.with_suffix(".partial").unlink(missing_ok=True)
    sealed.unlink(missing_ok=True)


class OwlBrowserStorage:
    """The interface ``cloud_desktop.CloudDesktop`` uses for saved browser storage: the storage
    an owl's next browser starts from (``current``), and the storage a completed session leaves
    (``stage``). ``store`` is the host's session record (``state.HostState``)."""

    def __init__(self, directory: Path, store):
        self.directory = directory / FOLDER
        self.store = store
        self._lock = threading.Lock()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix":
            # mkdir sets no mode on a folder that is already there.
            os.chmod(self.directory, 0o700)
        self._cipher = AESGCM(self._key())

    def _key(self) -> bytes:
        """This folder's key, made by the first host that needs it. A new key is written whole
        to a file of its own, then linked into place; a link never replaces a key that is there.
        So no host can find a key half written, by a host that stopped while writing it or by
        one that starts at the same moment: hosts that start together all use the first key."""
        path = self.directory / KEY
        try:
            return _read_key(path)
        except FileNotFoundError:
            pass
        # A file of this host's own, which only its user can read (mkstemp makes it 0600).
        descriptor, partial = tempfile.mkstemp(
            prefix=f"{KEY}.", suffix=".partial", dir=self.directory
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(os.urandom(_KEY_BYTES))
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(partial, path)
            except FileExistsError:
                pass  # another host made the key first: it is this folder's key
        finally:
            Path(partial).unlink(missing_ok=True)
        return _read_key(path)

    def _path(self, bot_id: str) -> Path:
        return _sealed(self.directory, bot_id)

    @staticmethod
    def _aad(owner: str, bot_id: str) -> bytes:
        return json.dumps(["alysis-owl-browser-v1", owner, bot_id], separators=(",", ":")).encode()

    def current(
        self,
        owner: str,
        bot_id: str,
        *,
        cancel: Callable[[], bool] = lambda: False,
        task_id: str | None = None,
    ) -> bytes | None:
        """The storage the owl's next browser starts from; None for an owl that has none yet.

        Storage that can't be read (damaged, sealed for another owl, or a file the disk won't
        give back) must not keep the owl from browsing: its browser starts empty, the reason goes
        to diagnostics, and the next completed session's storage replaces it."""
        try:
            sealed = self._path(bot_id).read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            diagnostics.record("browser_state_not_restored", exc)
            return None
        try:
            if sealed[:4] != _MAGIC:
                raise ValueError("version")
            nonce, body = sealed[4 : 4 + _NONCE_BYTES], sealed[4 + _NONCE_BYTES :]
            return self._cipher.decrypt(nonce, body, self._aad(owner, bot_id))
        except (InvalidTag, ValueError) as exc:
            diagnostics.record("browser_state_not_restored", exc)
            return None

    def stage(
        self,
        owner: str,
        bot_id: str,
        task_id: str,
        data: bytes,
        *,
        cancel: Callable[[], bool] = lambda: False,
    ) -> None:
        """Keep the storage of the owl's session that is being saved now, in place of the last."""
        session = self.store.task(owner, task_id)
        if session.get("bot_id") != bot_id or session.get("status") != RUNNING:
            raise ObjectStorageError(
                "Website storage belongs to a session of this owl that is not running."
            )
        if not isinstance(data, bytes):
            raise TypeError("Browser storage must be bytes.")
        nonce = os.urandom(_NONCE_BYTES)
        sealed = _MAGIC + nonce + self._cipher.encrypt(nonce, data, self._aad(owner, bot_id))
        if len(sealed) > MAX_FILE_BYTES:
            raise ObjectStorageError(
                "The owl's website storage is larger than can be kept; the last saved one stays."
            )
        if cancel():
            raise ObjectStorageError("Saving the owl's website storage was cancelled.")
        path = self._path(bot_id)
        partial = path.with_suffix(".partial")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        with self._lock:
            try:
                try:
                    with os.fdopen(os.open(partial, flags, 0o600), "wb") as stream:
                        stream.write(sealed)
                        stream.flush()
                        os.fsync(stream.fileno())
                    replace_file(partial, path)
                finally:
                    partial.unlink(missing_ok=True)
            except OSError as exc:
                # A full or refusing disk is a refused save, like the others here: the computer's
                # files are saved after it all the same (``CloudDesktop._stage_browser_state``).
                raise ObjectStorageError(
                    "The owl's website storage could not be written; the last saved one stays."
                ) from exc

    def clear(self, owner: str, bot_id: str) -> None:
        """Forget the owl's website storage: its next browser starts empty."""
        with self._lock:
            remove(self.directory.parent, bot_id)
