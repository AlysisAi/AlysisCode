"""One exact Owl output per authorized assignment. A saved intent is never replayed."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
import time
import unicodedata
import uuid
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path, PureWindowsPath

from ..config import _data_dir
from ..owls_artifacts import (
    MAX_BYTES,
    OutputError,
    OutputVerificationError,
    create_output,
    output_format,
    safe_content,
    safe_name,
)
from ..surface.types import ApprovalRequest
from .owl_files import CREATE_TOOL, OwlFileTools
from .owl_text import screened_prose

INTENT = "owl_worker_file_intent"
UNCERTAIN = "I couldn't verify the saved file. Check the output folder before trying again."
FILE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["operation", "name"],
    "properties": {
        "operation": {"type": "string", "enum": ["create", "replace"]},
        "name": {"type": "string"},
        "path": {
            "type": "string",
            "description": "Required for replacement. Exact existing owlId/YYYY-MM-DD/name.",
        },
    },
    "description": (
        "Only for a requested deliverable. Assign one new file by name or the exact existing Owl "
        "output the person explicitly asked to replace. One background file per message: "
        "make any other requested file yourself, in this turn. Not with resume_task."
    ),
}


def _target(owl, name, path):
    safe_name(name)
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,199}", owl)
        or owl.endswith(".")
        or PureWindowsPath(owl).is_reserved()
        or not isinstance(path, str)
        or name != name.strip()
        or any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in name)
    ):
        raise ValueError
    owner, day, leaf = path.split("/")
    if owner != owl or leaf != name or date.fromisoformat(day).isoformat() != day:
        raise ValueError
    output_format(Path(name).suffix.lower())
    return day


@dataclass(frozen=True)
class _Directory:
    fd: int

    def stat(self, name):
        return os.stat(name, dir_fd=self.fd, follow_symlinks=False)

    def exists_exact(self, name):
        with os.scandir(self.fd) as entries:
            return any(entry.name == name for entry in entries)

    def reader(self, name):
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)

    def create(self, name):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        return os.open(name, flags, 0o600, dir_fd=self.fd)

    def remove(self, name):
        os.unlink(name, dir_fd=self.fd)

    def commit(self, stage, name, replacing):
        if replacing:
            os.replace(stage, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        else:
            os.link(stage, name, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
            self.remove(stage)
        os.fsync(self.fd)


@contextmanager
def _folder(owl, day, *, create=False):
    if os.name == "nt":
        from ._windows_worker_output import retained_folder

        with retained_folder(_data_dir(), owl, day, create) as folder:
            yield folder
        return
    # Pin every component, including the output root. Never follow a symlink.
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(_data_dir(), flags)
    try:
        for part in ("owl-outputs", owl, day):
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if create:
                    raise
                yield None
                return
            os.close(fd)
            fd = child
        yield _Directory(fd)
    finally:
        os.close(fd)


def _identity(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
        raise ValueError
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size]


def _version(folder, name):
    if folder is None:
        return None
    try:
        before = folder.stat(name)
    except FileNotFoundError:
        return None
    # A case-insensitive alias would disagree with the host's exact retrieval path.
    if not folder.exists_exact(name):
        raise ValueError
    identity = _identity(before)
    with os.fdopen(folder.reader(name), "rb") as f:
        digest = hashlib.sha256(f.read(MAX_BYTES + 1)).hexdigest()
        if identity != _identity(os.fstat(f.fileno())):
            raise ValueError
    if identity != _identity(folder.stat(name)):
        raise ValueError
    return [*identity, digest]


def _artifact(worker, version, path, summary, artifact_id, at):
    name = path.split("/")[-1]
    kind, mime = output_format(Path(name).suffix.lower())
    if (
        not isinstance(artifact_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}\.[0-9a-f]{64}", artifact_id)
        or artifact_id.split(".")[1] != version[-1]
        or not isinstance(summary, str)
        or not 1 <= len(summary) <= 300
        or summary.splitlines() != [summary]
        or screened_prose(summary, private_values={worker}, questions=[]) != summary
        or not isinstance(at, str)
        or datetime.fromisoformat(at).tzinfo is None
        or datetime.fromisoformat(at).isoformat(timespec="milliseconds") != at
    ):
        raise ValueError
    return {
        "v": 1,
        "type": "artifact.created",
        "seq": 0,
        "turnId": worker,
        "owlId": path.split("/")[0],
        "at": at,
        "artifactId": artifact_id,
        "name": name,
        "path": path,
        "kind": kind,
        "mime": mime,
        "sizeBytes": version[-2],
        "summary": safe_content(summary),
        "verified": True,
    }


@dataclass
class Assignment:
    source: str
    descriptor: dict
    day: str
    original: list | None
    revoked: bool = False
    attempted: bool = False
    confirmed: bool = False
    uncertain: bool = False
    artifact: dict | None = None

    @classmethod
    def capture(cls, source, owl, spec):
        if (
            not isinstance(spec, dict)
            or set(spec) - {"operation", "name", "path"}
            or spec.get("operation") not in ("create", "replace")
            or (os.name != "nt" and not hasattr(os, "O_NOFOLLOW"))
        ):
            raise ValueError
        name = spec.get("name")
        creating = spec["operation"] == "create"
        path = spec.get("path")
        if creating:
            today = datetime.now(UTC).date().isoformat()
            path = f"{owl}/{today}/{name}"
            if spec.get("path", path) != path:
                raise ValueError
        day = _target(owl, name, path)
        # A reviewed assignment must display the same filename on its receipt.
        from .owl_turn import _file_label

        if _file_label(name) != name:
            raise ValueError
        with _folder(owl, day) as folder:
            original = _version(folder, name)
        if creating != (original is None):
            raise ValueError
        return cls(source, {**spec, "path": path}, day, original)

    def tool(self, activity, worker):
        base = OwlFileTools().tools()[CREATE_TOOL]
        props = base.parameters["properties"]
        props.pop("replace")
        props.pop("imageFrom")
        props.pop("path")
        name = self.descriptor["name"]
        props["name"] = {"type": "string", "enum": [name]}
        return replace(
            base,
            description=(
                "Submit only the assigned file, whole. Use text for documents or source, rows for CSV, "
                "named sheets for XLSX, where a number that follows from other cells is a formula "
                'cell: {"formula": "=SUM(B2:B9)"}. Text for .docx and .pdf is Markdown, never HTML; '
                "style sets size (points), color (#RRGGBB) and alignment by part: title, headings, "
                "body. Give a short factual summary in the person's language. "
                "Never include secrets. The person must approve. Submit again only when the result "
                "says what to correct."
            ),
            run=lambda args: self.submit(activity, worker, args),
        )

    def submit(self, activity, worker, args):
        with activity.lock:
            if self.attempted or not activity.can_publish(worker):
                return {"error": "This assignment cannot publish again."}
            self.attempted = True
        name = self.descriptor["name"]
        if (
            not isinstance(args, dict)
            or args.get("name") != name
            or set(args) - {"name", "summary", "text", "style", "rows", "sheets"}
        ):
            return {"error": "Only the assigned output is allowed."}
        try:
            # Convert and reopen off the dispatcher, with no authority over the output tree.
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    receipt = create_output(Path(tmp), worker.owl_id, args)
                except OutputVerificationError:
                    raise
                except OutputError as exc:
                    # Its content can't be made into that file. Nothing left the private folder
                    # and nobody was asked, so the task may correct it.
                    with activity.lock:
                        self.attempted = False
                    return {"error": f"{exc} Nothing was saved. Correct this and submit again."}
                _target(worker.owl_id, name, receipt["path"])
                if (
                    receipt.get("verified") is not True
                    or receipt["name"] != name
                    or (receipt["kind"], receipt["mime"])
                    != output_format(Path(name).suffix.lower())
                ):
                    raise ValueError
                content = (Path(tmp) / receipt["path"]).read_bytes()
            if len(content) != receipt["sizeBytes"] or not 0 < len(content) <= MAX_BYTES:
                raise ValueError
            path = self.descriptor["path"]
            artifact = _artifact(
                worker.id,
                [len(content), hashlib.sha256(content).hexdigest()],
                path,
                receipt["summary"],
                receipt["artifactId"],
                datetime.now(UTC).isoformat(timespec="milliseconds"),
            )
            replacing = self.original is not None
            with activity.lock:
                if not activity.can_publish(worker):
                    raise ValueError
                surface = activity.engine_sessions[worker.child_id].surface
            decision = surface.request_approval(
                ApprovalRequest(
                    kind="fs_delete" if replacing else "fs_write",
                    reason="Save the assigned Owl output.",
                    preview=f"{'Replace' if replacing else 'Create'} {path}",
                    files=[path],
                    metadata={
                        "mandatory_explicit_approval": True,
                        "always_ask_person": True,
                        "allow_for_session_disabled": True,
                        "destructive": replacing,
                        "owl_worker_file": worker.id,
                        "owl_file_replace": replacing,
                    },
                )
            )
            if (
                not (decision.allow and self.confirmed)
                or decision.allow_for_session
                or decision.allow_for_session_dir
            ):
                return {"error": "File permission was not granted."}
            self._publish(activity, worker, content, artifact)
        except Exception:
            if not self.artifact:
                return {
                    "error": UNCERTAIN
                    if self.uncertain
                    else "I couldn't save that output. Do not retry."
                }
        return {"verified": True, "name": name}

    def _publish(self, activity, worker, content, artifact):
        name = artifact["name"]
        with activity.lock:
            if not activity.can_publish(worker):
                raise ValueError
            store = activity.engine_sessions[worker.parent].store
        with _folder(worker.owl_id, self.day, create=True) as folder:
            stage = ".writing-" + uuid.uuid4().hex
            fd = folder.create(stage)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                    version = [
                        *_identity(os.fstat(stream.fileno())),
                        hashlib.sha256(content).hexdigest(),
                    ]
                # Windows finalizes the modification time only once the writer closes.
                # Preserve the open handle's file ID, size and digest across that transition.
                if os.name == "nt":
                    version[2] = _identity(folder.stat(stage))[2]
                if _version(folder, stage) != version or _version(folder, name) != self.original:
                    raise ValueError
                with activity.lock, activity.slots.publishing(worker.owl_id, worker.id) as expires:
                    if not activity.can_publish(worker) or not store.enabled:
                        raise ValueError
                    store.append(
                        INTENT,
                        {
                            "id": worker.id,
                            "sourceId": self.source,
                            "file": self.descriptor,
                            "version": version,
                            "artifact": artifact,
                        },
                    )
                    with store.path.open("r+b" if os.name == "nt" else "rb") as log:
                        os.fsync(log.fileno())
                    self.uncertain = True
                    # Re-check after the durable write, immediately before changing the name.
                    with _folder(worker.owl_id, self.day) as current:
                        if current is None or not os.path.samestat(
                            os.fstat(folder.fd), os.fstat(current.fd)
                        ):
                            raise ValueError
                    if (
                        not activity.can_publish(worker, check_source=True)
                        or _version(folder, stage) != version
                        or _version(folder, name) != self.original
                        or time.time() >= expires
                    ):
                        raise ValueError
                    folder.commit(stage, name, self.original is not None)
                    stage = None
                    with _folder(worker.owl_id, self.day) as current:
                        if _version(current, name) != version:
                            raise ValueError
                    self.artifact = artifact
                    self.uncertain = False
            finally:
                if stage:
                    with suppress(FileNotFoundError):
                        folder.remove(stage)


def _recover(worker, day, intent):
    """Only the exact staged object in the assigned location proves a commit."""
    try:
        target = intent["file"]
        path = target["path"]
        with _folder(worker.owl_id, day) as folder:
            version = _version(folder, target["name"])
        if (
            not version
            or version != intent["version"]
            or target["operation"] not in ("create", "replace")
        ):
            return None
        saved = intent["artifact"]
        frame = _artifact(
            worker.id, version, path, saved["summary"], saved["artifactId"], saved["at"]
        )
        return frame if frame == saved else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def restored_assignment(owl, identifier, event):
    """Validate a saved file label for terminal events without restoring write authority."""
    from .owl_turn import _IDENTITY

    if not event or not re.fullmatch(r"acp-owl-[0-9a-f]{32}", identifier):
        return None
    source = event.get("sourceId")
    turn = event.get("turnId")
    if not all(isinstance(value, str) and _IDENTITY.fullmatch(value) for value in (source, turn)):
        return None
    try:
        target = event["file"]
        day = _target(owl, target["name"], target["path"])
    except (ValueError, KeyError, TypeError):
        return None
    return Assignment(source, target, day, None, revoked=True, attempted=True)


def restored_results(parent, files, intents):
    from .owl_activity import UPDATE, Worker

    results = []
    for identifier, intent in reversed(intents.items()):
        event = files.get(identifier)
        if (
            not event
            or event.get("file") != intent.get("file")
            or event.get("sourceId") != intent.get("sourceId")
        ):
            continue
        assignment = restored_assignment(parent.owl_id, identifier, event)
        if not assignment:
            continue
        name = assignment.descriptor["name"]
        turn = event["turnId"]
        worker = Worker(
            identifier,
            parent.owl_id,
            parent.session_id,
            name,
            summary=name,
            turn_id=turn,
            file=assignment,
        )
        artifact = _recover(worker, assignment.day, intent)
        worker.state = "done" if artifact else "failed"
        worker.message = artifact["summary"] if artifact else ""
        results.append(
            {
                "sessionUpdate": UPDATE,
                "kind": f"worker.{worker.state}",
                "sourceId": assignment.source,
                "turnId": turn,
                "message_id": identifier,
                "worker": worker.public(),
                **(
                    {"artifact": artifact, "text": worker.message}
                    if artifact
                    else {"reason": "uncertain", "code": "worker_failed"}
                ),
            }
        )
        if len(results) >= 16:
            break
    return results[::-1]
