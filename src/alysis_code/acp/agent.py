"""``alysis acp``: the engine as an Agent Client Protocol agent over stdio.

The ACP host writes JSON-RPC 2.0 messages, one per line, to stdin and reads the agent's on
stdout. Underneath, this process runs the engine's IDE bridge (``ide/stdio_bridge.py``) in
memory and calls its methods, so an ACP session is an ordinary engine session: the same tools,
approvals, sandbox, cancellation and redaction as the desktop app and the editors.

ACP                                   engine (IDE protocol v1)
initialize                            capabilities of this agent
session/new {cwd, mcpServers}         session.create (the servers are added for that session only)
session/prompt                        chat.send; the reply waits for the job to end
session/update (agent -> host)        message, reasoning and tool events
session/request_permission (a -> h)   an approval prompt; the answer goes to approval.respond
session/cancel                        session.cancel for the running job
session/set_mode                      session.setMode (default = review, auto, read_only)
session/set_config_option             "mode": session.setMode; "model": session.setModel

The mode is offered twice: as ``modes`` for hosts that predate config options, and as the
first config option for hosts that use config options only, as the protocol asks.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import queue
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import redirect_stdout, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from .. import __version__
from ..agent.tool_discovery import FALLBACK_UP_FRONT_SCHEMA_CHARS
from .errors import (
    INTERNAL_ERROR,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    AcpError,
    invalid_params,
)
from .mcp_servers import resolve_acp_mcp_servers
from .prompt import PROMPT_IMAGE_TYPES, PromptImage, read_prompt
from .updates import SessionUpdates, permission_tool_call

ACP_PROTOCOL_VERSION = 1
MAX_LINE_CHARS = 8 * 1024 * 1024
# How long the engine waits for the person's answer to an approval. ACP hosts show the request
# and wait for a person, who may be away for a while; the engine then denies it.
APPROVAL_TIMEOUT_S = 15 * 60
# How often a running turn's job is checked when no event has arrived for it.
JOB_POLL_S = 1.0
FINAL_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})
# Streaming events never end a job; any other event may be the last one of a turn.
_STREAMING_EVENTS = frozenset({"message_delta", "reasoning_delta", "tool_call_progress"})
_APPROVAL_BINDING_FIELDS = (
    "action_fingerprint",
    "project_fingerprint",
    "runtime_fingerprint",
    "policy_fingerprint",
    "operation_id",
    "job_id",
    "tool_call_id",
    "expires_at",
)

MODES: tuple[dict[str, str], ...] = (
    {
        "id": "default",
        "name": "Ask for approval",
        "description": "Asks before changing files, running commands or using tools that act.",
    },
    {
        "id": "auto",
        "name": "Approve for me",
        "description": "Runs normal work; a reviewer answers what would otherwise ask.",
    },
    {"id": "read_only", "name": "Read only", "description": "Looks, never changes anything."},
)
_ENGINE_MODES = {"default": "review", "auto": "auto", "read_only": "readonly"}


class BridgeError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class _Prompt:
    request_id: Any
    job_id: str
    usage_before: dict[str, Any]
    # The job has ended; the reply waits until every event it wrote has been sent.
    ended: dict[str, Any] | None = None


@dataclass
class _Session:
    session_id: str
    workspace: Path
    mode_id: str
    model: str
    models: tuple[str, ...]
    updates: SessionUpdates
    prompt: _Prompt | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class _PermissionRequest:
    session_id: str
    payload: dict[str, Any]


class _BridgeOutput(io.TextIOBase):
    """The in-memory stdout of the engine's bridge: every line it writes is handed on, parsed."""

    def __init__(self, receive: Callable[[dict[str, Any]], None]) -> None:
        super().__init__()
        self._receive = receive
        self._partial = ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self._partial += text
        while "\n" in self._partial:
            line, self._partial = self._partial.split("\n", 1)
            if line.strip():
                message = json.loads(line)
                if isinstance(message, dict):
                    self._receive(message)
        return len(text)

    def flush(self) -> None:
        return None


def account_models() -> tuple[str, ...]:
    """The models the signed-in Alysis account serves, when it is the active provider.

    Empty for any other provider, or when the list can't be read: then only the session's own
    model is offered.
    """
    from .. import account_login
    from ..account_images import picture_models
    from ..alysis_cloud import PROFILE_KEY
    from ..config import load_config, load_persisted_profile_keys

    cfg = load_config()
    if str((cfg.extra_fields or {}).get("active_profile") or "").strip() != PROFILE_KEY:
        return ()
    served = account_login.gateway_models()
    if not served:
        return ()
    key = load_persisted_profile_keys().get(PROFILE_KEY)
    # The models the account makes pictures with are not chat models.
    pictures = picture_models(key) if key else frozenset()
    return tuple(model for model in served if model not in pictures)


def _default_bridge(output: TextIO, create_session_fn: Callable[..., Any]) -> Any:
    from ..ide.stdio_bridge import StdioBridge

    return StdioBridge(
        stdin=io.StringIO(),
        stdout=output,
        create_session_fn=create_session_fn,
        approval_timeout_seconds=APPROVAL_TIMEOUT_S,
    )


def _default_create_session(**kwargs: Any) -> Any:
    from ..ide.stdio_bridge import create_session

    return create_session(**kwargs)


class AcpAgent:
    def __init__(
        self,
        *,
        stdin: TextIO,
        stdout: TextIO,
        bridge_factory: Callable[[TextIO, Callable[..., Any]], Any] = _default_bridge,
        create_session_fn: Callable[..., Any] = _default_create_session,
        model_catalog: Callable[[], tuple[str, ...]] = account_models,
        job_poll_seconds: float = JOB_POLL_S,
    ) -> None:
        self._stdin = stdin
        self._stdout = stdout
        self._out_lock = threading.Lock()
        self._bridge_lock = threading.Lock()
        self._replies: dict[str, dict[str, Any]] = {}
        self._events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._ids = itertools.count(1)
        self._sessions: dict[str, _Session] = {}
        self._sessions_lock = threading.Lock()
        self._permissions: dict[str, _PermissionRequest] = {}
        self._permissions_lock = threading.Lock()
        self._session_servers: dict[str, tuple[Any, ...]] = {}
        self._session_instructions: dict[str, str] = {}
        self._sessions_without_memory: set[str] = set()
        self._sessions_without_local_commands: set[str] = set()
        self._sessions_checking_replies: set[str] = set()
        self._create_session_fn = create_session_fn
        self._model_catalog = model_catalog
        self._catalog: tuple[str, ...] | None = None
        self._job_poll_seconds = job_poll_seconds
        self._closed = threading.Event()
        self._bridge = bridge_factory(_BridgeOutput(self._from_bridge), self._create_session)
        self._dispatcher = threading.Thread(
            target=self._dispatch_events, name="alysis-acp-events", daemon=True
        )

    # The host side ---------------------------------------------------------------------------

    def run(self) -> int:
        self._dispatcher.start()
        try:
            while not self._closed.is_set():
                line = self._stdin.readline(MAX_LINE_CHARS + 1)
                if not line:
                    return 0
                if len(line) > MAX_LINE_CHARS and not line.endswith("\n"):
                    self._discard_rest_of_line()
                    self._send_error(None, INVALID_REQUEST, "The message is too large.")
                    continue
                if line.strip():
                    self._receive(line)
            return 0
        finally:
            self.close()

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        with suppress(Exception):
            # Cancels running work, denies pending approvals and closes every session.
            self._bridge.close()
        self._events.put(None)
        if self._dispatcher.is_alive() and self._dispatcher is not threading.current_thread():
            self._dispatcher.join(timeout=5.0)

    def _discard_rest_of_line(self) -> None:
        while True:
            rest = self._stdin.readline(MAX_LINE_CHARS + 1)
            if not rest or rest.endswith("\n"):
                return

    def _receive(self, line: str) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            self._send_error(None, PARSE_ERROR, "The message is not valid JSON.")
            return
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            self._send_error(None, INVALID_REQUEST, "Expected one JSON-RPC 2.0 message per line.")
            return
        method = message.get("method")
        if isinstance(method, str):
            if "id" in message:
                self._answer_request(message["id"], method, message.get("params"))
            else:
                self._take_notification(method, message.get("params"))
        elif "id" in message:
            self._take_host_reply(message)

    def _answer_request(self, request_id: Any, method: str, params: Any) -> None:
        params = params if isinstance(params, dict) else {}
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "initialize": self._initialize,
            "authenticate": lambda _params: {},
            "session/new": self._new_session,
            "session/set_mode": self._set_mode,
            "session/set_config_option": self._set_config_option,
            "session/set_model": self._set_model,
        }
        try:
            if method == "session/prompt":
                self._start_prompt(request_id, params)
                return
            handler = handlers.get(method)
            if handler is None:
                raise AcpError(METHOD_NOT_FOUND, f"Unknown method: {method}")
            result = handler(params)
        except AcpError as error:
            self._send_error(request_id, error.code, error.message)
            return
        except BridgeError as error:
            self._send_error(request_id, INTERNAL_ERROR, error.message)
            return
        except Exception as error:  # noqa: BLE001 - its text may carry paths or provider details
            _log(f"{method} failed: {type(error).__name__}")
            self._send_error(request_id, INTERNAL_ERROR, "The agent hit an unexpected error.")
            return
        self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _take_notification(self, method: str, params: Any) -> None:
        if method != "session/cancel" or not isinstance(params, dict):
            return
        session = self._session_or_none(params.get("sessionId"))
        prompt = session.prompt if session is not None else None
        if session is None or prompt is None:
            return
        with suppress(BridgeError):
            # The job stops at its next safe point; the prompt then ends as cancelled.
            self._call(
                "session.cancel", {"session_id": session.session_id, "job_id": prompt.job_id}
            )

    def _take_host_reply(self, message: dict[str, Any]) -> None:
        with self._permissions_lock:
            request = self._permissions.pop(str(message.get("id")), None)
        if request is None:
            return
        allow = for_session = False
        outcome = (message.get("result") or {}).get("outcome")
        if isinstance(outcome, dict) and outcome.get("outcome") == "selected":
            chosen = outcome.get("optionId")
            allow = chosen in {"allow", "allow_session"}
            for_session = chosen == "allow_session"
        payload = request.payload
        params: dict[str, Any] = {
            "session_id": request.session_id,
            "approval_id": payload.get("approval_id"),
            "allow": allow,
            "allow_for_session": for_session,
        }
        for name in _APPROVAL_BINDING_FIELDS:
            if name in payload:
                params[name] = payload[name]
        with suppress(BridgeError):
            # Already answered, expired or cancelled: the engine has decided; nothing to undo.
            self._call("approval.respond", params)

    # ACP methods -----------------------------------------------------------------------------

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "protocolVersion": ACP_PROTOCOL_VERSION,
            "agentInfo": {"name": "alysis", "title": "Alysis Code", "version": __version__},
            "authMethods": [],
            "agentCapabilities": {
                "loadSession": False,
                "promptCapabilities": {"image": True, "audio": False, "embeddedContext": True},
                "mcpCapabilities": {"http": True, "sse": False},
                # How much MCP tool schema a session sends with every request, so a host can share
                # it among the servers it mounts. Counted in characters, which never exceed bytes.
                # session/new takes _meta.alysis.systemPrompt: the host's instructions for the
                # session, which join its system prompt instead of riding in every prompt;
                # _meta.alysis.memory false: the host keeps the session's memory, so the engine's
                # own long-term memory is off for it; _meta.alysis.replyCheck true: each answer
                # is checked against what its turn did before it is final; and
                # _meta.alysis.localCommands false: the host runs the session's commands on a
                # computer it supplies, so the engine offers no tools that run programs on this
                # one. A prompt's text blocks
                # whose annotations.audience leaves out "user" are context, not the request.
                # _meta.alysis.apps true: the signed-in account's connected More apps join the
                # session, each action approved by its own effect. A permission request whose
                # toolCall carries _meta.alysis.askEveryTime needs a fresh decision: no saved or
                # session-wide grant may answer it. An MCP tool may declare its approval effect in
                # _meta.alysis.effect; its calls then carry _meta.alysis.approval.
                "_meta": {
                    "alysis": {
                        "mcpToolSchemaBytes": FALLBACK_UP_FRONT_SCHEMA_CHARS,
                        "sessionSystemPrompt": True,
                        "sessionMemory": True,
                        "replyCheck": True,
                        "promptContext": True,
                        "apps": True,
                        "askEveryTime": True,
                        "mcpToolEffects": True,
                        "sessionLocalCommands": True,
                    }
                },
            },
        }

    def _new_session(self, params: dict[str, Any]) -> dict[str, Any]:
        cwd = params.get("cwd")
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            raise invalid_params("cwd must be an absolute path.")
        workspace = Path(cwd)
        if not workspace.is_dir():
            raise invalid_params("cwd must be an existing folder.")
        servers = resolve_acp_mcp_servers(params.get("mcpServers"), http=True)
        instructions = _host_instructions(params.get("_meta"))
        host_keeps_memory = _host_keeps_memory(params.get("_meta"))
        checks_replies = _host_checks_replies(params.get("_meta"))
        wants_apps = _host_wants_apps(params.get("_meta"))
        local_commands = _local_commands(params.get("_meta"))
        session_id = f"acp-{uuid.uuid4().hex}"
        self._session_servers[session_id] = servers
        if instructions:
            self._session_instructions[session_id] = instructions
        if host_keeps_memory:
            self._sessions_without_memory.add(session_id)
        if checks_replies:
            self._sessions_checking_replies.add(session_id)
        if not local_commands:
            self._sessions_without_local_commands.add(session_id)
        try:
            created = self._call(
                "session.create",
                {
                    "session_id": session_id,
                    "workspace": cwd,
                    "mode": _ENGINE_MODES["default"],
                    "reasoning_trace": True,
                    "stream_reset": True,
                    **({"hub_apps": True} if wants_apps else {}),
                },
            )
        finally:
            self._session_servers.pop(session_id, None)
            self._session_instructions.pop(session_id, None)
            self._sessions_without_memory.discard(session_id)
            self._sessions_checking_replies.discard(session_id)
            self._sessions_without_local_commands.discard(session_id)
        status = self._call("session.status", {"session_id": session_id})
        model = str(status.get("model") or "")
        session = _Session(
            session_id=session_id,
            workspace=Path(str(created.get("workspace_root") or cwd)),
            mode_id="default",
            model=model,
            models=self._models_with(model),
            updates=SessionUpdates(
                Path(str(created.get("workspace_root") or cwd)), checked_answers=checks_replies
            ),
        )
        with self._sessions_lock:
            self._sessions[session_id] = session
        reply: dict[str, Any] = {
            "sessionId": session_id,
            "modes": {"currentModeId": session.mode_id, "availableModes": list(MODES)},
            "configOptions": _config_options(session),
        }
        meta: dict[str, Any] = {}
        up_front = _mcp_up_front(status.get("mcp_up_front"))
        if up_front:
            # Which of the host's servers go with every request, and which the model loads
            # through tool_search because the session's tool budget is spent.
            meta["mcpUpFront"] = up_front
        apps = _apps_status(created.get("hub_apps")) if wants_apps else None
        if apps is not None:
            # How many connected apps joined, or why none could (signed out, offline, ...).
            meta["apps"] = apps
        if meta:
            reply["_meta"] = {"alysis": meta}
        return reply

    def _set_mode(self, params: dict[str, Any]) -> dict[str, Any]:
        self._switch_mode(self._session(params.get("sessionId")), params.get("modeId"))
        return {}

    def _set_config_option(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._session(params.get("sessionId"))
        config_id = params.get("configId")
        if config_id == "mode":
            self._switch_mode(session, params.get("value"))
        elif config_id == "model":
            self._switch_model(session, params.get("value"))
        else:
            raise invalid_params("Unknown setting.")
        return {"configOptions": _config_options(session)}

    def _switch_mode(self, session: _Session, mode_id: Any) -> None:
        if not isinstance(mode_id, str) or mode_id not in _ENGINE_MODES:
            raise invalid_params("Unknown mode.")
        self._call(
            "session.setMode", {"session_id": session.session_id, "mode": _ENGINE_MODES[mode_id]}
        )
        session.mode_id = mode_id

    def _set_model(self, params: dict[str, Any]) -> dict[str, Any]:
        self._switch_model(self._session(params.get("sessionId")), params.get("modelId"))
        return {}

    def _switch_model(self, session: _Session, model: Any) -> None:
        if not isinstance(model, str) or not model.strip():
            raise invalid_params("Choose a model.")
        model = model.strip()
        if len(session.models) > 1 and model not in session.models:
            raise invalid_params(f"{model} is not one of this session's models.")
        status = self._call("session.setModel", {"session_id": session.session_id, "model": model})
        session.model = str(status.get("model") or model)
        if session.model not in session.models:
            session.models = (*session.models, session.model)

    def _start_prompt(self, request_id: Any, params: dict[str, Any]) -> None:
        session = self._session(params.get("sessionId"))
        prompt = read_prompt(params.get("prompt"))
        with session.lock:
            if session.prompt is not None:
                raise invalid_params("This session is already working on a prompt.")
            usage_before = self._usage(session)
            send: dict[str, Any] = {
                "session_id": session.session_id,
                "message": prompt.text,
                "idempotency_key": uuid.uuid4().hex,
            }
            if prompt.context:
                # What the host added for the model only: context for the turn, not the request.
                send["host_context"] = list(prompt.context)
            if prompt.images:
                saved = _save_prompt_images(session.workspace, prompt.images)
                status = self._call("session.status", {"session_id": session.session_id})
                reads_images = status.get("model_reads_images") is True
                if reads_images:
                    send["images"] = saved
                send["message"] = "\n\n".join(
                    part for part in (prompt.text, _attachment_note(saved, reads_images)) if part
                )
            sent = self._call("chat.send", send)
            job_id = str(sent.get("job_id") or "")
            if not job_id:
                raise AcpError(INTERNAL_ERROR, "The engine did not start the turn.")
            session.prompt = _Prompt(
                request_id=request_id, job_id=job_id, usage_before=usage_before
            )
        # The reply is sent when the job ends (see _finish_prompt).
        self._events.put({"type": "acp.check_job", "session_id": session.session_id})

    # The engine side -------------------------------------------------------------------------

    def _create_session(self, **kwargs: Any) -> Any:
        session_id = str(kwargs.get("session_id_override") or "")
        servers = self._session_servers.get(session_id)
        if servers:
            kwargs["host_mcp_servers"] = servers
        if session_id in self._sessions_without_local_commands:
            kwargs["local_commands"] = False
        instructions = self._session_instructions.get(session_id)
        if instructions:
            # The host's instructions join the session's system prompt, never the person's
            # request, so checks that read the request don't take them for things asked.
            kwargs["trusted_system_prompt_append"] = "\n\n".join(
                part for part in (kwargs.get("trusted_system_prompt_append"), instructions) if part
            )
        session = self._create_session_fn(**kwargs)
        if session_id in self._sessions_without_memory:
            # The host keeps this session's memory: no saved-memory context, no memory tools.
            session.memory_managed_externally = True
        if session_id in self._sessions_checking_replies:
            # Each answer is checked against what its turn did before it is final.
            session.reply_check_enabled = True
        return session

    def _from_bridge(self, message: dict[str, Any]) -> None:
        # Runs on whichever thread the bridge writes from; never blocks.
        request_id = message.get("id")
        if "ok" in message and isinstance(request_id, str) and request_id.startswith("acp-"):
            self._replies[request_id] = message
        elif isinstance(message.get("type"), str):
            self._events.put(message)

    def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = f"acp-{next(self._ids)}"
        line = json.dumps(
            {"protocol_version": "1", "id": request_id, "method": method, "params": params}
        )
        with self._bridge_lock:
            # The bridge answers on this thread before process_line returns.
            self._bridge.process_line(line)
        reply = self._replies.pop(request_id, None)
        if reply is None:
            raise BridgeError("no_reply", "The engine did not answer.")
        if reply.get("ok") is not True:
            error = reply.get("error") or {}
            raise BridgeError(
                str(error.get("code") or "engine_error"),
                str(error.get("message") or "The engine refused the request."),
            )
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def _dispatch_events(self) -> None:
        while True:
            try:
                event = self._events.get(timeout=self._job_poll_seconds)
            except queue.Empty:
                for session in self._live_sessions():
                    self._check_job(session)
                continue
            if event is None:
                return
            try:
                self._on_event(event)
            except Exception as error:  # noqa: BLE001 - one bad event must not stop every session
                _log(f"event {event.get('type')} failed: {type(error).__name__}")

    def _on_event(self, event: dict[str, Any]) -> None:
        session = self._session_or_none(event.get("session_id"))
        if session is None:
            return
        event_type = str(event.get("type"))
        if event_type == "acp.check_job":
            self._check_job(session)
            return
        if event_type == "acp.finish":
            self._finish(session, event.get("job_id"))
            return
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if event_type == "prompt_for_input" and payload.get("kind") == "approval":
            self._ask_permission(session, payload)
            return
        with session.lock:
            # Waits for a prompt that is still being started, so its first events are not lost.
            prompt = session.prompt
        if prompt is None or event.get("job_id") != prompt.job_id:
            return
        for update in session.updates.updates(event_type, payload):
            self._notify(session, update)
        if event_type not in _STREAMING_EVENTS:
            self._check_job(session)

    def _ask_permission(self, session: _Session, payload: dict[str, Any]) -> None:
        tool_call_id = payload.get("tool_call_id")
        known = session.updates.tool(tool_call_id) if isinstance(tool_call_id, str) else None
        options = [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}]
        if payload.get("allow_for_session_supported") is True:
            options.append(
                {"optionId": "allow_session", "name": "Allow for this chat", "kind": "allow_always"}
            )
        options.append({"optionId": "deny", "name": "Deny", "kind": "reject_once"})
        request_id = f"permission-{uuid.uuid4().hex}"
        with self._permissions_lock:
            self._permissions[request_id] = _PermissionRequest(session.session_id, dict(payload))
        self._send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "session/request_permission",
                "params": {
                    "sessionId": session.session_id,
                    "toolCall": permission_tool_call(
                        payload, known=known, workspace=session.workspace
                    ),
                    "options": options,
                },
            }
        )

    def _check_job(self, session: _Session) -> None:
        prompt = session.prompt
        if prompt is None or prompt.ended is not None:
            return
        try:
            job = self._call("job.status", {"job_id": prompt.job_id})
        except BridgeError:
            job = {"status": "failed", "error": "The turn's state is no longer available."}
        if job.get("status") not in FINAL_JOB_STATUSES:
            return
        prompt.ended = job
        # The job wrote all its events before it ended, so they are queued ahead of this marker.
        self._events.put(
            {"type": "acp.finish", "session_id": session.session_id, "job_id": prompt.job_id}
        )

    def _finish(self, session: _Session, job_id: Any) -> None:
        with session.lock:
            prompt = session.prompt
            if prompt is None or prompt.job_id != job_id or prompt.ended is None:
                return
            session.prompt = None
        for update in session.updates.finish():
            self._notify(session, update)
        self._finish_prompt(session, prompt, prompt.ended)

    def _finish_prompt(self, session: _Session, prompt: _Prompt, job: Mapping[str, Any]) -> None:
        status = job.get("status")
        outcome = ((job.get("result") or {}).get("task_outcome") or {}) if job.get("result") else {}
        failure = None
        if status == "failed":
            failure = str(job.get("error") or "The turn failed.")
        elif status == "completed" and outcome.get("outcome") == "provider_failure":
            diagnostic = outcome.get("provider_diagnostic")
            failure = str(
                (diagnostic or {}).get("message")
                if isinstance(diagnostic, dict) and diagnostic.get("message")
                else job.get("error")
                or "The model's provider returned an error before the answer was finished."
            )
        if failure is not None:
            self._send_error(prompt.request_id, INTERNAL_ERROR, failure)
            return
        if status == "cancelled":
            stop_reason = "cancelled"
        elif outcome.get("outcome") == "deadline_exceeded":
            stop_reason = "max_turn_requests"
        else:
            stop_reason = "end_turn"
        result: dict[str, Any] = {"stopReason": stop_reason}
        try:
            usage, cost = _usage_delta(prompt.usage_before, self._usage(session))
        except BridgeError:
            usage, cost = None, None
        if usage is not None:
            result["usage"] = usage
        if cost is not None:
            result["_meta"] = {"alysis": {"costUsd": cost}}
        self._send({"jsonrpc": "2.0", "id": prompt.request_id, "result": result})

    def _usage(self, session: _Session) -> dict[str, Any]:
        totals = self._call("session.usage", {"session_id": session.session_id}).get("totals")
        return dict(totals) if isinstance(totals, dict) else {}

    # Helpers ---------------------------------------------------------------------------------

    def _models_with(self, current: str) -> tuple[str, ...]:
        if self._catalog is None:
            try:
                self._catalog = tuple(self._model_catalog())
            except Exception:  # noqa: BLE001 - the list is optional; the session still works
                self._catalog = ()
        models = self._catalog
        if current and current not in models:
            models = (current, *models)
        return models

    def _session(self, raw_id: Any) -> _Session:
        session = self._session_or_none(raw_id)
        if session is None:
            raise invalid_params("Unknown session.")
        return session

    def _session_or_none(self, raw_id: Any) -> _Session | None:
        if not isinstance(raw_id, str):
            return None
        with self._sessions_lock:
            return self._sessions.get(raw_id)

    def _live_sessions(self) -> list[_Session]:
        with self._sessions_lock:
            return [session for session in self._sessions.values() if session.prompt is not None]

    def _notify(self, session: _Session, update: dict[str, Any]) -> None:
        self._send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": session.session_id, "update": update},
            }
        )

    def _send_error(self, request_id: Any, code: int, message: str) -> None:
        self._send(
            {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
        )

    def _send(self, message: dict[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=True, separators=(",", ":")) + "\n"
        with self._out_lock:
            self._stdout.write(line)
            self._stdout.flush()


# Where the engine keeps images a person pastes, beside the workspace's own files (see clipboard.py).
PROMPT_IMAGE_FOLDER = ".alysis_images"


def _save_prompt_images(workspace: Path, images: tuple[PromptImage, ...]) -> list[str]:
    """Each image as a new file in the workspace's image folder; their workspace-relative paths."""
    root = workspace.resolve()
    folder = root / PROMPT_IMAGE_FOLDER
    if folder.is_symlink():
        raise AcpError(
            INTERNAL_ERROR,
            f"{PROMPT_IMAGE_FOLDER} in this folder is a link; images are not saved through one.",
        )
    folder.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    saved: list[str] = []
    for image in images:
        name = f"prompt_{stamp}_{uuid.uuid4().hex[:8]}{PROMPT_IMAGE_TYPES[image.mime_type]}"
        with open(folder / name, "xb") as file:
            file.write(image.data)
        saved.append(f"{PROMPT_IMAGE_FOLDER}/{name}")
    return saved


def _attachment_note(saved: list[str], reads_images: bool) -> str:
    """The model-facing line that names a prompt's images, so it can refer to the files."""
    files = ", ".join(saved)
    if reads_images:
        return f"[Attached images, also saved in this workspace: {files}]"
    return (
        f"[The person attached images, saved in this workspace: {files}. The model for this "
        "conversation reads text only, so you can't see them: say so in your reply, and offer "
        "what you can do with the files themselves.]"
    )


MAX_HOST_INSTRUCTIONS_CHARS = 256 * 1024
HOST_INSTRUCTIONS_HEADING = "Instructions from the app that runs this session:"


def _host_instructions(meta: Any) -> str:
    """The host's instructions for a session from session/new's _meta.alysis.systemPrompt."""
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    text = alysis.get("systemPrompt") if isinstance(alysis, Mapping) else None
    if text is None:
        return ""
    if not isinstance(text, str):
        raise invalid_params("_meta.alysis.systemPrompt must be text.")
    if len(text) > MAX_HOST_INSTRUCTIONS_CHARS:
        raise invalid_params("_meta.alysis.systemPrompt is too long.")
    text = text.strip()
    return f"{HOST_INSTRUCTIONS_HEADING}\n\n{text}" if text else ""


def _host_keeps_memory(meta: Any) -> bool:
    """Whether session/new's _meta.alysis.memory is false: the host keeps the session's memory (an
    owl harness keeps one per owl), so the engine's own long-term memory is off for the session."""
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    value = alysis.get("memory") if isinstance(alysis, Mapping) else None
    if value is None:
        return False
    if not isinstance(value, bool):
        raise invalid_params("_meta.alysis.memory must be true or false.")
    return value is False


def _host_checks_replies(meta: Any) -> bool:
    """Whether session/new's _meta.alysis.replyCheck is true: the host asks for each answer to be
    checked against what its turn did before it is final (agent/reply_check.py)."""
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    value = alysis.get("replyCheck") if isinstance(alysis, Mapping) else None
    if value is None:
        return False
    if not isinstance(value, bool):
        raise invalid_params("_meta.alysis.replyCheck must be true or false.")
    return value


def _host_wants_apps(meta: Any) -> bool:
    """Whether session/new's _meta.alysis.apps is true: the host asks for the signed-in account's
    connected More apps in the session (hub_apps.load_hub_catalogs)."""
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    value = alysis.get("apps") if isinstance(alysis, Mapping) else None
    if value is None:
        return False
    if not isinstance(value, bool):
        raise invalid_params("_meta.alysis.apps must be true or false.")
    return value


def _apps_status(raw: Any) -> dict[str, Any] | None:
    """The part of session.create's hub_apps status a host may show: how many apps loaded and,
    when none could, the reason's code. Never the account's allowance or keys."""
    if not isinstance(raw, Mapping):
        return None
    status: dict[str, Any] = {}
    loaded = raw.get("loaded")
    if type(loaded) is int and loaded >= 0:
        status["loaded"] = loaded
    error = raw.get("error")
    if isinstance(error, str) and re.fullmatch(r"[a-z_]{1,64}", error):
        status["error"] = error
    return status or None


def _local_commands(meta: Any) -> bool:
    """Whether the engine may run commands on this computer: false when session/new's
    _meta.alysis.localCommands is false, because the host runs the session's commands on a computer
    it supplies (an owl's own computer)."""
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    value = alysis.get("localCommands") if isinstance(alysis, Mapping) else None
    if value is None:
        return True
    if not isinstance(value, bool):
        raise invalid_params("_meta.alysis.localCommands must be true or false.")
    return value


def _mcp_up_front(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    return [
        {
            "server": str(entry["server"]),
            "tools": int(entry["tools"]),
            "upFront": int(entry["up_front"]),
        }
        for entry in raw
        if isinstance(entry, dict) and {"server", "tools", "up_front"} <= set(entry)
    ]


def _config_options(session: _Session) -> list[dict[str, Any]]:
    """The session's settings, most important first, each with its current value."""
    return [_mode_option(session), _model_option(session)]


def _mode_option(session: _Session) -> dict[str, Any]:
    return {
        "id": "mode",
        "name": "Mode",
        "category": "mode",
        "type": "select",
        "currentValue": session.mode_id,
        "options": [
            {"value": mode["id"], "name": mode["name"], "description": mode["description"]}
            for mode in MODES
        ],
    }


def _model_option(session: _Session) -> dict[str, Any]:
    return {
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": session.model,
        "options": [{"value": model, "name": model} for model in session.models],
    }


def _usage_delta(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> tuple[dict[str, int] | None, float | None]:
    def grew(name: str) -> int:
        return max(0, _int(after.get(name)) - _int(before.get(name)))

    usage = {
        "inputTokens": grew("prompt_tokens"),
        "outputTokens": grew("completion_tokens"),
        "totalTokens": grew("total_tokens"),
    }
    cached = grew("cached_prompt_tokens")
    if cached:
        usage["cachedReadTokens"] = cached
    cost = None
    if after.get("cost_usd") is not None:
        cost = max(0.0, _float(after.get("cost_usd")) - _float(before.get("cost_usd")))
    return (usage if any(usage.values()) else None), cost


def _log(line: str) -> None:
    # stderr is the host's log; only names reach it, never values.
    with suppress(Exception):
        print(f"alysis acp: {line}", file=sys.stderr, flush=True)


def _int(value: Any) -> int:
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0


def _float(value: Any) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def run_acp_server() -> int:
    """Serve ACP on this process's stdin and stdout until the host closes stdin."""
    from ..ide.parent_watchdog import start_parent_watchdog
    from ..ide.stdio_transport import claim_protocol_streams

    with suppress(Exception):
        # As the IDE bridge does: restore points use the engine's own Git where none is installed.
        from ..windows_toolchain import add_bundled_git_to_path

        add_bundled_git_to_path()
    # stdout carries the protocol. Keep private copies of the streams, and send anything else
    # the process prints to stderr, so a stray print can't corrupt a message.
    protocol_stdin, protocol_stdout = claim_protocol_streams()
    agent = AcpAgent(stdin=protocol_stdin, stdout=protocol_stdout)
    start_parent_watchdog(grace_seconds=10.0, on_parent_exit=lambda _pid: agent.close())
    with redirect_stdout(sys.stderr):
        return agent.run()
