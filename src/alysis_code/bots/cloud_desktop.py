"""Task-scoped cloud computers behind the existing bot permission boundary.

The controller retains model credentials, library and a durable allocation intent.
Each task gets a fresh worker. Enabled workspace checkpoints preserve files from
completed tasks; library exports are separate. SQLite uses filesystem leases.
A shared store uses the worker epoch and durable allocation ledger for recovery.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from ..cancellation import CooperativeCancellationError
from . import cloud_reply_parts, diagnostics
from .compute import (
    ComputeCreationRefused,
    ComputeError,
    ComputeReplyTooLarge,
    ComputerIdentity,
    ComputerRef,
    ComputeStopped,
    ComputeUncertain,
    validate_command,
    wait_for,
)
from .computer import ComputerLocks
from .computer_context import opening_task
from .desktop_linux import (
    HUMAN_KEYS,
    ComputerActionUncertain,
    ComputerRefused,
    ComputerReplyTooLarge,
    DesktopCapacityBusy,
    DesktopError,
    DesktopNotSent,
    DesktopNotStarted,
    DesktopStartupCleanupError,
    declared_features,
)
from .files import FILE_CHUNK_BYTES, MAX_FILE_BYTES
from .models import FileInput
from .object_storage import ObjectStorageError
from .private_input import seal_input
from .workspaces import WorkspaceError, WorkspaceStore, sync_directory

MODULE = "alysis_code.bots.cloud_desktop_worker"
PYTHON = "/opt/alysis/.venv/bin/python"
# A native disk image need not retain OCI ENV metadata or an editable install.
# Use only the qualified image's fixed source root, independent of ambient env.
SOURCE_ROOT = "/opt/alysis/src"
BOOTSTRAP = (
    f'import runpy,sys; sys.path.insert(0,"{SOURCE_ROOT}"); '
    f'runpy.run_module("{MODULE}",run_name="__main__")'
)
# Sent with each command that may need it, so every published computer image can keep a reply
# larger than its provider returns of a command's output and give it in parts.
REPLY_PARTS = Path(cloud_reply_parts.__file__).read_text(encoding="utf-8")
REQUEST_IN_PARTS = (
    REPLY_PARTS
    + f"\nsys.path.insert(0, {SOURCE_ROOT!r})\nrun_request({MODULE!r}, int(sys.argv.pop()))\n"
)
READ_PART = REPLY_PARTS + "\nserve_part()\n"
# What a computer image's browser declares when it starts (cloud_browser_worker.FEATURES), read
# from the image itself; an image from before it declared anything answers with none. For a
# computer whose browser a host started without recording what it declared.
BROWSER_FEATURES = (
    "import json, os, sys\n"
    "if os.geteuid() == 0:\n"
    "    os.setgroups([]); os.setgid(1000); os.setuid(1000)\n"
    f"sys.path.insert(0, {SOURCE_ROOT!r})\n"
    "try:\n"
    "    from alysis_code.bots.cloud_browser_worker import FEATURES\n"
    "except ImportError:\n"
    "    FEATURES = ()\n"
    'print(json.dumps({"browser_features": list(FEATURES)}))\n'
)
# Room left in a command's output for the receipt around a reply or a part.
OUTPUT_MARGIN = 4096
# The largest reply read in parts: twice the bridge's own wire allowance (cloud_desktop_worker).
MAX_KEPT_REPLY = 8 * 1024 * 1024
PART_ATTEMPTS = 3
# While a person who took control uses the computer, a command that runs on is looked at this often
# (_wait_beside_person); a person who pauses this long between gestures is not waiting for it.
PERSON_TURN_SECONDS = 0.25
PERSON_SECONDS = 3


def worker_argv(mode, session, *args, output_bytes=None):
    """The command that runs the computer's bridge client. output_bytes: how much of a command's
    output the provider returns, when it returns less than a whole reply can be. A request's reply
    larger than that is then kept on the computer and read in parts (cloud_reply_parts), as long
    as that wrapper still fits a command's bounds; otherwise the request goes as it always did."""
    plain = [PYTHON, "-I", "-c", BOOTSTRAP, mode, session, *args]
    if mode != "request" or output_bytes is None:
        return plain
    in_parts = [
        PYTHON,
        "-I",
        "-c",
        REQUEST_IN_PARTS,
        mode,
        session,
        *args,
        str(output_bytes - OUTPUT_MARGIN),
    ]
    try:
        validate_command(in_parts, 1)
    except ValueError:
        return plain
    return in_parts


def provider_output_bytes(provider):
    """What the provider declares it returns of a command's output, or None for all of it."""
    value = getattr(provider, "command_output_bytes", None)
    if type(value) is int and value >= 16 * OUTPUT_MARGIN:
        return value
    return None


def part_bytes(output_bytes):
    """The bytes of a kept reply one command returns: base64 of them, with the part's receipt,
    fits in what the provider returns."""
    return (output_bytes - OUTPUT_MARGIN) // 4 * 3


def kept_reply(text):
    """The receipt for a reply kept on the computer (cloud_reply_parts.keep), or None when the
    command printed its reply itself."""
    try:
        receipt = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(receipt, dict) or set(receipt) != {"parts"}:
        return None
    kept = receipt["parts"]
    if (
        not isinstance(kept, dict)
        or set(kept) != {"name", "bytes", "sha256"}
        or not isinstance(kept["name"], str)
        or len(kept["name"]) != 32
        or not set(kept["name"]) <= set("0123456789abcdef")
        or type(kept["bytes"]) is not int
        or kept["bytes"] < 1
        or not isinstance(kept["sha256"], str)
        or len(kept["sha256"]) != 64
        or not set(kept["sha256"]) <= set("0123456789abcdef")
    ):
        raise _UnmatchedReceipt("Cloud action has a malformed receipt; outcome is uncertain.")
    if kept["bytes"] > MAX_KEPT_REPLY:
        error = ComputeReplyTooLarge("The computer's reply exceeds what this host reads.")
        error.facts = {"kept_bytes": kept["bytes"], "over_allowance": True}
        raise error
    return kept


def _part(receipt, size, offset, length):
    """One part's bytes from its command receipt (cloud_reply_parts.read_part), checked."""
    if receipt.exit_code != 0:
        raise ValueError("The computer did not give this part.")
    reply = json.loads(receipt.stdout)
    if (
        not isinstance(reply, dict)
        or reply.get("bytes") != size
        or reply.get("offset") != offset
        or not isinstance(reply.get("part"), str)
    ):
        raise ValueError("The computer gave another part.")
    data = base64.b64decode(reply["part"], validate=True)
    if len(data) != length:
        raise ValueError("The computer gave a part of another size.")
    return data


# Requests that only read the computer: when one's reply is too large to receive, nothing on the
# computer changed, so the computer keeps working and the caller may ask for less. Every other
# request whose receipt is lost retires the computer and is never replayed.
READ_ONLY_OPERATIONS = frozenset({"ping", "status", "capture", "observe", "read_clipboard"})
READ_ONLY_BROWSER_METHODS = frozenset(
    {"snapshot", "pages", "page_report", "read_value", "capture_image", "status", "frame"}
)


def reads_only(operation, arguments):
    if operation == "browser_call":
        return isinstance(arguments, dict) and arguments.get("method") in READ_ONLY_BROWSER_METHODS
    return operation in READ_ONLY_OPERATIONS


def _refusal_reason(detail: object) -> str:
    """A computer's reason for a refusal, as one short line of plain text, or ""."""
    if not isinstance(detail, str):
        return ""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in detail).split())
    return text[:200].rstrip(". ")


def _desktop_did_not_start(reply: dict) -> bool:
    """Whether this refusal says that the computer's desktop ended while it came up.

    A computer that names ``error_class`` also declares its desktop in every reply once it has
    one, so a refusal without that declaration comes from a computer that has none. A desktop it
    could not take down again is another class (DesktopStartupCleanupError)."""
    return (
        reply.get("error_class") == DesktopError.__name__
        and not reply.get("fatal")
        and "desktop_features" not in reply
    )


class ComputerReadUnconfirmed(DesktopError):
    """A request that only reads the computer got no complete answer. Reading changes nothing, so
    the computer keeps working and the reader may look again or ask for less."""


def left_out(receipt):
    """What the computer could not save with its workspace (workspace_archive.save_workspace): how
    many entries and a few of their names, or None when it saved everything or did not say."""
    value = receipt.get("left_out") if isinstance(receipt, dict) else None
    if not isinstance(value, dict) or type(value.get("count")) is not int or value["count"] < 1:
        return None
    names = value.get("names")
    names = names if isinstance(names, list) else []
    return {
        "count": value["count"],
        "names": [name[:200] for name in names[:5] if isinstance(name, str)],
    }


class _MemoryGone(DesktopError):
    """A computer that slept with its memory woke without its dispatcher: every program that was
    open on it is gone, and nothing on it can answer again."""


class _UnmatchedReceipt(ValueError):
    """The guest command ended, but without this request's complete receipt."""


# How long one request may take, end to end, through the provider.
REQUEST_SECONDS = 50
# The task event (and diagnostics entry) for a request whose receipt did not arrive whole.
RECEIPT_EVENT = "computer_receipt_unconfirmed"
# The task event for where the computer a task is opening is: ``queued`` (waiting for a free
# computer), ``starting`` (booting, or waking from sleep) and ``ready`` once its surface works. The
# app's live line says so while the step that needs the computer waits for it (nowDoing.ts).
PHASE_EVENT = "computer_phase"
# Reply shapes that mean the computer's dispatcher gave no answer of its own.
_NO_ANSWER = frozenset({"empty", "unreadable", "bridge_failed"})
# Run on the computer after a request got no answer, to tell a dying computer (out of memory, its
# dispatcher gone) from a slow or cut answer. Kernel counters and a process count only.
GUEST_PROBE = f"""
import json, os, sys
def table(path):
    values = {{}}
    try:
        with open(path) as stream:
            for line in stream:
                parts = line.replace(":", " ").split()
                if len(parts) >= 2 and parts[1].isdigit():
                    values[parts[0]] = int(parts[1])
    except OSError:
        pass
    return values
session, bridges = sys.argv[1].encode(), 0
for pid in os.listdir("/proc"):
    if pid.isdigit() and int(pid) != os.getpid():
        try:
            with open("/proc/" + pid + "/cmdline", "rb") as stream:
                words = stream.read().split(b"\\0")
        except OSError:
            continue
        if b"{MODULE}" in words and session in words:
            bridges += 1
vm, memory = table("/proc/vmstat"), table("/proc/meminfo")
print(json.dumps({{
    "oom_kills": vm.get("oom_kill"),
    "mem_total_kib": memory.get("MemTotal"),
    "mem_available_kib": memory.get("MemAvailable"),
    "bridges": bridges,
}}))
"""
PROBE_SECONDS = 10
# Packs the workspace of a computer whose dispatcher is gone, as the dispatcher itself would have:
# its files are still on its disk, newer than the copy kept when it last went to sleep. An image
# from before ``save_workspace`` can only pack a workspace without anything an archive can't hold.
RESCUE_WORKSPACE = (
    "import json, os, sys, uuid\n"
    "if os.geteuid() == 0:\n"
    "    os.setgroups([]); os.setgid(1000); os.setuid(1000)\n"
    f"sys.path.insert(0, {SOURCE_ROOT!r})\n"
    "from alysis_code.bots.cloud_desktop_worker import root_for\n"
    "from alysis_code.bots import workspace_archive\n"
    'save = getattr(workspace_archive, "save_workspace", workspace_archive.pack_workspace)\n'
    "root = root_for(sys.argv[1])\n"
    'target = root / ("export-" + uuid.uuid4().hex)\n'
    'print(json.dumps({**save(root / "workspace", target), "path": str(target)}))\n'
)


def _size(value):
    if isinstance(value, bytes):
        return len(value)
    return len(value.encode("utf-8", "surrogatepass")) if isinstance(value, str) else 0


def _reply_shape(text, identity, session):
    if not text.strip():
        return "empty"
    try:
        reply = json.loads(text)
    except ValueError:
        return "unreadable"
    if not isinstance(reply, dict):
        return "unreadable"
    if "id" not in reply and isinstance(reply.get("error"), str):
        # The guest bridge's last resort (cloud_desktop_worker): no answer from the dispatcher.
        return "bridge_failed"
    if set(reply) == {"parts"}:
        # A reply kept on the computer, to read in parts (cloud_reply_parts).
        return "kept"
    if reply.get("id") != identity or reply.get("session") != session:
        return "other_request"
    if isinstance(reply.get("result"), dict) ^ isinstance(reply.get("error"), str):
        return "matched"
    return "incomplete"


def receipt_facts(error, receipt, identity, session):
    """What tells apart why a request's receipt did not arrive whole: the provider's own facts
    (its HTTP status and error code, bytes received, a deadline or allowance crossed, the
    transport's error class), the guest command's exit status, how much stdout and stderr arrived,
    whether stdout was cut, and the reply's shape. Counts, flags and identifiers only: never the
    output, the request or an error's text."""
    facts = {"exception": type(error).__name__}
    provided = getattr(error, "facts", None)
    if isinstance(provided, dict):
        for key, value in provided.items():
            if isinstance(value, bool | int | float) or (
                isinstance(value, str) and len(value) <= 80
            ):
                facts[key] = value
    if receipt is not None:
        stdout = receipt.stdout
        text = stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else stdout
        text = text if isinstance(text, str) else ""
        shape = _reply_shape(text, identity, session)
        facts.update(
            exit_code=receipt.exit_code if type(receipt.exit_code) is int else None,
            stdout_bytes=_size(stdout),
            stderr_bytes=_size(receipt.stderr),
            reply=shape,
            # The worker prints one JSON object: one that starts but does not end was cut.
            stdout_cut=shape == "unreadable"
            and text.lstrip().startswith("{")
            and not text.rstrip().endswith("}"),
        )
    return {key: value for key, value in facts.items() if value is not None}


class CloudDesktopFactory:
    def __init__(
        self,
        owner,
        provider,
        spec,
        ledger: Path,
        *,
        browser_enabled=False,
        preview_urls=(),
        persist_workspace=False,
        store=None,
        browser_state_key=None,
        browser_states=None,
        max_computers=2,
        wait_for_capacity=False,
        computer_streams=None,
        retain_browser_while_waiting=False,
        billing=None,
        device=None,
        keep_computers=False,
    ):
        if max_computers is not None and (type(max_computers) is not int or max_computers < 1):
            raise ValueError("Computer capacity must be positive or explicit null.")
        if (
            spec.suspend_mode == "Memory"
            and getattr(provider, "supports_memory_sleep", False) is not True
        ):
            raise ValueError("This provider does not support memory-preserving sleep.")
        if keep_computers and (
            spec.suspend_mode != "Memory"
            or not getattr(provider, "find_is_complete", False)
            or getattr(store, "shared", False)
        ):
            raise ValueError("Only computers that sleep, recorded by one host, can be kept.")
        self.owner, self.provider, self.spec = owner, provider, spec
        # Each owl keeps its one computer, asleep between uses and after any failure, until the
        # owl is deleted (delete_sleeping); otherwise a computer lasts as long as its work.
        self.keep_computers = keep_computers
        self.billing = billing
        # The device's one count of owls' computers, shared with its other hosts (device_computers.py).
        self.device = device
        self.max_computers = max_computers
        self.wait_for_capacity = wait_for_capacity
        self.leases = WorkspaceStore(ledger)
        self.browser_enabled = browser_enabled
        self.preview_urls = tuple(preview_urls)
        self.persist_workspace = persist_workspace
        self.store = store
        self.computer_streams = computer_streams
        # Computers on this device: a task waiting for the person keeps its browser page until
        # idle expiry, so an approved click still finds it. Cloud computers close (billing).
        self.retain_browser_while_waiting = retain_browser_while_waiting
        self.lifecycle = lambda bot_id, phase: None
        # Whether an owl's files are also kept when its computer ends without finishing its work
        # (a step was stopped, its browser or a reply failed). A task store decides by the
        # task's outcome instead; a host whose computer serves many conversations keeps them.
        self.keeps_unfinished = lambda bot_id: False
        # The phase each task opening a computer was last told (PHASE_EVENT), until it is ready.
        self._told = {}
        from .browser_state import BrowserStates

        if browser_states is not None and browser_state_key is not None:
            raise ValueError("Give saved browser storage or its key, not both.")
        # Saved browser storage: the task store's own (by its key), or one its host keeps itself
        # (owl_computer.browser_storage), with the same current/stage interface.
        self.browser_states = (
            BrowserStates(store, browser_state_key)
            if browser_state_key is not None
            else browser_states
        )
        self._instances = {}
        self._pending = []
        self._starting = set()
        self._operations = ComputerLocks()
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._waiters = []
        self._update_capacity()

    def _update_capacity(self):
        self._capacity_snapshot = {
            "active": len(self._instances)
            + sum(not c._cleaned for c in self._pending)
            + len(self._starting),
            "limit": self.max_computers,
            "queued": len(self._waiters),
            "cleanup_pending": sum(
                c._closed and not c._cleaned for c, _ in self._instances.values()
            )
            + sum(not c._cleaned for c in self._pending),
            "observed_at": time.time(),
        }
        if self.device is not None:
            try:
                self.device.publish(self._capacity_snapshot["active"])
            except OSError as exc:
                diagnostics.record("device_computers_unavailable", exc)

    def _device_admits(self, own):
        """Room on the device for one more computer, counting its other hosts' too (device_computers.py)."""
        if self.device is None or self.max_computers is None:
            return True
        try:
            return self.device.admit(own, self.max_computers)
        except OSError as exc:
            # The count can't be read: this host keeps to its own budget, as before.
            diagnostics.record("device_computers_unavailable", exc)
            return True

    def reconcile(self):
        if getattr(self.store, "shared", False):
            from .allocation_ledger import AllocationLedger

            AllocationLedger(self.store, self.owner).reconcile(
                self.provider, preserve_memory=self.spec.suspend_mode == "Memory"
            )

    def recovery_available(self, bot_id):
        if self.spec.suspend_mode != "Memory" or self.store is None:
            return False
        from .workspace_objects import WorkspaceObjects

        if self.store.objects is not None:
            return WorkspaceObjects(self.store).current(self.owner, bot_id) is not None
        return False

    def recover(self, bot_id, *, deleting=False):
        """Explicit recovery discards only this Bot's detached computer."""
        from .allocation_ledger import AllocationLedger
        from .compute import ComputerRef

        with self._operations.hold(bot_id):
            with self._condition:
                if bot_id in self._instances or bot_id in self._starting:
                    raise DesktopError("Close the computer's active session before recovering it.")
            if not deleting and not self.recovery_available(bot_id):
                raise DesktopError("There is no saved workspace recovery point yet.")
            ledger = AllocationLedger(self.store, self.owner)
            record = ledger.get(bot_id)
            if not record or record["state"] == "deleted":
                return
            if record.get("resume_kind") != "memory" or record["scope"] != self.provider.scope:
                raise DesktopError("Computer ownership requires operator recovery.")
            if record["state"] not in {"sleeping", "sleep_requested", "sleep_lost", "resuming"}:
                raise DesktopError("Wait for this computer to sleep before recovering it.")
            identity = ComputerIdentity(self.owner, bot_id, record["allocation_id"])
            ref = ComputerRef(record["provider"], record["scope"], record["resource_id"], identity)
            state = self.provider.status(ref).state
            if state == "running":
                self.provider.stop(ref)
                wait_for(self.provider, ref, "stopped", timeout=60)
                state = "stopped"
            if state == "stopped":
                self.provider.delete(ref)
                wait_for(self.provider, ref, "missing", timeout=60)
            elif state != "missing":
                raise DesktopError("Computer recovery is waiting for its state to settle.")
            ledger.save(bot_id, {**record, "state": "deleted"})

    def keep_workspace(self, bot_id):
        """A copy of the owl's workspace as it is now, for a computer whose sleep is lost. One that
        can't be taken (it is too large, or still changing) leaves the last copy in place."""
        with self._condition:
            entry = self._instances.get(bot_id)
        if entry is None or entry[0]._closed:
            return
        try:
            entry[0].copy_workspace()
        except Exception as exc:
            diagnostics.record("workspace_copy_not_kept", exc)

    def delete_sleeping(self, bot_id):
        """The owl is gone: delete the computer it left asleep."""
        from .compute import ComputerRef

        with self._operations.hold(bot_id):
            lease = self.leases.acquire(self.owner, bot_id)
            try:
                path = Path(lease.name) / "allocation.json"
                record = json.loads(path.read_text()) if path.exists() else None
                if not record or record["state"] == "deleted":
                    return
                if record["scope"] != self.provider.scope:
                    raise DesktopError("Previous allocation belongs to another provider scope.")
                identity = ComputerIdentity(self.owner, bot_id, record["allocation_id"])
                found = self.provider.find(identity)
                if found is not None:
                    ref = ComputerRef(found.provider, found.scope, found.resource_id, identity)
                    if self.provider.status(ref).state == "running":
                        self.provider.stop(ref)
                        wait_for(self.provider, ref, "stopped", timeout=60)
                    if self.provider.status(ref).state != "missing":
                        self.provider.delete(ref)
                        wait_for(self.provider, ref, "missing", timeout=60)
                path.unlink()
            finally:
                lease.cleanup()

    def __call__(self, bot_id, _workspace, *, cancel):
        surface = self._acquire(bot_id, "desktop", cancel)
        try:
            if self.browser_enabled and surface._unified_desktop:
                surface.start_browser(self.preview_urls, cancel)
            self._tell_ready()
            return surface
        except BaseException:
            self._forget_told()
            surface.close()
            raise

    def _tell(self, phase):
        """Tell the task opening a computer (computer_context.opening_for) where it is, once per
        phase. Called outside this factory's lock: a task event is a write to the store."""
        task_id = opening_task()
        if task_id is None or self.store is None:
            return
        with self._lock:
            if self._told.get(task_id) == phase:
                return
            self._told[task_id] = phase
        self.store.event(self.owner, task_id, PHASE_EVENT, {"phase": phase})

    def _tell_ready(self):
        """The computer the task waited for works: tell it, when it was told it was waiting."""
        task_id = opening_task()
        with self._lock:
            told = self._told.pop(task_id, None) if task_id is not None else None
        if told is not None and self.store is not None:
            self.store.event(self.owner, task_id, PHASE_EVENT, {"phase": "ready"})

    def _forget_told(self):
        """The computer did not open: the step's own result says what happened."""
        task_id = opening_task()
        if task_id is not None:
            with self._lock:
                self._told.pop(task_id, None)

    def _acquire(self, bot_id, surface, cancel):
        # Only this Bot's surface attachment/startup is serialized. Reserve a
        # slot under the condition, then provision outside the shared lock.
        with self._operations.hold(bot_id):
            if self.persist_workspace and self.store is None:
                raise DesktopError("Durable cloud workspaces require the owning task store.")
            ticket = None
            queued = False
            try:
                while True:
                    if queued:
                        self._tell("queued")
                    closed = None
                    with self._condition:
                        if cancel():
                            raise CooperativeCancellationError("Computer allocation cancelled.")
                        entry = self._instances.get(bot_id)
                        if entry is not None:
                            computer, surfaces = entry
                            if computer._closed:
                                closed = computer
                            elif surface in surfaces:
                                raise WorkspaceError(
                                    "This bot's cloud computer is already in use or retiring."
                                )
                            else:
                                surfaces.add(surface)
                                return CloudSurface(self, computer, surface)
                    if closed is not None:
                        # Put to sleep or closed under its other surface (its credits or
                        # provider could not be confirmed, a step failed): open it again.
                        self._settle_closed(bot_id, closed)
                        continue
                    with self._condition:
                        if self.wait_for_capacity and ticket is None:
                            ticket = object()
                            self._waiters.append(ticket)
                        self._pending = [c for c in self._pending if not c._cleaned]
                        own = len(self._instances) + len(self._pending) + len(self._starting)
                        full = self.max_computers is not None and (
                            own >= self.max_computers or not self._device_admits(own)
                        )
                        if full or (ticket is not None and self._waiters[0] is not ticket):
                            self._update_capacity()
                            if not self.wait_for_capacity:
                                raise DesktopCapacityBusy(
                                    "All available computers are busy. Try again after current work finishes."
                                )
                            self.lifecycle(bot_id, "queued")
                            queued = True
                            self._condition.wait(timeout=0.25)
                            continue
                        self._starting.add(bot_id)
                        if ticket is not None:
                            self._waiters.remove(ticket)
                            ticket = None
                        self._update_capacity()
                        self._condition.notify_all()
                    self.lifecycle(bot_id, "starting")
                    try:
                        self._tell("starting")
                        if self.billing:
                            self.billing.admit()
                        computer = CloudDesktop(self, bot_id, cancel=cancel)
                    except DesktopCapacityBusy:
                        with self._condition:
                            self._starting.discard(bot_id)
                            self._update_capacity()
                            self._condition.notify_all()
                            if self.wait_for_capacity:
                                self.lifecycle(bot_id, "queued")
                                queued = True
                                self._condition.wait(timeout=0.5)
                                continue
                        self.lifecycle(bot_id, "failed")
                        raise
                    except BaseException as exc:
                        if not isinstance(exc, CooperativeCancellationError):
                            diagnostics.record("computer_start_failed", exc)
                        with self._condition:
                            if isinstance(exc, DesktopStartupCleanupError):
                                self._pending.append(exc.executor)
                            self._starting.discard(bot_id)
                            self._update_capacity()
                            self._condition.notify_all()
                        self.lifecycle(bot_id, "failed")
                        raise
                    with self._condition:
                        self._instances[bot_id] = (computer, {surface})
                        self._starting.discard(bot_id)
                        self._update_capacity()
                        self._condition.notify_all()
                    # Return the handle even if cancellation arrived just now:
                    # the caller owns cleanup rather than losing a created VM.
                    self.lifecycle(bot_id, "ready")
                    return CloudSurface(self, computer, surface)
            except CooperativeCancellationError:
                with self._condition:
                    if bot_id not in self._instances:
                        self.lifecycle(bot_id, "stopped")
                self._forget_told()
                raise
            except BaseException:
                self._forget_told()
                raise
            finally:
                with self._condition:
                    if ticket is not None:
                        self._waiters.remove(ticket)
                        self._condition.notify_all()
                    self._update_capacity()

    def _settle_closed(self, bot_id, computer):
        """Let a new session open this owl's computer in place of a closed one that a surface
        still holds. Its sleep (or cleanup) finishes first: then the durable record says what
        a new session reopens. Call holding the owl's operation lock, not the condition."""
        if not computer._cleaned:
            try:
                computer.close()
            except Exception as exc:
                diagnostics.record("closed_computer_not_settled", exc)
                # As before a computer could be reopened: the caller's retry comes later.
                raise WorkspaceError(
                    "This bot's cloud computer is still "
                    + ("going to sleep" if computer._sleep_intent else "closing")
                    + ". Try again in a moment."
                ) from None
        with self._condition:
            entry = self._instances.get(bot_id)
            if entry is not None and entry[0] is computer and computer._cleaned:
                # Its remaining surfaces are dead (alive() is False) and release as no-ops.
                del self._instances[bot_id]
                self._update_capacity()
                self._condition.notify_all()

    def computer_open(self, bot_id):
        """Whether a computer of this owl runs, or sleeps with its browser kept in memory: then
        its browser's storage is newer than the saved one."""
        with self._condition:
            if bot_id in self._instances or bot_id in self._starting:
                return True
        if self.spec.suspend_mode == "Memory" and getattr(self.store, "shared", False):
            from .allocation_ledger import AllocationLedger

            record = AllocationLedger(self.store, self.owner).get(bot_id)
            return bool(record) and record.get("state") != "deleted"
        return False

    def live_browser(self, bot_id):
        """The owl's running computer when its browser can clear site data as it runs; else None.
        Call while holding ``closed_computer``, so the computer cannot close meanwhile."""
        with self._condition:
            entry = self._instances.get(bot_id)
        computer = entry[0] if entry else None
        if (
            computer is None
            or computer._closed
            or not computer._browser_started
            or "site_data" not in computer.browser_features
        ):
            return None
        return computer

    @contextmanager
    def closed_computer(self, bot_id):
        """Keep this owl's computer from starting while its saved browser storage changes.

        Yields whether one is open anyway (``computer_open``); then the saved storage is not
        what its browser holds, and changing it alone would not last.
        """
        with self._operations.hold(bot_id):
            yield self.computer_open(bot_id)

    def capacity(self):
        # A snapshot never waits for provisioning, checkpointing or deletion.
        result = dict(self._capacity_snapshot)
        if getattr(self.store, "shared", False):
            from .allocation_ledger import AllocationLedger

            result["active"] = AllocationLedger(self.store, self.owner).capacity(
                self.provider.scope
            )
        return result

    def browser(self, bot_id, cancel):
        from .browser import BrowserStartupCleanupError
        from .cloud_browser import CloudBrowser

        if not self.browser_enabled:
            raise ValueError("Cloud browser is disabled.")
        try:
            surface = self._acquire(bot_id, "browser", cancel)
        except DesktopStartupCleanupError as exc:
            raise BrowserStartupCleanupError(exc.executor) from None
        try:
            browser = CloudBrowser(surface, self.preview_urls, cancel)
            if self.retain_browser_while_waiting:
                browser.retain_while_waiting = True
            self._tell_ready()
            return browser
        except BaseException:
            self._forget_told()
            try:
                surface.close()
            except Exception:
                raise BrowserStartupCleanupError(surface) from None
            raise

    def _release(self, surface, *, completed=False, cancel=lambda: False, pause_session=None):
        with self._operations.hold(surface.owner):
            with self._condition:
                entry = self._instances.get(surface.owner)
                if entry is None or entry[0] is not surface._computer:
                    if surface._computer._cleaned:
                        # Its computer closed and a new session took its place (_settle_closed).
                        return
                    raise DesktopError("Cloud computer ownership changed.")
                computer, surfaces = entry
            computer._completed = computer._completed and completed
            last = surfaces == {surface.surface}
            try:
                if not completed:
                    computer.close()
                if last:
                    self.lifecycle(surface.owner, "saving" if computer._completed else "stopped")
                    if pause_session is not None and self.spec.suspend_mode == "Memory":
                        computer.hibernate()
                    elif computer._completed:
                        computer.finish(cancel=cancel, pause_session=pause_session)
                    else:
                        computer.close()
                    self.lifecycle(surface.owner, "stopped")
                else:
                    surfaces.remove(surface.surface)
            except BaseException:
                self.lifecycle(surface.owner, "failed")
                raise
            finally:
                with self._condition:
                    if last and computer._cleaned:
                        del self._instances[surface.owner]
                        self._condition.notify_all()
                    self._update_capacity()


class CloudSurface:
    """One manager's lease on a task computer, with fail-closed shared teardown."""

    def __init__(self, factory, computer, surface):
        self._factory, self._computer, self.surface = factory, computer, surface
        self._released = False

    def __getattr__(self, name):
        return getattr(self._computer, name)

    def alive(self):
        return not self._released and self._computer.alive()

    def _request(self, *args, **kwargs):
        if self._released:
            raise DesktopError("Cloud surface has been released.")
        return self._computer._request(*args, **kwargs)

    def call(self, *args, **kwargs):
        if self._released:
            raise DesktopError("Cloud surface has been released.")
        return self._computer.call(*args, **kwargs)

    def capture(self):
        if self._released:
            raise DesktopError("Cloud surface has been released.")
        pixels = self._computer.capture()
        if self._released:
            raise DesktopError("Cloud surface was revoked.")
        return pixels

    def rfb(self, args):
        if not self.alive():
            raise DesktopError("Computer surface revoked.")
        result = self._computer.rfb(args)
        if not self.alive():
            raise DesktopError("Computer surface revoked.")
        return result

    @property
    def network(self):
        return (
            "browser-mediated"
            if self._unified_desktop and self._factory.browser_enabled
            else "offline"
        )

    @property
    def surfaces(self):
        if self._unified_desktop:
            return ()  # Browser and applications share one display.
        return ("desktop", "browser") if self._factory.browser_enabled else ()

    def human_input(self, event):
        if self._released:
            raise DesktopError("Cloud surface has been released.")
        computer = self._computer
        # The viewer captures the shared computer's active display. Human input
        # must follow that display even when its manager was bound to the other
        # surface. Agent operations select their own display in _request.
        with computer._person_acts(), computer._lock:
            if isinstance(event, dict) and event.get("kind") == "surface":
                if self._unified_desktop:
                    raise DesktopError("This computer has one desktop. Open apps from its dock.")
                if set(event) != {"kind", "surface"} or event["surface"] not in self.surfaces:
                    raise DesktopError("Computer surface is unavailable.")
                target = event["surface"]
                computer.human_input(
                    {"kind": "release"}, surface=computer._resume_surface or self.surface
                )
                if target == "browser":
                    computer.start_browser(self._factory.preview_urls, lambda: False)
                else:
                    computer._request("observe", {}, cancel=lambda: False)
                # Selecting an existing browser must also bind its screen. A
                # release gesture changes no document and clears held input.
                result = computer.human_input({"kind": "release"}, surface=target)
                computer._resume_surface = target
                return result
            return computer.human_input(event, surface=computer._resume_surface or self.surface)

    def finish(self, *, cancel=lambda: False):
        self._release(completed=True, cancel=cancel)

    def suspend(self, session):
        self._release(completed=True, pause_session=session)

    def close(self):
        self._release(completed=False)

    def _release(self, *, completed, cancel=lambda: False, pause_session=None):
        if not self._released:
            try:
                self._factory._release(
                    self, completed=completed, cancel=cancel, pause_session=pause_session
                )
            finally:
                with self._factory._condition:
                    entry = self._factory._instances.get(self.owner)
                    if (
                        entry is None
                        or entry[0] is not self._computer
                        or self.surface not in entry[1]
                    ):
                        self._released = True


class CloudDesktop:
    def __init__(self, factory, bot_id, *, cancel):
        self.owner = bot_id
        self.provider, self.spec = factory.provider, factory.spec
        self.ref = None
        self._closed = False
        self._cleaned = False
        self._completed = True
        self.workspace_persistent = factory.persist_workspace
        self.workspace_reopened = False
        # What the save this computer's workspace was reopened from had to leave out, if anything.
        self.workspace_left_out = None
        self.memory_reopened = False
        self._resume_surface = None
        self._store = factory.store
        self._lifecycle = factory.lifecycle
        self._keeps_unfinished = factory.keeps_unfinished
        self._files_settled = False  # its files are saved, or were tried to be, as it ends
        self._answers = True  # its dispatcher has answered every request so far
        self._objects = getattr(self._store, "objects", None)
        self._remote_snapshot = None
        self._account = factory.owner
        self._billing = factory.billing
        self._meter = None
        self._task_id = None
        self._browser_states = factory.browser_states
        self._browser_started = False
        # What its browser declared at start (cloud_browser_worker.FEATURES); none for older images.
        # Kept in the computer's record, so a computer that wakes with its browser still running
        # is the same browser to the next host (_browser_declared: whether this host knows it).
        self.browser_features = frozenset()
        self._browser_declared = False
        # What its desktop declared (desktop_worker.ELEMENTS), with each reply once it runs;
        # none for older images. ``desktop_declared``: whether it has said so to this host yet.
        self.desktop_features = frozenset()
        self.desktop_declared = False
        self._unified_desktop = True
        self._lock = threading.RLock()
        # The person's hands on it now: how many of their gestures wait or run, and when the last
        # one ended (_person_acts, _wait_beside_person).
        self._gestures = 0
        self._last_gesture = float("-inf")
        self._gestures_lock = threading.Lock()
        self._stop = threading.Event()
        self._keepalive_thread = None
        self._view_lock = threading.Lock()
        self._rfb_lock = threading.Lock()
        self._rfb_write_lock = threading.Lock()
        self._stream_lock = threading.Lock()
        self._streams = (
            factory.computer_streams
            if factory.computer_streams and factory.computer_streams.enabled(bot_id)
            else None
        )
        self._native_stream = callable(getattr(factory.provider, "open_stream", None)) and (
            factory.computer_streams is None or factory.computer_streams.enabled(bot_id)
        )
        self._stream = None
        self._stream_attempted = False
        self._stream_connecting = False
        self._pending_stream = None
        self._input_key = None
        self._input_sequence = 0
        self._sleep_intent = False
        self._retained_memory = False
        # Once it works, a kept computer is only ever put to sleep here (close).
        self._kept = factory.keep_computers
        self._opened = False
        # Set once the durable record says "resuming": a wake-up that then fails
        # must put the record back to what the provider confirms.
        self._wake_marked = False
        self._lease = factory.leases.acquire(factory.owner, bot_id)
        self._shared_ledger = None
        self._max_computers = factory.max_computers
        if getattr(self._store, "shared", False):
            from .allocation_ledger import AllocationLedger

            self._shared_ledger = AllocationLedger(self._store, self._account)
        self._record = Path(self._lease.name) / "allocation.json"
        self._snapshot = Path(self._lease.name) / "workspace.tar"
        self._left_out = Path(self._lease.name) / "left-out.json"
        self._candidate = Path(self._lease.name) / "candidate.tar"
        self._candidate_record = Path(self._lease.name) / "candidate.json"
        # The paused task's own candidate, when that same task is now resuming.
        self._resume_source: Path | None = None
        self.identity = None
        try:
            previous = (
                self._shared_ledger.get(bot_id)
                if self._shared_ledger
                else json.loads(self._record.read_text())
                if self._record.exists()
                else None
            )
            if previous is not None:
                if previous["state"] != "deleted" and previous["scope"] != self.provider.scope:
                    raise DesktopError("Previous allocation belongs to another provider scope.")
                asleep = previous.get("resume_kind") == "memory" and (
                    previous["state"] in {"sleeping", "sleep_requested", "sleep_lost", "resuming"}
                    # A kept computer whose host ended without putting it to sleep: this host
                    # holds the owl's lease, so nothing else uses it.
                    or (self._kept and previous["state"] == "allocated")
                )
                if asleep and self._kept:
                    self.identity = ComputerIdentity(
                        factory.owner, bot_id, previous["allocation_id"]
                    )
                    if self.provider.find(self.identity) is None:
                        # Gone for good: the owl starts again from its last copy.
                        self.ref = None
                        self._save("deleted")
                        previous = {**previous, "state": "deleted"}
                        asleep = False
                if asleep:
                    self._retained_memory = True
                    try:
                        self._resume_memory(factory, previous, cancel)
                    except _MemoryGone as gone:
                        # Nothing of its memory is left to keep: the owl starts again from its
                        # files, instead of a computer that could never answer it again.
                        diagnostics.record("computer_memory_gone", gone)
                        self._replace_without_memory()
                        previous = {**previous, "state": "deleted"}
                    else:
                        self._opened = True
                        return
                if previous["state"] != "deleted":
                    self.identity = ComputerIdentity(
                        factory.owner, bot_id, previous["allocation_id"]
                    )
                    self.ref = self.provider.find(self.identity)
                    # A crash while creating: in the cloud the VM may exist where find() cannot see
                    # it yet, so an operator decides; a local computer is its folder, so a missing
                    # one is simply gone and the owl starts fresh.
                    if (
                        self.ref is None
                        and previous["state"] == "creating"
                        and not getattr(self.provider, "find_is_complete", False)
                    ):
                        raise DesktopError(
                            "Earlier creation is uncertain; operator reconciliation required."
                        )
                    self._retire()
            if self.workspace_persistent:
                self._settle_checkpoint()
                if self._objects is not None:
                    from .workspace_objects import WorkspaceObjects

                    checkpoints = WorkspaceObjects(self._store)
                    self._remote_snapshot = checkpoints.current(
                        self._account, self.owner, task_id=opening_task()
                    )
                    if self._remote_snapshot is None and self._snapshot.exists():
                        with self._snapshot.open("rb") as stream:
                            self._remote_snapshot = checkpoints.import_baseline(
                                self._account,
                                self.owner,
                                iter(lambda: stream.read(65536), b""),
                                self._snapshot.stat().st_size,
                            )
            if cancel():
                raise CooperativeCancellationError("Computer allocation cancelled.")
            self.identity = ComputerIdentity(factory.owner, bot_id, uuid4().hex)
            self.ref = None
            self._save("creating")
            try:
                self.ref = self.provider.create(self.identity, self.spec)
            except ComputeCreationRefused:
                # A typed pre-dispatch refusal proves there is no resource to
                # reconcile. Unknown provider outcomes keep their intent below.
                self._save("deleted")
                raise
            self._save("allocated")
            wait_for(self.provider, self.ref, "running", timeout=60)
            if cancel():
                raise CooperativeCancellationError("Computer allocation cancelled.")
            # Run the qualified image as a coherent package. Mixing bridge files
            # from another release with installed modules invalidates qualification.
            language = (
                self._store.browser_language(self._account) if self._store is not None else None
            )
            receipt = self.provider.run(
                self.ref,
                worker_argv(
                    "start_memory" if self.spec.suspend_mode == "Memory" else "start",
                    self.identity.allocation_id,
                    *([language] if language else []),
                ),
                timeout=30,
            )
            if receipt.exit_code != 0:
                raise DesktopError("Cloud computer runtime failed to start; no task action ran.")
            try:
                ready = json.loads(receipt.stdout)
            except (ValueError, TypeError):
                raise DesktopError("Cloud computer returned no valid readiness receipt.") from None
            expected = {
                "ready": True,
                "session": self.identity.allocation_id,
                "uid": 1000,
            }
            if self.spec.suspend_mode == "Memory":
                expected["memory_sleep"] = True
            if receipt.exit_code != 0 or ready != expected:
                raise DesktopError(
                    "Cloud computer did not return its unprivileged readiness receipt."
                )
            if self.workspace_persistent and (
                self._remote_snapshot or self._resume_source or self._snapshot.exists()
            ):
                self._restore(cancel)
            self._start_meter()
            self._keepalive_thread = threading.Thread(
                target=self._keepalive, name="alysis-computer-lease", daemon=True
            )
            self._keepalive_thread.start()
            self._opened = True
        except DesktopCapacityBusy:
            # Reservation was definitely refused before provider.create.
            self._closed = self._cleaned = True
            self._lease.cleanup()
            raise
        except BaseException as failure:
            if self._retained_memory:
                # A failed reconnect must not erase the only copy of unsaved
                # application state. The durable record retains ownership.
                if self._wake_marked and isinstance(failure, Exception):
                    self._return_to_sleep(failure)
                self._closed = True
                self._stop.set()
                if not self._cleaned:
                    self._lease.cleanup()
                    self._cleaned = True
                raise
            try:
                self.close()
            except BaseException:
                raise DesktopStartupCleanupError(self) from None
            raise

    def _resume_memory(self, factory, previous, cancel):
        if self.spec.suspend_mode != "Memory":
            raise DesktopError("This connection cannot resume the saved computer memory.")
        self.identity = ComputerIdentity(factory.owner, self.owner, previous["allocation_id"])
        self._browser_started = previous.get("browser_started", False)
        if self._browser_started and "browser_features" in previous:
            self.browser_features = declared_features(previous["browser_features"])
            self._browser_declared = True
        self._unified_desktop = previous.get("unified_desktop", False) is True
        self._task_id = previous.get("task_id")
        self.ref = ComputerRef(
            previous["provider"], previous["scope"], previous["resource_id"], self.identity
        )
        if self._shared_ledger:
            self._shared_ledger.activate(
                self.owner, self.identity.allocation_id, max_active=self._max_computers
            )
        else:
            self._save("resuming")
        self._wake_marked = True
        found = self.provider.find(self.identity)
        if found is None:
            # Keep the recorded computer, so the record can say it is gone.
            raise DesktopError("The sleeping computer is unavailable. Recover from saved work.")
        if found.resource_id != previous.get("resource_id"):
            raise DesktopError("Sleeping computer identity does not match.")
        self.ref = found
        if cancel():
            raise CooperativeCancellationError("Computer resume cancelled.")
        state = self.provider.status(self.ref).state
        if state == "stopped":
            self.provider.start(self.ref)
            wait_for(self.provider, self.ref, "running", timeout=60)
        elif state != "running":
            raise DesktopError("The sleeping computer is still changing state.")
        if self._shared_ledger:
            self._shared_ledger.get(self.owner)  # Recheck the epoch after provider resume I/O.
        identity = uuid4().hex
        request = {
            "id": identity,
            "session": self.identity.allocation_id,
            "operation": "resume_memory",
            "arguments": {},
        }
        receipt = self.provider.run(
            self.ref,
            worker_argv(
                "request",
                self.identity.allocation_id,
                base64.b64encode(json.dumps(request).encode()).decode(),
            ),
            timeout=30,
        )
        if receipt.exit_code != 0 and self._kept and self._probe_guest().get("guest_bridges") == 0:
            raise _MemoryGone("The computer woke without anything that was open on it.")
        reply = json.loads(receipt.stdout)
        restored = reply.get("result", {})
        surface = restored.get("surface")
        if (
            receipt.exit_code != 0
            or reply.get("id") != identity
            or reply.get("session") != self.identity.allocation_id
            or restored != {"ready": True, "uid": 1000, "memory_sleep": True, "surface": surface}
            or surface not in {None, "desktop", "browser"}
        ):
            raise DesktopError("Computer memory could not be reconnected. Recover from saved work.")
        self._heard_features(reply)
        self._input_sequence = 0
        self._resume_surface = surface
        # None: nothing had come up on it before it slept, so its desktop starts now.
        self.memory_reopened = surface is not None
        # A browser whose start was stopped before its answer came is running all the same.
        self._browser_started = self._browser_started or surface == "browser"
        self._save("allocated")
        self.workspace_reopened = True
        self._start_meter()
        self._keepalive_thread = threading.Thread(
            target=self._keepalive, name="alysis-computer-lease", daemon=True
        )
        self._keepalive_thread.start()
        self._retained_memory = False

    def _rescue_files(self):
        """Keep what is on this computer's disk, without its dispatcher. Files that can't be read
        leave the last copy in place."""
        try:
            receipt = self.provider.run(
                self.ref,
                [PYTHON, "-I", "-c", RESCUE_WORKSPACE, self.identity.allocation_id],
                timeout=REQUEST_SECONDS,
            )
            if receipt.exit_code != 0:
                raise DesktopError("The computer's files could not be packed.")
            self._keep_copy(json.loads(receipt.stdout))
        except (ComputeError, DesktopError, OSError, ValueError, TypeError, KeyError) as exc:
            diagnostics.record("workspace_copy_not_kept", exc)

    def _keep_unfinished(self):
        """This computer ends without finishing its work: keep its files, and its browser's
        sign-ins when it can still hand them over, for the owl's next one (keeps_unfinished)."""
        if (
            self._files_settled
            or not self._opened
            or self._closed
            or self.ref is None
            or not self.workspace_persistent
            or self._objects is not None
            or not self._keeps_unfinished(self.owner)
        ):
            return
        # Once: a request below that fails ends this computer itself.
        self._files_settled = True
        try:
            if self.provider.status(self.ref).state != "running":
                return
        except ComputeError as exc:
            diagnostics.record("workspace_copy_not_kept", exc)
            return
        self._rescue_files()
        if self._answers and self._browser_started and self._browser_states is not None:
            try:
                data = self._browser_snapshot(lambda: False)
                if data is not None:
                    self._stage_browser_state(data, lambda: False)
            except Exception as exc:
                self._browser_state_unsaved(exc)

    def _replace_without_memory(self):
        """Take what is on the disk of a computer that lost its memory, and delete it, so that a
        fresh one starts from its files."""
        self._rescue_files()
        self._retire()
        self._retained_memory = self._wake_marked = False
        self._browser_started = self._browser_declared = False
        self.browser_features = frozenset()
        self._unified_desktop = True
        self._task_id = None
        self.ref = self.identity = None

    def _heard_features(self, reply):
        """Every reply of a computer whose desktop runs says what that desktop can do."""
        if "desktop_features" in reply:
            self.desktop_features = declared_features(reply["desktop_features"])
            self.desktop_declared = True

    def _return_to_sleep(self, failure):
        """A wake-up that did not finish leaves the computer asleep, not "resuming".

        "resuming" counts as an awake computer: it holds a Cloud capacity slot and
        keeps Cloud maintenance waiting. The provider decides what the record says,
        exactly as when the computer goes to sleep: a stopped computer is asleep, a
        running one is put back to sleep with its memory, a missing one is lost. A
        state the provider cannot confirm stays pending; the next start's
        reconciliation settles it.
        """
        try:
            self.hibernate()
        except Exception as exc:
            diagnostics.record("computer_wake_not_settled", exc, after=type(failure).__name__)

    def _start_meter(self):
        if self._billing:
            self._meter = self._billing.start(
                self.owner,
                self._billing_exhausted,
                running=lambda: self.provider.status(self.ref).state == "running",
            )

    def _billing_exhausted(self):
        self._stop.set()  # Fence tool input before waiting for the provider lock.
        try:
            if self._store is not None and self._task_id is not None:
                self._store.event(
                    self._account,
                    self._task_id,
                    "computer_billing_paused",
                    {
                        "message": "The Cloud computer paused because its credits or billing connection could not be confirmed. Check your Cloud allowance before reopening it."
                    },
                )
        finally:
            self.hibernate()

    def _end_meter(self):
        if self._meter:
            self._meter.close()

    def hibernate(self):
        """Stop a quiescent viewer without closing its applications or deleting it."""
        self._end_meter()
        with self._lock:
            if self._cleaned:
                return
            self._sleep_intent = True
            self._closed = True
            self._stop.set()
            if self._stream:
                self._stream.close()
            if self._pending_stream:
                self._pending_stream.close()
            self._save("sleep_requested")
            state = self.provider.status(self.ref).state
            if state == "running":
                self.provider.stop(self.ref)
                wait_for(self.provider, self.ref, "stopped", timeout=60)
            elif state == "missing":
                self._save("sleep_lost")
                self._lease.cleanup()
                self._cleaned = True
                return
            elif state != "stopped":
                raise DesktopError("Computer sleep is unconfirmed; its memory was retained.")
            self._save("sleeping")
            self._lease.cleanup()
            self._cleaned = True

    def _keepalive(self):
        # A model call is active work even while no guest command is running.
        # Ping the guest dispatcher too: screen polling uses a separate socket
        # and cannot keep its command bridge alive. Both idle guards remain
        # enabled if this controller disappears.
        while not self._stop.wait(min(60, self.spec.idle_seconds / 3)):
            if not self._lock.acquire(blocking=False):
                continue
            try:
                if self._closed or self._stop.is_set():
                    return
                self._request("ping", {}, cancel=lambda: False)
            except Exception:
                if self._store is not None and self._task_id is not None:
                    self._store.event(
                        self._account,
                        self._task_id,
                        "computer_keepalive_failed",
                        {
                            "message": "Computer activity could not be confirmed. The idle safety guard remains enabled."
                        },
                    )
            finally:
                self._lock.release()

    def _save(self, state):
        value = {
            "scope": self.provider.scope,
            "allocation_id": self.identity.allocation_id,
            "state": state,
        }
        if self.spec.suspend_mode == "Memory":
            value.update(
                resume_kind="memory",
                image=self.spec.image,
                browser_started=self._browser_started,
                unified_desktop=self._unified_desktop,
                task_id=self._task_id,
            )
            if self._browser_declared:
                value.update(browser_features=sorted(self.browser_features))
        if self.ref is not None:
            value.update(provider=self.ref.provider, resource_id=self.ref.resource_id)
        if self._shared_ledger is not None:
            if state == "creating":
                self._shared_ledger.reserve(self.owner, value, max_active=self._max_computers)
            else:
                self._shared_ledger.save(self.owner, value)
            return
        temporary = self._record.with_suffix(".tmp")
        with temporary.open("w") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self._record)
        sync_directory(self._record.parent)

    def bind_task(self, task_id):
        if self._task_id not in (None, task_id):
            raise DesktopError("This cloud computer belongs to a different task.")
        if self.workspace_persistent or self._browser_states is not None:
            task = self._store.task(self._account, task_id)
            if task["bot_id"] != self.owner:
                raise DesktopError("Workspace task ownership does not match.")
        self._task_id = task_id
        if self.spec.suspend_mode == "Memory":
            self._save("allocated")

    def start_browser(self, previews, cancel):
        if self._browser_started:
            if not self._browser_declared:
                self._ask_browser_features(cancel)
            return
        if self._browser_states is None and self._store is not None:
            with self._store.connect() as db:
                self._store._bot(db, self._account, self.owner)
                saved = db.execute(
                    "SELECT 1 FROM browser_states WHERE bot_id=? "
                    "UNION ALL SELECT 1 FROM browser_baselines WHERE bot_id=? LIMIT 1",
                    (self.owner, self.owner),
                ).fetchone()
            if saved:
                raise DesktopError(
                    "This bot has saved browser storage; its stable encryption key is required. The previous state was retained."
                )
        if self._browser_states is not None:
            data = self._browser_states.current(
                self._account, self.owner, cancel=cancel, task_id=opening_task() or self._task_id
            )
            if data is not None:
                prepared = self._request(
                    "browser_restore_prepare",
                    {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()},
                    cancel=cancel,
                )
                path = CloudDesktopFiles._path(self, prepared["path"], "transfer-")
                chunks = (
                    data[index : index + FILE_CHUNK_BYTES]
                    for index in range(0, len(data), FILE_CHUNK_BYTES)
                )
                CloudDesktopFiles._upload(self, path, chunks, size=len(data), cancel=cancel)
                self._request(
                    "browser_restore", {"transfer_id": prepared["transfer_id"]}, cancel=cancel
                )
        language = self._store.browser_language(self._account) if self._store is not None else None
        # The person's time zone, where the store knows it (an owl computer's host): the computer's
        # clock, apps and commands show it. A worker from before it ignores the field.
        time_zone = getattr(self._store, "computer_time_zone", None)
        zone = time_zone(self._account) if callable(time_zone) else None
        options = {
            "preview_urls": list(previews),
            "persistent": self._browser_states is not None,
            **({"language": language} if language else {}),
            **({"time_zone": zone} if zone else {}),
        }
        try:
            started = self._request("browser_start", options, cancel=cancel)
        except DesktopNotStarted:
            # On images whose display resets when its last client leaves, the check for the window
            # manager can cut that same window manager off while it connects, and the desktop ends.
            # Such a computer makes a new display and desktop when it is asked again. A second
            # loss has another cause and is reported.
            started = self._request("browser_start", options, cancel=cancel)
        self.browser_features = declared_features(
            started.get("features") if isinstance(started, dict) else None
        )
        self._browser_started = self._browser_declared = True

    def _ask_browser_features(self, cancel):
        """What this computer's running browser declares, asked of its image: its record is from
        a host that did not keep it, and a browser that is running is not started again. Asking
        changes nothing on the computer. Without an answer the browser stays an older one for
        now (today's tools and rules), and the next use asks again."""
        try:
            receipt = self._run_cancellable(
                [PYTHON, "-I", "-c", BROWSER_FEATURES], cancel, timeout=20
            )
            answer = json.loads(receipt.stdout) if receipt.exit_code == 0 else None
            features = answer.get("browser_features") if isinstance(answer, dict) else None
            if not isinstance(features, list):
                raise DesktopError("The computer did not say what its browser can do.")
        except (ComputeError, DesktopError, ValueError, TypeError) as exc:
            diagnostics.record("browser_features_unknown", exc)
            return
        self.browser_features = declared_features(features)
        self._browser_declared = True

    def _settle_checkpoint(self):
        # The task database is the authority. A candidate staged before final
        # cleanup cannot replace the prior checkpoint if Stop/failure won the
        # terminal task transaction, even after the last cancellation check.
        if not self._candidate_record.exists():
            self._candidate.unlink(missing_ok=True)
            return
        record = json.loads(self._candidate_record.read_text())
        task = self._store.task(self._account, record["task_id"])
        if task["bot_id"] != self.owner:
            raise DesktopError("Workspace checkpoint belongs to another bot.")
        resuming = (
            task["status"]
            not in {
                "completed",
                "failed",
                "cancelled",
                "interrupted",
            }
            and record["task_id"] == opening_task()
        )
        if resuming and not self._candidate.exists():
            return  # Its state is already the snapshot; the record still awaits its outcome.
        if task["status"] == "completed" or resuming:
            source = self._candidate if self._candidate.exists() else self._snapshot
            if source.stat().st_size != record["bytes"] or source.stat().st_size > MAX_FILE_BYTES:
                raise DesktopError("Workspace checkpoint integrity check failed.")
            with source.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != record["sha256"]:
                    raise DesktopError("Workspace checkpoint integrity check failed.")
            if resuming:
                # The same task continues after a pause (an approval, a question, background
                # work): it starts from its own latest state. The record stays, so the task's
                # final outcome still decides whether that state is kept.
                self._resume_source = source
                return
            if source == self._candidate:
                self._publish_snapshot(self._candidate, record)
        elif task["status"] in {"failed", "cancelled", "interrupted"}:
            self._candidate.unlink(missing_ok=True)
        else:
            raise DesktopError("Previous workspace task is still finalizing; try again later.")
        self._candidate_record.unlink()
        sync_directory(self._snapshot.parent)

    def _retire(self):
        self._end_meter()
        if self.ref is None:
            return
        state = self.provider.status(self.ref).state
        if state == "transitioning":
            raise DesktopError(
                "Cloud lifecycle transition is unconfirmed; cleanup remains pending."
            )
        if state == "running":
            self.provider.stop(self.ref)
            wait_for(self.provider, self.ref, "stopped", timeout=60)
            state = "stopped"
        if state == "stopped":
            self.provider.delete(self.ref)
            wait_for(self.provider, self.ref, "missing", timeout=60)
        elif state != "missing":
            raise DesktopError("Cloud shutdown is unconfirmed; cleanup remains pending.")
        self._save("deleted")

    def alive(self):
        # This is the local session fence, not an Azure management-plane probe.
        # Every screen/input RPC still checks the owned resource's running state
        # and exact guest receipt. Slow ARM status must not hold the input lock
        # or turn an otherwise fresh screen into an expired frame.
        return not self._closed and not self._stop.is_set() and self.ref is not None

    def input_ready(self):
        return self._stream is None or not self._stream.closed

    def prepare_input(self):
        with self._lock:
            if self._stream is not None and self._stream.closed:
                # A lost input may or may not have consumed its guest sequence.
                # The existing memory-resume fence clears held keys and rotates
                # the in-memory receiver. Never guess a sequence or replay it.
                if self.spec.suspend_mode != "Memory":
                    raise DesktopError("Reconnect this computer before taking control.")
                receipt = self._input_receiver(reset=True)
                if receipt.get("ready") is not True or receipt.get("memory_sleep") is not True:
                    raise DesktopError("Computer input reset was not confirmed.")
                self._input_key = None
                self._input_sequence = 0
                self._stream = None
        self._ensure_stream(reconnect=True, background=True)
        with self._lock:
            if self._input_key is None:
                key = self._input_receiver().get("public_key")
                if not isinstance(key, str):
                    raise DesktopError("Private input receiver was not confirmed.")
                self._input_key = key

    def _input_receiver(self, *, reset=False):
        identity = uuid4().hex
        request = {
            "id": identity,
            "session": self.identity.allocation_id,
            "operation": "resume_memory" if reset else "human_input_key",
            "arguments": {},
        }
        try:
            if not self._stream_owned():
                raise ValueError
            receipt = self.provider.run(
                self.ref,
                worker_argv(
                    "request",
                    self.identity.allocation_id,
                    base64.b64encode(json.dumps(request).encode()).decode(),
                ),
                timeout=15,
            )
            if receipt.exit_code != 0 or not self._stream_owned():
                raise ValueError
            return self._stream_reply(
                json.loads(receipt.stdout), identity, self.identity.allocation_id
            )
        except Exception:
            # Key reads/resets cannot perform an application action. An uncertain
            # receipt must not retire a VM holding unsaved applications.
            raise DesktopError("Computer input reset was not confirmed.") from None

    def _stream_owned(self):
        if not self.alive():
            return False
        if self._shared_ledger is not None:
            record = self._shared_ledger.get(self.owner)
            return record["allocation_id"] == self.identity.allocation_id
        return True

    def _ensure_stream(self, *, reconnect=False, background=False):
        if self._streams is None and not self._native_stream:
            return
        with self._stream_lock:
            if self._stream is not None and not self._stream.closed:
                return
            if self._stream_connecting or (self._stream_attempted and not reconnect):
                return
            if not self._stream_owned():
                raise DesktopError("Computer ownership ended.")
            self._stream_attempted = True
            self._stream_connecting = True
        if background:
            # Provider upload/start may take seconds. Keep the existing screen
            # and input RPC usable until a verified persistent link is ready.
            threading.Thread(target=self._connect_stream, daemon=True).start()
        else:
            self._connect_stream()

    def _connect_stream(self):
        link = None
        try:
            # The relay is independent of the desktop worker, so existing
            # memory-preserved browsers can adopt it without losing windows.
            source = Path(__file__).with_name("computer_stream_worker.py").read_bytes()
            target = "/opt/alysis/src/alysis_code/bots/computer_stream_worker.py"
            session = self.identity.allocation_id
            if not self._native_stream:
                link = self._streams.create(session, self._stream_owned)
                self._pending_stream = link
            if not self._stream_owned():
                raise DesktopError("Computer ownership ended.")
            self.provider.upload(self.ref, target, [source], size=len(source))
            bootstrap = (
                "import hashlib,pathlib,runpy,sys; "
                f"assert hashlib.sha256(pathlib.Path({target!r}).read_bytes()).hexdigest()=="
                f"{hashlib.sha256(source).hexdigest()!r}; "
                'sys.path.insert(0,"/opt/alysis/src"); '
                'runpy.run_module("alysis_code.bots.computer_stream_worker",run_name="__main__")'
            )

            def command(mode, *args):
                return [
                    PYTHON,
                    "-I",
                    "-c",
                    bootstrap,
                    mode,
                    session,
                    link.identity if link is not None else uuid4().hex,
                    *args,
                ]

            if self._native_stream:
                # Azure authenticates the persistent shell; the guest receives
                # only this trusted UID1000 relay, never an Azure credential.
                link = self.provider.open_stream(
                    self.ref, command("stdio"), valid=self._stream_owned
                )
                self._pending_stream = link
                with self._lock:
                    if not self._stream_owned():
                        raise DesktopError("Computer ownership ended.")
                    self._stream = link
                return
            receipt = self.provider.run(self.ref, command("start"), timeout=15)
            key = json.loads(receipt.stdout)
            if receipt.exit_code != 0 or set(key) != {"public_key"}:
                raise ValueError
            identity = uuid4().hex
            config = {
                "url": self._streams.url + "/" + link.identity,
                "token": link.token,
                "certificate": self._streams.certificate,
            }
            envelope = seal_input(
                key["public_key"],
                session,
                identity,
                1,
                {"surface": "desktop", "event": config},
            )
            payload = base64.b64encode(
                json.dumps({"id": identity, "envelope": envelope}).encode()
            ).decode()
            receipt = self.provider.run(self.ref, command("connect", payload), timeout=10)
            if receipt.exit_code != 0 or json.loads(receipt.stdout) != {"configured": True}:
                raise ValueError
            link.wait()
            with self._lock:
                if not self._stream_owned():
                    raise DesktopError("Computer ownership ended.")
                self._stream = link
        except Exception:
            if link is not None:
                link.close()
            # A failed initial setup can use the existing authenticated RPC.
            # An established link's lost inputs are never sent through it.
        finally:
            with self._stream_lock:
                self._pending_stream = None
                self._stream_connecting = False

    @staticmethod
    def _stream_reply(reply, identity, session):
        if (
            not isinstance(reply, dict)
            or reply.get("id") != identity
            or reply.get("session") != session
            or not (isinstance(reply.get("result"), dict) ^ isinstance(reply.get("error"), str))
        ):
            raise DesktopError("Computer stream has no matching complete receipt.")
        if "error" in reply:
            raise DesktopError("Computer stream operation rejected; inspect before retrying.")
        return reply["result"]

    def _record_unconfirmed(self, operation, arguments, error, receipt, identity, started, *, kept):
        """Record, for support, why a request's receipt did not arrive whole (receipt_facts):
        in the task's events and the diagnostics file. Never the request, its output or an
        error's text. Never raises: a diagnostic must not replace the failure it describes."""
        try:
            facts = receipt_facts(error, receipt, identity, self.identity.allocation_id)
            method = arguments.get("method") if isinstance(arguments, dict) else None
            facts.update(
                operation=operation,
                read_only=reads_only(operation, arguments),
                computer_kept=kept,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                timeout_s=REQUEST_SECONDS,
                provider=self.ref.provider,
            )
            if operation == "browser_call" and isinstance(method, str):
                facts["method"] = method
            facts = {
                key: value
                for key, value in facts.items()
                if not isinstance(value, str) or (value.isprintable() and len(value) <= 80)
            }
            if (
                facts.get("reply") in _NO_ANSWER
                or facts.get("timed_out")
                or facts.get("deadline_expired")
            ):
                facts.update(self._probe_guest())
        except Exception:
            facts = {"exception": type(error).__name__, "operation": str(operation)[:40]}
        diagnostics.record(RECEIPT_EVENT, error, **facts)
        if self._store is not None and self._task_id is not None:
            try:
                self._store.event(self._account, self._task_id, RECEIPT_EVENT, facts)
            except Exception:
                pass  # A diagnostic write must not replace the failure it describes.

    def _probe_guest(self):
        """After a request got no answer from the computer's dispatcher: whether the kernel has
        killed processes for memory, how much memory is left, and whether this session's
        dispatcher still runs. A failed probe says only that it failed."""
        try:
            receipt = self.provider.run(
                self.ref,
                [PYTHON, "-I", "-c", GUEST_PROBE, self.identity.allocation_id],
                timeout=PROBE_SECONDS,
            )
            value = json.loads(receipt.stdout) if receipt.exit_code == 0 else None
        except (ComputeError, ValueError, TypeError):
            value = None
        if not isinstance(value, dict):
            return {"guest_probe": False}
        facts = {"guest_probe": True}
        for key in ("oom_kills", "mem_total_kib", "mem_available_kib", "bridges"):
            if type(value.get(key)) is int:
                facts["guest_" + key] = value[key]
        return facts

    def _request(self, operation, arguments, *, cancel):
        with self._lock:
            if self._closed or self._stop.is_set():
                raise DesktopError("Cloud computer is closed.")
            if self._shared_ledger is not None:
                self._shared_ledger.get(self.owner)  # Checks the live worker epoch before dispatch.
            identity = uuid4().hex
            if operation in {"browser_start", "browser_call"}:
                self._resume_surface = "browser"
            elif operation in {
                "observe",
                "capture",
                "run",
                "launch",
                "command_start",
                "command_wait",
                "click",
                "type",
                "key",
                "scroll",
                "element",
                "pointer",
                "focus_window",
            }:
                self._resume_surface = "desktop"
            if operation == "human_input":
                if self._input_key is None:
                    raise DesktopError("Private input channel is unavailable.")
                sequence = self._input_sequence + 1
                arguments = seal_input(
                    self._input_key,
                    self.identity.allocation_id,
                    identity,
                    sequence,
                    arguments,
                )
                self._input_sequence = sequence
            request = {
                "id": identity,
                "session": self.identity.allocation_id,
                "operation": operation,
                "arguments": arguments,
            }
            payload = json.dumps(request).encode()
            if len(payload) > 48000:
                raise DesktopError("Cloud computer request exceeds its allowance.")
            output_bytes = provider_output_bytes(self.provider)
            argv = worker_argv(
                "request",
                self.identity.allocation_id,
                base64.b64encode(payload).decode(),
                output_bytes=output_bytes,
            )
            # Cancellation can stop the entire VM while its RPC is outstanding.
            # Never retry the command, even if the transport response is lost.
            matched = False
            receipt = None
            started = time.monotonic()
            try:
                receipt = self._run_cancellable(argv, cancel, urgent=operation == "human_input")
                if cancel() or self._stop.is_set():
                    raise CooperativeCancellationError("Cloud computer operation cancelled.")
                text = receipt.stdout
                kept = kept_reply(text) if receipt.exit_code == 0 else None
                if kept is not None:
                    text = self._read_kept(kept, output_bytes, cancel)
                reply = json.loads(text)
                if (
                    receipt.exit_code != 0
                    or not isinstance(reply, dict)
                    or reply.get("id") != identity
                    or reply.get("session") != self.identity.allocation_id
                    or not (
                        isinstance(reply.get("result"), dict) ^ isinstance(reply.get("error"), str)
                    )
                ):
                    raise _UnmatchedReceipt(
                        "Cloud action has no matching complete receipt; outcome is uncertain."
                    )
                matched = True
                self._heard_features(reply)
                if "error" in reply:
                    from . import diagnostics

                    # What the computer reported, for support: a class name and a flag only.
                    diagnostics.record(
                        "computer_operation_rejected",
                        operation=operation,
                        error_type=str(reply.get("error_type") or "")[:60],
                        error_class=str(reply.get("error_class") or "")[:60],
                        detail=str(reply.get("error_detail") or "")[:120],
                        fatal=bool(reply.get("fatal")),
                    )
                    if reply.get("fatal"):
                        self._answers = False
                        self._lifecycle(self.owner, "failed")
                        self.close()
                    # The computer's own reason, when it gives one: fixed text written in its
                    # code, or an operating-system error's name (cloud_desktop_worker.py).
                    reason = _refusal_reason(reply.get("error_detail"))
                    if operation == "browser_start" and _desktop_did_not_start(reply):
                        raise DesktopNotStarted(
                            "The owl's computer did not come up: its desktop ended while it was starting"
                            + (f" ({reason})" if reason else "")
                            + ". Nothing ran on it."
                        )
                    if operation.startswith("browser_"):
                        from .cloud_browser import remote_error

                        raise remote_error(reply)
                    if reply.get("error_type") == DesktopNotSent.__name__:
                        # The computer refused before it sent anything (a stale look, a screen
                        # that changed where the step acts): nothing happened.
                        raise DesktopNotSent(
                            "The computer refused this step before doing anything"
                            + (f" ({reason})" if reason else "")
                            + "."
                        )
                    # Local and Cloud owls' computers answer through this same channel. What the
                    # computer does not take is a ValueError there; a fatal answer is its last.
                    refused = reply.get("error_type") == ValueError.__name__
                    kind = ComputerRefused if refused and not reply.get("fatal") else DesktopError
                    raise kind(
                        "The owl's computer refused this step"
                        + (f" ({reason})" if reason else "")
                        + "."
                    )
                return reply["result"]
            except CooperativeCancellationError:
                self.close()
                raise
            except ComputeStopped as stopped:
                # Refused before dispatch, so nothing ran; say why the computer stopped.
                self._lifecycle(self.owner, "failed")
                self.close()
                raise DesktopError(str(stopped)) from None
            except (ComputeError, ValueError, TypeError) as error:
                if matched:
                    # The computer's own complete answer, refusing the request (a browser's
                    # refusal of invalid input is also a ValueError): nothing is uncertain.
                    raise
                # No complete receipt: the request may or may not have run, and is never
                # replayed. A read changed nothing, so the computer keeps working.
                read = reads_only(operation, arguments)
                self._record_unconfirmed(
                    operation, arguments, error, receipt, identity, started, kept=read
                )
                if read and isinstance(error, ComputeReplyTooLarge):
                    raise ComputerReplyTooLarge(
                        "The computer's reply was too large to receive in one step; nothing changed."
                    ) from None
                if read:
                    raise ComputerReadUnconfirmed(
                        "This read got no complete answer from the computer. Reading changes "
                        "nothing, so the computer and its pages are as they were. A smaller read (a page's "
                        "text, or a part of it) has a smaller answer."
                    ) from None
                self._answers = False
                self._lifecycle(self.owner, "failed")
                self.close()
                raise ComputerActionUncertain(
                    str(error)
                    if isinstance(error, _UnmatchedReceipt)
                    else "Cloud operation interrupted; no success is confirmed."
                ) from None
            except DesktopError:
                # Validation rejection with a matched receipt is safe to inspect;
                # malformed or missing receipts retire the VM, never replay.
                if not matched:
                    self._lifecycle(self.owner, "failed")
                    self.close()
                raise

    def _run_cancellable(self, argv, cancel, timeout=REQUEST_SECONDS, *, urgent=False):
        """Run one command on the computer, giving up waiting as soon as the task is cancelled
        or the computer stops. The command itself is never retried here. ``urgent``: the
        person's own input."""
        pool = ThreadPoolExecutor(max_workers=1)

        def given_up():
            return cancel() or self._stop.is_set()

        # A provider whose requests take turns (local_vm) drops one still waiting once it is
        # given up, and lets the person's input go ahead of other waiting requests.
        extra = (
            {"cancel": given_up, "urgent": urgent}
            if getattr(self.provider, "run_takes_turns", False)
            else {}
        )
        try:
            if given_up():
                raise CooperativeCancellationError("Cloud computer operation cancelled.")
            future = pool.submit(self.provider.run, self.ref, argv, timeout=timeout, **extra)
            while not future.done():
                if given_up():
                    raise CooperativeCancellationError("Cloud computer operation cancelled.")
                time.sleep(0.05)
            return future.result()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _read_kept(self, kept, output_bytes, cancel):
        """The text of a reply the computer kept because it was larger than the provider returns
        of one command's output: read part by part, then checked whole against the receipt's size
        and SHA-256. Reading a part changes nothing, so a lost part is asked for again."""
        size, step = kept["bytes"], part_bytes(output_bytes)
        data = bytearray()
        for offset in range(0, size, step):
            length = min(step, size - offset)
            argv = [
                PYTHON,
                "-I",
                "-c",
                READ_PART,
                self.identity.allocation_id,
                kept["name"],
                str(offset),
                str(step),
            ]
            for attempt in range(PART_ATTEMPTS):
                try:
                    data += _part(self._run_cancellable(argv, cancel), size, offset, length)
                    break
                except ComputeStopped:
                    raise
                except (ComputeError, ValueError, TypeError) as error:
                    if attempt == PART_ATTEMPTS - 1:
                        lost = ComputeUncertain("A part of the computer's reply did not arrive.")
                        lost.facts = {
                            "kept_bytes": size,
                            "parts_read": offset // step,
                            "part_error": type(error).__name__,
                        }
                        raise lost from None
        if hashlib.sha256(data).hexdigest() != kept["sha256"]:
            mismatch = ComputeUncertain("The computer's reply did not match its receipt.")
            mismatch.facts = {"kept_bytes": size, "parts_read": -(-size // step), "checksum": False}
            raise mismatch
        return data.decode("utf-8")

    @contextmanager
    def _person_acts(self):
        """One of the person's gestures, from before it waits for its turn."""
        with self._gestures_lock:
            self._gestures += 1
        try:
            yield
        finally:
            with self._gestures_lock:
                self._gestures -= 1
                self._last_gesture = time.monotonic()

    def _wait_beside_person(self, arguments):
        """The next look at a command that runs on. Each look holds the computer while it waits,
        so for a person who took control meanwhile every gesture would wait for one, as long as
        the command runs: while they use the computer, wait here, with it free, and only look."""
        with self._gestures_lock:
            using = self._gestures or time.monotonic() - self._last_gesture < PERSON_SECONDS
        if not using:
            return arguments
        self._stop.wait(PERSON_TURN_SECONDS)
        return {**arguments, "wait": 0}

    def human_input(self, event, *, surface="desktop"):
        with self._lock:
            if HUMAN_KEYS not in self.browser_features | self.desktop_features:
                # An older image takes a click or the wheel alone, and one press at a time.
                if event.get("kind") in {"pointer", "scroll"}:
                    event = {key: value for key, value in event.items() if key != "keys"}
                elif event.get("kind") == "presses":
                    for keys in event["presses"]:
                        done = self.human_input({"kind": "key", "keys": keys}, surface=surface)
                    return done
            if self._input_key is None:
                receipt = self._request("human_input_key", {}, cancel=lambda: False)
                self._input_key = receipt.get("public_key")
                if not isinstance(self._input_key, str):
                    raise DesktopError(
                        "This worker does not support private input. Update its image."
                    )
            if self._stream is not None and not self._stream.closed:
                identity = uuid4().hex
                session = self.identity.allocation_id
                sequence = self._input_sequence + 1
                envelope = seal_input(
                    self._input_key,
                    session,
                    identity,
                    sequence,
                    {"surface": surface, "event": event},
                )
                self._input_sequence = sequence
                try:
                    reply = self._stream.request(
                        {
                            "id": identity,
                            "session": session,
                            "operation": "human_input",
                            "arguments": envelope,
                        },
                        timeout=12,
                    )
                    return self._stream_reply(reply, identity, session)
                except Exception:
                    self._stream.close()
                    # Keep applications and the paused task intact. The next
                    # explicit take may establish a new channel; never replay.
                    raise ComputerActionUncertain(
                        "Computer input was not confirmed; inspect before taking control again."
                    ) from None
            if self._stream is not None and event.get("kind") != "release":
                raise DesktopError("Computer input disconnected. Take control again.")
            return self._request(
                "human_input", {"surface": surface, "event": event}, cancel=lambda: False
            )

    def call(self, owner, operation, arguments, *, cancel=lambda: False):
        if owner != self.owner:
            raise DesktopError("This computer belongs to another bot.")
        if operation == "check_file":
            from .artifact_validation import await_check

            return await_check(
                lambda operation, **args: self._request(
                    operation, {**arguments, **args}, cancel=cancel
                )
            )
        if operation not in {
            "observe",
            "run",
            "launch",
            "command_start",
            "command_wait",
            "status",
            "stop_process",
            "click",
            "type",
            "key",
            "scroll",
            "element",
            "pointer",
            "focus_window",
            "read_clipboard",
        }:
            raise ValueError("Unsupported remote computer action.")
        if operation == "command_wait":
            arguments = self._wait_beside_person(arguments)
        return self._request(operation, arguments, cancel=cancel)

    def rfb(self, args):
        from .desktop_rfb import validate

        validate(args)
        if not self.alive():
            raise DesktopError("Computer is closed.")
        self._ensure_stream(background=True)
        identity, session = uuid4().hex, self.identity.allocation_id
        request = {"id": identity, "session": session, "operation": "rfb", "arguments": args}
        if self._stream is not None and not self._stream.closed:
            reply = self._stream.request(request, timeout=4)
        else:
            # The guest already serves these bytes on its view-only socket. A slow
            # provider read must not hold up clicks, or retire applications on a lost frame.
            with self._rfb_write_lock if args["action"] == "write" else self._rfb_lock:
                if not self._stream_owned():
                    raise DesktopError("Computer stream revoked.")
                limit = provider_output_bytes(self.provider)
                payload = base64.b64encode(json.dumps(request).encode()).decode()
                argv = worker_argv("request", session, payload, output_bytes=limit)
                try:
                    receipt = self.provider.run(self.ref, argv, timeout=4)
                    if receipt.exit_code != 0:
                        raise DesktopError("Computer display request failed.")
                    text = receipt.stdout
                    kept = kept_reply(text) if limit is not None else None
                    if kept is not None:
                        text = self._read_kept(kept, limit, self._stop.is_set)
                    reply = json.loads(text)
                except (ComputeError, ValueError, TypeError):
                    raise DesktopError("Computer display reply was not confirmed.") from None
                if not self._stream_owned():
                    raise DesktopError("Computer stream revoked.")
        result = self._stream_reply(reply, identity, session)
        if not self.alive():
            raise DesktopError("Computer stream revoked.")
        return result

    def capture(self):
        if not self._view_lock.acquire(blocking=False):
            raise BlockingIOError("Screen capture is already running.")
        try:
            if not self.alive():
                raise DesktopError("Cloud computer is closed.")
            self._ensure_stream(background=True)
            identity = uuid4().hex
            session = self.identity.allocation_id
            request = {"id": identity, "session": session}
            if self._stream is not None and not self._stream.closed:
                try:
                    reply = self._stream.request(
                        {
                            **request,
                            "operation": "screen",
                            "arguments": {},
                        },
                        timeout=4,
                    )
                    if (
                        reply.get("id") == identity
                        and reply.get("session") == session
                        and isinstance(reply.get("error"), str)
                        and "result" not in reply
                    ):
                        raise BlockingIOError("Computer screen is not ready.")
                    result = self._stream_reply(reply, identity, session)
                    if not self.alive():
                        raise DesktopError("Cloud screen was revoked.")
                    if self._native_stream:
                        if result.get("mime") != "image/jpeg":
                            raise DesktopError("Invalid computer stream image format.")
                        return base64.b64decode(result["image"], validate=True)
                    return base64.b64decode(result["png"], validate=True)
                except BlockingIOError:
                    raise
                except Exception:
                    self._stream.close()
                    raise DesktopError("Computer screen stream disconnected.") from None
            receipt = self.provider.run(
                self.ref,
                worker_argv(
                    "screen", session, base64.b64encode(json.dumps(request).encode()).decode()
                ),
                timeout=4,
            )
            reply = json.loads(receipt.stdout)
            if (
                receipt.exit_code != 0
                or not self.alive()
                or reply.get("id") != identity
                or reply.get("session") != session
            ):
                raise DesktopError("No current screen receipt.")
            return base64.b64decode(reply["result"]["png"], validate=True)
        finally:
            self._view_lock.release()

    @property
    def workspace_lifetime(self):
        if self._kept:
            # It sleeps with its memory between uses, and its files stay on it (keep_computers).
            return (
                "Workspace files stay on this computer while it sleeps and wakes. A copy is kept "
                "each time it goes to sleep: if a sleep is ever lost, the computer starts again "
                "from that copy, without its open windows and running processes. Up to 50 MiB "
                "per copy, regular files and directories only. Export deliverables to the library."
            )
        return (
            "Workspace files are checkpointed after successful task completion or a verified "
            "human-control idle pause, and restored into a fresh computer. Cancelled, failed or "
            "interrupted tasks keep the last committed checkpoint; later scratch writes are not "
            "retained. Unsaved windows and running processes are not preserved. Up to 50 MiB per workspace "
            "archive, regular files and directories only. Export deliverables to the library."
        )

    def _restore(self, cancel):
        if self._remote_snapshot is not None:
            ref = self._remote_snapshot
            prepared = self._request(
                "workspace_restore_prepare", {"size": ref.size, "sha256": ref.sha256}, cancel=cancel
            )
            path = CloudDesktopFiles._path(self, prepared["path"], "transfer-")
            with closing(self._objects.read(ref, cancel=cancel)) as chunks:
                CloudDesktopFiles._upload(self, path, chunks, size=ref.size, cancel=cancel)
            self._request(
                "workspace_restore", {"transfer_id": prepared["transfer_id"]}, cancel=cancel
            )
            self.workspace_reopened = True
            return
        snapshot = self._resume_source or self._snapshot
        size = snapshot.stat().st_size
        digest = hashlib.sha256()
        with snapshot.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        prepared = self._request(
            "workspace_restore_prepare", {"size": size, "sha256": digest.hexdigest()}, cancel=cancel
        )
        path = CloudDesktopFiles._path(self, prepared["path"], "transfer-")
        with snapshot.open("rb") as stream:
            self.provider.upload(
                self.ref, path, iter(lambda: stream.read(65536), b""), size=size, cancel=cancel
            )
        self._request("workspace_restore", {"transfer_id": prepared["transfer_id"]}, cancel=cancel)
        self.workspace_reopened = True
        if self._left_out.exists():
            self.workspace_left_out = left_out(json.loads(self._left_out.read_text()))

    def _publish_snapshot(self, saved, receipt):
        """``saved`` is the owl's last saved workspace now, with what it had to leave out."""
        missing = left_out(receipt)
        if missing is None:
            self._left_out.unlink(missing_ok=True)
        else:
            self._left_out.write_text(json.dumps({"left_out": missing}))
        os.replace(saved, self._snapshot)
        sync_directory(self._snapshot.parent)

    def checkpoint(self, session):
        """Commit saved human work before the paused task can execute again.

        This intentionally leaves the guest, applications and in-memory state
        alive. Archive validation rejects writers changing files during capture.
        Stop/ownership loss is rechecked before publishing the durable pointer.
        """
        from .workspace_objects import WorkspaceObjects, check_checkpoint

        if not self.workspace_persistent or self._objects is None:
            raise DesktopError("Durable workspace storage is required before returning control.")

        def cancelled():
            return self._stop.is_set() or (
                self._task_id is not None
                and self._store.task(self._account, self._task_id)["status"] != "waiting"
            )

        temporary = self._snapshot.with_suffix(".handback")
        with self._lock:
            try:
                with self._store.connect() as db:
                    check_checkpoint(
                        self._store, db, self._account, self.owner, self._task_id, session
                    )
                receipt = self._request("workspace_checkpoint", {}, cancel=cancelled)
                path = CloudDesktopFiles._path(self, receipt["path"], "export-")
                size = receipt["bytes"]
                if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
                    raise DesktopError("Workspace checkpoint exceeds its allowance.")
                digest, total = hashlib.sha256(), 0
                with closing(
                    self.provider.download(self.ref, path, size=size, cancel=cancelled)
                ) as chunks:
                    with temporary.open("wb") as stream:
                        for chunk in chunks:
                            total += len(chunk)
                            if total > size:
                                raise DesktopError("Workspace checkpoint exceeds its receipt.")
                            digest.update(chunk)
                            stream.write(chunk)
                        if total != size or digest.hexdigest() != receipt["sha256"]:
                            raise DesktopError("Workspace checkpoint integrity check failed.")
                        stream.flush()
                        os.fsync(stream.fileno())
                with temporary.open("rb") as stream:
                    WorkspaceObjects(self._store).stage_pause(
                        self._account,
                        self.owner,
                        self._task_id,
                        session,
                        iter(lambda: stream.read(65536), b""),
                        size,
                        cancel=cancelled,
                    )
            finally:
                temporary.unlink(missing_ok=True)

    def site_data(self, arguments, *, cancel=lambda: False):
        """Read or clear site data in this computer's running browser (sign-ins)."""
        if not self._browser_started or "site_data" not in self.browser_features:
            raise DesktopError("This computer's browser cannot change its sign-ins while it runs.")
        return self._request("browser_site_data", arguments, cancel=cancel)

    def finish(self, *, cancel=lambda: False, pause_session=None):
        # A quiescent human pause can commit a checkpoint without completing the
        # task. Failure/Stop retains the last committed point in either case.
        temporary = self._snapshot.with_suffix(".pending")
        try:
            if pause_session is not None:
                from .workspace_objects import check_checkpoint

                if not self.workspace_persistent:
                    raise DesktopError("Idle checkpoints require durable workspace storage.")
                with self._store.connect() as db:
                    check_checkpoint(
                        self._store, db, self._account, self.owner, self._task_id, pause_session
                    )
            browser_data = None
            if self._browser_states is not None and self._browser_started and not self._closed:
                if self._task_id is None and pause_session is None:
                    raise DesktopError("Browser checkpoint requires an owning task.")
                browser_data = self._browser_snapshot(cancel)
            if self.workspace_persistent and not self._closed:
                if self._task_id is None and pause_session is None:
                    raise DesktopError("Workspace checkpoint requires an owning task.")
                receipt = self._request("workspace_snapshot", {}, cancel=cancel)
                path = CloudDesktopFiles._path(self, receipt["path"], "export-")
                size = receipt["bytes"]
                if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
                    raise DesktopError("Workspace snapshot exceeds its allowance.")
                digest, total = hashlib.sha256(), 0
                with closing(
                    self.provider.download(self.ref, path, size=size, cancel=cancel)
                ) as chunks:
                    with temporary.open("wb") as stream:
                        for chunk in chunks:
                            total += len(chunk)
                            if total > size:
                                raise DesktopError("Workspace snapshot exceeds its receipt.")
                            digest.update(chunk)
                            stream.write(chunk)
                        if total != size or digest.hexdigest() != receipt["sha256"]:
                            raise DesktopError("Workspace snapshot integrity check failed.")
                        stream.flush()
                        os.fsync(stream.fileno())
                self._files_settled = True
                # Delete the disposable machine BEFORE publishing a replacement.
                # A cleanup failure must not claim successful durable completion.
                self._retire()
                if browser_data is not None and pause_session is None:
                    self._stage_browser_state(browser_data, cancel)
                if cancel():
                    raise CooperativeCancellationError("Workspace checkpoint cancelled.")
                if self._objects is not None:
                    from .workspace_objects import WorkspaceObjects

                    with temporary.open("rb") as stream:
                        checkpoints = WorkspaceObjects(self._store)
                        if pause_session is not None:
                            checkpoints.stage_pause(
                                self._account,
                                self.owner,
                                self._task_id,
                                pause_session,
                                iter(lambda: stream.read(65536), b""),
                                size,
                                browser_states=self._browser_states,
                                browser_data=browser_data,
                                cancel=cancel,
                            )
                            return
                        checkpoints.stage(
                            self._account,
                            self.owner,
                            self._task_id,
                            iter(lambda: stream.read(65536), b""),
                            size,
                            cancel=cancel,
                        )
                    return
                if pause_session is not None:
                    from .workspace_objects import check_checkpoint

                    with self._store.connect(write=True) as db:
                        check_checkpoint(
                            self._store, db, self._account, self.owner, self._task_id, pause_session
                        )
                        os.replace(temporary, self._snapshot)
                        sync_directory(self._snapshot.parent)
                    return
                os.replace(temporary, self._candidate)
                candidate_record = self._candidate_record.with_suffix(".pending")
                with candidate_record.open("w") as stream:
                    json.dump(
                        {
                            "task_id": self._task_id,
                            "bytes": size,
                            "sha256": digest.hexdigest(),
                            "left_out": left_out(receipt),
                        },
                        stream,
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(candidate_record, self._candidate_record)
                sync_directory(self._snapshot.parent)
            elif browser_data is not None:
                self._retire()
                self._stage_browser_state(browser_data, cancel)
        finally:
            temporary.unlink(missing_ok=True)
            self.close()

    def _browser_snapshot(self, cancel):
        """This computer's browser storage, to save when its task completes; None when the
        computer refused to make it (its browser's clean shutdown was not confirmed, or its
        storage is over the archive allowance, its type and reason in diagnostics).

        Saving the browser's storage serves the next task's sign-ins; it is not the task's
        work. A refusal therefore leaves the owl's last saved storage in place (the next browser
        starts from it), is recorded on the task, and the computer's files are still saved and
        the computer retired as usual. A refusal that stopped the computer, or no matching
        receipt, is not one: those raise as before."""
        from ..ide.managed_browser import BrowserError

        try:
            receipt = self._request("browser_snapshot", {}, cancel=cancel)
        except BrowserError as exc:
            if self._closed:
                raise
            self._browser_state_unsaved(exc)
            return None
        path = CloudDesktopFiles._path(self, receipt["path"], "export-")
        size = receipt["bytes"]
        if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
            raise DesktopError("Browser snapshot exceeds its allowance.")
        with closing(self.provider.download(self.ref, path, size=size, cancel=cancel)) as chunks:
            parts, total = [], 0
            for chunk in chunks:
                total += len(chunk)
                if total > size:
                    raise DesktopError("Browser snapshot exceeds its receipt.")
                parts.append(chunk)
            data = b"".join(parts)
        if len(data) != size or hashlib.sha256(data).hexdigest() != receipt["sha256"]:
            raise DesktopError("Browser snapshot integrity check failed.")
        return data

    def _stage_browser_state(self, data, cancel):
        """Save the browser storage of this computer's completed task. Object storage that
        refuses or fails it leaves the owl's last saved storage in place, as a refused snapshot
        does (``_browser_snapshot``); the computer's files are saved after it either way."""
        try:
            self._browser_states.stage(
                self._account, self.owner, self._task_id, data, cancel=cancel
            )
        except ObjectStorageError as exc:
            self._browser_state_unsaved(exc)

    def _browser_state_unsaved(self, exc):
        diagnostics.record("browser_state_not_saved", exc)
        if self._task_id is None:
            return  # an idle pause of an unclaimed viewer: no task to tell
        self._store.event(
            self._account,
            self._task_id,
            "browser_state_not_saved",
            {
                "message": "Website storage from this task (such as sign-ins) was not saved. "
                "The owl's next browser starts from its last saved storage.",
                "error_type": type(exc).__name__,
            },
        )

    def copy_workspace(self):
        """Keep a copy of the workspace beside this computer's record, with the computer still on."""
        with self._lock:
            self._keep_copy(self._request("workspace_checkpoint", {}, cancel=lambda: False))

    def _keep_copy(self, receipt):
        """Download the workspace archive the computer made, in place of the last copy."""
        temporary = self._snapshot.with_suffix(".copy")
        path = CloudDesktopFiles._path(self, receipt["path"], "export-")
        size = receipt["bytes"]
        if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
            raise DesktopError("Workspace copy exceeds its allowance.")
        try:
            digest = hashlib.sha256()
            with (
                closing(
                    self.provider.download(self.ref, path, size=size, cancel=lambda: False)
                ) as chunks,
                temporary.open("wb") as stream,
            ):
                for chunk in chunks:
                    digest.update(chunk)
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if digest.hexdigest() != receipt["sha256"]:
                raise DesktopError("Workspace copy integrity check failed.")
            self._publish_snapshot(temporary, receipt)
        finally:
            temporary.unlink(missing_ok=True)

    def close(self):
        if not self._cleaned and (self._sleep_intent or (self._kept and self._opened)):
            return self.hibernate()
        self._keep_unfinished()
        self._stop.set()
        if self._stream:
            self._stream.close()
        if self._pending_stream:
            self._pending_stream.close()
        with self._lock:
            if self._cleaned:
                return
            self._closed = True
            if self.identity is not None and self.ref is None:
                self.ref = self.provider.find(self.identity)
                if self.ref is None:
                    # Shared allocation intent lives only in PostgreSQL. Local
                    # scratch cannot confirm cleanup or release its retry handle.
                    record = (
                        self._shared_ledger.get(self.owner)
                        if self._shared_ledger is not None
                        else json.loads(self._record.read_text())
                        if self._record.exists()
                        else None
                    )
                    if record is not None and record["state"] == "creating":
                        raise DesktopError(
                            "Creation outcome unknown; retain allocation intent for reconciliation."
                        )
            self._retire()
            self._lease.cleanup()
            self._cleaned = True


class CloudDesktopFiles:
    @staticmethod
    def _upload(executor, path, chunks, *, size, cancel):
        # Compute adapters sanitize source exceptions along with transport
        # errors. Retain only the typed storage failure, never its private text.
        storage_failed = False

        def source():
            nonlocal storage_failed
            try:
                yield from chunks
            except ObjectStorageError:
                storage_failed = True
                raise

        with closing(source()) as body:
            try:
                executor.provider.upload(executor.ref, path, body, size=size, cancel=cancel)
            except ComputeError:
                if storage_failed:
                    raise ObjectStorageError("Stored file could not be read or verified.") from None
                raise

    @staticmethod
    def _path(executor, path, prefix):
        root = f"/tmp/alysis-cloud-{executor.identity.allocation_id}/"
        suffix = path.removeprefix(root + prefix)
        from uuid import UUID

        if path != root + prefix + suffix or UUID(suffix).hex != suffix:
            raise DesktopError("Cloud transfer receipt has an invalid staging path.")
        return path

    def import_file(self, executor, store, owner, task, source, token):
        token.throw_if_cancelled()
        prepared = executor._request(
            "import_prepare",
            {"name": source["name"], "size": source["size_bytes"], "sha256": source["sha256"]},
            cancel=lambda: token.is_cancelled,
        )
        path = self._path(executor, prepared["path"], "transfer-")
        try:
            with closing(store.file_chunks(owner, task["bot_id"], source["id"])) as chunks:
                self._upload(
                    executor,
                    path,
                    chunks,
                    size=source["size_bytes"],
                    cancel=lambda: token.is_cancelled,
                )
        except ComputeError:
            token.throw_if_cancelled()
            raise DesktopError("Cloud upload was not confirmed; inspect before retrying.") from None
        token.throw_if_cancelled()
        store.file(owner, task["bot_id"], source["id"])
        if not store.bot(owner, task["bot_id"])["files_enabled"]:
            raise DesktopError("File transfer permission was removed.")
        result = executor._request(
            "import_commit",
            {"transfer_id": prepared["transfer_id"]},
            cancel=lambda: token.is_cancelled,
        )
        if any(
            result.get(k) != v
            for k, v in {
                "name": source["name"],
                "bytes": source["size_bytes"],
                "sha256": source["sha256"],
                "written": True,
            }.items()
        ):
            raise DesktopError("Cloud import did not return the expected file receipt.")
        return {**result, "source_file_id": source["id"]}

    def export_file(
        self,
        executor,
        store,
        owner,
        task,
        name,
        token,
        *,
        previous_file_id=None,
        expected_sha256=None,
    ):
        saved = executor._request("export", {"name": name}, cancel=lambda: token.is_cancelled)
        path = self._path(executor, saved["path"], "export-")
        if (
            saved.get("name") != name
            or type(saved.get("bytes")) is not int
            or not 0 <= saved["bytes"] <= MAX_FILE_BYTES
        ):
            raise DesktopError("Cloud export receipt is invalid.")
        if expected_sha256 is not None and saved.get("sha256") != expected_sha256:
            raise DesktopError("The file changed after validation; check it again before saving.")

        def chunks():
            digest, count = hashlib.sha256(), 0
            try:
                with closing(
                    executor.provider.download(
                        executor.ref, path, size=saved["bytes"], cancel=lambda: token.is_cancelled
                    )
                ) as download:
                    for chunk in download:
                        token.throw_if_cancelled()
                        digest.update(chunk)
                        count += len(chunk)
                        yield chunk
            except ComputeError:
                token.throw_if_cancelled()
                raise DesktopError("Cloud download was incomplete; no file was saved.") from None
            if count != saved["bytes"] or digest.hexdigest() != saved.get("sha256"):
                raise DesktopError(
                    "Cloud file failed its independent integrity check; nothing was saved."
                )

        if saved["bytes"] <= 100000:
            data = b"".join(chunks())
            try:
                content = data.decode("utf-8")
            except UnicodeDecodeError:
                content = None
            if content is not None and "\0" not in content:
                return store.save_file(
                    owner,
                    task["bot_id"],
                    FileInput(name=name, content=content, previous_file_id=previous_file_id),
                    source_task_id=task["id"],
                )
            return store.save_stream(
                owner,
                task["bot_id"],
                name,
                iter([data]),
                len(data),
                source_task_id=task["id"],
                previous_file_id=previous_file_id,
            )
        with closing(chunks()) as download:
            return store.save_stream(
                owner,
                task["bot_id"],
                name,
                download,
                saved["bytes"],
                source_task_id=task["id"],
                previous_file_id=previous_file_id,
            )
