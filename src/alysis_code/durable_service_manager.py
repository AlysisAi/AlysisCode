from __future__ import annotations

import errno
import hashlib
import ipaddress
import json
import math
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psutil

from .agent.scoped_access import ExecutionDirectoryIdentity
from .atomic_io import replace_file
from .background_runner import _apply_env_overrides
from .command_text import command_text
from .config import ConfigError
from .engine_program import engine_program
from .error_text import sanitize_optional_error_summary
from .execution_deadline import (
    MINIMUM_TOOL_START_SECONDS,
    DeadlineExhausted,
    DeadlineOperation,
    ExecutionDeadline,
    deadline_timeout_or_raise,
)
from .patient_wait import PatientLimit, ProgressWatch, process_tree_work
from .sandbox_runner import (
    _SENSITIVE_ENV_KEYS,
)
from .sandbox_settings import ShellSandboxSettings

SERVICE_SCHEMA_VERSION = 1
SERVICE_STDOUT_LOG = "stdout.log"
SERVICE_STDERR_LOG = "stderr.log"
SERVICE_METADATA = "service.json"
SERVICE_PREVIEW_READY = "preview-ready.json"
SERVICE_PREVIEW_TOKEN = "preview-token"
_STOP_TIMEOUT_S = 3.0
_KILL_TIMEOUT_S = 1.0
# A preview is a second engine process. On a busy computer it can start for much longer than
# the time it normally needs, and ending it only makes the next attempt start over.
_PREVIEW_START = PatientLimit(quiet_s=10, longest_s=120, busy_s=60)
# One look at the preview's address and one at who listens there.
_PROBE_TIMEOUT_S = 2.0


class ProcessOwnership(StrEnum):
    SESSION = "SESSION"
    DURABLE_SERVICE = "DURABLE_SERVICE"


class DurableServiceStatus(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    EXITED = "exited"
    FAILED = "failed"
    STOPPED = "stopped"
    STALE = "stale"
    UNKNOWN = "unknown"


class ReadinessStatus(StrEnum):
    READY = "ready"
    NOT_READY = "not_ready"
    FAILED = "failed"
    # The probe got no answer in time, which says nothing about the service.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DurableServiceStart:
    service_id: str
    payload: dict[str, Any]


class DurableServiceManager:
    def __init__(
        self,
        *,
        root: Path,
        state_dir: Path,
        settings: ShellSandboxSettings,
        session_id: str = "",
    ) -> None:
        self.root = root.resolve()
        # The conversation that starts the services. A later process of it can list and stop them.
        self.session_id = session_id
        self.state_dir = state_dir.resolve()
        self.settings = settings
        self._popens: dict[str, subprocess.Popen[bytes]] = {}

    def resolve_preview_access(self, requested: object = "auto") -> str:
        return _resolve_preview_access(
            requested,
            configured=getattr(self.settings, "preview_access", "auto"),
        )

    def start_preview(
        self,
        *,
        cwd: Path,
        access: str = "auto",
        port: int | None = None,
        execution_deadline: ExecutionDeadline | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> DurableServiceStart:
        """Start a constrained static preview using semantic network access.

        The conversation's running preview of the same folder is returned instead of a second one:
        it shows the files as they are now, and its address may be open already."""

        cwd_abs = cwd.resolve()
        try:
            cwd_abs.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"cwd escapes root: {cwd}") from exc
        if not cwd_abs.is_dir():
            raise ValueError(f"preview cwd is not a directory: {cwd}")
        if port is not None and (
            isinstance(port, bool) or not isinstance(port, int) or port <= 0 or port > 65535
        ):
            raise ValueError("preview port must be between 1 and 65535")
        effective_access = self.resolve_preview_access(access)
        running = self._running_preview(cwd_abs, effective_access, port)
        if running is not None:
            return running
        token = secrets.token_urlsafe(32) if effective_access == "lan" else None
        readiness_spec = normalize_readiness_spec(
            {
                "type": "preview_ready",
                "timeout_s": _PREVIEW_START.quiet_s,
                "interval_s": 0.1,
            }
        )

        def _preview_launch(service_id: str) -> dict[str, Any]:
            service_dir = self._service_dir(service_id)
            ready_path = service_dir / SERVICE_PREVIEW_READY
            token_path = service_dir / SERVICE_PREVIEW_TOKEN
            argv = [
                # Python loads nothing from the project, which may come from anywhere.
                *engine_program("alysis_code.preview_server", "--alysis-internal-preview-server"),
                "--root",
                os.fspath(cwd_abs),
                "--access",
                effective_access,
                "--ready-file",
                os.fspath(ready_path),
            ]
            if port is not None:
                argv.extend(["--port", str(port)])
            if token is not None:
                _write_private_text(token_path, token)
                argv.extend(["--token-file", os.fspath(token_path)])
            return {
                "backend": "host-preview",
                "popen_args": argv,
                "popen_cwd": self.root,
                "shell": False,
                "env": _safe_parent_env(),
            }

        return self._start_prepared(
            cleaned_cmd=f"alysis-workspace-preview:{effective_access}",
            cwd_abs=cwd_abs,
            readiness_spec=readiness_spec,
            launch_builder=_preview_launch,
            execution_deadline=execution_deadline,
            cancel_check=cancel_check,
            metadata_extra={
                "preview_access": effective_access,
                "preview_authentication_required": token is not None,
            },
            metadata_from_readiness=_preview_metadata_from_readiness,
        )

    def _running_preview(
        self, cwd: Path, access: str, port: int | None
    ) -> DurableServiceStart | None:
        for preview in self.started_previews():
            if not preview["running"] or preview["cwd"] != os.fspath(cwd):
                continue
            payload = self.status(preview["service_id"])
            if (
                payload["readiness"]["status"] == ReadinessStatus.READY.value
                and payload.get("preview_access") == access
                and port in {None, payload.get("preview_port")}
            ):
                payload["already_running"] = True
                return DurableServiceStart(service_id=preview["service_id"], payload=payload)
        return None

    def _start_prepared(
        self,
        *,
        cleaned_cmd: str,
        cwd_abs: Path,
        readiness_spec: dict[str, Any],
        launch_builder: Callable[[str], dict[str, Any]],
        execution_deadline: ExecutionDeadline | None = None,
        cancel_check: Callable[[], bool] | None = None,
        execution_directory: ExecutionDirectoryIdentity | None = None,
        metadata_extra: dict[str, Any] | None = None,
        metadata_from_readiness: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> DurableServiceStart:
        # This identity only refuses changed directories; it grants no authority.
        directory = execution_directory or ExecutionDirectoryIdentity.capture(str(cwd_abs))
        directory.check()
        if directory.path != str(cwd_abs):
            raise ConfigError("The execution directory does not match its approval.")
        if execution_deadline is not None:
            decision = execution_deadline.start_decision(
                DeadlineOperation.SHELL_BACKGROUND,
                minimum_remaining_seconds=MINIMUM_TOOL_START_SECONDS,
            )
            if not decision.allowed:
                raise DeadlineExhausted("Shared deadline prevents starting a new durable service")
        service_id = f"svc_{uuid.uuid4().hex[:16]}"
        service_dir = self._service_dir(service_id)
        service_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = service_dir / SERVICE_STDOUT_LOG
        stderr_path = service_dir / SERVICE_STDERR_LOG
        metadata_path = service_dir / SERVICE_METADATA
        try:
            launch = launch_builder(service_id)
            # Preparation shares the readiness deadline and may create a private
            # preview token, which must be removed even if launch is denied.
            deadline_timeout_or_raise(
                execution_deadline,
                None,
                operation="durable service launch",
            )
            started_at = time.time()
            with (
                stdout_path.open("ab", buffering=0) as stdout_fh,
                stderr_path.open("ab", buffering=0) as stderr_fh,
            ):
                directory.check()
                popen = subprocess.Popen(
                    launch["popen_args"],
                    shell=bool(launch["shell"]),
                    cwd=str(launch["popen_cwd"]),
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_fh,
                    stderr=stderr_fh,
                    env=launch["env"],
                    start_new_session=(os.name != "nt"),
                    creationflags=(
                        subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                        if os.name == "nt"
                        else 0
                    ),
                    close_fds=True,
                )
        except BaseException:
            self._safe_unlink(metadata_path)
            self._safe_unlink(service_dir / SERVICE_PREVIEW_READY)
            self._safe_unlink(service_dir / SERVICE_PREVIEW_TOKEN)
            raise

        self._popens[service_id] = popen
        metadata = {
            "schema_version": SERVICE_SCHEMA_VERSION,
            "service_id": service_id,
            "ownership": ProcessOwnership.DURABLE_SERVICE.value,
            "status": DurableServiceStatus.RUNNING.value,
            "pid": popen.pid,
            "pgid": _process_group_id(popen.pid),
            "pid_start_token": _pid_start_token(popen.pid),
            "started_at_wall": started_at,
            "session_id": self.session_id,
            "root": os.fspath(self.root),
            "cwd": os.fspath(cwd_abs),
            "execution_directory_identity": asdict(directory),
            "backend": str(launch["backend"]),
            "cmd_sha256": hashlib.sha256(cleaned_cmd.encode("utf-8")).hexdigest(),
            "readiness": readiness_spec,
            "stdout_log_path": os.fspath(stdout_path),
            "stderr_log_path": os.fspath(stderr_path),
        }
        metadata.update(metadata_extra or {})
        try:
            self._write_metadata(metadata)
            readiness_timeout = _PREVIEW_START.longest_s
            remaining_readiness_timeout = deadline_timeout_or_raise(
                execution_deadline,
                None,
                operation="durable service readiness",
            )
            if remaining_readiness_timeout is not None:
                readiness_timeout = min(readiness_timeout, remaining_readiness_timeout)
            readiness_payload = self._check_readiness(
                metadata=metadata,
                timeout_s=readiness_timeout,
                watch=ProgressWatch(_PREVIEW_START, lambda: process_tree_work(popen.pid)),
                cancel_check=cancel_check,
            )
            if execution_deadline is not None and execution_deadline.is_exhausted():
                readiness_payload = {
                    "type": readiness_spec["type"],
                    "status": ReadinessStatus.FAILED.value,
                    "detail": "shared deadline exhausted before service handoff",
                    "failure_category": "deadline",
                }
        except BaseException:
            try:
                self._terminate_loaded_metadata(metadata, remove_metadata=False)
            except OSError:
                pass  # Cleanup happened before its failing persistence attempt.
            finally:
                _terminate_popen_tree(popen, timeout_s=_STOP_TIMEOUT_S)
                self._safe_unlink(service_dir / SERVICE_PREVIEW_TOKEN)
            raise
        if readiness_payload["status"] != ReadinessStatus.READY.value:
            self._terminate_loaded_metadata(metadata, remove_metadata=False)
            status_payload = self.status(service_id)
            self._safe_unlink(service_dir / SERVICE_PREVIEW_TOKEN)
            status_payload.pop("access_url", None)
            status_payload["failure_category"] = "readiness_failed"
            status_payload["readiness"] = readiness_payload
            startup_error = _service_startup_error(stderr_path=stderr_path, stdout_path=stdout_path)
            if startup_error:
                status_payload["startup_error"] = startup_error
            return DurableServiceStart(service_id=service_id, payload=status_payload)
        try:
            if metadata_from_readiness is not None:
                metadata.update(metadata_from_readiness(readiness_payload))
                self._write_metadata(metadata)
        except BaseException:
            try:
                self._terminate_loaded_metadata(metadata, remove_metadata=False)
            except OSError:
                pass  # Preserve the original storage failure after cleanup.
            finally:
                _terminate_popen_tree(popen, timeout_s=_STOP_TIMEOUT_S)
                self._safe_unlink(service_dir / SERVICE_PREVIEW_TOKEN)
            raise
        payload = _metadata_public_payload(
            metadata,
            status=DurableServiceStatus.RUNNING.value,
            alive=True,
            identity_valid=True,
            readiness=readiness_payload,
        )
        return DurableServiceStart(
            service_id=service_id, payload=self._attach_preview_access_url(payload, metadata)
        )

    def status(self, service_id: str, *, timeout_s: float | None = None) -> dict[str, Any]:
        metadata = self._read_metadata(service_id)
        if metadata is None:
            return {
                "service_id": service_id,
                "ownership": ProcessOwnership.DURABLE_SERVICE.value,
                "status": DurableServiceStatus.UNKNOWN.value,
                "alive": False,
                "readiness": {
                    "type": "process_alive",
                    "status": ReadinessStatus.FAILED.value,
                    "detail": "metadata not found",
                },
                "failure_category": "unknown_service",
            }
        alive, identity_valid = self._metadata_process_alive(metadata)
        status = (
            DurableServiceStatus.RUNNING.value
            if alive
            else DurableServiceStatus.STALE.value
            if not identity_valid
            else DurableServiceStatus.EXITED.value
        )
        metadata["status"] = status
        self._write_metadata(metadata)
        readiness = self._check_readiness(
            metadata=metadata,
            timeout_s=(
                _readiness_timeout(dict(metadata.get("readiness") or {}))
                if timeout_s is None
                else max(0.0, timeout_s)
            ),
        )
        payload = _metadata_public_payload(
            metadata,
            status=status,
            alive=alive,
            identity_valid=identity_valid,
            readiness=readiness,
        )
        return self._attach_preview_access_url(payload, metadata)

    def stop(self, service_id: str) -> dict[str, Any]:
        metadata = self._read_metadata(service_id)
        if metadata is None:
            return {
                "service_id": service_id,
                "ownership": ProcessOwnership.DURABLE_SERVICE.value,
                "status": DurableServiceStatus.UNKNOWN.value,
                "stopped": False,
                "failure_category": "unknown_service",
            }
        alive, identity_valid = self._metadata_process_alive(metadata)
        if alive and not identity_valid and not metadata.get("cleanup_processes"):
            payload = _metadata_public_payload(
                metadata,
                status=DurableServiceStatus.STALE.value,
                alive=False,
                identity_valid=False,
                readiness={
                    "type": "process_alive",
                    "status": ReadinessStatus.FAILED.value,
                    "detail": "pid identity does not match durable service metadata",
                },
            )
            payload["stopped"] = False
            payload["failure_category"] = "stale_metadata_identity_mismatch"
            metadata["status"] = DurableServiceStatus.STALE.value
            self._write_metadata(metadata)
            return payload
        if alive or metadata.get("backend") == "docker" or metadata.get("cleanup_processes"):
            if not self._terminate_loaded_metadata(metadata, remove_metadata=True):
                payload = self.status(service_id)
                payload["stopped"] = False
                payload["failure_category"] = "service_cleanup_unverified"
                return payload
        else:
            self._remove_metadata(metadata)
        payload = _metadata_public_payload(
            metadata,
            status=DurableServiceStatus.STOPPED.value,
            alive=False,
            identity_valid=identity_valid,
            readiness={
                "type": str(dict(metadata.get("readiness") or {}).get("type") or "process_alive"),
                "status": ReadinessStatus.FAILED.value,
                "detail": "service stopped",
            },
        )
        payload["stopped"] = True
        return payload

    def recorded_preview_urls(self) -> tuple[str, ...]:
        """Read registered preview origins without probing or changing any service."""
        urls: list[str] = []
        for path in self.state_dir.glob(f"*/{SERVICE_METADATA}"):
            metadata = self._read_metadata(path.parent.name)
            if not metadata or metadata.get("backend") != "host-preview":
                continue
            registered = metadata.get("preview_urls")
            if not isinstance(registered, list):
                continue
            alive, identity_valid = self._metadata_process_alive(metadata)
            if alive and identity_valid:
                urls.extend(url for url in registered if isinstance(url, str))
        return tuple(urls)

    def started_previews(self) -> list[dict[str, Any]]:
        """The previews this conversation started and that nobody stopped, without probing them.

        A preview goes on when its engine ends, so those of an earlier engine count too."""
        service_ids = list(self._popens)
        if self.session_id:
            for path in sorted(self.state_dir.glob(f"*/{SERVICE_METADATA}")):
                metadata = self._read_metadata(path.parent.name)
                if metadata and metadata.get("session_id") == self.session_id:
                    service_ids.append(path.parent.name)
        previews: list[dict[str, Any]] = []
        for service_id in dict.fromkeys(service_ids):
            metadata = self._read_metadata(service_id)
            if metadata is None or not metadata.get("preview_url"):
                continue
            popen = self._popens.get(service_id)
            previews.append(
                {
                    "service_id": service_id,
                    "cwd": str(metadata.get("cwd") or ""),
                    # Only the process that started a preview learns how it ended.
                    "running": all(self._metadata_process_alive(metadata))
                    if popen is None
                    else popen.poll() is None,
                    "exit_code": None if popen is None else popen.poll(),
                    "started_at_wall": metadata.get("started_at_wall"),
                    # An address with a sign-in is of no use without its secret.
                    "address": None
                    if metadata.get("preview_authentication_required")
                    else str(metadata["preview_url"]),
                }
            )
        return previews

    def is_running(self, service_id: str) -> bool:
        """Read process identity and liveness without refreshing readiness or metadata."""
        metadata = self._read_metadata(service_id)
        return bool(metadata and all(self._metadata_process_alive(metadata)))

    def list_active(self) -> list[dict[str, Any]]:
        if not self.state_dir.exists():
            return []
        services: list[dict[str, Any]] = []
        for metadata_path in sorted(self.state_dir.glob(f"*/{SERVICE_METADATA}")):
            service_id = metadata_path.parent.name
            payload = self.status(service_id)
            if payload.get("status") == DurableServiceStatus.RUNNING.value or payload.get(
                "cleanup_pending"
            ):
                services.append(payload)
        return services

    def _check_readiness(
        self,
        *,
        metadata: dict[str, Any],
        timeout_s: float,
        watch: ProgressWatch | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        readiness = dict(metadata.get("readiness") or {})
        readiness_type = str(readiness.get("type") or "process_alive")
        if readiness_type != "preview_ready":
            # Only previews start now. A service an earlier version started keeps its
            # stored probe, but only its process can still be checked.
            alive, identity_valid = self._metadata_process_alive(metadata)
            ready = alive and identity_valid
            return {
                "type": "process_alive",
                "status": (ReadinessStatus.READY if ready else ReadinessStatus.FAILED).value,
                "strength": "process_alive",
                "endpoint_owned": False,
                "detail": "process is alive" if ready else "process is not alive",
            }
        deadline = time.monotonic() + max(0.0, timeout_s)
        interval_s = max(0.02, min(float(readiness.get("interval_s") or 0.1), 1.0))
        service_id = str(metadata.get("service_id") or "")
        ready_path = self._service_dir(service_id) / SERVICE_PREVIEW_READY
        while True:
            if cancel_check is not None and cancel_check():
                return {
                    "type": readiness_type,
                    "status": ReadinessStatus.FAILED.value,
                    "detail": "stopped before it was ready",
                }
            answered = True
            alive, identity_valid = self._metadata_process_alive(metadata)
            if not alive or not identity_valid:
                return {
                    "type": readiness_type,
                    "status": ReadinessStatus.FAILED.value,
                    "detail": "process is not alive",
                }
            try:
                ready = _read_preview_ready(
                    ready_path,
                    expected_access=str(metadata.get("preview_access") or ""),
                )
            except (OSError, ValueError) as exc:
                last_detail = str(exc)
            else:
                host = str(ready["probe_host"])
                port = int(ready["port"])
                try:
                    with socket.create_connection((host, port), timeout=_PROBE_TIMEOUT_S) as conn:
                        ownership = _endpoint_ownership(
                            metadata,
                            peer=conn.getpeername(),
                            timeout_s=max(_PROBE_TIMEOUT_S, deadline - time.monotonic()),
                        )
                        if not ownership["endpoint_owned"]:
                            raise OSError(ownership["detail"])
                        return {
                            "type": readiness_type,
                            "status": ReadinessStatus.READY.value,
                            "host": host,
                            "port": port,
                            "preview_urls": list(ready["preview_urls"]),
                            "access": str(ready["access"]),
                            "runtime": str(ready["runtime"]),
                            "authentication_required": bool(ready["authentication_required"]),
                            "detail": "preview server reported ready and accepted TCP",
                            **ownership,
                        }
                except OSError as exc:
                    answered = not isinstance(exc, TimeoutError)
                    last_detail = str(exc)
            stuck = watch.verdict() if watch is not None else None
            if time.monotonic() >= deadline or stuck is not None:
                return {
                    "type": readiness_type,
                    "status": (
                        ReadinessStatus.FAILED if answered else ReadinessStatus.UNKNOWN
                    ).value,
                    "detail": f"{last_detail}; {stuck}" if stuck else last_detail,
                }
            time.sleep(min(interval_s, max(0.0, deadline - time.monotonic())))

    def _metadata_process_alive(self, metadata: dict[str, Any]) -> tuple[bool, bool]:
        pid = int(metadata.get("pid") or 0)
        if pid <= 0:
            return False, False
        expected_token = str(metadata.get("pid_start_token") or "")
        popen = self._popens.get(str(metadata.get("service_id") or ""))
        if popen is not None and popen.poll() is not None:
            return False, True
        if expected_token:
            current_token = _pid_start_token(pid)
            if current_token != expected_token:
                return _pid_exists(pid), False
        elif popen is None:
            # Historical metadata without identity is inspectable but cannot
            # authorize termination of a PID that may now belong to someone else.
            return _pid_exists(pid), False
        return _pid_exists(pid), True

    def _terminate_loaded_metadata(
        self,
        metadata: dict[str, Any],
        *,
        remove_metadata: bool,
    ) -> bool:
        service_id = str(metadata.get("service_id") or "")
        alive, identity_valid = self._metadata_process_alive(metadata)
        if alive and not identity_valid and not metadata.get("cleanup_processes"):
            return False
        popen = self._popens.get(service_id)
        cleanup_verified = True
        # Versions before the Docker sandbox was removed could start a service in a
        # container; stopping one left running from such a version removes its container.
        if str(metadata.get("backend") or "") == "docker" and metadata.get("container_name"):
            container = _owned_container_snapshot(metadata, timeout_s=2.0)
            cleanup_verified = False
            if container is not None and (docker := shutil.which("docker")):
                try:
                    removed = subprocess.run(
                        [docker, "rm", "--force", str(container["id"])],
                        cwd=os.fspath(self.root),
                        env=_safe_parent_env(),
                        capture_output=True,
                        timeout=_STOP_TIMEOUT_S,
                        check=False,
                    )
                    cleanup_verified = removed.returncode == 0
                except (OSError, subprocess.SubprocessError):
                    pass
        if alive or metadata.get("cleanup_processes"):
            processes_stopped = _terminate_owned_process_tree(
                metadata,
                timeout_s=_STOP_TIMEOUT_S,
                include_leader=alive and identity_valid,
                persist_metadata=self._write_metadata,
            )
            if popen is not None:
                with _ignore_timeout():
                    popen.wait(timeout=_KILL_TIMEOUT_S)
            cleanup_verified = cleanup_verified and processes_stopped
        metadata["status"] = (
            DurableServiceStatus.STOPPED.value
            if cleanup_verified
            else DurableServiceStatus.UNKNOWN.value
        )
        metadata["cleanup_pending"] = not cleanup_verified
        if remove_metadata and cleanup_verified:
            self._remove_metadata(metadata)
        else:
            self._write_metadata(metadata)
        return cleanup_verified

    def _read_metadata(self, service_id: str) -> dict[str, Any] | None:
        normalized = _normalize_service_id(service_id)
        if not normalized:
            return None
        path = self._service_dir(normalized) / SERVICE_METADATA
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        if raw.get("service_id") != normalized:
            return None
        if raw.get("ownership") != ProcessOwnership.DURABLE_SERVICE.value:
            return None
        if Path(str(raw.get("root") or "")).resolve() != self.root:
            return None
        return raw

    def _write_metadata(self, metadata: dict[str, Any]) -> None:
        service_id = str(metadata.get("service_id") or "")
        service_dir = self._service_dir(service_id)
        service_dir.mkdir(parents=True, exist_ok=True)
        path = service_dir / SERVICE_METADATA
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        temporary.write_text(
            json.dumps(_sanitize_metadata(metadata), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        replace_file(temporary, path)

    def _remove_metadata(self, metadata: dict[str, Any]) -> None:
        service_id = str(metadata.get("service_id") or "")
        service_dir = self._service_dir(service_id)
        self._safe_unlink(service_dir / SERVICE_METADATA)
        self._safe_unlink(service_dir / SERVICE_PREVIEW_READY)
        self._safe_unlink(service_dir / SERVICE_PREVIEW_TOKEN)

    def _attach_preview_access_url(
        self,
        payload: dict[str, Any],
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        preview_url = str(payload.get("preview_url") or "").strip()
        if not preview_url:
            return payload
        if not bool(metadata.get("preview_authentication_required")):
            payload["access_url"] = preview_url
            return payload
        service_id = str(metadata.get("service_id") or "")
        try:
            token = (
                (self._service_dir(service_id) / SERVICE_PREVIEW_TOKEN)
                .read_text(encoding="utf-8")
                .strip()
            )
        except OSError:
            return payload
        if token:
            payload["access_url"] = _url_with_preview_token(preview_url, token)
        return payload

    def _service_dir(self, service_id: str) -> Path:
        normalized = _normalize_service_id(service_id)
        if not normalized:
            raise ValueError("invalid service_id")
        return self.state_dir / normalized

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            return


def normalize_readiness_spec(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not raw:
        return {"type": "process_alive", "timeout_s": 1.0, "interval_s": 0.1}
    if not isinstance(raw, dict):
        return {"type": "process_alive", "timeout_s": 1.0, "interval_s": 0.1}
    readiness_type = str(raw.get("type") or "process_alive").strip().lower()
    out: dict[str, Any] = {
        "type": readiness_type,
        "timeout_s": _bounded_float(raw.get("timeout_s"), default=5.0, low=0.0, high=30.0),
        "interval_s": _bounded_float(raw.get("interval_s"), default=0.1, low=0.02, high=2.0),
    }
    return out


def _resolve_preview_access(requested: object, *, configured: object) -> str:
    requested_value = str(requested or "auto").strip().lower()
    configured_value = str(configured or "auto").strip().lower()
    allowed = {"auto", "local", "lan"}
    if requested_value not in allowed:
        raise ValueError(f"preview access must be one of: {', '.join(sorted(allowed))}")
    if configured_value not in allowed:
        configured_value = "auto"
    effective = configured_value if requested_value == "auto" else requested_value
    # Auto is deliberately semantic. The current runtime policy selects a local
    # preview, while keeping the tool contract stable for future remote runtimes.
    return "local" if effective == "auto" else effective


def _host_resolves_only_to_loopback(host: str) -> bool:
    cleaned = str(host or "").strip()
    if not cleaned:
        return False
    try:
        addresses = socket.getaddrinfo(
            cleaned,
            None,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
        )
    except OSError:
        return False
    resolved: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for candidate in addresses:
        raw_address = str(candidate[4][0]).split("%", 1)[0]
        try:
            resolved.append(ipaddress.ip_address(raw_address))
        except ValueError:
            return False
    return bool(resolved) and all(address.is_loopback for address in resolved)


def _preview_metadata_from_readiness(readiness: dict[str, Any]) -> dict[str, Any]:
    urls = [str(item) for item in readiness.get("preview_urls") or [] if str(item).strip()]
    if not urls:
        raise ValueError("preview readiness did not provide a reachable URL")
    return {
        "preview_url": urls[0],
        "preview_urls": urls,
        "preview_port": int(readiness.get("port") or 0),
        "preview_runtime": str(readiness.get("runtime") or "unknown"),
    }


def _read_preview_ready(path: Path, *, expected_access: str) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise OSError("preview readiness file has not been created") from exc
    except json.JSONDecodeError as exc:
        raise ValueError("preview readiness file is invalid JSON") from exc
    if not isinstance(raw, dict):
        raise ValueError("preview readiness payload must be an object")
    access = str(raw.get("access") or "").strip().lower()
    if access not in {"local", "lan"} or access != expected_access:
        raise ValueError("preview readiness access does not match the requested policy")
    try:
        port = int(raw.get("port") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("preview readiness port is invalid") from exc
    if port <= 0 or port > 65535:
        raise ValueError("preview readiness port is out of range")
    probe_host = str(raw.get("probe_host") or "").strip()
    if not probe_host or not _host_resolves_only_to_loopback(probe_host):
        raise ValueError("preview readiness probe host must resolve only to loopback")
    authentication_required = bool(raw.get("authentication_required"))
    if authentication_required != (access == "lan"):
        raise ValueError("preview readiness authentication does not match the access policy")
    urls: list[str] = []
    for candidate in raw.get("preview_urls") or []:
        value = str(candidate or "").strip()
        parsed = urlsplit(value)
        try:
            parsed_port = parsed.port
        except ValueError:
            continue
        if parsed.scheme != "http" or not parsed.hostname or parsed_port != port:
            continue
        urls.append(value)
    if not urls:
        raise ValueError("preview readiness URLs are invalid")
    return {
        "access": access,
        "port": port,
        "probe_host": probe_host,
        "preview_urls": list(dict.fromkeys(urls)),
        "runtime": str(raw.get("runtime") or "unknown"),
        "authentication_required": authentication_required,
    }


def _write_private_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(value)
            handle.write("\n")
    except BaseException:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        raise


def _url_with_preview_token(url: str, token: str) -> str:
    parsed = urlsplit(url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query = [(key, value) for key, value in query if key != "alysis_token"]
    query.append(("alysis_token", token))
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
    )


def _readiness_timeout(readiness: dict[str, Any]) -> float:
    return _bounded_float(readiness.get("timeout_s"), default=5.0, low=0.0, high=30.0)


def _bounded_float(value: Any, *, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _safe_parent_env() -> dict[str, str]:
    blocked = {key.upper() for key in _SENSITIVE_ENV_KEYS}
    return _apply_env_overrides(
        {key: value for key, value in os.environ.items() if key.upper() not in blocked},
        None,
    )


def _service_startup_error(*, stderr_path: Path, stdout_path: Path) -> str | None:
    for path in (stderr_path, stdout_path):
        try:
            raw = path.read_bytes()[-16_384:]
        except OSError:
            continue
        text = raw.decode("utf-8", errors="replace").strip()
        summary = sanitize_optional_error_summary(text, max_chars=1000)
        if summary:
            return summary
    return None


def _normalize_service_id(service_id: str) -> str:
    cleaned = str(service_id or "").strip()
    if not cleaned or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_" for ch in cleaned):
        return ""
    return cleaned


def _metadata_public_payload(
    metadata: dict[str, Any],
    *,
    status: str,
    alive: bool,
    identity_valid: bool,
    readiness: dict[str, Any],
) -> dict[str, Any]:
    payload = {
        "service_id": metadata.get("service_id"),
        "ownership": metadata.get("ownership") or ProcessOwnership.DURABLE_SERVICE.value,
        "status": status,
        "alive": bool(alive),
        "identity_valid": bool(identity_valid),
        "pid": metadata.get("pid"),
        "pgid": metadata.get("pgid"),
        "backend": metadata.get("backend"),
        "cleanup_pending": bool(metadata.get("cleanup_pending")),
        "readiness": readiness,
        "start_timestamp": metadata.get("started_at_wall"),
        "stdout_log_path": metadata.get("stdout_log_path"),
        "stderr_log_path": metadata.get("stderr_log_path"),
        "log_paths": {
            "stdout": metadata.get("stdout_log_path"),
            "stderr": metadata.get("stderr_log_path"),
        },
        "failure_category": None
        if status == DurableServiceStatus.RUNNING.value
        and readiness.get("status") == ReadinessStatus.READY.value
        else "readiness_unknown"
        if readiness.get("status") == ReadinessStatus.UNKNOWN.value
        else "service_not_ready",
    }
    preview_url = str(metadata.get("preview_url") or "").strip()
    if preview_url:
        payload["preview_url"] = preview_url
    preview_urls = [str(item) for item in metadata.get("preview_urls") or [] if str(item).strip()]
    if preview_urls:
        payload["preview_urls"] = preview_urls
    preview_access = str(metadata.get("preview_access") or "").strip()
    if preview_access:
        payload["preview_access"] = preview_access
        payload["authentication_required"] = bool(metadata.get("preview_authentication_required"))
        payload["preview_runtime"] = str(metadata.get("preview_runtime") or "unknown")
        payload["preview_port"] = int(metadata.get("preview_port") or 0)
    return payload


def _sanitize_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    allowed_keys = {
        "schema_version",
        "service_id",
        "ownership",
        "status",
        "pid",
        "pgid",
        "pid_start_token",
        "started_at_wall",
        "session_id",
        "root",
        "cwd",
        "execution_directory_identity",
        "backend",
        "container_name",
        "container_id",
        "cmd_sha256",
        "readiness",
        "stdout_log_path",
        "stderr_log_path",
        "preview_url",
        "preview_urls",
        "preview_access",
        "preview_authentication_required",
        "preview_port",
        "preview_runtime",
        "cleanup_pending",
        "cleanup_processes",
    }
    return {key: metadata[key] for key in sorted(allowed_keys) if key in metadata}


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - exercised on Windows
        # ``os.kill(pid, 0)`` is not a non-mutating existence probe on Windows:
        # CPython implements unsupported signals through TerminateProcess, so it
        # can kill the service while it is still starting. Query its exit status
        # through a read-only process handle instead.
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        get_exit_code_process = kernel32.GetExitCodeProcess
        get_exit_code_process.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        get_exit_code_process.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        handle = open_process(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            if not get_exit_code_process(handle, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == still_active
        finally:
            close_handle(handle)
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno == errno.EPERM
    return True


def _pid_start_token(pid: int) -> str | None:
    if not Path("/proc/self/stat").exists():
        try:
            return f"process:{psutil.Process(pid).create_time():.6f}"
        except (psutil.Error, OSError):
            return None
    stat_path = Path("/proc") / str(pid) / "stat"
    try:
        text = stat_path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        after_comm = text.rsplit(") ", 1)[1]
        fields = after_comm.split()
        return f"linux:{fields[19]}"
    except (IndexError, ValueError):
        return None


def _endpoint_ownership(
    metadata: dict[str, Any],
    *,
    peer: tuple[Any, ...] | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Associate a reachable endpoint with this launch, never just a live PID.

    Missing OS visibility is not proof. Global listeners are checked as well as
    descendants, so a shared/reused port with an unrelated owner is ambiguous.
    """
    rejected = {"endpoint_owned": False, "strength": "unverified"}
    pid = int(metadata.get("pid") or 0)
    token = str(metadata.get("pid_start_token") or "")
    if not token or _pid_start_token(pid) != token:
        return {**rejected, "detail": "service process identity cannot be verified"}
    try:
        process = psutil.Process(pid)
        owned = {item.pid: item for item in [process, *process.children(recursive=True)]}
        if sys.platform == "darwin":
            connections = _macos_tcp_listeners(timeout_s)
        else:
            connections = psutil.net_connections(kind="tcp")
        matches = []
        for connection in connections:
            if connection.type != socket.SOCK_STREAM:
                continue
            if connection.status != psutil.CONN_LISTEN or not connection.laddr or peer is None:
                continue
            if int(connection.laddr.port) != int(peer[1]):
                continue
            address = ipaddress.ip_address(str(connection.laddr.ip).split("%", 1)[0])
            target = ipaddress.ip_address(str(peer[0]).split("%", 1)[0])
            if address != target and not address.is_unspecified:
                continue
            if address.version != target.version:
                continue
            matches.append(connection)
        if not matches:
            return {**rejected, "detail": "no owned listener was visible for the endpoint"}
        if any(item.pid not in owned for item in matches):
            return {
                **rejected,
                "detail": "endpoint is occupied by an unrelated or unidentifiable listener",
            }
        # Recheck cached Process identities after enumeration to reject PID reuse
        # or a launcher exiting during the observation.
        if not process.is_running() or _pid_start_token(pid) != token:
            return {**rejected, "detail": "service identity changed during readiness probe"}
        for connection in matches:
            owner = owned[connection.pid]
            if not owner.is_running():
                return {**rejected, "detail": "listener exited during readiness probe"}
        return {
            "endpoint_owned": True,
            "strength": "owned_endpoint",
            "listener_pids": sorted({item.pid for item in matches}),
            "detail": "endpoint listener belongs to the launched service",
        }
    except subprocess.TimeoutExpired:
        raise TimeoutError("the list of listening programs was not read in time") from None
    except (
        psutil.Error,
        OSError,
        ValueError,
        NotImplementedError,
        subprocess.SubprocessError,
    ) as exc:
        return {**rejected, "detail": f"endpoint ownership unavailable: {type(exc).__name__}"}


def _macos_tcp_listeners(timeout_s: float) -> list[Any]:
    """Read Darwin's system-wide PCB table without privileged process inspection.

    psutil's global scan requires root on macOS. The system netstat reads the
    kernel table, including unrelated listeners and their owning PIDs. Unknown
    output is an error, never an empty or partially trusted ownership result.
    Where macOS gives this program no table at all, the user's processes are asked.
    """
    started = time.monotonic()
    result = subprocess.run(
        ["/usr/sbin/netstat", "-anv", "-p", "tcp"],
        capture_output=True,
        **command_text(),
        check=True,
        timeout=max(0.01, timeout_s),
        env={**os.environ, "LC_ALL": "C"},
    )
    if not result.stdout.strip():
        # What a program without a developer's signature gets, and whatever it starts.
        return _own_processes_tcp_listeners(timeout_s - (time.monotonic() - started))
    return _parse_macos_tcp_listeners(result.stdout)


def _own_processes_tcp_listeners(timeout_s: float) -> list[Any]:
    """The listeners of every process of this user, as each process reports them.

    macOS shows a process's sockets to its own user only. A listener of another user can't
    be mistaken for ours: the kernel refuses to bind an address and port that overlap with
    those of another user's socket, except for root. A process of this user that can't be
    read leaves the answer open, so it is an error.
    """
    deadline = time.monotonic() + timeout_s
    user = os.geteuid()
    listeners: list[Any] = []
    for process in psutil.process_iter():
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired("listening programs", timeout_s)
        try:
            connections = process.net_connections(kind="tcp")
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            try:
                if process.uids().effective == user:
                    raise
            except psutil.NoSuchProcess:
                pass
            continue
        for connection in connections:
            if connection.status != psutil.CONN_LISTEN or not connection.laddr:
                continue
            address, port = connection.laddr
            # An IPv6 wildcard usually takes IPv4 connections too, as netstat's tcp46 says.
            addresses = ["0.0.0.0", "::"] if address == "::" else [address]
            listeners.extend(
                SimpleNamespace(
                    type=socket.SOCK_STREAM,
                    status=psutil.CONN_LISTEN,
                    laddr=SimpleNamespace(ip=ip, port=port),
                    pid=process.pid,
                )
                for ip in addresses
            )
    return listeners


def _parse_macos_tcp_listeners(output: str) -> list[Any]:
    columns: list[str] | None = None
    listeners: list[Any] = []
    for line in output.splitlines():
        if line.startswith("Proto "):
            columns = (
                line.replace("Local Address", "local").replace("Foreign Address", "foreign").split()
            )
            if not {"local", "(state)"} <= set(columns) or not (
                {"pid", "process:pid"} & set(columns)
            ):
                raise ValueError("Unknown macOS listener table header")
            continue
        if not line.startswith(("tcp4 ", "tcp6 ", "tcp46 ")):
            continue
        if columns is None:
            raise ValueError("Missing macOS listener table header")
        fields = line.split()
        pid_column = "process:pid" if "process:pid" in columns else "pid"
        pid_index = columns.index(pid_column)
        # The process name may itself contain spaces; all surrounding fields
        # are scalar. Fold only that column before indexing by the header.
        if pid_column == "process:pid":
            tail = len(columns) - pid_index - 1
            end = len(fields) - tail if tail else len(fields)
            fields[pid_index:end] = [" ".join(fields[pid_index:end])]
        if len(fields) != len(columns):
            raise ValueError("Malformed macOS listener table row")
        if fields[columns.index("(state)")] != "LISTEN":
            continue
        address, port = fields[columns.index("local")].rsplit(".", 1)
        addresses = [address]
        if address == "*":
            # Darwin labels dual-stack listeners tcp46 and prints one IPv4
            # wildcard row. It can accept both families and must participate in
            # either ownership check, including unrelated-owner rejection.
            addresses = {
                "tcp4": ["0.0.0.0"],
                "tcp6": ["::"],
                "tcp46": ["0.0.0.0", "::"],
            }[fields[0]]
        owner_pid = int(fields[pid_index].rsplit(":", 1)[-1])
        listeners.extend(
            SimpleNamespace(
                type=socket.SOCK_STREAM,
                status=psutil.CONN_LISTEN,
                laddr=SimpleNamespace(ip=address, port=int(port)),
                pid=owner_pid if owner_pid > 0 else None,
            )
            for address in addresses
        )
    if columns is None:
        raise ValueError("Missing macOS listener table")
    return listeners


def _owned_container_snapshot(
    metadata: dict[str, Any], *, timeout_s: float
) -> dict[str, Any] | None:
    docker = shutil.which("docker")
    container_name = str(metadata.get("container_name") or "")
    if not docker or not container_name:
        return None
    template = (
        '{"id":{{json .Id}},"running":{{json .State.Running}},'
        '"ports":{{json .NetworkSettings.Ports}},'
        '"networks":{{json .NetworkSettings.Networks}},'
        '"service":{{json (index .Config.Labels "alysis.service_id")}}}'
    )
    try:
        inspected = subprocess.run(
            [docker, "inspect", "--format", template, container_name],
            capture_output=True,
            **command_text(),
            timeout=max(0.01, timeout_s),
            check=False,
        )
        if inspected.returncode != 0:
            return None
        container = json.loads(inspected.stdout)
        if not isinstance(container, dict) or container.get("service") != metadata.get(
            "service_id"
        ):
            return None
        if not container.get("id"):
            return None
        if metadata.get("container_id") and metadata["container_id"] != container["id"]:
            return None
        return container
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None


def _terminate_owned_process_tree(
    metadata: dict[str, Any],
    *,
    timeout_s: float,
    include_leader: bool,
    persist_metadata: Callable[[dict[str, Any]], None],
) -> bool:
    """Persist owned identities before signalling, including across cleanup retries."""
    identities: dict[tuple[int, float], dict[str, Any]] = {}
    for record in metadata.get("cleanup_processes") or []:
        if not isinstance(record, dict):
            return False
        pid, created = record.get("pid"), record.get("create_time")
        if (
            type(pid) is not int
            or pid <= 0
            or type(created) not in {float, int}
            or not math.isfinite(created)
            or created <= 0
        ):
            return False
        identities[(pid, float(created))] = {"pid": pid, "create_time": float(created)}

    roots: list[psutil.Process] = []
    unresolved: dict[tuple[int, float], dict[str, Any]] = {}
    for identity, record in identities.items():
        try:
            process = psutil.Process(identity[0])
            if process.create_time() == identity[1] and process.is_running():
                roots.append(process)
            # A different creation time proves that the original owned process
            # exited. Its replacement is never signalled or adopted.
        except psutil.NoSuchProcess:
            pass
        except psutil.Error:
            unresolved[identity] = record
    if include_leader:
        pid = int(metadata.get("pid") or 0)
        try:
            leader = psutil.Process(pid)
            if _pid_start_token(pid) != metadata.get("pid_start_token"):
                return False
            if leader.is_running():
                roots.append(leader)
        except psutil.NoSuchProcess:
            pass
        except psutil.Error:
            return False

    owned: dict[tuple[int, float], psutil.Process] = {}
    try:
        for root in roots:
            try:
                descendants = root.children(recursive=True)
            except psutil.NoSuchProcess:
                descendants = []
            for process in [root, *descendants]:
                try:
                    if process.is_running():
                        owned[(process.pid, process.create_time())] = process
                except psutil.NoSuchProcess:
                    pass
    except psutil.Error:
        # Do not stop a parent when its descendants could not be inventoried:
        # losing that parent would make safe discovery on a retry impossible.
        return False

    records = {identity: {"pid": identity[0], "create_time": identity[1]} for identity in owned}
    process_identities = {id(process): identity for identity, process in owned.items()}
    metadata["cleanup_processes"] = list({**unresolved, **records}.values())
    metadata["cleanup_pending"] = True
    persist_metadata(metadata)
    processes = list(owned.values())
    for process in reversed(processes):
        try:
            process.terminate()
        except psutil.Error:
            pass  # The waits below must establish termination, not the signal.
    pending = _wait_for_processes(processes, timeout_s)
    for process in pending:
        try:
            process.kill()
        except psutil.Error:
            pass
    for process in _wait_for_processes(pending, _KILL_TIMEOUT_S):
        try:
            if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
                continue
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            pass
        identity = process_identities[id(process)]
        unresolved[identity] = records[identity]
    metadata["cleanup_processes"] = list(unresolved.values())
    return not unresolved


def _wait_for_processes(processes: list[psutil.Process], timeout_s: float) -> list[psutil.Process]:
    """The processes not known to be gone after ``timeout_s``: all of them when unsure."""
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            return psutil.wait_procs(processes, timeout=remaining)[1]
        except psutil.Error:
            return processes
        except OSError as exc:
            # Linux answers EINVAL about a process that ends while it is looked
            # up, which psutil does not expect. The next look finds it gone.
            if exc.errno != errno.EINVAL or not remaining:
                return processes


def _process_group_id(pid: int) -> int | None:
    if os.name == "nt":
        return None
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def _terminate_popen_tree(popen: subprocess.Popen[bytes], *, timeout_s: float) -> None:
    if popen.poll() is not None:
        return
    if os.name == "nt":  # pragma: no cover - exercised on Windows
        _terminate_windows_process_tree(pid=popen.pid, timeout_s=timeout_s)
    else:
        pgid = _process_group_id(popen.pid)
        if pgid is not None:
            with _ignore_process_lookup():
                os.killpg(pgid, signal.SIGTERM)
        else:
            with _ignore_process_lookup():
                popen.terminate()
    try:
        popen.wait(timeout=timeout_s)
        return
    except subprocess.TimeoutExpired:
        pass
    if os.name == "nt":  # pragma: no cover - exercised on Windows
        _terminate_windows_process_tree(pid=popen.pid, timeout_s=_KILL_TIMEOUT_S)
    else:
        pgid = _process_group_id(popen.pid)
        if pgid is not None:
            with _ignore_process_lookup():
                os.killpg(pgid, signal.SIGKILL)
        else:
            with _ignore_process_lookup():
                popen.kill()
    with _ignore_timeout():
        popen.wait(timeout=_KILL_TIMEOUT_S)


def _process_tree_order(
    root: int, children_by_parent: dict[int, list[int]], started: Callable[[int], int | None]
) -> list[int]:
    """``root`` and every process it started, parents before their children.

    Windows keeps a process's parent id after that parent has ended and gives the id to a
    new process, so parent ids can point at a process that started later, or form a circle.
    A process that started before ``root`` or before its listed parent was not started by
    it, and each process is visited once."""
    ordered: list[int] = []
    seen = {root}
    pending = [(root, started(root))]
    while pending:
        current, current_start = pending.pop()
        ordered.append(current)
        for child in children_by_parent.get(current, ()):
            if child in seen:
                continue
            seen.add(child)
            child_start = started(child)
            if (
                current_start is not None
                and child_start is not None
                and child_start < current_start
            ):
                continue
            pending.append((child, child_start))
    return ordered


def _terminate_windows_process_tree(*, pid: int, timeout_s: float) -> None:
    if pid <= 0:
        return
    _ = timeout_s
    import ctypes
    from ctypes import wintypes

    th32cs_snapprocess = 0x00000002
    process_terminate = 0x0001
    process_query_limited_information = 0x1000
    invalid_handle_value = ctypes.c_void_p(-1).value

    class ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_snapshot = kernel32.CreateToolhelp32Snapshot
    create_snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    create_snapshot.restype = wintypes.HANDLE
    process_first = kernel32.Process32FirstW
    process_first.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    process_first.restype = wintypes.BOOL
    process_next = kernel32.Process32NextW
    process_next.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    process_next.restype = wintypes.BOOL
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    terminate_process = kernel32.TerminateProcess
    terminate_process.argtypes = [wintypes.HANDLE, wintypes.UINT]
    terminate_process.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    get_process_times = kernel32.GetProcessTimes
    get_process_times.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4]
    get_process_times.restype = wintypes.BOOL

    def started(target_pid: int) -> int | None:
        handle = open_process(process_query_limited_information, False, target_pid)
        if not handle:
            return None
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not get_process_times(handle, *(ctypes.byref(t) for t in times)):
                return None
            return (int(times[0].dwHighDateTime) << 32) | int(times[0].dwLowDateTime)
        finally:
            close_handle(handle)

    children_by_parent: dict[int, list[int]] = {}
    snapshot = create_snapshot(th32cs_snapprocess, 0)
    if snapshot and snapshot != invalid_handle_value:
        try:
            entry = ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(entry)
            if process_first(snapshot, ctypes.byref(entry)):
                while True:
                    child_pid = int(entry.th32ProcessID)
                    parent_pid = int(entry.th32ParentProcessID)
                    children_by_parent.setdefault(parent_pid, []).append(child_pid)
                    if not process_next(snapshot, ctypes.byref(entry)):
                        break
        finally:
            close_handle(snapshot)

    for target_pid in reversed(_process_tree_order(pid, children_by_parent, started)):
        handle = open_process(process_terminate, False, target_pid)
        if not handle:
            continue
        try:
            terminate_process(handle, 1)
        finally:
            close_handle(handle)


class _ignore_process_lookup:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return isinstance(exc, ProcessLookupError)


class _ignore_timeout:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return isinstance(exc, subprocess.TimeoutExpired)
