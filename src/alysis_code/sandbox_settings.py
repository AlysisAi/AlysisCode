from __future__ import annotations

import json
import math
import platform
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .branding import env_get
from .config import AppConfig, ConfigError

_MODES_BY_STRICTNESS = ("off", "warn", "strict")
_VALID_MODES = set(_MODES_BY_STRICTNESS)
_VALID_BACKENDS = {"auto", "bwrap", "seatbelt", "windows-native", "windows-mxc"}
# What happens when the mode asks for a sandbox and no backend is usable on this machine:
# "refuse" (no command runs), or "ask" (each command runs on the host only after the user
# approves that exact command). A host sets "ask" only when it can show those approvals.
_VALID_UNAVAILABLE_FALLBACKS = {"refuse", "ask"}
_VALID_NETWORK = {"off", "on"}
_VALID_BWRAP_PROFILES = {"compat", "hardened"}
_VALID_PREVIEW_ACCESS = {"auto", "local", "lan"}


@dataclass(frozen=True)
class ShellSandboxSettings:
    mode: str = "strict"
    backend: str = "auto"
    network: str = "off"
    filesystem_access: str = "workspace-write"
    windows_read_roots: tuple[str, ...] = ()
    # Folders on Windows that a command was let write for one operation
    # (permissions.write_folders). They are also in additional_workspace_roots,
    # which makes them writable, but they are not projects: no names are
    # reserved in them. Never loaded from project configuration.
    windows_plain_write_roots: tuple[str, ...] = ()
    # Shell discovery is metadata-only. Fixed contained file workers need only
    # their explicit roots, including runtime paths beside private app state.
    windows_directory_discovery: bool = True
    additional_workspace_roots: tuple[str, ...] = ()
    # Host-admitted, operation-local read grants for Seatbelt. Not loaded from
    # project config/environment and never promoted to writable workspaces.
    additional_read_roots: tuple[str, ...] = ()
    # Reviewed Seatbelt capabilities; never populated from project configuration.
    network_domains: tuple[str, ...] | None = None
    private_network_endpoints: tuple[str, ...] = ()
    unix_sockets: tuple[str, ...] = ()
    additional_read_files: tuple[str, ...] = ()
    forward_env: tuple[str, ...] = ()
    ssh_agent_socket: str | None = None
    git_metadata_access: bool = False
    # Reviewed contained Git authentication for one operation. Never read
    # from project config or persisted in a permission profile.
    github_auth: bool = False
    preview_access: str = "auto"
    bwrap_profile: str = "hardened"
    clear_env: bool = True
    protect_repo_meta: bool = True
    safe_git_writes: bool = True
    background_max_concurrent: int = 4
    background_output_max_lines: int = 2000
    background_output_max_bytes: int = 256 * 1024
    background_kill_timeout_s: float = 10.0
    unavailable_fallback: str = "refuse"


@dataclass(frozen=True)
class PermissionModeSandbox:
    """What one permission mode means for the sandbox."""

    mode: str
    filesystem_access: str
    unavailable_fallback: str


# The same table as the desktop app's ``applyPermissionEnvironment``. Where the person picks
# a permission mode, that mode is the whole answer to "what may commands touch?":
#
# - Read only, Ask first and Ask if risky always run commands in the sandbox. They differ in
#   who answers approvals, not in what a command may touch. Without a usable sandbox each
#   command needs an approval instead of every command being refused.
# - Full access runs commands on the host. It skips approvals, so it never offers an
#   approval in place of a sandbox the person asked to keep.
_PERMISSION_MODE_SANDBOXES = {
    "readonly": PermissionModeSandbox("strict", "read-only", "ask"),
    "review": PermissionModeSandbox("strict", "workspace-write", "ask"),
    "auto": PermissionModeSandbox("strict", "workspace-write", "ask"),
    "fullaccess": PermissionModeSandbox("off", "workspace-write", "refuse"),
}


def sandbox_for_permission_mode(
    permission_mode: str, *, strict_under_full_access: bool = False
) -> PermissionModeSandbox:
    try:
        policy = _PERMISSION_MODE_SANDBOXES[permission_mode]
    except KeyError as exc:
        raise ConfigError(f"Unknown permission mode: {permission_mode!r}") from exc
    if permission_mode == "fullaccess" and strict_under_full_access:
        return replace(policy, mode="strict")
    return policy


def cfg_for_permission_mode(
    cfg: AppConfig, permission_mode: str, *, over_environment: bool | None = None
) -> AppConfig:
    """Return ``cfg`` with its sandbox decided by ``permission_mode``.

    For sessions where a person picks the mode and can answer approvals. A saved
    ``shell_sandbox.mode`` then no longer decides; an environment variable set for this
    process still does. Configurations that never go through here (one-shot runs, the IDE
    bridge, servers) resolve exactly as their config and environment say.

    ``over_environment`` is for a mode chosen while the process runs, where its environment was
    set for an earlier one: the stricter of the two then holds. ``None`` keeps what ``cfg`` has.
    """
    if permission_mode not in _PERMISSION_MODE_SANDBOXES:
        raise ConfigError(f"Unknown permission mode: {permission_mode!r}")
    bound = cfg.model_copy()
    bound._sandbox_permission_mode = permission_mode
    if over_environment is not None:
        bound._sandbox_mode_over_environment = over_environment
    return bound


def permission_mode_of(cfg: object) -> str | None:
    """The permission mode that decides this configuration's sandbox, if one does."""
    return cfg._sandbox_permission_mode if isinstance(cfg, AppConfig) else None


def sandbox_mode_over_environment(cfg: object) -> bool:
    """Whether the permission mode of ``cfg`` bounds what the environment allows."""
    return isinstance(cfg, AppConfig) and cfg._sandbox_mode_over_environment


def stricter_sandbox_mode(one: str, other: str) -> str:
    return max(one, other, key=_MODES_BY_STRICTNESS.index)


def permission_mode_sandbox(cfg: AppConfig) -> PermissionModeSandbox | None:
    permission_mode = permission_mode_of(cfg)
    if permission_mode is None:
        return None
    return sandbox_for_permission_mode(
        permission_mode, strict_under_full_access=sandbox_stays_on_in_full_access(cfg)
    )


ADDITIONAL_WORKSPACE_ROOTS_ENV = "ALYSIS_SHELL_SANDBOX_ADDITIONAL_WORKSPACE_ROOTS"
# Set by a launcher whose own sandbox holds this whole process and lets it start no second one,
# such as the box around each owl's engine on a Cloud server (its filter refuses mount).
HOST_SANDBOX_ENV = "ALYSIS_HOST_SANDBOX"


def host_sandbox_holds_engine() -> bool:
    """Explicit launcher authority: only what started this process knows how it is confined."""
    return env_get(HOST_SANDBOX_ENV) == "1"


# Set by a launcher whose machine has a network that nothing can be sent through, such as one
# that only passes downloads from package sites on, and no service of its own to protect.
NETWORK_ENDS_HERE_ENV = "ALYSIS_SHELL_SANDBOX_NETWORK_ENDS_HERE"


def network_leads_out(network: str) -> bool:
    """Whether a command with this network setting could change something somewhere else.

    Explicit launcher authority, as in ``host_sandbox_holds_engine``: the engine can't see
    from inside where a network ends. The launcher also answers for what listens in the machine
    itself, which commands with a network can reach.
    """
    return network != "off" and env_get(NETWORK_ENDS_HERE_ENV) != "1"


def additional_workspace_roots_from_environment() -> tuple[str, ...]:
    """Explicit launcher authority, never a project-config or model-tool field."""
    raw = env_get(ADDITIONAL_WORKSPACE_ROOTS_ENV)
    if raw is None:
        return ()
    try:
        if len(raw) > 131_072:
            raise ValueError("oversized folder list")
        values = json.loads(raw)
        if not isinstance(values, list) or len(values) > 32:
            raise ValueError("expected at most 32 folders")
        if any(
            not isinstance(value, str)
            or not value.strip()
            or "\0" in value
            or not Path(value).is_absolute()
            for value in values
        ):
            raise ValueError("folders must be absolute paths")
        return tuple(dict.fromkeys(values))
    except (ValueError, TypeError) as exc:
        raise ConfigError(f"Invalid {ADDITIONAL_WORKSPACE_ROOTS_ENV}: {exc}") from exc


def _parse_choice(
    raw: object,
    *,
    field_name: str,
    allowed: set[str],
    default: str,
) -> str:
    if raw is None:
        return default
    value = str(raw).strip().lower()
    if value in allowed:
        return value
    opts = ", ".join(sorted(allowed))
    raise ConfigError(f"Invalid {field_name}: {raw!r}. Expected one of: {opts}")


def _parse_backend(raw: object, *, field_name: str, default: str) -> str:
    if raw is not None and str(raw).strip().lower() == "docker":
        raise ConfigError(
            f"Invalid {field_name}: the Docker sandbox was removed. Use auto: macOS and Windows "
            "use their built-in sandbox, and Linux uses bubblewrap (install the bubblewrap "
            "package, or run `alysis setup sandbox`)."
        )
    return _parse_choice(raw, field_name=field_name, allowed=_VALID_BACKENDS, default=default)


def _parse_bool(raw: object, *, field_name: str, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    value = str(raw).strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Invalid {field_name}: {raw!r}. Expected one of: 0, 1")


def _parse_optional_positive_int(
    raw: object,
    *,
    field_name: str,
    default: int | None,
) -> int | None:
    if raw is None:
        return default
    try:
        value = int(str(raw).strip())
    except ValueError as e:
        raise ConfigError(f"Invalid {field_name}: {raw!r}. Expected positive integer.") from e
    if value <= 0:
        raise ConfigError(f"Invalid {field_name}: {raw!r}. Expected positive integer.")
    return value


def _parse_positive_float(
    raw: object,
    *,
    field_name: str,
    default: float,
) -> float:
    if raw is None:
        return default
    try:
        value = float(str(raw).strip())
    except ValueError as e:
        raise ConfigError(f"Invalid {field_name}: {raw!r}. Expected positive number.") from e
    if value <= 0 or not math.isfinite(value):
        raise ConfigError(f"Invalid {field_name}: {raw!r}. Expected positive number.")
    return value


def _parse_optional_string(
    raw: object,
    *,
    field_name: str,
    default: str | None,
) -> str | None:
    if raw is None:
        return default
    value = str(raw).strip()
    if not value:
        raise ConfigError(f"Invalid {field_name}: value cannot be empty")
    return value


def resolve_shell_sandbox_settings(cfg: AppConfig) -> ShellSandboxSettings:
    mode = "strict"
    backend = "auto"
    network = "off"
    preview_access = "auto"
    bwrap_profile = "hardened"
    clear_env = True
    protect_repo_meta = True
    safe_git_writes = True
    background_max_concurrent = 4
    background_output_max_lines = 2000
    background_output_max_bytes = 256 * 1024
    background_kill_timeout_s = 10.0
    unavailable_fallback = "refuse"

    raw_cfg = cfg.extra_fields.get("shell_sandbox")
    if raw_cfg is not None and not isinstance(raw_cfg, dict):
        raise ConfigError("Invalid shell_sandbox config: expected object")

    cfg_map: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
    policy = permission_mode_sandbox(cfg)
    configured_access = cfg_map.get("filesystem_access")
    if policy is not None and policy.filesystem_access == "read-only":
        configured_access = "read-only"
    filesystem_access = _parse_choice(
        env_get("ALYSIS_SHELL_SANDBOX_FILESYSTEM_ACCESS") or configured_access,
        field_name="shell_sandbox.filesystem_access",
        allowed={"read-only", "workspace-write"},
        default="workspace-write",
    )
    read_roots = cfg_map.get("windows_read_roots", [])
    if not isinstance(read_roots, list) or any(
        not isinstance(p, str) or not p.strip() for p in read_roots
    ):
        raise ConfigError(
            "shell_sandbox.windows_read_roots must be a list of absolute directory paths"
        )
    mode = _parse_choice(
        cfg_map.get("mode"),
        field_name="shell_sandbox.mode",
        allowed=_VALID_MODES,
        default=mode,
    )
    backend = _parse_backend(
        cfg_map.get("backend"),
        field_name="shell_sandbox.backend",
        default=backend,
    )
    network = _parse_choice(
        cfg_map.get("network"),
        field_name="shell_sandbox.network",
        allowed=_VALID_NETWORK,
        default=network,
    )
    preview_access = _parse_choice(
        cfg_map.get("preview_access"),
        field_name="shell_sandbox.preview_access",
        allowed=_VALID_PREVIEW_ACCESS,
        default=preview_access,
    )
    bwrap_profile = _parse_choice(
        cfg_map.get("bwrap_profile"),
        field_name="shell_sandbox.bwrap_profile",
        allowed=_VALID_BWRAP_PROFILES,
        default=bwrap_profile,
    )
    clear_env = _parse_bool(
        cfg_map.get("clear_env"),
        field_name="shell_sandbox.clear_env",
        default=clear_env,
    )
    protect_repo_meta = _parse_bool(
        cfg_map.get("protect_repo_meta"),
        field_name="shell_sandbox.protect_repo_meta",
        default=protect_repo_meta,
    )
    safe_git_writes = _parse_bool(
        cfg_map.get("safe_git_writes"),
        field_name="shell_sandbox.safe_git_writes",
        default=safe_git_writes,
    )
    background_max_concurrent = _parse_optional_positive_int(
        cfg_map.get("background_max_concurrent"),
        field_name="shell_sandbox.background_max_concurrent",
        default=background_max_concurrent,
    )
    background_output_max_lines = _parse_optional_positive_int(
        cfg_map.get("background_output_max_lines"),
        field_name="shell_sandbox.background_output_max_lines",
        default=background_output_max_lines,
    )
    background_output_max_bytes = _parse_optional_positive_int(
        cfg_map.get("background_output_max_bytes"),
        field_name="shell_sandbox.background_output_max_bytes",
        default=background_output_max_bytes,
    )
    background_kill_timeout_s = _parse_positive_float(
        cfg_map.get("background_kill_timeout_s"),
        field_name="shell_sandbox.background_kill_timeout_s",
        default=background_kill_timeout_s,
    )

    unavailable_fallback = _parse_choice(
        cfg_map.get("unavailable_fallback"),
        field_name="shell_sandbox.unavailable_fallback",
        allowed=_VALID_UNAVAILABLE_FALLBACKS,
        default=unavailable_fallback,
    )

    if policy is not None:
        mode = policy.mode
        # "refuse" saved on purpose is stricter than asking, so it stays.
        if cfg_map.get("unavailable_fallback") is None or policy.unavailable_fallback == "refuse":
            unavailable_fallback = policy.unavailable_fallback

    mode = _parse_choice(
        env_get("ALYSIS_SHELL_SANDBOX_MODE"),
        field_name="ALYSIS_SHELL_SANDBOX_MODE",
        allowed=_VALID_MODES,
        default=mode,
    )
    backend = _parse_backend(
        env_get("ALYSIS_SHELL_SANDBOX_BACKEND"),
        field_name="ALYSIS_SHELL_SANDBOX_BACKEND",
        default=backend,
    )
    network = _parse_choice(
        env_get("ALYSIS_SHELL_SANDBOX_NETWORK"),
        field_name="ALYSIS_SHELL_SANDBOX_NETWORK",
        allowed=_VALID_NETWORK,
        default=network,
    )
    preview_access = _parse_choice(
        env_get("ALYSIS_SHELL_SANDBOX_PREVIEW_ACCESS"),
        field_name="ALYSIS_SHELL_SANDBOX_PREVIEW_ACCESS",
        allowed=_VALID_PREVIEW_ACCESS,
        default=preview_access,
    )
    bwrap_profile = _parse_choice(
        env_get("ALYSIS_SHELL_SANDBOX_BWRAP_PROFILE"),
        field_name="ALYSIS_SHELL_SANDBOX_BWRAP_PROFILE",
        allowed=_VALID_BWRAP_PROFILES,
        default=bwrap_profile,
    )
    clear_env = _parse_bool(
        env_get("ALYSIS_SHELL_SANDBOX_CLEAR_ENV"),
        field_name="ALYSIS_SHELL_SANDBOX_CLEAR_ENV",
        default=clear_env,
    )
    protect_repo_meta = _parse_bool(
        env_get("ALYSIS_SHELL_SANDBOX_PROTECT_REPO_META"),
        field_name="ALYSIS_SHELL_SANDBOX_PROTECT_REPO_META",
        default=protect_repo_meta,
    )
    safe_git_writes = _parse_bool(
        env_get("ALYSIS_SHELL_SANDBOX_SAFE_GIT_WRITES"),
        field_name="ALYSIS_SHELL_SANDBOX_SAFE_GIT_WRITES",
        default=safe_git_writes,
    )
    background_max_concurrent = _parse_optional_positive_int(
        env_get("ALYSIS_SHELL_SANDBOX_BACKGROUND_MAX_CONCURRENT"),
        field_name="ALYSIS_SHELL_SANDBOX_BACKGROUND_MAX_CONCURRENT",
        default=background_max_concurrent,
    )
    background_output_max_lines = _parse_optional_positive_int(
        env_get("ALYSIS_SHELL_SANDBOX_BACKGROUND_OUTPUT_MAX_LINES"),
        field_name="ALYSIS_SHELL_SANDBOX_BACKGROUND_OUTPUT_MAX_LINES",
        default=background_output_max_lines,
    )
    background_output_max_bytes = _parse_optional_positive_int(
        env_get("ALYSIS_SHELL_SANDBOX_BACKGROUND_OUTPUT_MAX_BYTES"),
        field_name="ALYSIS_SHELL_SANDBOX_BACKGROUND_OUTPUT_MAX_BYTES",
        default=background_output_max_bytes,
    )
    background_kill_timeout_s = _parse_positive_float(
        env_get("ALYSIS_SHELL_SANDBOX_BACKGROUND_KILL_TIMEOUT_S"),
        field_name="ALYSIS_SHELL_SANDBOX_BACKGROUND_KILL_TIMEOUT_S",
        default=background_kill_timeout_s,
    )

    unavailable_fallback = _parse_choice(
        env_get("ALYSIS_SHELL_SANDBOX_FALLBACK"),
        field_name="ALYSIS_SHELL_SANDBOX_FALLBACK",
        allowed=_VALID_UNAVAILABLE_FALLBACKS,
        default=unavailable_fallback,
    )
    if policy is not None and sandbox_mode_over_environment(cfg):
        # The environment is that of the mode this process started in. Its "refuse" is too: a
        # command without a sandbox was then not to be asked about.
        mode = stricter_sandbox_mode(mode, policy.mode)
        if policy.filesystem_access == "read-only":
            filesystem_access = "read-only"
        unavailable_fallback = (
            "refuse"
            if cfg_map.get("unavailable_fallback") == "refuse"
            else policy.unavailable_fallback
        )

    # Resolve once for all consumers, including file tools and durable services.
    # Never probe availability here: a broken Windows bundle must not select host
    # execution as an automatic fallback.
    if backend == "auto" and platform.system() == "Windows":
        backend = "windows-mxc"
    return ShellSandboxSettings(
        mode=mode,
        backend=backend,
        network=network,
        filesystem_access=filesystem_access,
        windows_read_roots=tuple(read_roots),
        additional_workspace_roots=additional_workspace_roots_from_environment(),
        preview_access=preview_access,
        bwrap_profile=bwrap_profile,
        clear_env=clear_env,
        protect_repo_meta=protect_repo_meta,
        safe_git_writes=safe_git_writes,
        background_max_concurrent=background_max_concurrent,
        background_output_max_lines=background_output_max_lines,
        background_output_max_bytes=background_output_max_bytes,
        background_kill_timeout_s=background_kill_timeout_s,
        unavailable_fallback=unavailable_fallback,
    )


def normalize_sandbox_mode(value: object, *, default: str = "strict") -> str:
    """Return a valid sandbox mode, falling back to ``default`` for unknown input."""
    text = str(value or "").strip().lower()
    return text if text in _VALID_MODES else default


def sandbox_stays_on_in_full_access(cfg: AppConfig) -> bool:
    """The person's choice to keep the sandbox when a chat has Full access."""
    section = cfg.extra_fields.get("shell_sandbox")
    return _parse_bool(
        section.get("strict_under_full_access") if isinstance(section, dict) else None,
        field_name="shell_sandbox.strict_under_full_access",
        default=False,
    )


def keep_sandbox_on_in_full_access(cfg: AppConfig, keep: bool) -> AppConfig:
    section = cfg.extra_fields.get("shell_sandbox")
    section = dict(section) if isinstance(section, dict) else {}
    section["strict_under_full_access"] = keep
    cfg.extra_fields["shell_sandbox"] = section
    return cfg


def apply_sandbox_mode_to_config(cfg: AppConfig, mode: object) -> AppConfig:
    """Persist ``mode`` into both ``shell_sandbox`` and ``verify_sandbox`` config sections.

    Both sections must be written together: the verify/completion gate resolves its
    sandbox mode independently from the shell sandbox, so writing only one would leave
    the other defaulting to ``strict`` and still fail closed.
    """
    normalized = normalize_sandbox_mode(mode)
    extra = cfg.extra_fields
    if not isinstance(extra, dict):
        extra = {}
        cfg.extra_fields = extra
    for key in ("shell_sandbox", "verify_sandbox"):
        section = extra.get(key)
        if not isinstance(section, dict):
            section = {}
        section["mode"] = normalized
        extra[key] = section
    return cfg
