"""A Cloud server's owl computers: each owl's own computer, made by the Cloud service.

A Cloud server runs one account's owls and holds no cloud credential. It asks the Cloud service for
its owls' computers with a token that stands for that one server, and the service makes, starts,
puts to sleep, meters and deletes the computers of that server's account and of no other. Which
account, which image and which place in the cloud are the service's to know: nothing here names
them, so nothing that runs on the server can ask for another account's computer.

The computer itself is the one every owl has (``bots/cloud_desktop.py``): the same worker in it,
the same tools, the same receipts. Only where it runs, and who may start it, is different.

The service's API, version 1 (JSON over HTTPS, ``Authorization: Bearer <server token>``):

    PUT    /v1/computers/{allocation}         {bot_id, spec} -> {id, bot_id, state, raw_state, update?}
    GET    /v1/computers/{allocation}         -> {id, bot_id, state, raw_state}, or 404
    POST   /v1/computers/{allocation}/start   -> {id, bot_id, state, raw_state}, or 404
    POST   /v1/computers/{allocation}/stop    -> the same: asleep, with its memory
    DELETE /v1/computers/{allocation}         -> the same: gone for good. ``?put_away=1``: its owl's
                                              things are kept here, and it keeps its place among the
                                              account's computers until it has another (updates.py)
    POST   /v1/computers/{allocation}/run     {argv, timeout} -> {exit_code, stdout, stderr}
    PUT    /v1/computers/{allocation}/files?path=...          the file's bytes
    GET    /v1/computers/{allocation}/files?path=...&size=... -> the file's bytes
    GET    /v1/computers/{allocation}/exec    a WebSocket to a program in the computer

``allocation`` is the computer's own id, which this side chooses before it asks, so that a lost
answer is found again instead of asked for twice. ``update`` is there while the owl may move to a
computer of another version (updates.py): a mark of that version, which names no image.
``put_away_after`` is there while a sleeping computer may be put away: after how many seconds. A refusal
is ``{"error": {"code", "message", "dispatched"}}``: ``message`` is written for the person, and
``dispatched: false`` says that nothing was started, changed or run.

``start`` is answered once the computer runs (``state: "running"``). A computer that takes longer
than the service waits, and any computer of a service from before it waited, is answered with the
state it is in on the way there: this side then looks until it runs. A 404 to ``start`` or ``stop``
is the service's word that it knows no such computer.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

import httpx

from ..bots.compute import (
    TRANSFER_CHUNK_BYTES,
    TRANSFER_SECONDS,
    WORKER_REPLY_BYTES,
    CommandReceipt,
    ComputeCreationRefused,
    ComputeError,
    ComputeReplyTooLarge,
    ComputerIdentity,
    ComputerRef,
    ComputerSpec,
    ComputerStatus,
    ComputeStopped,
    ComputeUncertain,
    transfer_checkpoint,
    transfer_chunks,
    validate_command,
    validate_transfer,
)
from ..llm.managed_gateway_tls import managed_computers_trust
from .work import DesktopWork

NAME = "alysis-cloud"
STATES = frozenset({"running", "stopped", "paused", "transitioning", "missing", "unknown"})
# JSON can turn one byte of a command's output into six, as in the service's own provider.
MAX_RESPONSE_BYTES = 6 * WORKER_REPLY_BYTES
REFUSAL_BYTES = 64 * 1024
MESSAGE_CHARACTERS = 400
# A state change waits for the cloud's own answer; a command waits for itself and this much more.
CHANGE_SECONDS = 60
ANSWER_SECONDS = 15
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}")
_UPDATE = re.compile(r"[0-9a-f]{16}")
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{32,512}")
# From when to when a service may have an unused computer put away.
PUT_AWAY_SECONDS = range(10 * 60, 366 * 24 * 60 * 60)
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class CloudService:
    """Where this server's computers come from, and the token that stands for this server."""

    url: str
    token: str = field(repr=False)

    def __post_init__(self):
        parts = urlsplit(self.url) if isinstance(self.url, str) else None
        if (
            parts is None
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
            or parts.path not in ("", "/")
            or not (
                parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOOPBACK)
            )
        ):
            raise ValueError("The Cloud service needs an https address with no path.")
        if not isinstance(self.token, str) or not _TOKEN.fullmatch(self.token):
            raise ValueError("The Cloud service needs this server's token.")

    @classmethod
    def parse(cls, value: object) -> CloudService:
        if not isinstance(value, dict) or set(value) != {"url", "token"}:
            raise ValueError("Invalid Cloud service settings.")
        return cls(value["url"], value["token"])


def cloud_spec() -> ComputerSpec:
    """A Cloud owl's computer: asleep with its memory between uses, so it opens where it was left.
    The service chooses its image."""
    return ComputerSpec(
        NAME, cpu=2, memory_mib=4096, idle_seconds=180, internet=True, suspend_mode="Memory"
    )


class _Refused(Exception):
    def __init__(self, code: str, message: str, dispatched: bool):
        super().__init__(message)
        self.code, self.message, self.dispatched = code, message, dispatched


def _unknown(body: bytes) -> bool:
    """Whether the service itself says that it knows no such computer, and not something on the
    way to it."""
    import json

    try:
        return json.loads(body)["error"]["code"] == "not_found"
    except (ValueError, TypeError, KeyError):
        return False


def _refusal(body: bytes) -> _Refused | None:
    import json

    try:
        error = json.loads(body)["error"]
        code, message = error["code"], error["message"]
        dispatched = error.get("dispatched", True)
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    if (
        not isinstance(code, str)
        or not _CODE.fullmatch(code)
        or not isinstance(message, str)
        or not message.strip()
        or type(dispatched) is not bool
    ):
        return None
    return _Refused(code, message.strip()[:MESSAGE_CHARACTERS], dispatched)


class CloudComputers:
    """The computers of one Cloud server's owls, through the Cloud service."""

    name = NAME
    supports_memory_sleep = True
    # The service keeps its own record of every computer it made: one it doesn't know is gone.
    find_is_complete = True
    # The service returns at most this much of one command's output; a larger reply is read in
    # parts (cloud_desktop, cloud_reply_parts).
    command_output_bytes = 1024 * 1024

    def __init__(self, service: CloudService, *, transport: httpx.BaseTransport | None = None):
        self._service = service
        self._base = service.url.rstrip("/")
        self.work = DesktopWork(self._report_work)
        self.scope = self._base + "/v1/computers"
        # On Azure the Cloud server's traffic crosses the platform's TLS-inspecting egress proxy:
        # the first-party service is verified against the public roots plus the proxy's attested
        # root, never with verification off (llm/managed_gateway_tls.py).
        trust = managed_computers_trust(self.scope) if transport is None else None
        self._tls = trust.context if trust is not None else None
        tls = {"verify": self._tls} if self._tls is not None else {}
        self._client = httpx.Client(
            transport=transport, follow_redirects=False, trust_env=False, **tls
        )

    def close(self):
        self.work.close()
        self._client.close()

    def _report_work(self, allocation, start, end):
        self._asked(
            "POST",
            "/v1/work",
            body={"allocation": allocation, "start_ms": start, "end_ms": end},
            timeout=2,
        )

    @property
    def _headers(self):
        return {"Authorization": "Bearer " + self._service.token}

    def _path(self, identity: ComputerIdentity, *rest: str) -> str:
        return "/".join(["/v1/computers", quote(identity.allocation_id, safe=""), *rest])

    def _owned(self, ref: ComputerRef) -> ComputerIdentity:
        if ref.provider != self.name or ref.scope != self.scope:
            raise ComputeError("Computer belongs to another provider or scope.")
        return ref.identity

    # Requests --------------------------------------------------------------------------------

    def _request(self, method, path, *, body=None, timeout=ANSWER_SECONDS, one=False):
        """One request's answer, or None when the service knows no such computer. What was asked
        for may have happened when the answer is lost: nothing is asked twice. ``one``: the
        request changes one computer, so the service's own word that it knows none is an answer
        too, as it is to a question."""
        changes = method != "GET"
        error = ComputeUncertain if changes else ComputeError
        deadline = time.monotonic() + timeout
        data = bytearray()
        try:
            with self._client.stream(
                method, self._base + path, headers=self._headers, json=body, timeout=timeout
            ) as response:
                if response.status_code == 404 and method in ("GET", "DELETE"):
                    return None
                if not 200 <= response.status_code < 300:
                    for chunk in response.iter_bytes():
                        data.extend(chunk)
                        if len(data) > REFUSAL_BYTES or time.monotonic() >= deadline:
                            break
                    refused = _refusal(bytes(data))
                    if refused is not None:
                        raise refused
                    if one and response.status_code == 404 and _unknown(bytes(data)):
                        return None
                    raise error(f"The Cloud service returned HTTP {response.status_code}.")
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_RESPONSE_BYTES:
                        kind = ComputeReplyTooLarge if changes else error
                        raise kind("The Cloud service's answer exceeded its allowance.")
                    if time.monotonic() >= deadline:
                        raise error("The Cloud service's answer did not arrive in time.")
            import json

            value = json.loads(data) if data else {}
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (httpx.HTTPError, ValueError):
            raise error("The Cloud service's answer was lost; its outcome is unknown.") from None

    def _asked(self, *args, **kwargs):
        """A request on a computer that exists: a refusal before anything ran says so in words the
        person may read; any other leaves the outcome unknown."""
        try:
            return self._request(*args, **kwargs)
        except _Refused as refused:
            if refused.dispatched:
                raise ComputeUncertain(refused.message) from None
            raise ComputeStopped(refused.message) from None

    def _status(self, value, identity: ComputerIdentity) -> tuple[str, ComputerStatus]:
        resource, state, raw = value.get("id"), value.get("state"), value.get("raw_state")
        if value.get("bot_id") != identity.bot_id:
            raise ComputeError("Computer ownership does not match.")
        if not isinstance(resource, str) or not _ID.fullmatch(resource) or state not in STATES:
            raise ComputeError("The Cloud service returned an invalid computer.")
        raw = raw if isinstance(raw, str) and len(raw) <= 64 else state
        self.work.observed(identity.bot_id, identity.allocation_id, state == "running")
        update = value.get("update")
        if not isinstance(update, str) or not _UPDATE.fullmatch(update):
            update = None
        after = value.get("put_away_after")
        if type(after) is not int or after not in PUT_AWAY_SECONDS:
            after = None
        status = ComputerStatus(state, raw, "memory", update=update, put_away_after=after)
        return resource, status

    def report_update(self, owl: str, update: str, outcome: str) -> None:
        """What became of the owl's move to the version the service offered (updates.py)."""
        self._asked(
            "POST", "/v1/updates", body={"bot_id": owl, "update": update, "outcome": outcome}
        )

    # The provider ----------------------------------------------------------------------------

    def find(self, identity: ComputerIdentity) -> ComputerRef | None:
        value = self._asked("GET", self._path(identity))
        if value is None:
            return None
        resource, status = self._status(value, identity)
        if status.state == "missing":
            return None
        return ComputerRef(self.name, self.scope, resource, identity)

    def create(self, identity: ComputerIdentity, spec: ComputerSpec) -> ComputerRef:
        body = {
            "bot_id": identity.bot_id,
            "spec": {
                "cpu": spec.cpu,
                "memory_mib": spec.memory_mib,
                "idle_seconds": spec.idle_seconds,
                "internet": spec.internet,
                "suspend_mode": spec.suspend_mode,
            },
        }
        try:
            value = self._request("PUT", self._path(identity), body=body, timeout=CHANGE_SECONDS)
        except _Refused as refused:
            if refused.dispatched:
                raise ComputeUncertain(refused.message) from None
            raise ComputeCreationRefused(refused.message, code=refused.code) from None
        try:
            resource, _ = self._status(value, identity)
        except ComputeError as wrong:
            raise ComputeUncertain(str(wrong)) from None
        return ComputerRef(self.name, self.scope, resource, identity)

    def status(self, ref: ComputerRef) -> ComputerStatus:
        identity = self._owned(ref)
        value = self._asked("GET", self._path(identity))
        if value is None:
            self.work.observed(identity.bot_id, identity.allocation_id, False)
            return ComputerStatus("missing", "missing")
        resource, status = self._status(value, identity)
        if resource != ref.resource_id:
            raise ComputeError("The Cloud service returned a different computer.")
        return status

    def _change(self, ref: ComputerRef, method: str, *rest: str, query="") -> ComputerStatus:
        identity = self._owned(ref)
        value = self._asked(
            method, self._path(identity, *rest) + query, timeout=CHANGE_SECONDS, one=True
        )
        if value is None:
            self.work.observed(identity.bot_id, identity.allocation_id, False)
            return ComputerStatus("missing", "missing")
        try:
            resource, status = self._status(value, identity)
            if resource != ref.resource_id:
                raise ComputeError("The Cloud service returned a different computer.")
        except ComputeError as wrong:
            raise ComputeUncertain(str(wrong)) from None
        return status

    def start(self, ref: ComputerRef) -> ComputerStatus:
        """Wakes the computer, and says how it is: "running" from a service that waits until it
        runs, a state on the way there from an earlier one, "missing" for one that is gone."""
        return self._change(ref, "POST", "start")

    def stop(self, ref: ComputerRef) -> ComputerStatus:
        return self._change(ref, "POST", "stop")

    def delete(self, ref: ComputerRef) -> ComputerStatus:
        return self._change(ref, "DELETE")

    def put_away(self, ref: ComputerRef) -> ComputerStatus:
        """Delete the computer of an owl whose things are kept, and keep the owl's place."""
        return self._change(ref, "DELETE", query="?put_away=1")

    def forget(self, identity: ComputerIdentity) -> None:
        """The owl of a computer that is put away is gone, and its place with it."""
        self._asked("DELETE", self._path(identity), timeout=CHANGE_SECONDS)

    def run(self, ref: ComputerRef, argv: list[str], *, timeout: int = 30) -> CommandReceipt:
        validate_command(argv, timeout)
        identity = self._owned(ref)
        value = self._asked(
            "POST",
            self._path(identity, "run"),
            body={"argv": argv, "timeout": timeout},
            timeout=timeout + ANSWER_SECONDS,
        )
        fields = (value.get("exit_code"), value.get("stdout"), value.get("stderr"))
        if [type(item) for item in fields] != [int, str, str]:
            raise ComputeUncertain("The command has no complete receipt.")
        return CommandReceipt(*fields)

    def upload(self, ref, guest_path, chunks, *, size, cancel=lambda: False):
        validate_transfer(guest_path, size)
        identity = self._owned(ref)
        deadline = time.monotonic() + TRANSFER_SECONDS
        transfer_checkpoint(cancel, deadline)
        complete = False

        def check():
            transfer_checkpoint(cancel, deadline, ComputeUncertain)

        def source():
            nonlocal complete
            yield from transfer_chunks(chunks, size, check, ComputeUncertain)
            complete = True

        body = source()
        try:
            response = self._client.put(
                self._base + self._path(identity, "files"),
                params={"path": guest_path},
                headers={
                    **self._headers,
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(size),
                },
                content=body,
                timeout=TRANSFER_SECONDS,
            )
            check()
            if response.status_code not in (200, 201, 204) or not complete:
                refused = _refusal(response.content[:REFUSAL_BYTES])
                if refused is not None and not refused.dispatched:
                    raise ComputeStopped(refused.message)
                raise ComputeUncertain("The file's copy was not confirmed.")
        except httpx.HTTPError:
            raise ComputeUncertain("The file's copy was lost on the way.") from None
        finally:
            body.close()

    def download(self, ref, guest_path, *, size, cancel=lambda: False):
        """Only reading it to its end confirms a complete file; close it if abandoned."""
        validate_transfer(guest_path, size)
        identity = self._owned(ref)
        deadline = time.monotonic() + TRANSFER_SECONDS

        def check():
            transfer_checkpoint(cancel, deadline)

        check()
        try:
            with self._client.stream(
                "GET",
                self._base + self._path(identity, "files"),
                params={"path": guest_path, "size": str(size)},
                headers={**self._headers, "Accept-Encoding": "identity"},
                timeout=TRANSFER_SECONDS,
            ) as response:
                check()
                if (
                    response.status_code != 200
                    or response.headers.get("Content-Encoding", "identity") != "identity"
                ):
                    raise ComputeError("The file could not be read from the owl's computer.")
                yield from transfer_chunks(
                    response.iter_raw(chunk_size=TRANSFER_CHUNK_BYTES), size, check
                )
        except httpx.HTTPError:
            raise ComputeError("The file was lost on the way; discard what arrived.") from None

    def open_stream(self, ref, argv, *, valid):
        """The computer's screen and input, over a program the service opens in the computer: the
        picture never waits behind a command."""
        from websockets.sync.client import connect

        from ..bots.compute_azure_stream import AzureComputerStream, AzureExecStream

        validate_command(argv, 15)
        identity = self._owned(ref)
        if not valid():
            raise ComputeError("Start the owl's computer before opening its stream.")
        scheme = "wss" if self._base.startswith("https:") else "ws"
        url = scheme + self._base[self._base.index(":") :] + self._path(identity, "exec")

        tls = {"ssl": self._tls} if self._tls is not None and scheme == "wss" else {}

        def open_channel():
            if not valid():
                raise ComputeUncertain("Computer stream ownership ended.")
            websocket = connect(
                url,
                additional_headers=self._headers,
                **tls,
                proxy=None,
                open_timeout=10,
                close_timeout=2,
                max_size=6 * 1024 * 1024,
                max_queue=2,
                compression=None,
            )
            link = AzureExecStream(websocket, identity.allocation_id, valid)
            link.start(argv)
            return link

        links = []
        try:
            for _ in range(2):
                links.append(open_channel())
            return AzureComputerStream(*links, open_channel=open_channel)
        except Exception:
            for link in links:
                link.close()
            raise ComputeUncertain("The owl's screen could not be opened.") from None
