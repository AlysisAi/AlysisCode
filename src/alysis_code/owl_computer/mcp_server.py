"""``alysis computer mcp``: one owl's computer tools, as an MCP server over stdio.

An owl host mounts it for one conversation of one owl, with the computer host's address and
that conversation's grant in its environment (``ALYSIS_COMPUTER_URL``,
``ALYSIS_COMPUTER_TOKEN``). It holds no state of its own: each tool call goes to the computer
host, which runs it only while a turn of that conversation holds the owl's computer.

Whether the calling model sees images decides how some tools work (aiming at pixels, or at the
window elements the computer reads). A client may say so on each call, in ``_meta``
(``IMAGE_INPUT_META``); otherwise ``--text-only`` says the model takes no images.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable

from .. import __version__

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
IMAGE_INPUT_META = "com.alysisai/image_input"
URL_ENV = "ALYSIS_COMPUTER_URL"
TOKEN_ENV = "ALYSIS_COMPUTER_TOKEN"
# A command may run for 300 seconds, and its computer may first have to start.
CALL_TIMEOUT_SECONDS = 600
LIST_TIMEOUT_SECONDS = 30
# What an owl's model reads of its computer before any of its tools.
INSTRUCTIONS = (
    "Your own private Linux computer: a desktop with its apps. Its files are in /workspace, where "
    "commands list, read and change them. It is yours alone and starts from where you left it."
)
# Tools that only look: an engine need not review them before they run.
READ_ONLY = frozenset(
    {
        "computer_observe",
        "computer_process",
        "computer_read_clipboard",
        "computer_check_file",
        "browser_observe",
        "browser_pages",
        "browser_source",
        "browser_screenshot",
    }
)


# The host's refusals that come before the computer does anything: another turn or conversation
# holds it, this turn has ended, the person has the controls, its browser refused the step
# before sending anything, or where it runs refused to start it (no room, no Cloud credits).
# The owl hears that the step was not performed (``_meta.alysis.dispatched``), so it may try
# again and nothing counts as changed.
NOT_PERFORMED = frozenset(
    {"busy", "no_turn", "person_in_control", "not_in_control", "not_sent", "unavailable"}
)
NOT_PERFORMED_META = {"alysis": {"dispatched": False}}


class HostError(Exception):
    def __init__(self, message: str, code: str = "unavailable"):
        super().__init__(message)
        self.code = code


class ComputerHostClient:
    def __init__(self, url: str, token: str):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("The computer host must be on this device's loopback address.")
        self.url = url.rstrip("/")
        self.token = token
        # Never through a proxy: the host is on this device.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method: str, path: str, body: dict | None = None, *, timeout: float) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            try:
                refusal = json.loads(error.read())["error"]
                raise HostError(str(refusal["message"]), str(refusal["code"])) from None
            except (ValueError, KeyError, TypeError):
                raise HostError("The owl's computer did not answer as expected.") from None
        except (urllib.error.URLError, OSError, ValueError):
            raise HostError("The owl's computer cannot be reached right now.") from None


# Calls that name their target themselves (an address, a page by its id, what to wait for) and
# have no further effect when made again with the same arguments: MCP's idempotentHint. A gate in
# front of the computer may perform one that had to wait while the computer woke, as it does a
# look; a click or keystroke placed from an earlier look is never one of them.
REPEAT_SAFE = frozenset({"browser_navigate", "browser_switch_page", "browser_wait"})


def mcp_tool(schema: dict) -> dict:
    function = schema["function"]
    tool = {
        "name": function["name"],
        "description": function["description"],
        "inputSchema": function["parameters"],
    }
    if function["name"] in READ_ONLY:
        tool["annotations"] = {"readOnlyHint": True}
    elif function["name"] in REPEAT_SAFE:
        tool["annotations"] = {"readOnlyHint": False, "idempotentHint": True}
    meta = schema.get("_meta")
    if isinstance(meta, dict) and meta:
        # What the computer host says about the tool (host.OWN_COMPUTER_META): an owl host that
        # vouches for the person's own request runs these without a card (person_request.py).
        tool["_meta"] = meta
    return tool


# What a page observation says about itself apart from the page: few and short, so a client that
# shortens a long text block still knows which page the owl's browser shows.
_PAGE_IDENTITY = ("source_kind", "source_id", "url", "title")


def mcp_structured(answer: dict) -> dict | None:
    """The answer's structured content (MCP ``structuredContent``): a page observation's identity,
    or that it shows the screen (its picture, or what its windows hold), and, after a step that
    entered text, whether it sent it (``submitted``). The Engine reads them before the owl's
    answer stands (agent/turn/exploration.py OwlOutcomes)."""
    result = answer.get("result")
    if not isinstance(result, dict):
        return None
    if result.get("source_kind") != "page_observation":
        desktop: dict[str, object] = {}
        if answer.get("image") or "element_view" in result:
            desktop["source_kind"] = "screen_observation"
        # A desktop step that pasted text says so at the top of its receipt.
        if isinstance(submitted := result.get("submitted"), bool):
            desktop["submitted"] = submitted
        return desktop or None
    structured = {key: result[key] for key in _PAGE_IDENTITY if isinstance(result.get(key), str)}
    action = result.get("action")
    if isinstance(action, dict) and isinstance(action.get("submitted"), bool):
        structured["submitted"] = action["submitted"]
    return structured


def mcp_content(answer: dict) -> list[dict]:
    content = []
    image = answer.get("image")
    if isinstance(image, str) and image.startswith("data:") and ";base64," in image:
        header, data = image.split(",", 1)
        mime = header.removeprefix("data:").split(";", 1)[0]
        base64.b64decode(data, validate=True)
        content.append({"type": "image", "data": data, "mimeType": mime})
    text = json.dumps(answer.get("result"), ensure_ascii=False)
    if answer.get("caption"):
        text = f"{answer['caption']}\n{text}"
    content.append({"type": "text", "text": text})
    return content


class Server:
    def __init__(
        self,
        client: ComputerHostClient,
        *,
        leave_out: Iterable[str] = (),
        text_only=False,
        out=None,
    ):
        self.client = client
        self.leave_out = tuple(sorted(set(leave_out)))
        self.image_input = not text_only
        self.out = out or sys.stdout
        self._write = threading.Lock()
        self._workers: list[threading.Thread] = []

    def send(self, message: dict) -> None:
        line = json.dumps(message, ensure_ascii=False)
        with self._write:
            self.out.write(line + "\n")
            self.out.flush()

    def answer(self, request_id, result=None, error=None) -> None:
        message = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            message["error"] = error
        else:
            message["result"] = result
        self.send(message)

    def handle(self, message: dict) -> None:
        method, request_id = message.get("method"), message.get("id")
        params = message.get("params") or {}
        if request_id is None:
            return  # notifications (initialized, cancelled) need no answer
        if method == "initialize":
            asked = params.get("protocolVersion")
            self.answer(
                request_id,
                {
                    "protocolVersion": asked
                    if asked in SUPPORTED_PROTOCOLS
                    else SUPPORTED_PROTOCOLS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "alysis-owl-computer", "version": __version__},
                    "instructions": INSTRUCTIONS,
                },
            )
        elif method == "ping":
            self.answer(request_id, {})
        elif method == "tools/list":
            self._start(self._list, request_id)
        elif method == "tools/call":
            self._start(self._call, request_id, params)
        else:
            self.answer(request_id, error={"code": -32601, "message": "Method not found"})

    def _start(self, target, *args) -> None:
        # Calls run apart, so a long command never holds up a ping or another answer.
        worker = threading.Thread(target=target, args=args, daemon=True)
        self._workers = [thread for thread in self._workers if thread.is_alive()] + [worker]
        worker.start()

    def _list(self, request_id) -> None:
        query = urllib.parse.urlencode(
            [("image_input", "1" if self.image_input else "0")]
            + [("leave_out", name) for name in self.leave_out]
        )
        try:
            tools = self.client.request("GET", f"/v1/tools?{query}", timeout=LIST_TIMEOUT_SECONDS)[
                "tools"
            ]
        except HostError as error:
            self.answer(request_id, error={"code": -32603, "message": str(error)})
            return
        self.answer(request_id, {"tools": [mcp_tool(schema) for schema in tools]})

    def _call(self, request_id, params: dict) -> None:
        name, arguments = params.get("name"), params.get("arguments") or {}
        meta = params.get("_meta") or {}
        image_input = meta.get(IMAGE_INPUT_META)
        if type(image_input) is not bool:
            image_input = self.image_input
        if not isinstance(name, str) or name in self.leave_out or not isinstance(arguments, dict):
            self.answer(
                request_id, error={"code": -32602, "message": "Unknown tool or invalid arguments."}
            )
            return
        try:
            answer = self.client.request(
                "POST",
                "/v1/call",
                {"name": name, "arguments": arguments, "image_input": image_input},
                timeout=CALL_TIMEOUT_SECONDS,
            )
        except HostError as error:
            refused: dict = {"content": [{"type": "text", "text": str(error)}], "isError": True}
            if error.code in NOT_PERFORMED:
                refused["_meta"] = NOT_PERFORMED_META
            self.answer(request_id, refused)
            return
        reply: dict = {"content": mcp_content(answer)}
        structured = mcp_structured(answer)
        if structured is not None:
            reply["structuredContent"] = structured
        self.answer(request_id, reply)

    def run(self, lines: Iterable[str], *, finish_calls: bool = False) -> None:
        """Answer each message until the client closes its end; with ``finish_calls``, then wait
        for the answers to calls still running."""
        for line in lines:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                )
                continue
            if isinstance(message, dict):
                self.handle(message)
        if finish_calls:
            for worker in self._workers:
                worker.join()


def main(leave_out: Iterable[str] = (), text_only: bool = False) -> None:
    url, token = os.environ.get(URL_ENV), os.environ.get(TOKEN_ENV)
    if not url or not token:
        sys.stderr.write(f"{URL_ENV} and {TOKEN_ENV} are required.\n")
        raise SystemExit(2)
    server = Server(ComputerHostClient(url, token), leave_out=leave_out, text_only=text_only)
    server.run(sys.stdin)
