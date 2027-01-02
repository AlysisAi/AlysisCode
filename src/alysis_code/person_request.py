"""The person's own request, for one turn: what it permits inside the owl's own computer.

A request the person makes in an owl's own chat is their permission for the work it needs inside
the owl's own computer: a sealed computer of the owl's own that holds only copies of the person's
files. Asking again there with a card, or having a reviewer check each step, adds a wait without
adding safety. Only the host knows who started a turn, so the host vouches for it per prompt (ACP
``session/prompt`` ``_meta.alysis.personRequest``) and names that computer's tools:

    {"ownComputer": {"computer": true, "agents": ["vm_exec"]}}

``true`` stands for the server's own word on each tool (``_meta.alysis.ownComputer: true`` in its
listing: the tool acts only inside that computer); a list names the tools themselves, also those
of the host's agents server that a call reaches through its ``use_tool``. A call the grant covers
runs without a review or a card, at every approval level. Anything else follows the approval mode
as before: tools of any other server, and the person's own request's host actions below. A tool
that declares it asks every time still asks, and read-only mode and deny rules still hold.

The owl's own computer is the owl's to use whoever started the turn (the person's decision): its
desktop, programs, files and browser, input to the websites it opens included, never wait for a
person, also in a routine, an activation, another owl's assignment or a step the host takes by
itself, such as another try at joining a meeting. So a host that this engine tells
``ownComputerEveryTurn`` in ``initialize`` names that computer on every prompt, apart from any
person's request (``session/prompt`` ``_meta.alysis.ownComputer``, the same shape as
``personRequest.ownComputer``), together with the steps of its own that go with it (reading what
its computer shows). Only that part is kept for a turn the person didn't start.

A host that this engine tells ``hostServersEveryTurn`` in ``initialize`` also names, on every
prompt, the built-in servers it runs itself (``session/prompt`` ``_meta.alysis.hostServers``, from
``owlHostActionServers``). That says only whose they are, never what they may do: their tools then
follow the approval level like any tool the session knows, on every turn. A tool that only reads
(its ``readOnlyHint``) runs without asking; any other step asks at the levels that ask, and never
at Full access, unless it declares that it asks every time. Without it, a turn the person didn't
start sees those servers as connections it can't verify, which ask before every call, at Full
access too.

New Owls can also name its mounted built-in servers in ``owlHostActions`` (those this engine
names in ``initialize`` as ``owlHostActionServers``). The Engine admits only the specific scoped
operations below. The host still checks permissions before committing. Their receipts
(``structuredContent.owlHostAction``) confirm the steps they name.

``receiptServers`` names servers the host itself runs for the request whose word that a step ran
to its end (``_meta.alysis.completed``, a command that exited 0) it vouches for. The word of a
server in ``hostServers`` counts the same way, on every turn. Any other server's such mark is
ignored: a connector can't make its own step count as seen through. What it answers is something
the owl saw, and no more (``answered_outside``). The same servers can say that
work they started or asked the person about isn't over (``_meta.alysis.waiting``, its id) and which
work they saw end, well or not (``_meta.alysis.job``): the owl may wait on without repeating itself,
and what it started stays unconfirmed until that end.

``askingServers`` names servers the host itself runs for the request that put their calls to the
person themselves, in a place no owl can answer: the desktop app's own window, with Allow, Always
allow and Don't allow, before each command on the person's computer or before an owl uses their
screen. The Engine doesn't ask again for their calls, so the person is asked once; read-only mode
and deny rules still hold.

The grant lives for one turn and its tool calls, never in process state: executor threads don't
inherit ContextVars, so each tool call is bound to it, as project folders are.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any

# Bounds on what a host may name: a handful of servers and tools is all a computer has.
MAX_SERVERS = 16
MAX_TOOLS_PER_SERVER = 64
MAX_NAME_CHARS = 128

#: The host's own built-in servers it may vouch for in ``owlHostActions`` and name in ``hostServers``.
OWL_HOST_ACTION_SERVERS = ("agents", "data", "email", "device", "computer")
#: Those that give no receipt: a tap on the phone, or a click on the owl's Cloud computer, is answered
#: with what the screen shows.
_SHOWS_ITS_ANSWER = frozenset({"device", "computer"})
# The host's Email tools whose receipt confirms the step happened, by the receipt kind it gives.
_EMAIL_RECEIPTS = {
    "EMAIL_SEND_MESSAGE": "messageSent",
    "EMAIL_SAVE_DRAFT": "draftSaved",
    "EMAIL_MOVE_MESSAGES": "messagesMoved",
    "EMAIL_CHANGE_ADDRESS": "addressChanged",
}
# The receipt of a change to one of the owl's automations: made, changed, paused, resumed, started once or deleted. A new
# schedule has a receipt of its own, which says when it runs.
_ROUTINE_RECEIPT = "routineStep"
_ROUTINE_CHANGES = frozenset({"create", "update", "pause", "resume", "run_now"})
# The receipt of the settings tool's changes: the setting changed, or its card is in front of the
# person. Its lookups are reads (`_APP_SETTINGS_LOOKUPS`).
_SETTINGS_RECEIPT = "settingsStep"
# The receipt of the tool that hangs up the person's live call with the owl.
_CALL_ENDED_RECEIPT = "callEnded"
# The receipt of the host's own picture tools, which draw with the person's own image key: the picture is in their chat.
_PICTURE_RECEIPT = "pictureMade"
_PICTURE_TOOLS = frozenset({"generate_image", "edit_image"})
#: Receipt kinds that confirm a step of the host's Email, automation, settings, call or picture tools (owl_turn.py).
HOST_STEP_RECEIPTS = frozenset(
    {
        *_EMAIL_RECEIPTS.values(),
        _ROUTINE_RECEIPT,
        _SETTINGS_RECEIPT,
        _CALL_ENDED_RECEIPT,
        _PICTURE_RECEIPT,
    }
)

#: The Engine's own tools that change files in the owl's folder.
FILE_CHANGE_TOOLS = frozenset(
    {
        "fs_copy",
        "fs_delete",
        "fs_edit",
        "fs_mkdir",
        "fs_move",
        "fs_write",
        "git_apply_patch",
        "image_generate",
    }
)
#: Those and the Engine's document tool, which writes one new file: they note what each step did.
FILE_STEP_TOOLS = FILE_CHANGE_TOOLS | {"document_operation"}
#: The receipt of such a step that ended: the Engine made the changes itself, so it attests to them.
FILE_CHANGE_RECEIPT = "fileChange"
#: The receipt of such a step that failed and left every file as it was: the Engine looked.
FILE_UNCHANGED_RECEIPT = "fileUnchanged"
#: How the Engine's own document tool says that it wrote the document asked for. It then wrote the
#: file itself, as the tools above do. Any other status wrote none.
DOCUMENT_WRITTEN_STATUSES = frozenset({"created", "edited", "recalculated"})
#: Receipt kinds the host's own agents server gives any other step it carried out itself: a step of
#: the owl's own (when it looks again, a line in its log, a card in the chat), another change it
#: made, or a look it did.
AGENTS_STEP_RECEIPTS = frozenset({"ownStep", "hostStep", "hostRead"})
# A command or program on the owl's own computer, or a file there: its own answer, which the owl
# read, says what came of it, whether it went well or not.
OWN_COMPUTER_COMMAND = "ownComputerCommand"

#: The agents server's own way to run one of its tools that a turn does not list: the call runs that
#: tool exactly as a direct call would, and its result comes back unchanged.
_AGENTS_CALL_THROUGH = "use_tool"
#: The agents server's tools that act on the owl's computer. Its other tools are steps of the host's
#: own.
_AGENTS_COMPUTER_TOOLS = frozenset({"vm_exec"})


def engine_step_receipt(
    tool_name: str, metadata: Mapping[str, Any], result: Mapping[str, Any]
) -> dict[str, str] | None:
    """The receipt of a step one of the Engine's own tools carried out, or None if it attests to
    nothing.

    A tool declared to only read changed nothing, whatever it looked at (a page, a file, which
    tools are ready). A file check opened the file and reports what it saw. The document tool
    wrote the document it names. Without a receipt the turn would count such a step as work whose
    outcome nobody knows, and hold back a right answer.
    """
    if metadata.get("tool_type") != "builtin":
        return None
    if metadata.get("read_only_context") is True or tool_name == "artifact_check":
        return {"kind": "read"}
    if tool_name == "document_operation" and result.get("status") in DOCUMENT_WRITTEN_STATUSES:
        return {"kind": FILE_CHANGE_RECEIPT}
    return None


def answered_outside(metadata: Mapping[str, Any], result: Mapping[str, Any], grant: Any) -> bool:
    """Whether an app or tool server the person connected, or the host's server for the phone or the
    Cloud computer, answered a step, and not with an error.

    Its answer is something the owl saw, and all there is to see: nobody else can say what the
    step did. It confirms no more than that. The host's other servers confirm their steps with
    receipts, so one without a receipt stays unconfirmed.
    """
    from .hub_apps import AnsweredHubStep, is_hub_plugin

    if metadata.get("tool_type") != "mcp":
        return False
    if is_hub_plugin(metadata.get("plugin_id")):
        return isinstance(result, AnsweredHubStep)
    server_id = result.get("server_id")
    if (
        not isinstance(server_id, str)
        or metadata.get("mcp_server_id") != server_id
        or metadata.get("mcp_tool_id") != result.get("tool_name")
        or result.get("is_error") is not False
        or "waiting_for_job" in result
    ):
        return False
    # A built-in server's id gets a number behind it when another server has the name.
    name, _separator, number = server_id.rpartition("-")
    built_in = name if number.isdigit() else server_id
    if built_in in _SHOWS_ITS_ANSWER:
        return True
    return built_in not in OWL_HOST_ACTION_SERVERS and not (
        isinstance(grant, OwnComputerGrant) and grant.names(server_id)
    )


def is_call_through(server_id: str | None, tool_name: str) -> bool:
    """Whether this tool is the agents server's way to run another of its tools."""
    return server_id == "agents" and tool_name == _AGENTS_CALL_THROUGH


def called_through(
    server_id: str | None, tool_name: str, arguments: Mapping[str, Any] | None
) -> str | None:
    """The agents server's tool a call runs through its call-through tool, or None."""
    if not is_call_through(server_id, tool_name):
        return None
    name = arguments.get("name") if isinstance(arguments, Mapping) else None
    if not isinstance(name, str):
        return None
    # The owl chooses the spelling. One name per step, the one an approval is bound to (its
    # identity drops the space around a name), so a rule of the person's and a kept choice read
    # the same step.
    name = unicodedata.normalize("NFC", name).strip()
    return name if name and name != _AGENTS_CALL_THROUGH else None


class PersonRequestError(ValueError):
    """The host's ``personRequest`` value is not one this engine reads."""


@dataclass(frozen=True)
class OwnComputerGrant:
    """What the host allows on the authority of the person's own chat request."""

    # Servers whose tools count when they say they stay inside the owl's own computer.
    declared_servers: frozenset[str] = frozenset()
    # Tools the host names itself, as (server id, tool name).
    tools: frozenset[tuple[str, str]] = frozenset()
    owl_host_actions: frozenset[str] = frozenset()
    # Servers the host itself runs for this request whose word that a step ran to its end
    # (``_meta.alysis.completed``) it vouches for, as ``receiptServers`` names them.
    receipt_servers: frozenset[str] = frozenset()
    # Servers the host itself runs for this request that ask the person before each call
    # themselves, as ``askingServers`` names them: the Engine doesn't ask a second time.
    asking_servers: frozenset[str] = frozenset()
    # The built-in servers the host runs itself, as ``hostServers`` names them on every turn: whose
    # they are, never what they may do (their tools follow the approval level).
    host_servers: frozenset[str] = frozenset()

    def permits(
        self,
        server_id: str | None,
        tool_name: str,
        stays_inside: bool,
        arguments: Mapping[str, Any] | None = None,
    ) -> bool:
        if not server_id:
            return False
        if (server_id, tool_name) in self.tools:
            return True
        through = called_through(server_id, tool_name, arguments)
        if through is not None and (server_id, through) in self.tools:
            # The agents server runs the named tool exactly as a direct call would.
            return True
        return stays_inside and server_id in self.declared_servers

    def computer_command(
        self,
        server_id: str | None,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        stays_inside: bool,
        tells_outcome: bool,
    ) -> bool:
        """Whether a call runs a command or a program on the owl's own computer, or handles a file
        there, directly or through ``use_tool``: its own answer says what came of it
        (``tool_tells_outcome``), which a look at the screen wouldn't."""
        if server_id == "agents":
            name = called_through(server_id, tool_name, arguments) or tool_name
            return name in _AGENTS_COMPUTER_TOOLS and (server_id, name) in self.tools
        return tells_outcome and self.permits(server_id, tool_name, stays_inside)

    def has_computer(self) -> bool:
        """Whether the owl has a computer of its own on this turn. A place named outside of the
        chat's own folder is on that computer, not on the host the Engine runs on."""
        return bool(self.declared_servers) or any(
            server != "agents" or name in _AGENTS_COMPUTER_TOOLS for server, name in self.tools
        )

    def lacks_computer(
        self, server_id: str | None, tool_name: str, arguments: Mapping[str, Any] | None = None
    ) -> bool:
        """Whether a call needs the owl's own computer on a turn that has none. The host lists that
        computer's command tool on every turn, so that the tools of a chat stay the same, and names
        it beside its own steps only on a turn that has the computer."""
        name = called_through(server_id, tool_name, arguments) or tool_name
        return (
            server_id == "agents"
            and name in _AGENTS_COMPUTER_TOOLS
            and server_id in self.host_servers
            and any(server == server_id for server, _tool in self.tools)
            and (server_id, name) not in self.tools
        )

    def names(self, server_id: str) -> bool:
        """Whether the host names this server as one of its own, in whatever way."""
        return (
            server_id in self.declared_servers | self.receipt_servers | self.asking_servers
            or self.runs(server_id)
            or any(server == server_id for server, _tool in self.tools)
        )

    def runs(self, server_id: Any) -> bool:
        """Whether the host vouches for this built-in server as its own on this turn: for the
        person's request (``owlHostActions``) or on every turn (``hostServers``)."""
        return isinstance(server_id, str) and (
            server_id in self.owl_host_actions or server_id in self.host_servers
        )

    def merged(self, other: OwnComputerGrant | None) -> OwnComputerGrant:
        """This grant together with another one for the same turn."""
        if other is None:
            return self
        return OwnComputerGrant(
            self.declared_servers | other.declared_servers,
            self.tools | other.tools,
            self.owl_host_actions | other.owl_host_actions,
            self.receipt_servers | other.receipt_servers,
            self.asking_servers | other.asking_servers,
            self.host_servers | other.host_servers,
        )

    def to_payload(self) -> dict[str, Any]:
        """A plain form for the prompt queue; ``from_payload`` reads it back."""
        return {
            "declared_servers": sorted(self.declared_servers),
            "tools": sorted([server, tool] for server, tool in self.tools),
            "owl_host_actions": sorted(self.owl_host_actions),
            "receipt_servers": sorted(self.receipt_servers),
            "asking_servers": sorted(self.asking_servers),
            "host_servers": sorted(self.host_servers),
        }

    def vouches_completion(self, server_id: Any) -> bool:
        """Whether the host vouches for this server's word that a step ran to its end: it named
        the server for that, or runs it itself (``hostServers``)."""
        return isinstance(server_id, str) and (
            server_id in self.receipt_servers or server_id in self.host_servers
        )

    def host_asks(self, server_id: Any) -> bool:
        """Whether the host puts every call of this server to the person itself."""
        return isinstance(server_id, str) and server_id in self.asking_servers

    @classmethod
    def from_payload(cls, raw: Any) -> OwnComputerGrant | None:
        if raw is None:
            return None
        if not isinstance(raw, Mapping):
            raise PersonRequestError("A queued own-computer grant must be an object.")
        servers, tools = raw.get("declared_servers"), raw.get("tools")
        host_actions = _owl_host_action_servers(raw.get("owl_host_actions", []))
        receipt_servers = raw.get("receipt_servers", [])
        asking_servers = raw.get("asking_servers", [])
        host_servers = _owl_host_action_servers(raw.get("host_servers", []))
        if not isinstance(servers, list) or not all(_name(server) for server in servers):
            raise PersonRequestError("A queued own-computer grant names its servers by id.")
        if not _server_names(receipt_servers):
            raise PersonRequestError("A queued own-computer grant names its receipt servers by id.")
        if not _server_names(asking_servers):
            raise PersonRequestError("A queued own-computer grant names its asking servers by id.")
        if not isinstance(tools, list) or not all(
            isinstance(pair, list) and len(pair) == 2 and all(_name(part) for part in pair)
            for pair in tools
        ):
            raise PersonRequestError("A queued own-computer grant names its tools as pairs.")
        if len(servers) > MAX_SERVERS or len(tools) > MAX_SERVERS * MAX_TOOLS_PER_SERVER:
            raise PersonRequestError("A queued own-computer grant names too much.")
        grant = cls(
            frozenset(servers),
            frozenset((pair[0], pair[1]) for pair in tools),
            host_actions,
            frozenset(receipt_servers),
            frozenset(asking_servers),
            host_servers,
        )
        return grant if grant.names_anything() else None

    def names_anything(self) -> bool:
        return bool(
            self.declared_servers
            or self.tools
            or self.owl_host_actions
            or self.receipt_servers
            or self.asking_servers
            or self.host_servers
        )


def _name(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= MAX_NAME_CHARS


def _server_names(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= MAX_SERVERS
        and all(_name(server) for server in value)
    )


def _owl_host_action_servers(raw: Any) -> frozenset[str]:
    if not isinstance(raw, list) or not all(server in OWL_HOST_ACTION_SERVERS for server in raw):
        raise PersonRequestError("An owl host action grant must list built-in servers.")
    return frozenset(raw)


def own_computer_grant(person_request: Any) -> OwnComputerGrant | None:
    """The grant in a host's ``personRequest`` value, or None when it names nothing.

    Server names are the host's, as in ``session/new``'s ``mcpServers``; they map to server ids
    the way those servers' names do. Anything malformed is refused, never half read.
    """
    from .mcp.config import host_server_id

    if person_request is None:
        return None
    if not isinstance(person_request, Mapping):
        raise PersonRequestError("personRequest must be an object.")
    raw = person_request.get("ownComputer")
    host_actions = _owl_host_action_servers(person_request.get("owlHostActions", []))
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise PersonRequestError("personRequest.ownComputer must map server names to tools.")
    if len(raw) > MAX_SERVERS:
        raise PersonRequestError("personRequest.ownComputer names too many servers.")
    declared: set[str] = set()
    tools: set[tuple[str, str]] = set()
    for name, value in raw.items():
        if not _name(name):
            raise PersonRequestError("personRequest.ownComputer has a server without a name.")
        server_id = host_server_id(name)
        if value is True:
            declared.add(server_id)
        elif isinstance(value, list):
            if len(value) > MAX_TOOLS_PER_SERVER or not all(_name(tool) for tool in value):
                raise PersonRequestError(
                    f"personRequest.ownComputer[{name!r}] must list tool names."
                )
            tools.update((server_id, tool) for tool in value)
        elif value is not False:
            raise PersonRequestError(
                f"personRequest.ownComputer[{name!r}] must be true or a list of tool names."
            )
    receipts = _host_servers(person_request, "receiptServers")
    asking = _host_servers(person_request, "askingServers")
    grant = OwnComputerGrant(
        frozenset(declared),
        frozenset(tools),
        host_actions,
        frozenset(host_server_id(name) for name in receipts),
        frozenset(host_server_id(name) for name in asking),
    )
    return grant if grant.names_anything() else None


def every_turn_grant(own_computer: Any, host_servers: Any = None) -> OwnComputerGrant | None:
    """The grant in a host's every-turn ``ownComputer`` value (``{server: true | [tool, ...]}``):
    the owl's own computer and the host's own steps that go with it, kept whoever started the turn;
    and its ``hostServers``, the built-in servers it runs itself. It names tools and servers only,
    never a host action, a receipt or an asking server."""
    servers = frozenset()
    if host_servers is not None:
        try:
            servers = _owl_host_action_servers(host_servers)
        except PersonRequestError:
            raise PersonRequestError("hostServers must list built-in servers.") from None
    computer = None
    if own_computer is not None:
        try:
            computer = own_computer_grant({"ownComputer": own_computer})
        except PersonRequestError as error:
            message = str(error).replace("personRequest.ownComputer", "ownComputer")
            raise PersonRequestError(message) from None
    if not servers:
        return computer
    return OwnComputerGrant(host_servers=servers).merged(computer)


def _host_servers(person_request: Mapping[str, Any], key: str) -> list[str]:
    names = person_request.get(key, [])
    if not isinstance(names, list) or not all(_name(name) for name in names):
        raise PersonRequestError(f"personRequest.{key} must list server names.")
    if len(names) > MAX_SERVERS:
        raise PersonRequestError(f"personRequest.{key} names too many servers.")
    return names


def tool_stays_in_own_computer(raw_tool: Any) -> bool:
    """Whether a listed tool says it acts only inside the owl's own computer
    (``_meta.alysis.ownComputer: true``). It counts only for a server a grant names."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    return isinstance(alysis, Mapping) and alysis.get("ownComputer") is True


_current: ContextVar[OwnComputerGrant | None] = ContextVar("own_computer_grant", default=None)


@contextmanager
def grant_scope(grant: OwnComputerGrant | None):
    token = _current.set(grant)
    try:
        yield
    finally:
        _current.reset(token)


def permitted_by_request(
    server_id: str | None,
    tool_name: str,
    stays_inside: bool,
    arguments: Mapping[str, Any] | None = None,
) -> bool:
    """Whether the current turn's grant (the owl's own computer, and the person's own request)
    permits this tool call without asking."""
    grant = _current.get()
    return grant is not None and grant.permits(server_id, tool_name, stays_inside, arguments)


def own_computer_missing(
    server_id: str | None, tool_name: str, arguments: Mapping[str, Any] | None = None
) -> bool:
    """Whether this call needs the owl's own computer and the current turn has none."""
    grant = _current.get()
    return grant is not None and grant.lacks_computer(server_id, tool_name, arguments)


def shows_own_screen(server_id: str | None, tool_name: str, *, host: bool) -> bool:
    """The host's own call tool that shows the owl's screen to the person on their call, or stops it.

    It changes nothing on any computer and reaches no one but the person on the call, who can stop it
    there, so it never waits for an approval, whoever started the turn.
    """
    return host and server_id == "agents" and tool_name == "show_screen"


def hides_persons_words(server_id: str | None, tool_name: str, *, host: bool) -> bool:
    """The host's own step that hides a password, code, key or card number the person wrote in
    the conversation (hidden_words.py): the engine's copies lose the same words."""
    return host and server_id == "agents" and tool_name == "hide_secret"


def asked_by_host(server_id: str | None) -> bool:
    """Whether the current turn's host puts every call of this server to the person itself."""
    grant = _current.get()
    return grant is not None and grant.host_asks(server_id)


def mounted_owl_server(server_id: str) -> bool:
    """The host explicitly vouched for this built-in server as its own on this turn: for the
    person's request (``owlHostActions``) or on every turn (``hostServers``)."""
    grant = _current.get()
    return grant is not None and grant.runs(server_id)


def ambiguous_owl_binding(server_id: str | None, tool_name: str, *, host: bool) -> bool:
    """A same-name connection must not inherit a built-in grant or displace its review."""
    if not server_id:
        return False
    base, separator, suffix = server_id.partition("-")
    if not (
        (base == "agents" and tool_name in {"memory_update", "trigger"})
        or (base == "data" and tool_name == "data_describe")
    ):
        return False
    if not mounted_owl_server(base):
        return False
    # with_host_servers adds a numeric suffix on an ID collision. The grant
    # and receipts still refer to the original, unsuffixed identity.
    return (not host and not separator) or (host and suffix.isdigit())


def host_schedule_tool(name: str, metadata: Any) -> bool:
    """Only the host's own trigger binding can review or attest to a schedule."""
    return (
        name == "mcp__agents__trigger"
        and isinstance(metadata, dict)
        and metadata.get("tool_type") == "mcp"
        and metadata.get("mcp_server_id") == "agents"
        and metadata.get("host_mcp_tool") == "trigger"
    )


def host_attach_tool(name: str, metadata: Any) -> bool:
    """The host's own step that puts a finished file in the chat, for the person to open."""
    return (
        name == "mcp__agents__attach_file"
        and isinstance(metadata, dict)
        and metadata.get("tool_type") == "mcp"
        and metadata.get("mcp_server_id") == "agents"
        and metadata.get("host_mcp_tool") == "attach_file"
    )


def schedule_target_matches(arguments: Mapping[str, Any], result: Mapping[str, Any]) -> bool:
    """A preview and a receipt must each address the exact requested owl."""
    if "for_bot_id" not in arguments:
        return "forBotId" not in result
    target = arguments["for_bot_id"]
    if not isinstance(target, str) or not target.strip():
        return False
    return result.get("forBotId") == target.strip()


# The actions of the built-in app_settings tool that only look something up: a setting, where
# something is in the app, the theme guide or its history. Its other actions change the app or
# put a control in the chat, so they keep the normal review.
_APP_SETTINGS_LOOKUPS = frozenset({"find", "get", "places", "theme", "theme_history"})


def owl_host_read_by_request(
    server_id: str | None, tool_name: str, arguments: Mapping[str, Any]
) -> bool:
    """Whether a call to a built-in tool the host mounted for this request only looks, by its
    arguments: a tool with several actions can also change things with its others."""
    return (
        isinstance(arguments, Mapping)
        and owl_host_action(_current.get(), server_id, tool_name, arguments) == "read"
    )


def host_call_reads(grant: Any, metadata: Any, arguments: Any) -> bool:
    """The same for a call a turn ran, by its tool's metadata: only the host's own binding of a
    built-in tool, never a same-name tool of another server."""
    if not isinstance(metadata, Mapping) or metadata.get("tool_type") != "mcp":
        return False
    server_id, tool_name = metadata.get("mcp_server_id"), metadata.get("host_mcp_tool")
    return (
        isinstance(grant, OwnComputerGrant)
        and isinstance(server_id, str)
        and isinstance(tool_name, str)
        and isinstance(arguments, Mapping)
        and owl_host_action(grant, server_id, tool_name, arguments) == "read"
    )


def owl_host_action_by_request(
    server_id: str | None, tool_name: str, arguments: Mapping[str, Any]
) -> bool:
    """Allow scoped built-in actions that the host independently validates and records.

    Only the person's own request allows them: a server the host names on every turn is known, and
    its tools follow the approval level."""
    grant = _current.get()
    return (
        grant is not None
        and server_id in grant.owl_host_actions
        and owl_host_action(grant, server_id, tool_name, arguments)
        in {"read_data", "memory", "schedule"}
    )


def owl_host_action(
    grant: OwnComputerGrant | None,
    server_id: str | None,
    tool_name: str,
    arguments: Mapping[str, Any],
) -> str | None:
    """What a call on a built-in server the host runs itself does, whoever started the turn.

    It says which step the host's receipt can confirm, never that the step may run."""
    if grant is None or not grant.runs(server_id):
        return None
    if server_id == "data" and tool_name == "data_describe":
        # Looking up saved data is safe. A supplied SELECT needs the normal policy.
        return "read_data" if set(arguments) <= {"id"} else None
    if server_id == "email":
        # A receipt can verify these, but the normal approval rules still apply.
        return _EMAIL_RECEIPTS.get(tool_name)
    if server_id != "agents":
        return None
    action = arguments.get("action")
    if (
        tool_name == "session_search"
        or (tool_name == "trigger_info" and arguments.get("include_address", False) is False)
        # Given nothing at all it lists the places the owl could work on. With any argument it may
        # choose one, so it follows the approval level, whatever the argument says.
        or (tool_name == "select_computer" and not arguments)
        or (
            tool_name == "app_settings"
            and isinstance(action, str)
            and action in _APP_SETTINGS_LOOKUPS
        )
    ):
        return "read"
    if tool_name == "app_settings" and isinstance(action, str):
        # A receipt can verify a change, but the normal approval rules still apply.
        return _SETTINGS_RECEIPT
    if tool_name == "memory_update" and arguments.get("action") in (
        "append",
        "prefer",
        "replace",
        "supersede",
    ):
        return "memory"
    if tool_name == "memory_update" and arguments.get("action") in ("forget", "remove"):
        # A receipt can verify a removal, but the normal approval rules still apply.
        return "memoryRemoval"
    if (
        tool_name == "trigger"
        and arguments.get("action") in ("create", "review")
        and arguments.get("when") == "schedule"
    ):
        # A targeted receipt can verify a write, never authorize one.
        return "targetSchedule" if "for_bot_id" in arguments else "schedule"
    called, inner = tool_name, arguments
    if tool_name == _AGENTS_CALL_THROUGH:
        called, inner = arguments.get("name"), arguments.get("arguments")
    if called == "end_call":
        # The host hangs up only the live call its own person has with this owl.
        return _CALL_ENDED_RECEIPT
    if called in _PICTURE_TOOLS:
        # A receipt can verify these, but the normal approval rules still apply.
        return _PICTURE_RECEIPT
    action = inner.get("action") if isinstance(inner, Mapping) else None
    if called == "delete_trigger" or (
        called == "trigger" and isinstance(action, str) and action in _ROUTINE_CHANGES
    ):
        # A receipt can verify these, but the normal approval rules still apply.
        return _ROUTINE_RECEIPT
    return None


def owl_host_receipt_kind(
    grant: Any,
    server_id: str | None,
    tool_name: str,
    arguments: Mapping[str, Any],
) -> str | None:
    """The receipt that would confirm this step, on any built-in server the host runs itself.

    A receipt says what the host did, whoever started the turn, so a routine's own run reads it
    as the person's request does (``hostServers``). It never decides whether a step may run:
    that is ``owl_host_action_by_request``, on the person's request alone.
    """
    if not isinstance(grant, OwnComputerGrant):
        return None
    own = replace(grant, owl_host_actions=grant.owl_host_actions | grant.host_servers)
    return owl_host_action(own, server_id, tool_name, arguments)


def agents_step_receipt(grant: Any, server_id: str | None, receipt: Any) -> str | None:
    """The kind of step the host's own agents or data server says it carried out, or None. The
    caller checks that the call went to the host's own binding of that server."""
    if (
        not isinstance(grant, OwnComputerGrant)
        or server_id not in {"agents", "data"}
        or server_id not in grant.owl_host_actions | grant.host_servers
        or not isinstance(receipt, Mapping)
    ):
        return None
    kind = receipt.get("kind")
    return kind if isinstance(kind, str) and kind in AGENTS_STEP_RECEIPTS else None


def turn_tools(session: Any, tools: dict[str, Any]) -> dict[str, Any]:
    """The turn's tools, each call bound to the session's grant for this turn (if any)."""
    grant = getattr(session, "own_computer_grant", None)
    if not isinstance(grant, OwnComputerGrant):
        return tools
    result = {}
    for name, tool in tools.items():

        def run(arguments, original=tool.run):
            with grant_scope(grant):
                return original(arguments)

        result[name] = replace(tool, run=run)
    return result


__all__ = [
    "AGENTS_STEP_RECEIPTS",
    "HOST_STEP_RECEIPTS",
    "FILE_CHANGE_RECEIPT",
    "DOCUMENT_WRITTEN_STATUSES",
    "FILE_CHANGE_TOOLS",
    "FILE_STEP_TOOLS",
    "FILE_UNCHANGED_RECEIPT",
    "OWL_HOST_ACTION_SERVERS",
    "OWN_COMPUTER_COMMAND",
    "OwnComputerGrant",
    "PersonRequestError",
    "agents_step_receipt",
    "answered_outside",
    "called_through",
    "engine_step_receipt",
    "grant_scope",
    "host_attach_tool",
    "host_call_reads",
    "host_schedule_tool",
    "every_turn_grant",
    "is_call_through",
    "own_computer_grant",
    "owl_host_action",
    "mounted_owl_server",
    "owl_host_action_by_request",
    "owl_host_read_by_request",
    "owl_host_receipt_kind",
    "permitted_by_request",
    "schedule_target_matches",
    "tool_stays_in_own_computer",
    "turn_tools",
]


def tool_only_browses(raw_tool: Any) -> bool:
    """Whether a listed tool of the owl's own computer says it only moves about or reads pages in
    its browser (``_meta.alysis.onlyBrowses: true``, with ``noWebsiteInput``): one that fails has
    changed nothing a website or the person receives, as a failed web read hasn't."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    return (
        isinstance(alysis, Mapping)
        and alysis.get("ownComputer") is True
        and alysis.get("noWebsiteInput") is True
        and alysis.get("onlyBrowses") is True
    )


def tool_tells_outcome(raw_tool: Any) -> bool:
    """Whether a listed tool of the owl's own computer says that its own answer tells what came of
    the step (``_meta.alysis.tellsOutcome: true``): a command, a program or a file there, never
    pointer or keyboard input, whose effect only a look at the screen shows."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    return (
        isinstance(alysis, Mapping)
        and alysis.get("ownComputer") is True
        and alysis.get("noWebsiteInput") is True
        and alysis.get("tellsOutcome") is True
    )


def tool_only_starts(raw_tool: Any) -> bool:
    """Whether a listed tool that tells its outcome only starts a program
    (``_meta.alysis.onlyStarts: true``): its answer says that it runs, or why it doesn't. What the
    program did is told by a later step there, or by a look at the screen."""
    return tool_tells_outcome(raw_tool) and raw_tool["_meta"]["alysis"].get("onlyStarts") is True


def tool_shows_screen(raw_tool: Any) -> bool:
    """Whether a listed tool of the owl's own computer says it looks at what its screen or its
    browser's page shows now (``_meta.alysis.showsScreen: true``), not at its clipboard, files,
    programs or list of pages. Such a look shows what an earlier step there did."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    return (
        isinstance(alysis, Mapping)
        and alysis.get("ownComputer") is True
        and alysis.get("showsScreen") is True
    )


def tool_up_front_with(raw_tool: Any) -> tuple[str, ...]:
    """The tools of its own server a listed tool says go up front with it
    (``_meta.alysis.upFrontWith``): the step its result tells the model to take next. A few
    exact names; anything else is ignored."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    names = alysis.get("upFrontWith") if isinstance(alysis, Mapping) else None
    if not isinstance(names, list):
        return ()
    return tuple(
        dict.fromkeys(
            name
            for name in names[:4]
            if isinstance(name, str) and 0 < len(name) <= 64 and name.isprintable()
        )
    )


def _engine_tool_named(raw_tool: Any, mark: str) -> str:
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    name = alysis.get(mark) if isinstance(alysis, Mapping) else None
    return name if isinstance(name, str) and 0 < len(name) <= 64 and name.isprintable() else ""


def tool_stands_in_for(raw_tool: Any) -> str:
    """The Engine's own tool a listed tool does the job of where a session has none
    (``_meta.alysis.standsInFor: "<name>"``): a host's tool that needs something set up first, so
    a session with that tool of its own leaves this one out. Empty for any other tool."""
    return _engine_tool_named(raw_tool, "standsInFor")


def tool_goes_before(raw_tool: Any) -> str:
    """The Engine's own tool a listed tool goes before (``_meta.alysis.goesBefore: "<name>"``): the
    person set up a way of their own to do that job, so the Engine's own waits behind tool_search.
    Empty for any other tool."""
    return _engine_tool_named(raw_tool, "goesBefore")


def tool_gives_no_website_input(raw_tool: Any) -> bool:
    """Whether a listed tool of the owl's own computer says it gives no input a website could
    receive (``_meta.alysis.noWebsiteInput: true``: its browser's reading and moving about, its
    programs and files). Such a step that shows a page only looked at it."""
    meta = raw_tool.get("_meta") if isinstance(raw_tool, Mapping) else None
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    return (
        isinstance(alysis, Mapping)
        and alysis.get("ownComputer") is True
        and alysis.get("noWebsiteInput") is True
    )
