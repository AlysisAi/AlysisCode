from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..branding import canonical_user_config_dir, env_get, env_get_from
from ..runtime_kind import RuntimeKind
from .errors import McpConfigError as ConfigError
from .models import (
    McpConfigProblem,
    ProjectMcpConfigFile,
    ProjectMcpServerOverride,
    PromptsMode,
    ResolvedMcpConfig,
    ResolvedMcpHttpOAuthConfig,
    ResolvedMcpServer,
    ResourcesMode,
    RootsMode,
    UserMcpConfigFile,
    UserMcpHttpServer,
    UserMcpStdioServer,
    is_server_id,
    normalize_server_id,
)

_FORBIDDEN_PROJECT_SERVER_FIELDS = {
    "args",
    "command",
    "env",
    "headers",
    "oauth",
    "tool_prefix",
    "transport",
    "trust",
    "url",
}
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _mcp_config_dir() -> Path:
    override = env_get("ALYSIS_CONFIG_DIR")
    if override:
        return Path(override)
    return canonical_user_config_dir()


def user_mcp_config_path() -> Path:
    return _mcp_config_dir() / "mcp.json"


def project_mcp_config_path(workspace_root: Path) -> Path:
    return workspace_root.resolve() / ".alysis" / "mcp.json"


def redact_sensitive_mapping(values: Mapping[str, str] | None) -> dict[str, str]:
    if not values:
        return {}
    return {str(key): "[redacted]" for key in values}


def expand_env_placeholders(
    value: str,
    *,
    env: Mapping[str, str],
    source_path: Path,
    field_path: str,
) -> str:
    text = str(value)

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        resolved = env_get_from(env, var_name)
        if resolved is None:
            raise ConfigError(
                f"Invalid MCP config: {source_path}: {field_path}: missing environment variable "
                f"${{{var_name}}}"
            )
        return resolved

    return _ENV_PATTERN.sub(_replace, text)


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        # Windows programs may start the file with a UTF-8 mark.
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as e:  # noqa: BLE001
        raise ConfigError(f"Failed to read MCP config: {path}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"Invalid MCP config format (expected JSON object): {path}")
    return raw


def _normalize_server_keys(path: Path, raw: dict[str, Any]) -> dict[str, Any]:
    servers = raw.get("servers")
    if servers is None:
        raw["servers"] = {}
        return raw
    if not isinstance(servers, dict):
        raise ConfigError(f"Invalid MCP config: {path}: servers must be an object.")
    normalized_servers: dict[str, Any] = {}
    for raw_id, payload in servers.items():
        try:
            server_id = normalize_server_id(raw_id)
        except ConfigError as exc:
            raise ConfigError(f"Invalid MCP config: {path}: {exc}") from exc
        if server_id in normalized_servers:
            raise ConfigError(
                f"Invalid MCP config: {path}: duplicate server id after normalization: {server_id}"
            )
        normalized_servers[server_id] = payload
    raw["servers"] = normalized_servers
    return raw


def _raise_project_override_error(path: Path, *, server_id: str, field_name: str) -> None:
    raise ConfigError(
        f"Invalid MCP config: {path}: server '{server_id}': field '{field_name}': "
        "project config cannot override this field."
    )


def _raise_project_narrowing_error(
    path: Path,
    *,
    server_id: str,
    field_name: str,
    reason: str,
) -> None:
    raise ConfigError(
        f"Invalid MCP config: {path}: server '{server_id}': field '{field_name}': {reason}"
    )


def _validate_project_override_boundary(
    path: Path, *, server_id: str, payload: dict[str, Any]
) -> None:
    for field_name in sorted(_FORBIDDEN_PROJECT_SERVER_FIELDS):
        if field_name in payload:
            _raise_project_override_error(path, server_id=server_id, field_name=field_name)


def _format_validation_error(
    path: Path, exc: ValidationError, *, within: tuple[str, ...] = ()
) -> ConfigError:
    details: list[str] = []
    for err in exc.errors(include_url=False):
        loc = ".".join(str(part) for part in (*within, *err.get("loc", ())))
        msg = str(err.get("msg") or "invalid value")
        detail = f"{path}: {msg}" if not loc else f"{path}: {loc}: {msg}"
        details.append(detail)
    joined = "\n".join(details) if details else f"{path}: invalid MCP config"
    return ConfigError(f"Invalid MCP config:\n{joined}")


def _load_user_mcp_config(path: Path) -> UserMcpConfigFile:
    """The person's whole file, for changing it: an entry that can't be read is refused, not lost."""
    raw = _normalize_server_keys(path, _read_json_object(path))
    try:
        return UserMcpConfigFile.model_validate(raw)
    except ValidationError as exc:
        raise _format_validation_error(path, exc) from exc


def _load_entries(
    path: Path, file_model: type[UserMcpConfigFile] | type[ProjectMcpConfigFile]
) -> dict[str, list[tuple[str, Any]]]:
    """A file's entries as written, by the server id each one names.

    A file that can't be read as a whole is refused. What is wrong with one entry concerns only
    the server it names, so entries are checked one by one (``_user_server``, ``_project_override``).
    """
    raw = _read_json_object(path)
    entries = raw.pop("servers", None)
    if entries is not None and not isinstance(entries, dict):
        raise ConfigError(f"Invalid MCP config: {path}: servers must be an object.")
    try:
        file_model.model_validate(raw)
    except ValidationError as exc:
        raise _format_validation_error(path, exc) from exc
    by_server: dict[str, list[tuple[str, Any]]] = {}
    for raw_id, payload in (entries or {}).items():
        by_server.setdefault(raw_id.strip().lower(), []).append((raw_id, payload))
    return by_server


def _user_server(
    path: Path, *, server_id: str, entries: Sequence[tuple[str, Any]]
) -> UserMcpStdioServer | UserMcpHttpServer:
    try:
        normalize_server_id(server_id)
    except ConfigError as exc:
        raise ConfigError(f"Invalid MCP config: {path}: {exc}") from exc
    if len(entries) > 1:
        raise ConfigError(
            f"Invalid MCP config: {path}: duplicate server id after normalization: {server_id}"
        )
    try:
        checked = UserMcpConfigFile.model_validate({"servers": {server_id: entries[0][1]}})
    except ValidationError as exc:
        raise _format_validation_error(path, exc) from exc
    return checked.servers[server_id]


def _project_override(
    path: Path, *, server_id: str, entries: Sequence[tuple[str, Any]]
) -> ProjectMcpServerOverride | None:
    if not entries:
        return None
    if len(entries) > 1:
        raise ConfigError(
            f"Invalid MCP config: {path}: duplicate server id after normalization: {server_id}"
        )
    payload = entries[0][1]
    if isinstance(payload, dict):
        _validate_project_override_boundary(path, server_id=server_id, payload=payload)
    try:
        return ProjectMcpServerOverride.model_validate(payload)
    except ValidationError as exc:
        raise _format_validation_error(path, exc, within=("servers", server_id)) from exc


def _expand_user_secret_map(
    values: Mapping[str, str] | None,
    *,
    resolve: bool,
    env: Mapping[str, str],
    source_path: Path,
    field_name: str,
    server_id: str,
) -> tuple[dict[str, str], str | None]:
    """A server's ``env`` or ``headers`` with ``${VAR}`` references filled in, and why not.

    A server that is turned off is never started, so its references stay as written. When a
    variable is missing, that server gets no values and the reason; the other servers, and the
    session, are not affected.
    """
    if not values:
        return {}, None
    if not resolve:
        return dict(values), None
    expanded: dict[str, str] = {}
    for key, raw_value in values.items():
        try:
            expanded[key] = expand_env_placeholders(
                raw_value,
                env=env,
                source_path=source_path,
                field_path=f"servers.{server_id}.{field_name}.{key}",
            )
        except ConfigError as exc:
            return {}, str(exc)
    return expanded, None


def _normalize_name_key(value: str) -> str:
    return value.casefold()


def _merge_enabled(
    *,
    user_value: bool,
    project_value: bool | None,
    project_path: Path,
    server_id: str,
) -> bool:
    if project_value is None:
        return user_value
    if not user_value and project_value:
        _raise_project_narrowing_error(
            project_path,
            server_id=server_id,
            field_name="enabled",
            reason="project config cannot re-enable a server disabled in user config.",
        )
    return bool(project_value)


def _merge_enabled_in(
    *,
    user_value: tuple[RuntimeKind, ...] | None,
    project_value: tuple[RuntimeKind, ...] | None,
    project_path: Path,
    server_id: str,
) -> tuple[RuntimeKind, ...] | None:
    if project_value is None:
        return user_value
    if user_value is None:
        return project_value
    user_set = set(user_value)
    if any(kind not in user_set for kind in project_value):
        _raise_project_narrowing_error(
            project_path,
            server_id=server_id,
            field_name="enabled_in",
            reason="project config cannot broaden enabled_in beyond user config.",
        )
    return project_value


def _merge_allowed_tools(
    *,
    user_value: tuple[str, ...],
    project_value: tuple[str, ...] | None,
    project_path: Path,
    server_id: str,
) -> tuple[str, ...]:
    if project_value is None:
        return user_value
    if not user_value:
        return project_value
    user_set = {_normalize_name_key(name) for name in user_value}
    if any(_normalize_name_key(name) not in user_set for name in project_value):
        _raise_project_narrowing_error(
            project_path,
            server_id=server_id,
            field_name="allowed_tools",
            reason="project config cannot broaden allowed_tools beyond user config.",
        )
    return project_value


def _stable_union_names(
    base: tuple[str, ...],
    extra: tuple[str, ...],
) -> tuple[str, ...]:
    merged = list(base)
    seen = {_normalize_name_key(name) for name in base}
    for name in extra:
        key = _normalize_name_key(name)
        if key in seen:
            continue
        seen.add(key)
        merged.append(name)
    return tuple(merged)


def _merge_denied_tools(
    *,
    user_value: tuple[str, ...],
    project_value: tuple[str, ...] | None,
) -> tuple[str, ...]:
    if project_value is None:
        return user_value
    return _stable_union_names(user_value, project_value)


def _merge_timeout(
    *,
    field_name: str,
    user_value: float,
    project_value: float | None,
    project_path: Path,
    server_id: str,
) -> float:
    if project_value is None:
        return float(user_value)
    if float(project_value) > float(user_value):
        _raise_project_narrowing_error(
            project_path,
            server_id=server_id,
            field_name=field_name,
            reason=f"project config cannot increase {field_name} beyond user config.",
        )
    return float(project_value)


def _merge_roots_mode(
    *,
    user_value: RootsMode,
    project_value: RootsMode | None,
    project_path: Path,
    server_id: str,
) -> RootsMode:
    if project_value is None:
        return user_value
    if user_value == "disabled" and project_value == "workspace":
        _raise_project_narrowing_error(
            project_path,
            server_id=server_id,
            field_name="roots_mode",
            reason="project config cannot broaden roots exposure beyond user config.",
        )
    return project_value


def _merge_resources_mode(
    *,
    user_value: ResourcesMode,
    project_value: ResourcesMode | None,
    project_path: Path,
    server_id: str,
) -> ResourcesMode:
    if project_value is None:
        return user_value
    if user_value == "disabled" and project_value == "listed_read_only":
        _raise_project_narrowing_error(
            project_path,
            server_id=server_id,
            field_name="resources_mode",
            reason="project config cannot broaden resources exposure beyond user config.",
        )
    return project_value


def _merge_prompts_mode(
    *,
    user_value: PromptsMode,
    project_value: PromptsMode | None,
    project_path: Path,
    server_id: str,
) -> PromptsMode:
    if project_value is None:
        return user_value
    if user_value == "disabled" and project_value == "listed_get_only":
        _raise_project_narrowing_error(
            project_path,
            server_id=server_id,
            field_name="prompts_mode",
            reason="project config cannot broaden prompts exposure beyond user config.",
        )
    return project_value


def _validate_merged_tool_policy_overlap(
    *,
    source_path: Path,
    server_id: str,
    allowed_tools: tuple[str, ...],
    denied_tools: tuple[str, ...],
) -> None:
    overlap = sorted(
        name
        for name in allowed_tools
        if _normalize_name_key(name) in {_normalize_name_key(denied) for denied in denied_tools}
    )
    if not overlap:
        return
    joined = ", ".join(overlap)
    _raise_project_narrowing_error(
        source_path,
        server_id=server_id,
        field_name="allowed_tools/denied_tools",
        reason=f"allowed_tools and denied_tools cannot overlap after merge: {joined}",
    )


def _merge_server(
    *,
    server_id: str,
    user_server: UserMcpStdioServer | UserMcpHttpServer,
    project_override: ProjectMcpServerOverride | None,
    env: Mapping[str, str],
    user_path: Path,
    project_path: Path,
) -> ResolvedMcpServer:
    enabled = _merge_enabled(
        user_value=user_server.enabled,
        project_value=getattr(project_override, "enabled", None),
        project_path=project_path,
        server_id=server_id,
    )
    enabled_in = _merge_enabled_in(
        user_value=tuple(user_server.enabled_in) if user_server.enabled_in is not None else None,
        project_value=(
            tuple(project_override.enabled_in)
            if getattr(project_override, "enabled_in", None) is not None
            else None
        ),
        project_path=project_path,
        server_id=server_id,
    )
    allowed_tools = _merge_allowed_tools(
        user_value=tuple(user_server.allowed_tools),
        project_value=(
            tuple(project_override.allowed_tools)
            if getattr(project_override, "allowed_tools", None) is not None
            else None
        ),
        project_path=project_path,
        server_id=server_id,
    )
    denied_tools = _merge_denied_tools(
        user_value=tuple(user_server.denied_tools),
        project_value=(
            tuple(project_override.denied_tools)
            if getattr(project_override, "denied_tools", None) is not None
            else None
        ),
    )
    overlap_source_path = user_path if project_override is None else project_path
    _validate_merged_tool_policy_overlap(
        source_path=overlap_source_path,
        server_id=server_id,
        allowed_tools=allowed_tools,
        denied_tools=denied_tools,
    )
    startup_timeout_s = _merge_timeout(
        field_name="startup_timeout_s",
        user_value=float(user_server.startup_timeout_s),
        project_value=getattr(project_override, "startup_timeout_s", None),
        project_path=project_path,
        server_id=server_id,
    )
    call_timeout_s = _merge_timeout(
        field_name="call_timeout_s",
        user_value=float(user_server.call_timeout_s),
        project_value=getattr(project_override, "call_timeout_s", None),
        project_path=project_path,
        server_id=server_id,
    )
    roots_mode = _merge_roots_mode(
        user_value=user_server.roots_mode,
        project_value=getattr(project_override, "roots_mode", None),
        project_path=project_path,
        server_id=server_id,
    )
    resources_mode = _merge_resources_mode(
        user_value=user_server.resources_mode,
        project_value=getattr(project_override, "resources_mode", None),
        project_path=project_path,
        server_id=server_id,
    )
    prompts_mode = _merge_prompts_mode(
        user_value=user_server.prompts_mode,
        project_value=getattr(project_override, "prompts_mode", None),
        project_path=project_path,
        server_id=server_id,
    )

    if isinstance(user_server, UserMcpStdioServer):
        env_values, settings_error = _expand_user_secret_map(
            user_server.env,
            resolve=enabled,
            env=env,
            source_path=user_path,
            field_name="env",
            server_id=server_id,
        )
        return ResolvedMcpServer(
            id=server_id,
            transport="stdio",
            enabled=enabled,
            enabled_in=enabled_in,
            trust=user_server.trust,
            allowed_tools=allowed_tools,
            denied_tools=denied_tools,
            startup_timeout_s=startup_timeout_s,
            call_timeout_s=call_timeout_s,
            tool_prefix=user_server.tool_prefix,
            roots_mode=roots_mode,
            resources_mode=resources_mode,
            prompts_mode=prompts_mode,
            command=user_server.command,
            args=tuple(user_server.args),
            env=env_values,
            settings_error=settings_error,
        )
    oauth = None
    if user_server.oauth is not None:
        oauth = ResolvedMcpHttpOAuthConfig(
            client_id=user_server.oauth.client_id,
            redirect_host=user_server.oauth.redirect_host,
            redirect_port=user_server.oauth.redirect_port,
            scopes=tuple(user_server.oauth.scopes or []),
            authorization_server_url=user_server.oauth.authorization_server_url,
        )
    headers, settings_error = _expand_user_secret_map(
        user_server.headers,
        resolve=enabled,
        env=env,
        source_path=user_path,
        field_name="headers",
        server_id=server_id,
    )
    return ResolvedMcpServer(
        id=server_id,
        transport="http",
        enabled=enabled,
        enabled_in=enabled_in,
        trust=user_server.trust,
        allowed_tools=allowed_tools,
        denied_tools=denied_tools,
        startup_timeout_s=startup_timeout_s,
        call_timeout_s=call_timeout_s,
        tool_prefix=user_server.tool_prefix,
        roots_mode=roots_mode,
        resources_mode=resources_mode,
        prompts_mode=prompts_mode,
        url=user_server.url,
        headers=headers,
        oauth=oauth,
        settings_error=settings_error,
    )


def _turned_off(entries: Sequence[tuple[str, Any]]) -> bool:
    return any(
        isinstance(payload, dict) and payload.get("enabled") is False
        for _raw_id, payload in entries
    )


def _blocked_user_server(
    *, server_id: str, entries: Sequence[tuple[str, Any]], message: str
) -> ResolvedMcpServer:
    """A server whose own entry can't be read. It is never started, and keeps its name taken."""
    http = any(
        isinstance(payload, dict) and (payload.get("transport") == "http" or "url" in payload)
        for _raw_id, payload in entries
    )
    return ResolvedMcpServer(
        id=server_id,
        transport="http" if http else "stdio",
        enabled=not _turned_off(entries),
        enabled_in=None,
        trust="explicit",
        allowed_tools=(),
        denied_tools=(),
        startup_timeout_s=UserMcpStdioServer.model_fields["startup_timeout_s"].default,
        call_timeout_s=UserMcpStdioServer.model_fields["call_timeout_s"].default,
        tool_prefix=None,
        settings_error=message,
    )


def _resolve_server(
    *,
    server_id: str,
    user_server: UserMcpStdioServer | UserMcpHttpServer,
    project_entries: Sequence[tuple[str, Any]],
    env: Mapping[str, str],
    user_path: Path,
    project_path: Path,
) -> tuple[ResolvedMcpServer, McpConfigProblem | None]:
    """One server under the project's limits, and what is wrong with the project's entry.

    An entry that can't be applied may have been meant to limit this server, so the server does
    not start in that project: running it as the person set it up could allow more than the
    project wants. The person's other servers are not affected.
    """

    def merged(override: ProjectMcpServerOverride | None) -> ResolvedMcpServer:
        return _merge_server(
            server_id=server_id,
            user_server=user_server,
            project_override=override,
            env=env,
            user_path=user_path,
            project_path=project_path,
        )

    if not project_entries:
        return merged(None), None
    # What is wrong with the person's own settings is not the project's doing.
    alone = merged(None)
    try:
        override = _project_override(project_path, server_id=server_id, entries=project_entries)
        return merged(override), None
    except ConfigError as exc:
        message = str(exc)
    blocked = replace(
        alone,
        enabled=alone.enabled and not _turned_off(project_entries),
        env={},
        headers={},
        settings_error=message,
    )
    return blocked, McpConfigProblem(path=project_path, server_id=server_id, message=message)


def load_resolved_mcp_config(
    *,
    workspace_root: Path,
    env: Mapping[str, str] | None = None,
) -> ResolvedMcpConfig:
    resolved_workspace_root = workspace_root.resolve()
    user_path = user_mcp_config_path()
    project_path = project_mcp_config_path(resolved_workspace_root)
    effective_env = os.environ if env is None else env

    user_servers: dict[str, list[tuple[str, Any]]] = {}
    project_servers: dict[str, list[tuple[str, Any]]] = {}
    user_present = user_path.exists()
    project_present = project_path.exists()

    if user_present:
        user_servers = _load_entries(user_path, UserMcpConfigFile)
    if project_present:
        project_servers = _load_entries(project_path, ProjectMcpConfigFile)

    if not user_present and not project_present:
        return ResolvedMcpConfig(
            workspace_root=resolved_workspace_root,
            user_config_path=user_path,
            project_config_path=project_path,
            user_config_present=False,
            project_config_present=False,
            servers=(),
        )

    problems = [
        McpConfigProblem(
            path=project_path,
            server_id=server_id,
            message=(
                f"Invalid MCP config: {project_path}: unknown server id '{server_id}', so its "
                "entry has no effect. Project MCP config can only override user-defined servers "
                f"({user_path})."
            ),
        )
        for server_id in project_servers
        if server_id not in user_servers
    ]
    resolved_servers: list[ResolvedMcpServer] = []
    for server_id, entries in user_servers.items():
        try:
            user_server = _user_server(user_path, server_id=server_id, entries=entries)
        except ConfigError as exc:
            message = str(exc)
            problems.append(McpConfigProblem(path=user_path, server_id=server_id, message=message))
            if is_server_id(server_id):
                resolved_servers.append(
                    _blocked_user_server(
                        server_id=server_id,
                        entries=[*entries, *project_servers.get(server_id, ())],
                        message=message,
                    )
                )
            continue
        server, problem = _resolve_server(
            server_id=server_id,
            user_server=user_server,
            project_entries=project_servers.get(server_id, ()),
            env=effective_env,
            user_path=user_path,
            project_path=project_path,
        )
        resolved_servers.append(server)
        if problem is not None:
            problems.append(problem)

    return ResolvedMcpConfig(
        workspace_root=resolved_workspace_root,
        user_config_path=user_path,
        project_config_path=project_path,
        user_config_present=user_present,
        project_config_present=project_present,
        servers=tuple(resolved_servers),
        problems=tuple(problems),
    )


def host_server_id(name: str) -> str:
    """A valid MCP server id for a server name a session's host chose (any language or script).

    Letters are folded to ASCII where Unicode allows it; anything else becomes ``-``. A name with
    nothing usable left (one written only in Greek or Chinese, say) gets ``server-<hash>``.
    """
    folded = (
        unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii")
    )
    candidate = re.sub(r"[^a-z0-9._-]+", "-", folded.strip().casefold()).strip("-._")
    if candidate:
        return candidate
    # A name in a script with no ASCII letters keeps an id of its own, the same every time.
    digest = hashlib.sha256(str(name or "").encode("utf-8")).hexdigest()[:8]
    return f"server-{digest}"


def with_host_servers(
    config: ResolvedMcpConfig, servers: Sequence[ResolvedMcpServer]
) -> ResolvedMcpConfig:
    """``config`` plus MCP servers that the session's host supplied for that session only.

    The person's configured servers stay as they are. A host server whose id is already used gets
    the next free ``<id>-<n>``, so neither replaces the other.
    """
    if not servers:
        return config
    taken = {server.id for server in config.servers}
    added: list[ResolvedMcpServer] = []
    for server in servers:
        base = server.id
        server_id = base
        suffix = 2
        while server_id in taken:
            server_id = f"{base}-{suffix}"
            suffix += 1
        taken.add(server_id)
        added.append(server if server_id == base else replace(server, id=server_id))
    return replace(config, servers=(*config.servers, *added))
