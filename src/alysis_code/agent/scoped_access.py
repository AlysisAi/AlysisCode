"""Reviewed sandbox permissions. Never changes the baseline sandbox configuration.

Model arguments are proposals. Only this host-side admission path may turn a proposal
into runner settings, after path validation and the normal action approval authority.
Operation grants expire with their command tree. Explicit turn grants are held
only in this tool assembly, cleared at the next user message or policy rebuild.
Session grants and human-approved profiles live in protected host storage.

A file tool's approved read of an outside folder is remembered for the rest of the
user turn, for file-tool reads only. It is not a turn grant: commands inherit
nothing from it and it never admits a write.

In "Ask first" a new file outside the project is one question: the folder access and
the file's text are the same call, so one card shows both, unless they are too long for one
message. Deleting files there is one question too: the access card names each of them and
says that it goes. An owl asks the same way, and its card for deleting still goes to a
person every time. Reading back exactly the file such a write left, unchanged, asks
nothing: its text came from this chat.

With Full access and no sandbox nothing is asked for or granted: a file tool works on an
outside file as a command there does. Alysis's own data, credential folders, agent and
repository metadata and deny rules stay closed to it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..command_deletes import MAX_LISTED
from ..command_redaction import CHANGED_LINES
from ..config import ConfigError, split_verify_command_parts
from ..host_file_policy import HostFilePolicy, HostFilePolicyError, SecondPlaceError
from ..macos_access import FileIdentity, environment_identity, environment_names, file_identity
from ..macos_network import (
    SocketIdentity,
    network_domains,
    private_network_endpoints,
    socket_identity,
)
from ..project_folders import allowed_roots
from ..sandbox_settings import ShellSandboxSettings
from ..sensitive_paths import in_key_folder
from ..surface import ApprovalRequest
from ..surface.types import StandingApproval
from ..text_file_encoding import UNKNOWN_ENCODING
from ..tools.fs import (
    FilePrecondition,
    FsError,
    PreparedFsEdit,
    PreparedFsWrite,
    capture_file_precondition,
    classify_sensitive_path,
    prepare_fs_edit,
    prepare_fs_write,
    text_to_replace,
)
from .errors import ApprovalDeclinedError
from .sandbox_access_store import SandboxAccessStore


@dataclass(frozen=True, slots=True)
class SandboxAccessApproval(ApprovalRequest):
    """Internal type; untrusted tool metadata cannot opt into external-path review."""

    authentication: bool = False
    # Host-validated identities, never model-supplied preview/metadata or bytes.
    authentication_files: tuple[FileIdentity, ...] = ()


@dataclass(frozen=True, slots=True)
class NewFile:
    """A file that does not exist yet, as one fs_write call would create it."""

    path: Path
    folder: Path
    content: str
    diff: str

    @property
    def name_in_folder(self) -> str:
        return self.path.relative_to(self.folder).as_posix()

    def as_request(self) -> ApprovalRequest:
        """The question this change would ask by itself."""
        return ApprovalRequest(
            kind="fs_write", reason="", preview=self.diff, files=[self.name_in_folder]
        )

    @classmethod
    def proposed(cls, path: Path, folder: Path, content: Any) -> NewFile | None:
        if (
            not isinstance(content, str)
            or not content
            or path.resolve() != path
            or os.path.lexists(path)
            or not path.is_relative_to(folder)
            or path == folder
            or classify_sensitive_path(str(path)).sensitive
        ):
            return None
        from .tools_assembly import _unified_diff

        diff = _unified_diff("", content, path.relative_to(folder).as_posix())
        return cls(path, folder, content, diff)


@dataclass(frozen=True, slots=True)
class ChangedFile:
    """What one fs_write or fs_edit call would make of a file whose reading is already allowed.

    The card shows lines that are in the file now, so nothing is proposed for any other file.
    ``prepared`` holds the state of that file too: a call that prepares the same makes the same.
    """

    folder: Path
    kind: str
    prepared: PreparedFsEdit | PreparedFsWrite
    diff: str
    in_owl_chat: bool = False

    @property
    def path(self) -> Path:
        return self.prepared.path_obj

    def as_request(self) -> ApprovalRequest:
        """The question this change would ask by itself."""
        name = self.path.relative_to(self.folder).as_posix()
        return ApprovalRequest(kind=self.kind, reason="", preview=self.diff, files=[name])

    @classmethod
    def proposed(
        cls, kind: str, named: Path, folder: Path, args: dict[str, Any], *, in_owl_chat: bool
    ) -> ChangedFile | None:
        path = named.resolve()
        if (
            named.is_symlink()
            or not path.is_relative_to(folder)
            or classify_sensitive_path(str(path)).sensitive
        ):
            return None
        name = path.relative_to(folder).as_posix()
        prepared: PreparedFsEdit | PreparedFsWrite
        try:
            if kind == "fs_edit":
                prepared = prepare_fs_edit(root=folder, path=name, edits=args.get("edits") or [])
                before = prepared.original_text
            else:
                if not isinstance(args.get("content"), str):
                    return None
                prepared = prepare_fs_write(
                    root=folder, path=name, content=args["content"], encoding=args.get("encoding")
                )
                before = text_to_replace(prepared)
        except (FsError, OSError, ValueError):
            return None  # The tool itself says what is wrong, as it always did.
        if prepared.encoding == UNKNOWN_ENCODING or not prepared.precondition.exists:
            return None
        from .tools_assembly import _MAX_CHANGE_PREVIEW_CHARS, _unified_diff

        diff = _unified_diff(before, prepared.new_text, name)
        if not 0 < len(diff) <= _MAX_CHANGE_PREVIEW_CHARS:
            return None
        return cls(folder, kind, prepared, diff, in_owl_chat)


# The longest line that the app takes from the engine (its ideBridgeProtocol.ts), without the room
# for the paths and the rest of a question. It stops an engine that sends a longer one.
_LONGEST_MESSAGE = 1024 * 1024 - 64 * 1024


def _fits_one_message(*texts: str) -> bool:
    """Whether one question can hold these texts: the message about it (ide/stdio_bridge.py) has
    each of them twice, and escapes every sign beyond ASCII."""
    return 2 * sum(len(json.dumps(text)) for text in texts) <= _LONGEST_MESSAGE


def _state_on_disk(path: Path) -> tuple[int, ...] | None:
    """What tells whether this is still the same, unchanged file; its content stays unread."""
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True, slots=True)
class DeletedFiles:
    """Exactly the files one fs_delete call would delete, as they were when it was asked about."""

    folder: Path
    states: dict[Path, tuple[int, ...]]

    def as_request(self) -> ApprovalRequest:
        """The question this change would ask by itself."""
        names = [path.relative_to(self.folder).as_posix() for path in self.states]
        return ApprovalRequest(
            kind="fs_delete", reason="", preview="Delete files\n" + "\n".join(names), files=names
        )

    def covers(self, paths: list[Path]) -> bool:
        """Whether these are the same files, and nothing happened to them since."""
        return set(paths) == set(self.states) and all(
            _state_on_disk(path) == state for path, state in self.states.items()
        )

    @classmethod
    def proposed(cls, named: list[Path], paths: list[Path], folder: Path) -> DeletedFiles | None:
        states = {path: _state_on_disk(path) for path in paths}
        if (
            not states
            # The card lists no more than these by name.
            or len(states) > MAX_LISTED
            or None in states.values()
            or any(path.is_symlink() for path in named)
            or any(classify_sensitive_path(str(path)).sensitive for path in states)
            or not all(path.is_relative_to(folder) for path in states)
        ):
            return None
        return cls(folder, {path: state for path, state in states.items() if state is not None})


@dataclass(frozen=True, slots=True)
class WrittenFile:
    """What a file tool's write left on disk; any change makes it another file."""

    folder: DirectoryIdentity
    state: FilePrecondition

    def unchanged(self) -> bool:
        try:
            self.folder.check()
            return self.state == capture_file_precondition(
                root=Path(self.folder.path), path=self.state.path
            )
        except (ConfigError, FsError, OSError):
            return False


_FILE_TOOL_PATHS = {
    "fs_read": ("path",),
    "fs_write": ("path",),
    "fs_edit": ("path",),
    "fs_delete": ("path",),
    "fs_mkdir": ("path",),
    "fs_move": ("source_path", "destination_path"),
    "fs_copy": ("source_path", "destination_path"),
    "fs_list": ("root_path",),
    "search_rg": ("root_path",),
    "symbol_search": ("root_path",),
    "document_operation": ("source", "compare_with"),
    "asset_view": ("path",),
    "artifact_check": ("path",),
}
FILE_TOOLS = frozenset(_FILE_TOOL_PATHS)
# What is made from a document always goes into the workspace; its source is only read.
READING_TOOLS = frozenset(
    {
        "fs_read",
        "fs_list",
        "search_rg",
        "symbol_search",
        "document_operation",
        "asset_view",
        "artifact_check",
    }
)


def asks_for_folders() -> bool:
    """Whether a step can be given one more folder here, once a person or a rule allows it."""
    return os.name == "nt" or sys.platform == "darwin"


def _folder_read(name: str, target: Path) -> Path:
    """The folder a file tool's call is about: the one it goes through, or the one of its file."""
    whole = name in {"fs_list", "search_rg", "symbol_search"} or (
        name == "document_operation" and target.is_dir()
    )
    return target if whole else target.parent


def _each_named_path(
    name: str, args: dict[str, Any], change: Callable[[str], str]
) -> dict[str, Any]:
    """The arguments of a file tool call with ``change`` applied to every path they name."""
    changed = dict(args)
    for key in _FILE_TOOL_PATHS.get(name, ()):
        if isinstance(args.get(key), str) and args[key]:
            changed[key] = change(args[key])
    if name == "fs_delete" and isinstance(args.get("paths"), list):
        changed["paths"] = [
            change(value) if isinstance(value, str) else value for value in args["paths"]
        ]
    if name == "document_operation" and isinstance(args.get("sources"), list):
        changed["sources"] = [
            {**part, "path": change(part["path"])}
            if isinstance(part, dict) and isinstance(part.get("path"), str) and part["path"]
            else part
            for part in args["sources"]
        ]
    return changed


PERMISSIONS_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "description": (
        "Request additional access, reviewed under the current "
        "approval mode. The OS sandbox stays on. Use network for downloads/API calls; "
        "local_preview for a session-owned server bound to 127.0.0.1; list exact "
        "folders needed outside the project. Missing read folders are omitted, not granted; "
        "write folders must exist (request their existing parent to create a new directory). "
        "On macOS and Windows, local directory names/metadata can be discovered through shell tools without "
        "extra content access. Then request reads or writes for the discovered target. "
        "The default scope is this operation; "
        "scope=turn reuses access until the next user turn; scope=session until revoked.  Missing OS access may be requested here, "
        "but never bypass an approval or policy denial."
    ),
    "properties": {
        "network": {
            "type": "boolean",
            "description": "Outbound internet for this command and its children; not a domain allowlist.",
        },
        "local_preview": {
            "type": "boolean",
            "description": "Localhost access for this command tree, including host access to its preview server. Does not allow LAN ingress.",
        },
        "read_folders": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
        "write_folders": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
        "reason": {"type": "string", "maxLength": 1000},
        "scope": {"type": "string", "enum": ["operation", "turn", "session"]},
        "profile": {
            "type": "string",
            "maxLength": 64,
            "description": "Apply a previously approved permission profile for this workspace. Use sandbox_permissions to list or revoke profiles. Cannot be combined with new access fields.",
        },
        "save_as": {
            "type": "string",
            "maxLength": 64,
            "description": "Save these exact folder/network permissions as a reusable workspace profile after a person's approval. Authentication inputs, daemon sockets and Git metadata access cannot be saved.",
        },
        "network_domains": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 32,
            "description": "macOS: public DNS destinations for HTTP/HTTPS or CONNECT via an enforced proxy. *.example.com allows subdomains; **.example.com also includes the apex. Direct IP connections and OS trust-service networking stay blocked. Prefer this to broad network=true. Native system TLS validation requires both network=true and local_preview=true because the trust service may fetch certificate URLs outside domain filters; never disable certificate verification.",
        },
        "private_network_endpoints": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 16,
            "description": "macOS: exact private IP:port endpoints through the proxy, e.g. 127.0.0.1:8080. Requires a person for one operation. Does not allow direct sockets, other ports or the rest of the LAN. Link-local metadata services cannot be granted.",
        },
        "unix_sockets": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 8,
            "description": "macOS: exact existing Unix sockets, such as Docker's socket. Requires a person for this operation only: a daemon can act beyond the workspace. Use docker --host unix:///absolute/socket when needed.",
        },
        "read_files": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 16,
            "description": "macOS and Windows MXC: exact canonical files, such as an SSH key, known_hosts or a tool's credential configuration. Requires a person for one operation; never copies their contents or grants siblings. On macOS, approved files under the user's home are linked at their home-relative paths in private HOME. On Windows, use explicit file paths in the command or SSH configuration.",
        },
        "environment": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 16,
            "description": "macOS: names of existing launcher environment variables needed by this command, never secret values. Requires a person for one operation. Missing variables must be configured by the user outside the agent.",
        },
        "ssh_agent": {
            "type": "boolean",
            "description": "macOS: use the launcher's existing SSH agent for this operation after a person's approval. Keys remain in the agent; this does not grant networking or private key files.",
        },
        "github_auth": {
            "type": "boolean",
            "description": "macOS Seatbelt and Windows MXC: use the existing machine-installed GitHub CLI login for one literal git clone/fetch/pull/push/ls-remote command. Requires outbound networking. GitHub SSH remote URLs use HTTPS with this login. The command and its children receive the account credential and can exercise its full authority, not just access one repository. Credential values are never shown or saved by the permission system. Cannot be retained or saved in a profile.",
        },
        "git_metadata": {
            "type": "boolean",
            "description": "Request writes to the parts of Git metadata that decide what a later Git runs: configuration, hooks, a rebase, remotes and upstream tracking, submodule and worktree setup. Staging, committing and branching need no permission. macOS: for this exact shell command/script, also when it mixes Git with shell builtins (including cd) or other programs. Windows: for one literal Git command. write_folders does not grant Git metadata access. Prefer cwd with a literal Git command when possible. A person approves the whole command; other protected app state stays protected. Operation scope only.",
        },
    },
}

# What only macOS adds to a field above. Its tools alone say it, because the text is
# part of every request.
MACOS_PERMISSION_NOTES = {
    "network": (
        " On macOS, combining broad networking with local_preview also enables system "
        "certificate validation and its daemon network fetches."
    ),
    "local_preview": (
        " On macOS, combining this with broad network access also enables system "
        "certificate validation and its daemon network fetches."
    ),
}

# permissions.git_metadata as one system's tools describe it. The schema above
# names both systems; a tool shows only its own, because the text is part of
# every request and macOS shows it on two tools. The macOS session context
# already says what a commit needs and what it does not (git_policy).
_GIT_METADATA_DESCRIPTIONS = {
    "darwin": (
        "Request writes to Git config, hooks, a rebase, remotes or upstream tracking for "
        "this exact shell command/script, also one mixing Git with cd or other programs. "
        "write_folders does not grant this. Prefer cwd with a literal Git command. A person "
        "approves the whole command; other protected app state stays protected. Operation "
        "scope only."
    ),
    "win32": (
        "Request writes to the parts of Git metadata that decide what a later Git runs: "
        "configuration, hooks, a rebase, remotes and upstream tracking, submodule and "
        "worktree setup. Staging, committing and branching need no permission. Windows: for "
        "one literal Git command. write_folders does not grant Git metadata access. Prefer "
        "cwd with a literal Git command when possible. A person approves the whole command; "
        "other protected app state stays protected. Operation scope only."
    ),
}


# permissions.read_files as Windows' tools describe it, for the same reason.
WINDOWS_READ_FILES_DESCRIPTION = (
    "Exact files, such as an SSH key, known_hosts or a tool's credential configuration, named "
    "by their full path in the command too. The only way to a key folder such as .ssh, which "
    "read_folders never opens. A person approves it for one operation."
)


def git_metadata_description(platform: str) -> str:
    """What a tool on ``platform`` says about ``permissions.git_metadata``."""
    return _GIT_METADATA_DESCRIPTIONS.get(
        platform, PERMISSIONS_SCHEMA["properties"]["git_metadata"]["description"]
    )


@dataclass(frozen=True)
class DirectoryIdentity:
    path: str
    device: int
    inode: int

    def check(self) -> None:
        current = directory_identity(self.path)
        if current != self:
            raise ConfigError(
                "The requested folder changed during approval. No action ran; request access again."
            )


@dataclass(frozen=True)
class HostDirectoryIdentity(DirectoryIdentity):
    """A folder a file tool works in with Full access, where no grant is made or kept."""

    def check(self) -> None:
        if host_directory_identity(self.path) != self:
            raise ConfigError("The requested folder changed. No action ran; try again.")


@dataclass(frozen=True)
class ExecutionDirectoryIdentity:
    """Bind an existing cwd without admitting it as an additional permission root."""

    path: str
    device: int
    inode: int

    @classmethod
    def capture(cls, value: str) -> ExecutionDirectoryIdentity:
        path = Path(value)
        try:
            if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
                raise ConfigError("The execution directory changed; request access again.")
            info = path.stat()
            return cls(str(path), info.st_dev, info.st_ino)
        except OSError as exc:
            raise ConfigError("The execution directory changed; request access again.") from exc

    def check(self) -> None:
        if self.capture(self.path) != self:
            raise ConfigError("The execution directory changed; request access again.")


@dataclass(frozen=True)
class AccessGrant:
    settings: ShellSandboxSettings
    directories: tuple[DirectoryIdentity, ...] = ()
    command: str | None = None
    tool: str | None = None
    sockets: tuple[SocketIdentity, ...] = ()
    cwd: str | None = None
    files: tuple[FileIdentity, ...] = ()
    environment_fingerprint: bytes | None = field(default=None, repr=False)

    validate_current: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    execution_directory: ExecutionDirectoryIdentity | None = None

    def check(self) -> None:
        if self.validate_current is not None:
            self.validate_current()
        if self.execution_directory is not None:
            self.execution_directory.check()
        for directory in self.directories:
            directory.check()
        for item in self.sockets:
            item.check()
        for item in self.files:
            item.check()
        if (
            self.environment_fingerprint is not None
            and environment_identity(self.settings.forward_env) != self.environment_fingerprint
        ):
            raise ConfigError(
                "The requested environment changed during approval. Request access again."
            )


def _reject_metadata_permission_root(path: Path) -> None:
    from ..skills.discovery import project_skill_root_relative_paths
    from ..windows_sandbox import _PROTECTED_DIRS

    protected = {name.casefold() for name in _PROTECTED_DIRS}
    protected.update(parts[0].casefold() for parts in project_skill_root_relative_paths())
    if any(part.casefold() in protected for part in path.parts):
        raise ConfigError(
            "Agent settings, instruction and repository metadata cannot become permission roots. "
            "Request their ordinary project folder instead; its protected paths stay protected."
        )


def directory_identity(value: str) -> DirectoryIdentity:
    canonical = _ordinary_directory(value)
    home = Path.home().resolve()
    if canonical == Path(canonical.anchor) or home.is_relative_to(canonical):
        raise ConfigError(
            "Request a specific project/tool folder for file contents or edits, not an entire "
            "drive, home or user tree. On macOS, discover directory names first with shell "
            "tools without an additional read grant, then request the target folder."
        )
    info = canonical.stat()
    return DirectoryIdentity(str(canonical), info.st_dev, info.st_ino)


def host_directory_identity(value: str) -> HostDirectoryIdentity:
    """As ``directory_identity``, also for the home folder or a drive: nothing is granted there."""

    canonical = _ordinary_directory(value)
    info = canonical.stat()
    return HostDirectoryIdentity(str(canonical), info.st_dev, info.st_ino)


def _ordinary_directory(value: str) -> Path:
    if not isinstance(value, str) or not value or len(value) > 32760 or "\0" in value:
        raise ConfigError("Sandbox permissions require an absolute existing folder.")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ConfigError(
            "Sandbox permissions require an absolute folder without parent traversal."
        )
    _reject_metadata_permission_root(path)
    if os.name == "nt" and (not path.drive or path.drive.startswith("\\") or ":" in value[2:]):
        raise ConfigError("Sandbox permission folders must be on a local drive.")
    for ancestor in (path, *path.parents):
        info = ancestor.lstat()
        if (
            not ancestor.is_dir()
            or ancestor.is_symlink()
            or getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise ConfigError("Sandbox permission folders cannot contain links or reparse points.")
    canonical = path.resolve(strict=True)
    if classify_sensitive_path(str(canonical)).sensitive:
        raise ConfigError(
            "Credential and sensitive folders cannot receive automatic sandbox grants."
        )
    return canonical


class ScopedAccess:
    def __init__(
        self,
        *,
        root: Path,
        settings: ShellSandboxSettings,
        approve: Callable[[ApprovalRequest], Any],
        enabled: bool,
        policy: HostFilePolicy | None,
        record: Callable[[str, dict], None],
        events_since: Callable | None = None,
        access_store: SandboxAccessStore | None = None,
        validate_reuse: Callable[[ApprovalRequest], None] | None = None,
        reads_unasked: Callable[[ApprovalRequest, bool], str | None] | None = None,
        asks_once_for: (
            Callable[[ApprovalRequest, NewFile | ChangedFile | DeletedFiles], dict[str, Any] | None]
            | None
        ) = None,
        full_access: bool = False,
        reads_freely: Callable[[ApprovalRequest], StandingApproval | None] | None = None,
    ):
        self.root = root.resolve()
        self.settings = settings
        self.approve = approve
        self.enabled = enabled
        # Full access without a sandbox: commands already reach the whole computer without
        # asking, so the file tools need no grant either. Nothing is granted or remembered.
        self.full_access = full_access
        # Where no folder can be asked for (Linux): says which reads need nobody's answer, a
        # routine's in its owl's own chats (free_read_folder). Nothing else opens there.
        self.reads_freely = reads_freely
        self.policy = policy
        self.record = record
        self.events_since = events_since
        self.access_store = access_store
        self.validate_reuse = validate_reuse
        # What a card that asks for the folder access and what the call does there together must
        # carry, or None where these stay two questions.
        self.asks_once_for = asks_once_for
        self.reads_unasked = reads_unasked
        self._cursor = 0
        self._generation = 0
        self._turn_grant: AccessGrant | None = None
        self._turn_profile: tuple[str, dict] | None = None
        self._current_profile: tuple[str, dict] | None = None
        # Outside folders whose file-tool reads were approved in this user turn.
        self._turn_file_reads: tuple[DirectoryIdentity, ...] = ()
        # Outside files that approved file-tool writes left in this user turn.
        self._turn_written: dict[Path, WrittenFile] = {}
        # Outside folders that needed an approval, whatever it allowed. Never an authority:
        # they only say where a check without access of its own cannot work.
        self._reviewed_folders: set[Path] = set()
        # What the last approval showed the call would do, until that call takes it.
        self._approved_change: NewFile | ChangedFile | DeletedFiles | None = None
        self._decided_by_rule = False

    @staticmethod
    def _profile_fingerprint(payload: dict) -> str:
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def _payload(
        self,
        grant: AccessGrant,
        *,
        profile: str | None = None,
        source_profile: tuple[str, dict] | None = None,
    ) -> dict:
        # Extending a retained grant does not mint independent authority for
        # the access inherited from its profile. Keep that exact revision
        # revocable across engine restarts. Explicit save_as creates a new
        # person-approved profile and therefore a new source of authority.
        if (
            grant.settings.unix_sockets
            or grant.settings.private_network_endpoints
            or grant.settings.forward_env
            or grant.settings.additional_read_files
            or grant.settings.git_metadata_access
            or grant.settings.github_auth
        ):
            raise ConfigError(
                "Authentication, daemon and Git metadata permissions cannot be retained."
            )
        identities = {item.path: asdict(item) for item in grant.directories}
        return {
            "read_folders": [
                identities[p]
                for p in dict.fromkeys(
                    (*grant.settings.additional_read_roots, *grant.settings.windows_read_roots)
                )
                if p
                not in (*self.settings.additional_read_roots, *self.settings.windows_read_roots)
            ],
            "write_folders": [
                identities[p]
                for p in grant.settings.additional_workspace_roots
                if p not in self.settings.additional_workspace_roots
            ],
            "network": grant.settings.network == "on",
            "network_domains": list(grant.settings.network_domains)
            if grant.settings.network_domains is not None
            else None,
            "local_preview": grant.settings.preview_access == "local",
            "profile": profile or (source_profile[0] if source_profile else None),
            **(
                {"profile_fingerprint": self._profile_fingerprint(source_profile[1])}
                if source_profile and profile is None
                else {}
            ),
        }

    def _restore(self, payload: dict) -> AccessGrant:
        if set(payload) - {"profile_fingerprint", "profile_revision"} != {
            "read_folders",
            "write_folders",
            "network",
            "network_domains",
            "local_preview",
            "profile",
        }:
            raise ConfigError("Invalid saved sandbox permission fields.")
        if type(payload["network"]) is not bool or type(payload["local_preview"]) is not bool:
            raise ConfigError("Invalid saved sandbox network policy.")
        if payload["profile"] is not None:
            SandboxAccessStore.profile_name(payload["profile"])
        if "profile_fingerprint" in payload and (
            payload["profile"] is None
            or not isinstance(payload["profile_fingerprint"], str)
            or len(payload["profile_fingerprint"]) != 64
            or any(c not in "0123456789abcdef" for c in payload["profile_fingerprint"])
        ):
            raise ConfigError("Invalid saved sandbox profile identity.")
        if "profile_revision" in payload and (
            payload["profile"] is None
            or not isinstance(payload["profile_revision"], str)
            or len(payload["profile_revision"]) != 32
            or any(c not in "0123456789abcdef" for c in payload["profile_revision"])
        ):
            raise ConfigError("Invalid saved sandbox profile revision.")
        folders = {}
        for kind in ("read_folders", "write_folders"):
            values = payload[kind]
            if not isinstance(values, list) or len(values) > 64:
                raise ConfigError("Invalid saved sandbox folders.")
            items = []
            for value in values:
                if not isinstance(value, dict) or set(value) != {"path", "device", "inode"}:
                    raise ConfigError("Invalid saved folder identity.")
                item = directory_identity(value["path"])
                if asdict(item) != value:
                    raise ConfigError("A saved permission folder changed; request access again.")
                if self.policy is not None:
                    self.policy.guard_read(self.root, item.path)
                    if kind == "write_folders":
                        self.policy.guard_write(self.root, item.path)
                items.append(item)
            folders[kind] = tuple(items)
        domains = (
            network_domains(payload["network_domains"])
            if payload["network_domains"] is not None
            else None
        )
        if domains is not None and not payload["network"]:
            raise ConfigError("Invalid saved sandbox domain policy.")
        from ..sandbox_runner import select_shell_sandbox_backend

        backend = select_shell_sandbox_backend(self.settings).backend
        if backend not in {"windows-mxc", "seatbelt"}:
            raise ConfigError("Saved command permissions require Windows MXC or macOS Seatbelt.")
        if domains is not None and backend != "seatbelt":
            raise ConfigError("Domain grants currently require macOS Seatbelt.")
        reads = tuple(item.path for item in folders["read_folders"])
        settings = replace(
            self.settings,
            backend=backend,
            unavailable_fallback="refuse",
            network="on" if payload["network"] else "off",
            network_domains=domains,
            preview_access="local" if payload["local_preview"] else self.settings.preview_access,
            additional_read_roots=tuple(
                dict.fromkeys((*self.settings.additional_read_roots, *reads))
            )
            if backend == "seatbelt"
            else self.settings.additional_read_roots,
            windows_read_roots=tuple(dict.fromkeys((*self.settings.windows_read_roots, *reads)))
            if backend == "windows-mxc"
            else self.settings.windows_read_roots,
            additional_workspace_roots=tuple(
                dict.fromkeys(
                    (
                        *self.settings.additional_workspace_roots,
                        *(item.path for item in folders["write_folders"]),
                    )
                )
            ),
            # A folder that is attached to the session stays a project.
            windows_plain_write_roots=tuple(
                dict.fromkeys(
                    (
                        *self.settings.windows_plain_write_roots,
                        *(
                            item.path
                            for item in folders["write_folders"]
                            if item.path not in self.settings.additional_workspace_roots
                        ),
                    )
                )
            )
            if backend == "windows-mxc"
            else self.settings.windows_plain_write_roots,
        )
        return AccessGrant(
            settings, tuple(dict.fromkeys((*folders["read_folders"], *folders["write_folders"])))
        )

    def _reuse(self, grant: AccessGrant, command: str, tool: str, cwd: str | None) -> AccessGrant:
        if self.validate_reuse is not None and grant.settings != self.settings:
            self.validate_reuse(
                SandboxAccessApproval(
                    kind="sandbox_access",
                    reason="Uses the access you already approved",
                    command=command,
                    files=[item.path for item in grant.directories],
                    preview=json.dumps(
                        {
                            "tool": tool,
                            "cwd": cwd or str(self.root),
                            "retained_access": self._payload(grant),
                        }
                    ),
                    metadata={"access": "write", "tool": tool, "cwd": cwd or str(self.root)},
                )
            )
        return grant

    def manage(self, args: dict) -> dict:
        if not self.enabled or self.access_store is None:
            raise ConfigError("Reusable sandbox permissions are unavailable in this context.")
        action = args.get("action")
        if action == "revoke":
            profile = args.get("profile")
            if profile is not None:
                self.access_store.save(None, self.access_store.profile_name(profile))
            self.access_store.save(None)
            self._turn_grant = None
            self._turn_profile = None
            self._turn_file_reads = ()
            self._turn_written = {}
            self._generation += 1
            self.record(
                "sandbox_access_revoked",
                {
                    "profile": profile,
                    "running_children": "Launch-time access remains until the process is stopped.",
                },
            )
            return {
                "revoked": True,
                "profile": profile,
                "running_children_keep_launch_access": True,
            }
        if action != "list":
            raise ConfigError("Sandbox permissions support list or revoke.")
        return {"session": self.access_store.load(), "profiles": self.access_store.profiles()}

    def _current(self) -> AccessGrant:
        if self.events_since is not None:
            events, self._cursor = self.events_since(self._cursor)
            if any(event.get("type") == "user_message" for event in events):
                self._turn_grant = None
                self._turn_profile = None
                self._turn_file_reads = ()
                self._turn_written = {}
                self._generation += 1
        session_grant = None
        session_profile = None
        try:
            if self.enabled and self.access_store is not None:
                if self._turn_profile is not None:
                    name, original = self._turn_profile
                    if self.access_store.load(name) != original:
                        self._turn_grant = None
                        self._turn_profile = None
                        self._generation += 1
                payload = self.access_store.load()
                if payload is not None:
                    profile = payload.get("profile")
                    original = self.access_store.load(profile) if profile is not None else None
                    matches = original is not None and (
                        self._profile_fingerprint(original) == payload["profile_fingerprint"]
                        if "profile_fingerprint" in payload
                        else original == payload
                    )
                    if profile is not None and not matches:
                        self.access_store.save(None)
                        self._generation += 1
                    else:
                        session_grant = self._restore(payload)
                        session_profile = (profile, original) if profile is not None else None
            grant = self._turn_grant or session_grant or AccessGrant(self.settings)
            grant.check()
            self._current_profile = self._turn_profile if self._turn_grant else session_profile
        except (ConfigError, OSError):
            self._turn_grant = None
            self._turn_profile = None
            self._turn_file_reads = ()
            self._turn_written = {}
            # Discard stale session authority so a subsequent request can recover.
            # Invalid profiles remain visible for explicit revocation/replacement.
            if self.access_store is not None:
                self.access_store.save(None)
            self._generation += 1
            raise
        return grant

    def workspace_roots(self) -> tuple[str, ...]:
        """The folders a command can start in with the access this conversation has now."""

        settings = self._current().settings
        return (*settings.additional_workspace_roots, *settings.additional_read_roots)

    def prepare(
        self,
        proposal: Any,
        *,
        command: str,
        tool: str,
        files: tuple[str, ...] = (),
        cwd: str | None = None,
        file_reads_for_turn: bool = False,
        change: NewFile | ChangedFile | DeletedFiles | None = None,
        for_file_tool: bool = False,
    ) -> AccessGrant:
        # file_reads_for_turn is set by external_file_root only, never from model
        # arguments: the approval then also covers later file-tool reads under the
        # same folders until the next user message, and says so to whoever decides.
        current = self._current()
        generation = self._generation
        source_profile = self._current_profile
        if proposal is None:
            grant = self._reuse(current, command, tool, cwd)
            if self._current() != current or generation != self._generation:
                raise ConfigError("Sandbox access changed during approval. Request access again.")
            return grant
        if not self.enabled:
            raise ConfigError("Scoped access requests are unavailable in this execution context.")
        if not isinstance(proposal, dict) or set(proposal) - set(PERMISSIONS_SCHEMA["properties"]):
            raise ConfigError("Invalid scoped sandbox permission request.")
        # A file tool's own call is shown whole, however long the text it saves or the list of its
        # files: it names one folder, and the reviewer passes what it can't take in to a person.
        if (
            not isinstance(command, str)
            or not command.strip()
            or (len(command) > 3500 and not for_file_tool)
        ):
            raise ConfigError("Scoped access needs a bounded command that can be reviewed in full.")
        if self.settings.mode != "strict" or self.settings.filesystem_access != "workspace-write":
            raise ConfigError(
                "Scoped access requires the strict writable sandbox; it cannot override read-only policy."
            )
        for key in ("network", "local_preview", "ssh_agent", "git_metadata", "github_auth"):
            if key in proposal and type(proposal[key]) is not bool:
                raise ConfigError(f"{key} must be a boolean.")
        reason = proposal.get("reason", "")
        if not isinstance(reason, str) or len(reason) > 1000:
            raise ConfigError("The access reason must be a short string.")
        scope = proposal.get("scope", "operation")
        if (
            not isinstance(scope, str)
            or scope not in {"operation", "turn", "session"}
            or (scope == "turn" and self.events_since is None)
            or (scope == "session" and self.access_store is None)
        ):
            raise ConfigError(
                "Turn/session grants require an available conversation permission store."
            )
        if file_reads_for_turn and (
            scope != "operation"
            or self.events_since is None
            or set(proposal) - {"read_folders", "reason"}
        ):
            raise ConfigError("Remembered file reads cover read folders for one user turn only.")
        if "profile" in proposal:
            if self.access_store is None or set(proposal) - {"profile", "scope", "reason"}:
                raise ConfigError("A saved profile cannot be combined with new access fields.")
            name = self.access_store.profile_name(proposal["profile"])
            payload = self.access_store.load(name)
            if payload is None:
                raise ConfigError(
                    "No applicable permission profile exists; request and save access first."
                )
            grant = self._reuse(self._restore(payload), command, tool, cwd)
            if self.access_store.load(name) != payload:
                raise ConfigError("The permission profile changed during approval. Apply it again.")
            if self._current() != current or generation != self._generation:
                raise ConfigError("Sandbox access changed during approval. Request access again.")
            grant.check()
            self.record("sandbox_access_profile_applied", {"profile": name, "scope": scope})
            if scope == "session":
                self.access_store.save(payload)
                self._turn_grant = None
                self._turn_profile = None
            elif scope == "turn":
                self._turn_grant = grant
                self._turn_profile = (name, payload)
            return grant
        if scope == "operation" and not (set(proposal) - {"scope", "reason"}):
            # Descriptive fields request no new authority. Reuse still checks
            # any retained grant and its revocation/review requirements.
            return self.prepare(None, command=command, tool=tool, files=files, cwd=cwd)
        save_as = proposal.get("save_as")
        if save_as is not None:
            if self.access_store is None:
                raise ConfigError("Saved permission profiles are unavailable in this context.")
            save_as = self.access_store.profile_name(save_as)
        domains = (
            network_domains(proposal["network_domains"]) if "network_domains" in proposal else None
        )
        private_endpoints = private_network_endpoints(proposal.get("private_network_endpoints", []))
        if (domains is not None or private_endpoints) and proposal.get("network") is False:
            raise ConfigError("Domain access cannot be combined with network=false.")
        socket_values = proposal.get("unix_sockets", [])
        if (
            not isinstance(socket_values, list)
            or len(socket_values) > 8
            or any(not isinstance(v, str) for v in socket_values)
        ):
            raise ConfigError("Request at most eight exact daemon sockets.")
        sockets = tuple(socket_identity(value) for value in dict.fromkeys(socket_values))
        ssh_socket = None
        if proposal.get("ssh_agent"):
            ssh_socket = socket_identity(os.environ.get("SSH_AUTH_SOCK", ""))
            sockets = tuple(dict.fromkeys((*sockets, ssh_socket)))
        file_values = proposal.get("read_files", [])
        if (
            not isinstance(file_values, list)
            or len(file_values) > 16
            or any(not isinstance(v, str) for v in file_values)
        ):
            raise ConfigError("Request at most sixteen exact read files.")
        read_files = tuple(file_identity(value) for value in dict.fromkeys(file_values))
        environment = environment_names(proposal.get("environment", []))
        environment_fingerprint = environment_identity(environment) if environment else None
        if (
            read_files
            or environment
            or private_endpoints
            or proposal.get("git_metadata")
            or proposal.get("github_auth")
        ) and scope != "operation":
            raise ConfigError(
                "Authentication inputs and Git metadata grants are limited to one operation."
            )
        if sockets and scope != "operation":
            raise ConfigError("Daemon socket access is limited to one approved operation.")
        if save_as is not None and (
            sockets
            or read_files
            or environment
            or private_endpoints
            or proposal.get("git_metadata")
            or proposal.get("github_auth")
        ):
            raise ConfigError(
                "Authentication, daemon and Git metadata permissions cannot be saved."
            )
        from ..sandbox_runner import select_shell_sandbox_backend

        choice = select_shell_sandbox_backend(self.settings)
        if choice.backend not in {"windows-mxc", "seatbelt"}:
            raise ConfigError("Scoped command permissions require Windows MXC or macOS Seatbelt.")
        if proposal.get("github_auth"):
            if choice.backend not in {"windows-mxc", "seatbelt"} or tool != "shell_run":
                raise ConfigError(
                    "GitHub authentication requires macOS Seatbelt or Windows MXC shell_run."
                )
            if not proposal.get("network") and current.settings.network != "on":
                raise ConfigError(
                    "GitHub authentication also requires outbound network permission."
                )
            if choice.backend == "seatbelt":
                from ..macos_github_auth import validate_command
            else:
                from ..git_github_auth import validate_command

            validate_command(command)
        if (
            domains is not None or private_endpoints or sockets or environment
        ) and choice.backend != "seatbelt":
            raise ConfigError("Domain and daemon-socket grants currently require macOS Seatbelt.")
        if proposal.get("git_metadata") and choice.backend == "windows-mxc":
            from ..git_native import takes_metadata_permission

            # Under MXC only the Git job receives repository metadata, and it
            # runs one literal Git command. For anything else the permission
            # would be approved and then change nothing.
            if tool != "shell_run" or not takes_metadata_permission(command):
                raise ConfigError(
                    "On Windows permissions.git_metadata applies to one literal Git command "
                    "that changes the repository, run with shell_run on its own, such as "
                    "`git config user.name ...`, `git remote add ...` or `git rebase main`."
                )
        elif proposal.get("git_metadata") and choice.backend != "seatbelt":
            raise ConfigError("Git metadata grants require Windows MXC or macOS Seatbelt.")
        folders: dict[str, tuple[DirectoryIdentity, ...]] = {}
        missing_reads: list[str] = []
        for key in ("read_folders", "write_folders"):
            values = proposal.get(key, [])
            if not isinstance(values, list) or len(values) > 8:
                raise ConfigError("Request at most eight exact folders per permission type.")
            if any(not isinstance(value, str) for value in values):
                raise ConfigError("Permission folders must be strings.")
            identities_list = []
            for value in dict.fromkeys(values):
                try:
                    identities_list.append(directory_identity(value))
                except FileNotFoundError as exc:
                    if key == "read_folders":
                        # Absence grants nothing, even if another process later
                        # creates this path. Other valid read roots still work.
                        missing_reads.append(value)
                    else:
                        raise ConfigError(
                            f"Write folder does not exist: {value}. Request its existing "
                            "parent folder, then create the destination inside that scope."
                        ) from exc
            identities = tuple(identities_list)
            for item in identities:
                if self.policy is not None:
                    # Seatbelt checks every hardlink alias and resolved symlink
                    # under the final union of approved roots before execution.
                    if choice.backend == "seatbelt":
                        self.policy.guard_read(self.root, item.path)
                    elif for_file_tool:
                        # These tools check each file and link themselves. A command doesn't.
                        self.policy.guard_folder(self.root, item.path)
                    else:
                        try:
                            self.policy.guard_read(self.root, item.path, recursive=True)
                        except SecondPlaceError as exc:
                            raise SecondPlaceError(
                                f"{exc} A command cannot be given {item.path}, because something "
                                "in it also belongs to another place. The file tools can use it: "
                                "fs_list lists its files, search_rg searches it, fs_read reads a "
                                "file in it. A command that only lists names, also of folders, "
                                "needs no permission: run it without permissions."
                            ) from exc
                    if key == "write_folders":
                        self.policy.guard_write(self.root, item.path)
            folders[key] = identities
        reads = tuple(item.path for item in folders["read_folders"])
        writes = tuple(item.path for item in folders["write_folders"])
        baseline = current.settings
        admitted = replace(
            baseline,
            backend=choice.backend,
            unavailable_fallback="refuse",
            network="on"
            if proposal.get("network") or domains is not None or private_endpoints
            else baseline.network,
            network_domains=domains
            if domains is not None
            else (None if proposal.get("network") else baseline.network_domains),
            private_network_endpoints=private_endpoints,
            unix_sockets=tuple(item.path for item in sockets),
            additional_read_files=tuple(item.path for item in read_files),
            forward_env=environment,
            ssh_agent_socket=ssh_socket.path if ssh_socket else None,
            git_metadata_access=bool(proposal.get("git_metadata")),
            github_auth=bool(proposal.get("github_auth")),
            preview_access="local" if proposal.get("local_preview") else baseline.preview_access,
            windows_read_roots=tuple(dict.fromkeys((*baseline.windows_read_roots, *reads)))
            if choice.backend == "windows-mxc"
            else baseline.windows_read_roots,
            additional_read_roots=tuple(dict.fromkeys((*baseline.additional_read_roots, *reads)))
            if choice.backend == "seatbelt"
            else baseline.additional_read_roots,
            additional_workspace_roots=tuple(
                dict.fromkeys((*baseline.additional_workspace_roots, *writes))
            ),
            # A folder that is attached to the session stays a project.
            windows_plain_write_roots=tuple(
                dict.fromkeys(
                    (
                        *baseline.windows_plain_write_roots,
                        *(
                            path
                            for path in writes
                            if path not in baseline.additional_workspace_roots
                        ),
                    )
                )
            )
            if choice.backend == "windows-mxc"
            else baseline.windows_plain_write_roots,
        )
        system_trust = (
            choice.backend == "seatbelt"
            and admitted.network == "on"
            and admitted.preview_access == "local"
            and admitted.network_domains is None
            and not admitted.private_network_endpoints
        )
        details = {
            "tool": tool,
            "cwd": cwd or str(self.root),
            "scope": "file tools may read under these folders until the next user message; "
            "commands and writes get no access from this approval"
            if file_reads_for_turn
            else "this operation and its child processes only"
            if scope == "operation"
            else (
                "this user turn and its child processes; expires at the next user message"
                if scope == "turn"
                else "this chat until revoked or its workspace/sandbox policy changes; survives restart"
            ),
            "save_as": save_as,
            "retained_access": self._payload(current)
            if current.settings != self.settings
            else None,
            "read_folders": reads,
            "missing_read_folders_not_granted": missing_reads,
            "write_folders": writes,
            "outbound_network": proposal.get("network", False)
            or domains is not None
            or bool(private_endpoints)
            or current.settings.network == "on",
            "network_domains": domains,
            "private_network_endpoints": private_endpoints,
            "unix_sockets": [item.path for item in sockets],
            "read_files": [item.path for item in read_files],
            "environment_names": environment,
            "ssh_agent": ssh_socket.path if ssh_socket else None,
            "git_metadata_write": bool(proposal.get("git_metadata")),
            "github_auth": "Use the saved github.com CLI account over HTTPS, including GitHub SSH URLs. The command and its children receive the account credential with its full authority, not a repository-limited token."
            if proposal.get("github_auth")
            else None,
            "authentication_authority": "This command and its children can use these authentication inputs. Credential values are not shown or saved by the permission system. Approve only the exact intended command."
            if read_files or environment or ssh_socket or proposal.get("github_auth")
            else None,
            "daemon_authority": "The daemon may read/write host files, run containers or reach networks beyond this sandbox. This approval does not sandbox the daemon."
            if socket_values
            else None,
            "system_trust_authority": "macOS certificate validation can fetch certificate and revocation URLs through the system trust daemon, outside the command's network filters."
            if system_trust
            else None,
            "host_loopback": admitted.preview_access == "local",
            "lan_ingress": False,
            "sandbox": f"strict {choice.backend}",
            "reason": reason,
            "files": files,
        }
        preview = json.dumps(details, ensure_ascii=False)
        if len(preview) > 3500 and not for_file_tool:
            raise ConfigError(
                "The access request is too large to review exactly. Request fewer folders."
            )
        summary = [
            "Lets Alysis read files until your next message"
            if file_reads_for_turn
            else {
                "operation": "Extra access for this step only",
                "turn": "Extra access until this reply ends",
                "session": "Extra access for this chat until you take it back",
            }[scope]
        ]
        for label, values in (
            ("reach on the internet", domains or ()),
            ("reach on your private network", private_endpoints),
            ("read files in", reads),
            ("change files in", writes),
            ("read these files", tuple(item.path for item in read_files)),
            ("use these environment variables", environment),
            ("use these services on this computer", tuple(socket_values)),
            ("use your SSH keys through", (ssh_socket.path,) if ssh_socket else ()),
        ):
            if values:
                summary.append(label + ": " + ", ".join(values))
        if proposal.get("network") and domains is None:
            summary.append("reach any address on the internet")
        if proposal.get("local_preview"):
            summary.append("reach servers running on this computer")
        if system_trust:
            summary.append(
                "check certificates with this computer's own service, which can use the internet"
            )
        if proposal.get("git_metadata"):
            summary.append("change this project's Git data during the whole command")
        if proposal.get("github_auth"):
            summary.append("sign in to GitHub as you, for this command and everything it starts")
        if save_as:
            summary.append(f"also save this access for this project as {save_as!r}")
        if current.settings != self.settings:
            summary.append("includes the access you approved earlier")
        authentication = bool(
            read_files or environment or ssh_socket or proposal.get("github_auth")
        )
        # Bind the execution directory before either human card. A later symlink
        # swap must not make a remote write use a different repository.
        authentication_cwd = (
            ExecutionDirectoryIdentity.capture(cwd or str(self.root)) if authentication else None
        )
        request = SandboxAccessApproval(
            kind="sandbox_access",
            authentication=authentication,
            authentication_files=read_files,
            command=command,
            reason="; ".join(summary) + ".",
            preview=preview,
            files=list(
                dict.fromkeys((*files, *reads, *writes, *(item.path for item in read_files)))
            ),
            metadata={
                "access": "control"
                if sockets or read_files or environment or save_as or proposal.get("github_auth")
                else (
                    "write"
                    if writes or proposal.get("git_metadata")
                    else (
                        "network"
                        if admitted.network == "on" or proposal.get("local_preview")
                        else "read"
                    )
                ),
                "tool": tool,
                **({"deleted_files": files} if tool == "fs_delete" else {}),
                "cwd": cwd or str(self.root),
                "scope": scope,
                **(
                    {
                        "allow_for_session_disabled": True,
                        "mandatory_explicit_approval": True,
                        "always_ask_person": True,
                    }
                    if read_files or environment or ssh_socket or proposal.get("github_auth")
                    else {}
                ),
                **(
                    {"mandatory_explicit_approval": True, "allow_for_session_disabled": True}
                    if socket_values or private_endpoints or save_as is not None
                    else {}
                ),
            },
        )
        with_change = preview
        if isinstance(change, (NewFile, ChangedFile)):
            # Each line by itself in a field of its own: it is text, so whoever hides secrets in
            # this request, which stands for commands, never reads it as a shell would.
            lines = change.diff.removesuffix("\n").split("\n")
            with_change = json.dumps(
                {CHANGED_LINES: lines, **details}, ensure_ascii=False, indent=2
            )
            if not _fits_one_message(command, with_change):
                change = None
        both = (
            self.asks_once_for(request, change)
            if change is not None and self.asks_once_for is not None
            else None
        )
        asks_once = both is not None
        if both is not None and change is not None:
            request = replace(
                request,
                metadata={
                    **request.metadata,
                    **both,
                    "allow_for_session_disabled": True,
                    # Whoever answers must know that a yes also does this.
                    "includes_change": change.as_request().kind,
                    **(
                        {"changes_file": "own_chat" if change.in_owl_chat else "outside"}
                        if isinstance(change, ChangedFile)
                        else {}
                    ),
                },
            )
        if asks_once and isinstance(change, (NewFile, ChangedFile)):
            what = "Create a new" if isinstance(change, NewFile) else "Change a"
            request = replace(
                request,
                reason=f"{what} file outside this task's folder: {change.path}; " + request.reason,
                preview=with_change,
            )
        decision = self.approve(request)
        if not decision.allow:
            raise ApprovalDeclinedError("sandbox_access")
        self._decided_by_rule = decision.status == "allowed_by_policy"
        latest = self._current()
        if generation != self._generation or latest != current:
            raise ConfigError("The conversation changed during approval. Request access again.")
        for identities in folders.values():
            for item in identities:
                item.check()

        def validate_current() -> None:
            if self._current() != current or self._generation != generation:
                raise ConfigError("Sandbox access changed before dispatch. Request access again.")

        grant = AccessGrant(
            admitted,
            tuple(
                dict.fromkeys(
                    (
                        *current.directories,
                        *(item for items in folders.values() for item in items),
                    )
                )
            ),
            command,
            tool,
            sockets,
            cwd,
            read_files,
            environment_fingerprint,
            validate_current if authentication else None,
            authentication_cwd,
        )
        grant.check()
        self.record("sandbox_access_granted", details)
        self._reviewed_folders.update(Path(path).resolve() for path in (*reads, *writes))
        if asks_once:
            self._approved_change = change
        saved_payload = None
        if save_as is not None:
            # Recreating the same name/permissions after revocation must not
            # resurrect old consumers that have not yet observed the tombstone.
            saved_payload = {
                **self._payload(grant, profile=save_as),
                "profile_revision": uuid4().hex,
            }
            self.access_store.save(saved_payload, save_as)
        if scope == "session":
            self.access_store.save(
                saved_payload or self._payload(grant, source_profile=source_profile)
            )
            self._turn_grant = None
            self._turn_profile = None
        if scope == "turn":
            self._turn_grant = replace(grant, command=None, tool=None)
            self._turn_profile = (save_as, saved_payload) if save_as else source_profile
        return grant

    def folder_out_of_reach(self, commands: list[str]) -> Path | None:
        """An outside folder these checks name and cannot use, or None when none is known.

        Checks run with the session's own access only. A folder that needed an approval is
        outside it, and that approval was for another step.
        """
        if not self._reviewed_folders:
            return None
        inside = (
            *allowed_roots(self.root),
            *map(Path, self.settings.additional_workspace_roots),
            *map(Path, self.settings.additional_read_roots),
            *map(Path, self.settings.windows_read_roots),
        )
        for command in commands:
            base = self.root
            tokens = split_verify_command_parts(command) or []
            if tokens[:1] == ["cd"] and "&&" in tokens:
                base = self.root / os.path.expanduser(tokens[1])
            named: list[str] = []
            before_program = True
            for token in tokens:
                name, equal, value = token.partition("=")
                if token in {"&&", "||", ";", "|"}:
                    before_program = True
                elif equal and (token.startswith("-") or (before_program and name.isidentifier())):
                    named += value.split(os.pathsep)
                elif before_program:
                    # The program itself may lie in a tool folder every command can read.
                    before_program = token == "env"
                else:
                    named.append(token)
            for value in named:
                if not value or not ({"/", "\\"} & set(value) or value == ".."):
                    continue
                try:
                    path = (base / os.path.expanduser(value)).resolve()
                    if any(path.is_relative_to(folder) for folder in inside):
                        continue
                except (OSError, RuntimeError, ValueError):
                    continue
                for folder in self._reviewed_folders:
                    if path.is_relative_to(folder):
                        return folder
        return None

    def turn(self) -> int:
        """Changes with every user message, and when retained access is taken back."""
        try:
            self._current()
        except (ConfigError, OSError):
            pass  # Stale access was dropped; the next request reports it.
        return self._generation

    def file_paths(self, name: str, args: dict[str, Any]) -> list[Path]:
        """The paths a file tool call names."""
        paths: list[Path] = []

        def note(value: str) -> str:
            paths.append(Path(value) if Path(value).is_absolute() else self.root / value)
            return value

        _each_named_path(name, args, note)
        return paths

    def without_parent_steps(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """The same call with the real folder in place of a ``..`` that leads outside.

        The place that is judged and shown to a person is then the one the tool opens.
        """
        roots = allowed_roots(self.root)

        def real(value: str) -> str:
            path = Path(value) if Path(value).is_absolute() else self.root / value
            if ".." not in path.parts or any(path.resolve().is_relative_to(r) for r in roots):
                return value
            # The last name stays as it is: a link there is not what it points to.
            return str(path.resolve() if path.name == ".." else path.parent.resolve() / path.name)

        return _each_named_path(name, args, real)

    def free_read_folder(self, name: str, args: dict[str, Any]) -> DirectoryIdentity | None:
        """The folder outside the workspace that this call may read with nobody's answer, or None.

        Asks nobody, grants nothing and remembers nothing: the answer covers this one call.
        """
        if self.reads_freely is None or name not in READING_TOOLS:
            return None
        paths = self.file_paths(name, args)
        resolved = [path.resolve() for path in paths]
        roots = allowed_roots(self.root)
        external = [
            path
            for path, real in zip(paths, resolved, strict=True)
            if not any(real.is_relative_to(root) for root in roots)
        ]
        if not external:
            return None
        folder = _folder_read(name, external[0].resolve())
        try:
            for path in external:
                _reject_metadata_permission_root(path)
                _reject_metadata_permission_root(path.resolve())
                if self.policy is not None:
                    self.policy.guard_read(self.root, str(path))
        except (ConfigError, HostFilePolicyError, OSError):
            return None
        public = {
            key: value
            for key, value in args.items()
            if isinstance(key, str) and not key.startswith("_")
        }
        answer = self.reads_freely(
            SandboxAccessApproval(
                kind="sandbox_access",
                reason=f"Run {name} on the explicitly requested external path",
                command=f"{name} {json.dumps(public, ensure_ascii=False)}",
                files=list(dict.fromkeys((*map(str, paths), str(folder)))),
                preview=json.dumps(
                    {"tool": name, "read_folders": [str(folder)]}, ensure_ascii=False
                ),
                metadata={
                    "access": "read",
                    "tool": name,
                    "cwd": str(self.root),
                    "scope": "operation",
                },
            )
        )
        if answer is None or not answer.settled:
            return None
        if answer.outcome != "allow":
            raise ConfigError(answer.reason)
        try:
            identity = directory_identity(str(folder))
        except (ConfigError, OSError):
            return None
        # What the answer was about must still be there: a link put in its way leads elsewhere.
        if Path(identity.path) != folder or [path.resolve() for path in paths] != resolved:
            raise ConfigError("The requested path changed. No action ran; try again.")
        if any(not path.is_relative_to(folder) for path in resolved):
            raise ConfigError(
                "Files outside the workspace can be used together only from one folder. "
                "Copy the others into the workspace and use the copies."
            )
        identity.check()
        return identity

    def external_file_root(self, name: str, args: dict[str, Any]) -> DirectoryIdentity | None:
        self._approved_change = None  # An answer counts for its own call only.
        self._decided_by_rule = False
        paths = self.file_paths(name, args)
        # Host-selected project folders are already authorized for this tool call.
        # Read the live scope here so detached folders require a new approval.
        roots = allowed_roots(self.root)
        external = [
            path for path in paths if not any(path.resolve().is_relative_to(root) for root in roots)
        ]
        if not external:
            return None
        if not self.full_access and (
            not self.enabled
            or self.settings.mode != "strict"
            or self.settings.filesystem_access != "workspace-write"
        ):
            raise ConfigError("External file access is unavailable in this execution context.")
        # No common-ancestor widening for copies/moves between unrelated roots.
        # macOS exposes ordinary folders through aliases such as /var ->
        # /private/var. Review and bind the canonical destination, not the alias.
        # Recheck the mapping after approval so retargeting never changes access.
        # Preserve lexical metadata exclusions too: a .git/.agents alias must
        # not turn its target into an ordinary delegated workspace.
        for path in external:
            _reject_metadata_permission_root(path)
        resolved_paths = [path.resolve() for path in paths]
        if self.full_access:
            for path in external:
                _reject_metadata_permission_root(path.resolve())
                # Each named path, not only the folder they share.
                if in_key_folder(path) or in_key_folder(path.resolve()):
                    raise ConfigError(
                        "Credential and sensitive folders stay closed to the file tools."
                    )
        target = (
            external[0].resolve() if self.full_access or sys.platform == "darwin" else external[0]
        )
        candidate = _folder_read(name, target)
        if self.full_access and len(paths) > 1:
            # A grant never widens to a common parent. Here none is made: the folder is only
            # where the tool counts its names from.
            with contextlib.suppress(ValueError):  # different drives
                candidate = Path(os.path.commonpath([path.parent for path in resolved_paths]))
        while not candidate.exists() and candidate != candidate.parent:
            candidate = candidate.parent
        identity = (host_directory_identity if self.full_access else directory_identity)(
            str(candidate)
        )
        candidate = Path(identity.path)
        if any(not path.resolve().is_relative_to(candidate) for path in paths):
            if name == "document_operation":
                raise ConfigError(
                    "Documents outside the workspace can be used together only from one folder. "
                    "Copy the others into the workspace and use the copies."
                )
            raise ConfigError(
                "A copy or move between drives needs shell_run."
                if self.full_access
                else "Cross-folder copy/move needs shell_run with the exact read/write folders requested."
            )
        read_only = name in READING_TOOLS
        if self.full_access:
            self._check_full_access(name, paths, identity, read_only=read_only)
            if [path.resolve() for path in paths] != resolved_paths:
                raise ConfigError("The requested path changed. No action ran; try again.")
            return identity
        if self.policy is not None:
            # The folder's other files are not looked at, so each named one is, also when a
            # folder that was approved before covers it.
            for path in external:
                self.policy.guard_read(self.root, str(path))
        current = self._current()
        generation = self._generation
        granted = any(
            candidate.is_relative_to(Path(p).resolve())
            for p in (
                *current.settings.additional_workspace_roots,
                *(current.settings.additional_read_roots if read_only else ()),
            )
        )
        # Include the proposed edit, not only its destination, in the
        # reviewer's bounded action. Internal dispatch/cancellation objects
        # are neither model arguments nor part of the requested operation.
        public_args = {
            key: value
            for key, value in args.items()
            if isinstance(key, str) and not key.startswith("_")
        }
        command = f"{name} {json.dumps(public_args, ensure_ascii=False)}"
        remember = False
        if not granted and read_only and self._remembered_file_read(candidate):
            # Another read under a folder approved in this user turn is the same
            # capability. Explicit ask/deny rules are still rechecked each time.
            if self.validate_reuse is not None:
                self.validate_reuse(
                    SandboxAccessApproval(
                        kind="sandbox_access",
                        reason="Uses the file access you already approved",
                        command=command,
                        files=[str(candidate)],
                        preview=json.dumps({"tool": name, "read_folders": [str(candidate)]}),
                        metadata={"access": "read"},
                    )
                )
            if self._current() != current or generation != self._generation:
                raise ConfigError("Sandbox access changed during approval. Request access again.")
        elif not granted:
            remember = read_only and self.events_since is not None
            change: NewFile | ChangedFile | DeletedFiles | None = None
            if name == "fs_write" and not os.path.lexists(paths[0]):
                change = NewFile.proposed(resolved_paths[0], candidate, args.get("content"))
            elif name in {"fs_write", "fs_edit"}:
                change = self._change_to_a_readable_file(name, paths[0], candidate, args)
            elif name == "fs_delete":
                change = DeletedFiles.proposed(paths, resolved_paths, candidate)
            self.prepare(
                {
                    "read_folders" if read_only else "write_folders": [str(candidate)],
                    "reason": f"Run {name} on the explicitly requested external path",
                },
                command=command,
                tool=name,
                files=tuple(str(p) for p in paths),
                file_reads_for_turn=remember,
                change=change,
                for_file_tool=True,
            )
        if granted:
            self._reuse(
                current,
                f"{name} {json.dumps({k: v for k, v in args.items() if not k.startswith('_')}, ensure_ascii=False)}",
                name,
                None,
            )
            if self._current() != current or generation != self._generation:
                raise ConfigError("Sandbox access changed during approval. Request access again.")
        identity.check()
        if [path.resolve() for path in paths] != resolved_paths:
            raise ConfigError(
                "The requested path changed during approval. No action ran; request access again."
            )
        # A rule answers for each file itself. Only a yes to the folder counts for its other files.
        if remember and not self._decided_by_rule:
            self._turn_file_reads = tuple(dict.fromkeys((*self._turn_file_reads, identity)))
        return identity

    def _change_to_a_readable_file(
        self, name: str, path: Path, folder: Path, args: dict[str, Any]
    ) -> ChangedFile | None:
        """The exact change, if reading this file would take no question now."""
        if self.reads_unasked is None:
            return None
        path = path.parent.resolve() / path.name
        may_read = self.reads_unasked(
            SandboxAccessApproval(
                kind="sandbox_access",
                reason="Shows what a change replaces",
                command=f"fs_read {json.dumps({'path': str(path)}, ensure_ascii=False)}",
                files=[str(path), str(folder)],
                preview=json.dumps({"tool": "fs_read", "read_folders": [str(folder)]}),
                metadata={"access": "read", "tool": "fs_read"},
            ),
            self._remembered_file_read(folder),
        )
        if not may_read:
            return None
        return ChangedFile.proposed(name, path, folder, args, in_owl_chat=may_read == "own_chat")

    def take_approved_change(self) -> NewFile | ChangedFile | DeletedFiles | None:
        """What the last approval showed; it answers for one call only."""
        approved, self._approved_change = self._approved_change, None
        return approved

    def remember_written(self, folder: DirectoryIdentity, path: Path, content: Any) -> None:
        """Keep what an approved write or edit left, if it is exactly what that call made."""
        if self.events_since is None:
            return
        self._current()
        path = path.resolve()
        self._turn_written.pop(path, None)
        if isinstance(content, str):
            content = content.encode("utf-8")
        if not isinstance(content, bytes):
            return
        if classify_sensitive_path(str(path)).sensitive:
            return
        try:
            state = capture_file_precondition(
                root=Path(folder.path), path=path.relative_to(folder.path).as_posix()
            )
        except (FsError, OSError, ValueError):
            return
        if state.content_sha256 == hashlib.sha256(content).hexdigest():
            self._turn_written[path] = WrittenFile(folder, state)

    def written_file(self, name: str, args: dict[str, Any]) -> WrittenFile | None:
        """The file a call reads back, when it is exactly what this turn wrote."""
        value = args.get("path")
        if name != "fs_read" or not isinstance(value, str) or not value or not self.enabled:
            return None
        self._current()
        path = Path(value) if Path(value).is_absolute() else self.root / value
        written = self._turn_written.get(path.resolve())
        if written is None or path.is_symlink():
            return None
        if self.validate_reuse is not None:
            folder = written.folder.path
            self.validate_reuse(
                SandboxAccessApproval(
                    kind="sandbox_access",
                    reason="Reads back the file it just wrote",
                    command=f"{name} {json.dumps({'path': value}, ensure_ascii=False)}",
                    files=[str(path.resolve()), folder],
                    preview=json.dumps({"tool": name, "read_files": [str(path.resolve())]}),
                    metadata={"access": "read"},
                )
            )
            self._current()
            if self._turn_written.get(path.resolve()) is not written:
                return None
        if written.unchanged():
            return written
        self._turn_written.pop(path.resolve(), None)
        return None

    def _check_full_access(
        self, name: str, paths: list[Path], identity: DirectoryIdentity, *, read_only: bool
    ) -> None:
        """What Full access leaves in force: Alysis's own data and the permission rules."""

        searches = name in {"fs_list", "search_rg", "symbol_search"}
        if self.policy is not None:
            for path in paths:
                if searches:  # The tool looks inside itself, and leaves links out.
                    self.policy.guard_folder(self.root, str(path))
                else:
                    self.policy.guard_read(self.root, str(path))
                if not read_only:
                    self.policy.guard_write(self.root, str(path))
        if self.validate_reuse is not None:
            self.validate_reuse(
                SandboxAccessApproval(
                    kind="sandbox_access",
                    reason="Uses a file outside the project",
                    command=name,
                    files=[*(str(path) for path in paths), identity.path],
                    preview=json.dumps(
                        {"tool": name, "files": [str(path) for path in paths]}, ensure_ascii=False
                    ),
                    metadata={"access": "read" if read_only else "write", "tool": name},
                )
            )
        identity.check()

    def _remembered_file_read(self, candidate: Path) -> bool:
        for item in self._turn_file_reads:
            if not candidate.is_relative_to(item.path):
                continue
            try:
                item.check()
            except (ConfigError, OSError):
                # A replaced folder is a different folder: forget it and review again.
                self._turn_file_reads = tuple(i for i in self._turn_file_reads if i != item)
                continue
            return True
        return False
