"""Guest side of the private managed-browser bridge; no model or cloud keys."""

from __future__ import annotations

import base64
import hashlib
import os
import threading
from uuid import uuid4

from ..ide.browser_profiles import BrowserProfileError, BrowserProfileStore
from ..ide.managed_browser import BrowserLimitError, BrowserStaleFrameError
from .browser_linux import LinuxBrowserComputer
from .cloud_browser import BROWSER_EXECUTABLE, DOWNLOAD_WAIT, METHODS, OPERATIONS
from .cloud_desktop_worker import Transfers, new_export
from .compute import transfer_chunks
from .desktop_linux import HUMAN_KEYS
from .files import MAX_FILE_BYTES
from .models import FileInput

# Declared to the host when the browser starts. "site_data": the browser lists its cookies by
# identity and clears one site's data while it runs (sign-ins). HUMAN_KEYS: its display takes
# the person's clicks with keys held and runs of presses. OPERATIONS: what its browser
# does beyond the first images' (cloud_browser.py).
# "download_wait": a download that takes longer than one request answers "pending" and is asked
# for again (DOWNLOAD_WAIT).
FEATURES = ("site_data", HUMAN_KEYS, DOWNLOAD_WAIT, *OPERATIONS)
# How long one request waits for a download: well inside the host's own limit for a reply.
DOWNLOAD_WAIT_SECONDS = 25.0


class _Download:
    """One download, going on while the host asks for its outcome in as many requests as it
    takes. The browser refuses other work meanwhile, as it does during any step."""

    def __init__(self, work):
        self.id = uuid4().hex
        self._stop = threading.Event()
        self._done = threading.Event()
        self._result = self._error = None

        def run():
            try:
                self._result = work(self._stop.is_set)
            except BaseException as exc:
                self._error = exc
            finally:
                self._done.set()

        self._thread = threading.Thread(target=run, name="alysis-download", daemon=True)
        self._thread.start()

    def outcome(self):
        if not self._done.wait(DOWNLOAD_WAIT_SECONDS):
            return {"pending": self.id}
        if self._error is not None:
            raise self._error
        return self._result

    @property
    def done(self):
        return self._done.is_set()

    def end(self):
        self._stop.set()
        self._thread.join(10)


class BrowserBridge:
    def __init__(
        self,
        session,
        root,
        preview_urls,
        *,
        persistent=False,
        language=None,
        restore=None,
        shared_display=None,
        open_request=None,
    ):
        self.session, self.root = session, root
        uploads = root / "browser-uploads"
        uploads.mkdir(mode=0o700)
        self.transfers = Transfers(root, uploads)
        self.upload_names = {}
        self.frame = None
        self.downloading = None
        self.profiles = BrowserProfileStore(root / "browser-profiles") if persistent else None
        if restore is not None:
            from .workspace_archive import restore_workspace

            if self.profiles is None:
                raise ValueError("Persistent browser storage was not enabled.")
            lease = self.profiles.acquire("private-browser", session)
            try:
                restore_workspace(restore, lease.path)
            finally:
                lease.release()
        self.computer = LinuxBrowserComputer(
            session,
            lambda: False,
            preview_urls=lambda: tuple(preview_urls),
            system_trust=True,
            shared_display=shared_display,
            language=language,
            executable_path=BROWSER_EXECUTABLE,
            open_request=open_request,
            profile_store=self.profiles,
            account_id="private-browser" if persistent else None,
            # This browser runs inside the owl's own computer, which holds only the owl's own
            # work, and its egress proxy refuses private and internal destinations for every
            # connection. Pausing each request for a second check of its address there made
            # every request wait for another name lookup, and closed the whole browser when a
            # page merely embedded a private address, so its requests leave unpaused.
            pause_requests=False,
        )

    def close(self):
        if self.downloading is not None:
            self.downloading.end()
        self.computer.close()

    def snapshot(self):
        from .workspace_archive import pack_workspace

        if self.profiles is None:
            raise ValueError("Persistent browser storage was not enabled.")
        self.close()
        # Reacquisition verifies the managed browser's clean-shutdown attestation.
        lease = self.profiles.acquire("private-browser", self.session)
        try:
            if lease.recovered:
                # Typed, so the host learns which refusal this was (cloud_desktop_worker).
                raise BrowserProfileError(
                    "Browser shutdown was unclean; the previous saved state was retained."
                )
            target = new_export(self.root)
            return {**pack_workspace(lease.path, target), "path": str(target)}
        finally:
            lease.release()

    def call(self, args):
        if args["method"] == DOWNLOAD_WAIT:
            if self.downloading is None or self.downloading.id != args["id"]:
                raise ValueError("There is no such download.")
            return self.downloading.outcome()
        self.computer.ensure_browser()
        method = args["method"]
        browser, owner, sid = self.computer.browser, self.session, self.computer.session_id
        if method in METHODS:
            result = getattr(browser, method)(owner, sid, *args["args"], **args["kwargs"])
            return result if isinstance(result, dict) else {"dispatched": True}
        if method == "site_cookies":
            return {"cookies": browser.site_cookies(owner, sid)}
        if method == "clear_site_data":
            return browser.clear_site_data(
                owner, sid, cookies=args["cookies"], origins=args["origins"]
            )
        if method == "status":
            status = browser.status(owner, sid)
            return {"state": status.state, "command_generation": status.command_generation}
        if method == "screen":
            return {"png": base64.b64encode(self.computer.capture()).decode()}
        if method == "frame":
            frame = browser.capture_visual_frame(owner, sid)
            identity = uuid4().hex
            self.frame = (identity, frame)
            return {
                "frame_id": identity,
                "url": frame.url,
                "command_generation": frame.command_generation,
                "width": frame.width,
                "height": frame.height,
                "png": base64.b64encode(frame.png).decode(),
            }
        if method == "visual_click":
            saved, self.frame = self.frame, None
            if saved is None or saved[0] != args["frame_id"]:
                raise BrowserStaleFrameError("Visual observation expired.")
            return browser.click_visual_frame(
                owner, sid, saved[1], args["x"], args["y"], **args.get("options", {})
            )
        if method == "upload_prepare":
            name = FileInput(name=args["name"], content="").name
            prepared = self.transfers.prepare({**args, "name": uuid4().hex})
            self.upload_names[prepared["transfer_id"]] = name
            return prepared
        if method == "upload":
            identity = args["transfer_id"]
            name = self.upload_names.pop(identity)
            receipt = self.transfers.commit({"transfer_id": identity})
            path = self.transfers.workspace / receipt["name"]
            try:
                with path.open("rb") as stream:
                    return browser.upload_file(
                        owner,
                        sid,
                        args["selector"],
                        name=name,
                        size=receipt["bytes"],
                        chunks=iter(lambda: stream.read(65536), b""),
                        expected_sha256=receipt["sha256"],
                        **args["options"],
                    )
            finally:
                path.unlink(missing_ok=True)
        if method == "download":

            def collect(chunks, size):
                if not 0 <= size <= MAX_FILE_BYTES:
                    raise ValueError("Download exceeds the transfer allowance.")
                path = new_export(self.root)
                digest = hashlib.sha256()
                try:
                    with path.open("xb") as stream:
                        for chunk in transfer_chunks(chunks, size, lambda: None):
                            digest.update(chunk)
                            stream.write(chunk)
                        stream.flush()
                        os.fsync(stream.fileno())
                    return {"path": str(path), "bytes": size, "sha256": digest.hexdigest()}
                except BaseException:
                    path.unlink(missing_ok=True)
                    raise

            def work(cancel):
                return browser.download(
                    owner,
                    sid,
                    args["selector"],
                    max_bytes=args["max_bytes"],
                    collect=collect,
                    cancel=cancel,
                    **args["options"],
                )

            if not args.get("wait"):
                return work(None)  # a host that asks once and waits for the outcome
            if self.downloading is not None and not self.downloading.done:
                raise BrowserLimitError("Another download is still going on.")
            self.downloading = _Download(work)
            return self.downloading.outcome()
        raise ValueError("Unsupported browser operation.")
