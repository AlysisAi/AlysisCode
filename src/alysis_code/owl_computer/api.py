"""The computer host's private loopback API.

Only the process that started the host knows its **host token**, which allows everything. For
each conversation that may use an owl's computer it asks for a **grant**: a token for that one
owl, with which ``alysis computer mcp`` lists and calls the owl's computer tools. While a turn of
another conversation holds the owl's computer (``host.py``), a grant's call is refused.

Answers are JSON. A refusal names a stable ``code`` and says what happened in a sentence
written for the owl's model; nothing else of an internal error leaves the host.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sys
import threading
import traceback
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from ..bots import diagnostics
from ..bots.browser import BrowserImageResult
from ..bots.browser_tools import BrowserNotSent
from ..bots.compute import ComputeCreationRefused, ComputeStopped
from ..bots.desktop_linux import DesktopError, DesktopNotSent
from ..bots.files import FILE_CHUNK_BYTES, MAX_FILE_BYTES
from ..bots.human_input import paste_ignored
from ..cancellation import CooperativeCancellationError
from .host import Busy, ControlHeld, NotInControl, NoTurn, OwlComputers
from .state import ShelfError
from .viewer import WebSocket, accept_key, bridge

PROTOCOL = 1
MAX_JSON_BYTES = 1024 * 1024
OWL = r"(?P<owl>[^/]{1,768})"
VIEWER = re.compile(r"/v1/viewer/(?P<secret>[A-Za-z0-9_-]{43})")

ROUTES = [
    ("GET", re.compile(r"/v1/status"), "status"),
    ("GET", re.compile(r"/v1/tools"), "tools"),
    ("POST", re.compile(r"/v1/call"), "call"),
    ("GET", re.compile(rf"/v1/owls/{OWL}"), "owl"),
    ("DELETE", re.compile(rf"/v1/owls/{OWL}"), "delete"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/start"), "start"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/stop"), "stop"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/turns"), "begin_turn"),
    ("DELETE", re.compile(r"/v1/turns/(?P<turn>[0-9a-f]{32})"), "end_turn"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/grants"), "grant"),
    ("DELETE", re.compile(r"/v1/grants/(?P<grant>[0-9a-f]{32})"), "revoke"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/run"), "run"),
    ("GET", re.compile(rf"/v1/owls/{OWL}/frame"), "frame"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/control"), "control"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/looks"), "looks"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/input"), "input"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/viewers"), "viewer"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/export"), "export"),
    ("GET", re.compile(rf"/v1/owls/{OWL}/files"), "files"),
    ("POST", re.compile(rf"/v1/owls/{OWL}/files"), "put_file"),
    ("GET", re.compile(rf"/v1/owls/{OWL}/files/(?P<file>[0-9a-f]{{32}})"), "get_file"),
    ("DELETE", re.compile(rf"/v1/owls/{OWL}/files/(?P<file>[0-9a-f]{{32}})"), "remove_file"),
]


class Refusal(Exception):
    def __init__(self, status: HTTPStatus, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class Grant:
    id: str
    owl: str
    token: str


GRANT_PREFIX = "g1"
GRANT_PURPOSE = b"alysis-owl-computer-grant\0"


def grant_token(host_token: str, owl: str, grant_id: str) -> str:
    """A grant the owner makes itself, with no request: ``g1.<owl>.<id>.<seal>``, sealed with
    the host token, so it can hand one to an MCP server it is starting right now."""
    owl_part = base64.urlsafe_b64encode(owl.encode("utf-8")).decode().rstrip("=")
    seal = hmac.new(
        host_token.encode("utf-8"),
        GRANT_PURPOSE + owl.encode("utf-8") + b"\0" + grant_id.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return ".".join(
        [GRANT_PREFIX, owl_part, grant_id, base64.urlsafe_b64encode(seal).decode().rstrip("=")]
    )


class Grants:
    def __init__(self, host_token: str = ""):
        self._lock = threading.Lock()
        self._by_id: dict[str, Grant] = {}
        self._host_token = host_token

    def issue(self, owl: str) -> Grant:
        grant = Grant(secrets.token_hex(16), owl, secrets.token_urlsafe(32))
        with self._lock:
            self._by_id[grant.id] = grant
        return grant

    def revoke(self, grant_id: str) -> None:
        with self._lock:
            self._by_id.pop(grant_id, None)

    def sealed(self, token: str) -> Grant | None:
        parts = token.split(".")
        if len(parts) != 4 or parts[0] != GRANT_PREFIX or not self._host_token:
            return None
        _, owl_part, grant_id, _ = parts
        if not re.fullmatch(r"[0-9a-f]{32}", grant_id):
            return None
        try:
            owl = base64.urlsafe_b64decode(owl_part + "=" * (-len(owl_part) % 4)).decode("utf-8")
        except ValueError:
            return None
        expected = grant_token(self._host_token, owl, grant_id)
        if not hmac.compare_digest(expected.encode(), token.encode()):
            return None
        return Grant(grant_id, owl, token)

    def find(self, token: str) -> Grant | None:
        sealed = self.sealed(token)
        if sealed is not None:
            return sealed
        with self._lock:
            grants = list(self._by_id.values())
        found = None
        for grant in grants:
            # Compare every one, so timing does not say how many there are or which matched.
            if hmac.compare_digest(grant.token.encode(), token.encode()):
                found = grant
        return found


def tool_result(result) -> dict:
    if isinstance(result, BrowserImageResult):
        return {
            "result": result.observation,
            "image": result.image_url,
            **({"caption": result.caption} if result.caption else {}),
        }
    return {"result": result}


class ComputerHostServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, computers: OwlComputers, token: str, port: int = 0):
        if not isinstance(token, str) or len(token) < 32:
            raise ValueError("A host token of at least 32 characters is required.")
        self.computers = computers
        self.token = token
        self.grants = Grants(token)
        super().__init__(("127.0.0.1", port), _Handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    server: ComputerHostServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - the base class's name
        pass  # requests can name owls and files; the host keeps no request log

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_DELETE(self):
        self._handle("DELETE")

    # Dispatch -------------------------------------------------------------------------------

    def _handle(self, method: str) -> None:
        url = urlsplit(self.path)
        self.query = parse_qs(url.query)
        try:
            self._unread = max(0, int(self.headers.get("Content-Length", "0")))
        except ValueError:
            self._unread = 0
            self.close_connection = True
        try:
            self._route(method, url)
        finally:
            self._finish_body()

    def _finish_body(self) -> None:
        """A request's body a route did not read is read here, so the connection's next request
        starts where it should; a large one ends the connection instead."""
        if self._unread == 0 or self.close_connection:
            return
        if self._unread > MAX_JSON_BYTES:
            self.close_connection = True
            return
        self._read(self._unread)

    def _read(self, size: int) -> bytes:
        data = self.rfile.read(min(size, self._unread))
        self._unread -= len(data)
        return data

    def _route(self, method: str, url) -> None:
        viewer = VIEWER.fullmatch(url.path)
        if viewer and method == "GET":
            self._watch(viewer.group("secret"))
            return
        try:
            caller = self._caller()
            for verb, pattern, name in ROUTES:
                match = pattern.fullmatch(url.path)
                if match and verb == method:
                    params = {key: unquote(value) for key, value in match.groupdict().items()}
                    getattr(self, f"_{name}")(caller, **params)
                    return
            raise Refusal(HTTPStatus.NOT_FOUND, "not_found", "There is no such request.")
        except Refusal as refusal:
            self._send_json(
                refusal.status, {"error": {"code": refusal.code, "message": refusal.message}}
            )
        except Busy as exc:
            self._refuse(HTTPStatus.CONFLICT, "busy", exc)
        except NoTurn as exc:
            self._refuse(HTTPStatus.CONFLICT, "no_turn", exc)
        except ControlHeld as exc:
            self._refuse(HTTPStatus.CONFLICT, "person_in_control", exc)
        except NotInControl as exc:
            self._refuse(HTTPStatus.CONFLICT, "not_in_control", exc)
        except ShelfError as exc:
            self._refuse(HTTPStatus.NOT_FOUND, "no_file", exc)
        except CooperativeCancellationError:
            self._refuse(HTTPStatus.CONFLICT, "stopped", "The turn was stopped.")
        except (DesktopNotSent, BrowserNotSent) as exc:
            # Refused before the computer did anything: it is busy, cannot do that yet, or the
            # step aimed at a look it no longer shows. Written for the owl's model.
            self._refuse(HTTPStatus.CONFLICT, "not_sent", exc)
        except DesktopError as exc:
            # The computer's own refusals are written for the owl's model.
            self._refuse(HTTPStatus.UNPROCESSABLE_ENTITY, "refused", exc)
        except (ComputeCreationRefused, ComputeStopped) as exc:
            # Where the computer runs refused it before anything ran (no room or no Cloud
            # credits left, or it was stopped on purpose): its words say why, for the person.
            self._refuse(HTTPStatus.SERVICE_UNAVAILABLE, "unavailable", _said(exc))
        except ValueError as exc:
            self._refuse(HTTPStatus.BAD_REQUEST, "invalid", exc)
        except Exception as exc:
            # The owner keeps this stream in its own log; the caller learns only that it failed.
            print(
                f"alysis computer serve: {self.command} {self.path.split('?')[0]} failed",
                file=sys.stderr,
                flush=True,
            )
            traceback.print_exception(exc, file=sys.stderr)
            diagnostics.record("computer_host_request_failed", exc)
            self._refuse(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal",
                "The owl's computer could not do that. Nothing more is known here.",
            )

    def _refuse(self, status: HTTPStatus, code: str, error) -> None:
        message = error if isinstance(error, str) else str(error) or code
        if isinstance(error, Exception) and not isinstance(
            error, (DesktopError, Busy, NoTurn, ControlHeld, NotInControl)
        ):
            message = _plain(error, code)
        self._send_json(status, {"error": {"code": code, "message": message}})

    def _caller(self):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            raise Refusal(HTTPStatus.UNAUTHORIZED, "unauthorized", "A token is required.")
        token = header.removeprefix("Bearer ")
        if hmac.compare_digest(token.encode(), self.server.token.encode()):
            return "host"
        grant = self.server.grants.find(token)
        if grant is None:
            raise Refusal(HTTPStatus.UNAUTHORIZED, "unauthorized", "This token is not valid.")
        return grant

    @staticmethod
    def _host_only(caller) -> None:
        if caller != "host":
            raise Refusal(HTTPStatus.FORBIDDEN, "forbidden", "Only the owl host may do this.")

    # Bodies ---------------------------------------------------------------------------------

    def _length(self, limit: int) -> int:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise Refusal(HTTPStatus.BAD_REQUEST, "invalid", "Invalid request size.") from None
        if not 0 <= length <= limit:
            raise Refusal(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "too_large", "The request is too large."
            )
        return length

    def _json(self) -> dict:
        length = self._length(MAX_JSON_BYTES)
        if length == 0:
            return {}
        try:
            value = json.loads(self._read(length))
        except ValueError:
            raise Refusal(
                HTTPStatus.BAD_REQUEST, "invalid", "The request is not valid JSON."
            ) from None
        if not isinstance(value, dict):
            raise Refusal(HTTPStatus.BAD_REQUEST, "invalid", "The request must be a JSON object.")
        return value

    def _send_json(self, status: HTTPStatus, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _flag(self, name: str, default: bool) -> bool:
        values = self.query.get(name)
        if not values:
            return default
        return values[-1] in {"1", "true", "yes"}

    # Routes ---------------------------------------------------------------------------------

    def _status(self, caller):
        self._host_only(caller)
        computers = self.server.computers
        self._send_json(HTTPStatus.OK, {"protocol": PROTOCOL, "capacity": computers.capacity()})

    def _tools(self, caller):
        leave_out = frozenset(self.query.get("leave_out", []))
        tools = self.server.computers.tools(
            image_input=self._flag("image_input", True), leave_out=leave_out
        )
        self._send_json(HTTPStatus.OK, {"tools": tools})

    def _call(self, caller):
        if not isinstance(caller, Grant):
            raise Refusal(HTTPStatus.FORBIDDEN, "forbidden", "Tools are called with a grant.")
        body = self._json()
        name, arguments = body.get("name"), body.get("arguments", {})
        image_input = body.get("image_input", True)
        if (
            not isinstance(name, str)
            or not isinstance(arguments, dict)
            or type(image_input) is not bool
        ):
            raise Refusal(
                HTTPStatus.BAD_REQUEST, "invalid", "A tool name and arguments are required."
            )
        result = self.server.computers.call(
            caller.owl, name, arguments, holder=caller.id, image_input=image_input
        )
        self._send_json(HTTPStatus.OK, tool_result(result))

    def _owl(self, caller, owl):
        self._host_only(caller)
        self._send_json(HTTPStatus.OK, self.server.computers.status(owl))

    def _delete(self, caller, owl):
        self._host_only(caller)
        self.server.computers.delete(owl)
        self._send_json(HTTPStatus.OK, {"deleted": True})

    def _start(self, caller, owl):
        self._host_only(caller)
        self.server.computers.start(owl)
        self._send_json(HTTPStatus.OK, self.server.computers.status(owl))

    def _stop(self, caller, owl):
        self._host_only(caller)
        force = self._json().get("force", False)
        if type(force) is not bool:
            raise Refusal(HTTPStatus.BAD_REQUEST, "invalid", "force must be true or false.")
        self.server.computers.stop(owl, force=force)
        self._send_json(HTTPStatus.OK, self.server.computers.status(owl))

    def _begin_turn(self, caller, owl):
        self._host_only(caller)
        holder = self._json().get("grant")
        if holder is not None and (
            not isinstance(holder, str) or not re.fullmatch(r"[0-9a-f]{32}", holder)
        ):
            raise Refusal(HTTPStatus.BAD_REQUEST, "invalid", "grant must be a grant id.")
        turn = self.server.computers.begin_turn(owl, holder=holder)
        self._send_json(HTTPStatus.OK, {"turn": turn.id, "owl": owl})

    def _end_turn(self, caller, turn):
        self._host_only(caller)
        self.server.computers.end_turn(turn, cancelled=self._flag("cancelled", False))
        self._send_json(HTTPStatus.OK, {"ended": True})

    def _grant(self, caller, owl):
        self._host_only(caller)
        self.server.computers.status(owl)  # checks the owl id
        grant = self.server.grants.issue(owl)
        self._send_json(HTTPStatus.OK, {"grant": grant.id, "token": grant.token, "owl": owl})

    def _revoke(self, caller, grant):
        self._host_only(caller)
        self.server.grants.revoke(grant)
        self._send_json(HTTPStatus.OK, {"revoked": True})

    def _run(self, caller, owl):
        self._host_only(caller)
        body = self._json()
        command, timeout = body.get("command"), body.get("timeout", 10)
        if not isinstance(command, str) or type(timeout) is not int:
            raise Refusal(
                HTTPStatus.BAD_REQUEST,
                "invalid",
                "A command and a whole-second timeout are required.",
            )
        result = self.server.computers.run(owl, command, timeout)
        self._send_json(HTTPStatus.OK, tool_result(result))

    def _frame(self, caller, owl):
        self._host_only(caller)
        self._send_json(HTTPStatus.OK, self.server.computers.frame(owl))

    def _control(self, caller, owl):
        self._host_only(caller)
        held = self._json().get("held")
        if type(held) is not bool:
            raise Refusal(HTTPStatus.BAD_REQUEST, "invalid", "held must be true or false.")
        computers = self.server.computers
        status = computers.take_control(owl) if held else computers.give_back(owl)
        self._send_json(HTTPStatus.OK, status)

    def _looks(self, caller, owl):
        self._host_only(caller)
        allowed = self._json().get("allowed")
        if type(allowed) is not bool:
            raise Refusal(HTTPStatus.BAD_REQUEST, "invalid", "allowed must be true or false.")
        self._send_json(HTTPStatus.OK, self.server.computers.let_look(owl, allowed))

    def _input(self, caller, owl):
        self._host_only(caller)
        event = self._json().get("event")
        if not isinstance(event, dict):
            raise Refusal(HTTPStatus.BAD_REQUEST, "invalid", "An input event is required.")
        result = self.server.computers.human_input(owl, event)
        self._send_json(HTTPStatus.OK, {"done": not paste_ignored(result)})

    def _export(self, caller, owl):
        self._host_only(caller)
        path = self._json().get("path")
        if not isinstance(path, str):
            raise Refusal(HTTPStatus.BAD_REQUEST, "invalid", "A file path is required.")
        self._send_json(HTTPStatus.OK, tool_result(self.server.computers.export(owl, path)))

    def _viewer(self, caller, owl):
        self._host_only(caller)
        secret = self.server.computers.viewer(owl)
        self._send_json(HTTPStatus.OK, {"path": f"/v1/viewer/{secret}", "owl": owl})

    def _watch(self, secret: str) -> None:
        """A WebSocket for one viewer of an owl's computer; the path's secret is its credential
        (only the owl host has it, from ``POST /v1/owls/<owl>/viewers``)."""
        key = self.headers.get("Sec-WebSocket-Key", "")
        if (
            self.headers.get("Upgrade", "").lower() != "websocket"
            or self.headers.get("Sec-WebSocket-Version") != "13"
            or not re.fullmatch(r"[A-Za-z0-9+/]{22}==", key)
        ):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": {"code": "invalid", "message": "A WebSocket is required."}},
            )
            return
        try:
            owl, exchange, deliver = self.server.computers.viewer_stream(secret)
        except NotInControl as exc:
            self._send_json(
                HTTPStatus.NOT_FOUND, {"error": {"code": "not_found", "message": str(exc)}}
            )
            return
        self.send_response(HTTPStatus.SWITCHING_PROTOCOLS)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_key(key))
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True
        try:
            bridge(
                WebSocket(self.rfile, self.connection),
                exchange,
                deliver,
                typing=lambda inputs: self.server.computers.typing(owl, inputs),
            )
        except Exception as exc:
            print("alysis computer serve: a viewer ended with an error", file=sys.stderr)
            traceback.print_exception(exc, file=sys.stderr)

    def _files(self, caller, owl):
        self._host_only(caller)
        self._send_json(HTTPStatus.OK, {"files": self.server.computers.state.files(owl)})

    def _put_file(self, caller, owl):
        self._host_only(caller)
        names = self.query.get("name")
        if not names:
            raise Refusal(HTTPStatus.BAD_REQUEST, "invalid", "A file name is required.")
        size = self._length(MAX_FILE_BYTES)

        def chunks():
            left = size
            while left:
                chunk = self._read(min(FILE_CHUNK_BYTES, left))
                if not chunk:
                    raise ValueError("The file ended before its declared size.")
                left -= len(chunk)
                yield chunk

        record = self.server.computers.state.save_stream(
            "host", owl, names[-1], chunks(), size, origin="host"
        )
        self._send_json(HTTPStatus.OK, record)

    def _get_file(self, caller, owl, file):
        self._host_only(caller)
        state = self.server.computers.state
        record = state.file("host", owl, file)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(record["size_bytes"]))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        for chunk in state.file_chunks("host", owl, file):
            self.wfile.write(chunk)

    def _remove_file(self, caller, owl, file):
        self._host_only(caller)
        self.server.computers.state.remove_file(owl, file)
        self._send_json(HTTPStatus.OK, {"removed": True})


def _said(error: Exception) -> str:
    """A provider's refusal in its own words, which it writes for people; bounded."""
    text = " ".join(str(error).split())
    if not text or len(text) > 300:
        return "The owl's computer can't be started right now."
    return text


def _plain(error: Exception, code: str) -> str:
    """A refusal's words for errors whose own text is written for people (bad input)."""
    text = str(error)
    if (
        code in {"invalid", "not_sent"}
        and text
        and len(text) <= 300
        and "\\" not in text
        and "/" not in text
    ):
        return text
    return {
        "invalid": "The request is not valid.",
        "not_sent": "The owl's computer did not do that; nothing was sent.",
        "no_file": "There is no such file on this owl's shelf.",
    }.get(code, "The owl's computer could not do that.")
