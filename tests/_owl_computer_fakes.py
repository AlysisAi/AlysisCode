"""A stand-in owl computer for the computer host's tests (owl_computer/)."""

import base64
import hashlib
import io
import json
import shlex
import struct
import time
from uuid import uuid4

from PIL import Image

from alysis_code.bots.cloud_desktop import RESCUE_WORKSPACE
from alysis_code.bots.compute import CommandReceipt, ComputerRef, ComputerStatus
from alysis_code.bots.private_input import PrivateInput


def _png() -> str:
    output = io.BytesIO()
    Image.new("RGB", (1280, 800), (20, 120, 110)).save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode()


PNG = _png()


class Guest:
    """A stand-in for this device's VM driver and the computer image's worker inside it.

    Each computer keeps a workspace (name -> bytes). A command ``write NAME TEXT`` writes a file
    there, ``cat NAME`` prints one, anything else is echoed back. Workspaces leave a computer
    only as the archive the worker makes when it is saved, and enter a new one only from it.
    """

    scope = "test-scope"

    def __init__(self):
        self.rescued: list[str] = []  # owls whose files the host packed itself
        self.allocations = {}
        self.workspaces = {}
        self.created = []
        self.staged = {}
        self.transfers = {}
        self.imports = {}
        self.commands = []
        # The person's input as the computer received it, and what viewers sent its screen.
        self.inputs = []
        self.viewers = {}
        self.receivers = {}
        # How many of the person's gestures the computer takes before it refuses the next one,
        # and how long each takes it (a slower image types one key per request).
        self.inputs_taken_before_refusal = None
        self.input_seconds = 0
        # How the computer answers a paste nothing on its screen took: a newer image says so, an
        # older one refuses the gesture (its own words for it). None while a paste is taken.
        self.paste_answer = None
        # A newer image's stream reads and writes at once; the published one answers each
        # request (``exchange``) with what it has.
        self.duplex_stream = True
        # Each computer's browser: its website storage (site -> what the site left), as the
        # computer image keeps it in the browser's profile; the arguments it was started with;
        # and storage handed in before it starts (browser_restore).
        self.browser_storage = {}
        self.browser_starts = {}
        self.browser_restores = {}

    def find(self, identity):
        return next(
            (
                ref
                for ref, state in self.allocations.values()
                if ref.identity == identity and state != "missing"
            ),
            None,
        )

    def create(self, identity, spec):
        ref = ComputerRef("test", self.scope, identity.allocation_id, identity)
        self.allocations[ref.resource_id] = (ref, "running")
        self.workspaces[ref.resource_id] = {}
        self.created.append(identity.bot_id)
        return ref

    def status(self, ref):
        state = self.allocations[ref.resource_id][1]
        return ComputerStatus(state, state)

    def stop(self, ref):
        self.allocations[ref.resource_id] = (ref, "stopped")
        return self.status(ref)

    def delete(self, ref):
        self.allocations[ref.resource_id] = (ref, "missing")
        return self.status(ref)

    def running(self):
        return [
            ref.identity.bot_id for ref, state in self.allocations.values() if state == "running"
        ]

    def _stage(self, ref, data: bytes, prefix: str) -> dict:
        path = f"/tmp/alysis-cloud-{ref.identity.allocation_id}/{prefix}-{uuid4().hex}"
        self.staged[path] = data
        return {"path": path, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def run(self, ref, argv, *, timeout):
        if argv[3] == RESCUE_WORKSPACE:
            # The host's own packing of the disk, which needs no dispatcher.
            self.rescued.append(ref.identity.bot_id)
            files = {k: v.decode() for k, v in sorted(self.workspaces[ref.resource_id].items())}
            staged = self._stage(ref, json.dumps(files).encode(), "export")
            return CommandReceipt(0, json.dumps(staged), "")
        mode, session = argv[4], argv[5]
        if mode == "start":
            return CommandReceipt(
                0, json.dumps({"ready": True, "session": session, "uid": 1000}), ""
            )
        request = json.loads(base64.b64decode(argv[-1]))
        workspace = self.workspaces[ref.resource_id]
        if mode == "screen":
            reply = {"id": request["id"], "session": session, "result": {"png": PNG}}
            return CommandReceipt(0, json.dumps(reply), "")
        operation, arguments = request["operation"], request["arguments"]
        root = f"/tmp/alysis-cloud-{ref.identity.allocation_id}/"
        result = {}
        if operation == "observe":
            result = {"frame_id": uuid4().hex, "width": 1280, "height": 800, "png": PNG}
        elif operation == "run":
            command = arguments["command"]
            self.commands.append((ref.identity.bot_id, command))
            words = command.split(" ", 2)
            stdout = command
            if words[0] in {"cp", "rm"}:
                # The host's own copies for handing a file over: cp -- SOURCE TARGET, rm -f -- NAME.
                names = shlex.split(command)[2 if words[0] == "cp" else 3 :]
                # A disk takes names of up to 255 bytes, however many letters that is.
                too_long = any(len(part.encode()) > 255 for part in names[-1].split("/"))
                if words[0] == "cp" and (names[0] not in workspace or too_long):
                    error = "File name too long" if too_long else "No such file"
                    result = {"exit_code": 1, "stdout": "", "stderr": error}
                    reply = {"id": request["id"], "session": session, "result": result}
                    return CommandReceipt(0, json.dumps(reply), "")
                if words[0] == "cp":
                    workspace[names[1]] = workspace[names[0]]
                else:
                    workspace.pop(names[0], None)
                stdout = ""
            elif words[0] == "write":
                workspace[words[1]] = words[2].encode()
                stdout = ""
            elif words[0] == "cat":
                stdout = workspace.get(words[1], b"").decode()
            result = {"exit_code": 0, "stdout": stdout, "stderr": ""}
        elif operation == "workspace_snapshot":
            archive = json.dumps({k: v.decode() for k, v in sorted(workspace.items())}).encode()
            result = self._stage(ref, archive, "export")
        elif operation == "workspace_restore_prepare":
            transfer = uuid4().hex
            path = root + "transfer-" + uuid4().hex
            self.transfers[transfer] = path
            result = {"path": path, "transfer_id": transfer}
        elif operation == "workspace_restore":
            archive = json.loads(self.staged.pop(self.transfers.pop(arguments["transfer_id"])))
            workspace.update({k: v.encode() for k, v in archive.items()})
        elif operation == "export":
            name = arguments["name"]
            result = {"name": name, **self._stage(ref, workspace[name], "export")}
        elif operation == "import_prepare":
            transfer = uuid4().hex
            path = root + "transfer-" + uuid4().hex
            self.transfers[transfer] = path
            self.imports[transfer] = arguments["name"]
            result = {"path": path, "transfer_id": transfer}
        elif operation == "import_commit":
            data = self.staged.pop(self.transfers.pop(arguments["transfer_id"]))
            name = self.imports.pop(arguments["transfer_id"])
            workspace[name] = data
            result = {
                "name": name,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "written": True,
            }
        elif operation == "human_input_key":
            # As the computer image does: input arrives sealed for this computer's own key.
            receiver = self.receivers[ref.resource_id] = PrivateInput(session)
            result = {"public_key": receiver.public_key}
        elif operation == "human_input":
            opened = self.receivers[ref.resource_id].open(request["id"], arguments)
            time.sleep(self.input_seconds)
            if self.inputs_taken_before_refusal == len(self.inputs):
                reply = {"id": request["id"], "session": session, "error": "refused"}
                return CommandReceipt(0, json.dumps(reply), "")
            self.inputs.append((ref.identity.bot_id, opened["event"]))
            result = {"done": True}
            if opened["event"]["kind"] == "text" and self.paste_answer is not None:
                reply = {"id": request["id"], "session": session, **self.paste_answer}
                return CommandReceipt(0, json.dumps(reply), "")
        elif operation == "rfb":
            result = self._rfb(arguments)
        elif operation == "browser_start":
            self.browser_starts[ref.resource_id] = arguments
            self.browser_storage[ref.resource_id] = self.browser_restores.pop(ref.resource_id, {})
            result = {"ready": True, "features": []}
        elif operation == "browser_snapshot":
            # As the image packs the profile once its browser has shut down cleanly.
            storage = self.browser_storage[ref.resource_id]
            result = self._stage(ref, json.dumps(storage, sort_keys=True).encode(), "export")
        elif operation == "browser_restore_prepare":
            transfer = uuid4().hex
            path = root + "transfer-" + uuid4().hex
            self.transfers[transfer] = path
            result = {"path": path, "transfer_id": transfer}
        elif operation == "browser_restore":
            archive = self.staged.pop(self.transfers.pop(arguments["transfer_id"]))
            self.browser_restores[ref.resource_id] = json.loads(archive)
            result = {"ready": True}
        reply = {"id": request["id"], "session": session, "result": result}
        return CommandReceipt(0, json.dumps(reply), "")

    def visit(self, owl, site, value="signed in"):
        """A site the owl's running browser opened leaves its storage there."""
        (ref,) = [
            ref
            for ref, state in self.allocations.values()
            if ref.identity.bot_id == owl and state == "running"
        ]
        self.browser_storage[ref.resource_id][site] = value

    def browser_of(self, owl):
        """The website storage of the owl's running browser."""
        (ref,) = [
            ref
            for ref, state in self.allocations.values()
            if ref.identity.bot_id == owl and state == "running"
        ]
        return self.browser_storage[ref.resource_id]

    def _rfb(self, arguments):
        """A view-only RFB server (x11vnc -viewonly): version, no security, a 1280x800 screen."""
        client, action = arguments["client_id"], arguments["action"]
        if action == "open":
            self.viewers[client] = {"received": bytearray(), "out": bytearray(b"RFB 003.008\n")}
        viewer = self.viewers[client]
        if action == "close":
            self.viewers.pop(client)
            return {"data": "", "sequence": arguments["sequence"], "closed": True}
        received = viewer["received"]
        before = len(received)
        received.extend(base64.b64decode(arguments["data"]))
        for size, answer in (
            (12, bytes([1, 1])),
            (13, struct.pack("!I", 0)),
            (14, struct.pack("!HH16sI", 1280, 800, bytes(16), 3) + b"owl"),
        ):
            if before < size <= len(received):
                viewer["out"].extend(answer)
        if action in {"read", "write"} and not self.duplex_stream:
            raise AssertionError("This stream does not read and write at once.")
        out = b""
        if action != "write":
            # Like x11vnc's socket: what the screen sends is read, never returned to a write.
            out = bytes(viewer["out"])
            viewer["out"].clear()
            if not out and action == "read":
                time.sleep(0.05)
        reply = {"sequence": arguments["sequence"], "data": base64.b64encode(out).decode()}
        if action == "open" and self.duplex_stream:
            reply["duplex"] = True
        return reply

    def download(self, ref, path, *, size, cancel=lambda: False):
        data = self.staged.pop(path)
        assert len(data) == size
        yield data

    def upload(self, ref, path, chunks, *, size, cancel=lambda: False):
        data = b"".join(chunks)
        assert len(data) == size
        self.staged[path] = data


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now
