from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from typing import Any, NoReturn

import typer

from ...config import (
    AppConfig,
    ConfigError,
    clear_persisted_profile_key,
    config_snapshot,
    config_transaction,
    load_config,
    rename_persisted_profile_key,
    resolve_api_key,
    resolve_profile_api_key,
    save_config,
    save_config_changes,
    save_persisted_profile_key,
)
from ...provider_url import is_loopback_endpoint
from . import _patchable
from ._shared import _console, _Table


def _cli_module() -> Any:
    module = sys.modules.get("alysis_code.cli")
    if module is not None:
        return module
    from ... import cli

    return cli


profile_app = typer.Typer(add_completion=False, help="Provider profile commands.")


def _ensure_generic_profile_mutation_allowed(
    cfg: AppConfig,
    name: str,
    *,
    operation: str,
) -> None:
    """Keep generic profile commands from taking ownership of auth profiles."""

    from ...profiles import get_profile

    existing = get_profile(cfg, name)
    if existing is None or not existing.auth_provider:
        return
    raise ConfigError(
        f"Profile {existing.name!r} is managed by the {existing.auth_provider!r} "
        f"subscription connection and cannot be {operation} through generic profile "
        "commands. Choose a different profile name or manage the connection through auth."
    )


def _parse_profile_headers(header_values: list[str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_value in header_values or []:
        text = str(raw_value or "").strip()
        if not text:
            continue
        if "=" not in text:
            raise ConfigError("--header values must use k=v syntax.")
        key, value = text.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or not value:
            raise ConfigError("--header values must use non-empty k=v syntax.")
        headers[key] = value
    return headers


def _profile_api_key_status(cfg: AppConfig, profile_name: str) -> str:
    resolved = resolve_profile_api_key(cfg, profile_name)
    if not resolved.key:
        return "missing"
    return _cli_module()._api_key_source_label(resolved.source)


@profile_app.command("list")
def profile_list(
    json_output: bool = typer.Option(False, "--json", help="Emit a JSON array."),
) -> None:
    """List provider profiles."""
    from ...profiles import list_profiles

    cfg = _patchable("load_config", load_config)()
    active = str((cfg.extra_fields or {}).get("active_profile") or "")
    profiles = list_profiles(cfg)
    if json_output:
        typer.echo(
            json.dumps(
                [
                    {
                        "name": profile.name,
                        "active": profile.name == active,
                        "protocol": profile.protocol,
                        "base_url": profile.base_url,
                        "api_key": _profile_api_key_status(cfg, profile.name),
                        "default_model": profile.default_model,
                        "web_search": profile.web_search_adapter,
                    }
                    for profile in profiles
                ],
                sort_keys=True,
            )
        )
        return

    console = _console()
    table = _Table(title="Provider Profiles")
    table.add_column("name")
    table.add_column("active")
    table.add_column("protocol")
    table.add_column("base_url")
    table.add_column("api_key")
    table.add_column("default_model")
    table.add_column("web_search")
    for profile in profiles:
        table.add_row(
            profile.name,
            "✓" if profile.name == active else "",
            profile.protocol,
            profile.base_url,
            _profile_api_key_status(cfg, profile.name),
            profile.default_model,
            profile.web_search_adapter,
        )
    console.print(table)


@profile_app.command("show")
def profile_show(name: str = typer.Argument(..., help="Profile name.")) -> None:
    """Show one provider profile."""
    from ...profiles import get_profile

    console = _console()
    cfg = _patchable("load_config", load_config)()
    profile = get_profile(cfg, name)
    if profile is None:
        console.print(f"[red]Profile not found:[/red] {name}")
        raise typer.Exit(code=2)
    data = profile.to_dict()
    data["name"] = profile.name
    data["active"] = profile.name == str((cfg.extra_fields or {}).get("active_profile") or "")
    data["api_key"] = _profile_api_key_status(cfg, profile.name)
    console.print_json(json.dumps(data, indent=2, sort_keys=True))


@profile_app.command("add")
def profile_add(
    name: str = typer.Argument(..., help="Profile name."),
    base_url: str = typer.Option(..., "--base-url", help="OpenAI-compatible base URL."),
    api_key_env: str | None = typer.Option(None, "--api-key-env", help="API key env var."),
    header: list[str] | None = typer.Option(None, "--header", help="Extra request header k=v."),
    default_model: str = typer.Option("", "--default-model", help="Default model."),
    reasoning_trace_adapter: str = typer.Option(
        "auto",
        "--reasoning-trace-adapter",
        help="Safe reasoning-summary adapter for this provider profile.",
    ),
    web_search_adapter: str = typer.Option(
        "auto",
        "--web-search-adapter",
        help="web_search adapter for this profile.",
    ),
    web_search_model: str = typer.Option(
        "",
        "--web-search-model",
        help="Optional model used only by web_search.",
    ),
    notes: str = typer.Option("", "--notes", help="Notes."),
    protocol: str = typer.Option("openai_compat", "--protocol", help="Profile protocol."),
) -> None:
    """Add a custom provider profile."""
    from ...profiles import ProfileSpec, add_profile

    console = _console()
    try:
        with config_transaction(
            loader=_patchable("load_config", load_config), saver=save_config
        ) as cfg:
            _ensure_generic_profile_mutation_allowed(cfg, name, operation="overwritten")
            profile = ProfileSpec(
                name=name,
                protocol=protocol,
                base_url=base_url,
                api_key_env=api_key_env,
                extra_headers=_parse_profile_headers(header),
                default_model=default_model,
                reasoning_trace_adapter=reasoning_trace_adapter,
                web_search_adapter=web_search_adapter,
                web_search_model=web_search_model,
                notes=notes,
            )
            add_profile(cfg, profile)
    except ConfigError as exc:
        console.print(f"[red]Profile error:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    console.print(f"Added profile {profile.name}.")


@profile_app.command("remove")
def profile_remove(
    name: str = typer.Argument(..., help="Profile name."),
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation."),
) -> None:
    """Remove a provider profile."""
    from ...profiles import remove_profile

    console = _console()
    if not yes and not typer.confirm(f"Remove profile {name}?", default=False):
        console.print("Cancelled.")
        return
    try:
        with config_transaction(
            loader=_patchable("load_config", load_config), saver=save_config
        ) as cfg:
            remove_profile(cfg, name)
            clear_persisted_profile_key(name)
    except ConfigError as exc:
        console.print(f"[red]Profile error:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    console.print(f"Removed profile {name}.")


@profile_app.command("use")
def profile_use(name: str = typer.Argument(..., help="Profile name.")) -> None:
    """Switch the active provider profile."""
    from ...profiles import set_active_profile

    console = _console()
    try:
        with config_transaction(
            loader=_patchable("load_config", load_config), saver=save_config
        ) as cfg:
            set_active_profile(cfg, name)
    except ConfigError as exc:
        console.print(f"[red]Profile error:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    console.print(f"Active profile: {name}")


def select_api_profile_model(
    profile_name: str,
    model_name: str,
    *,
    loader: Callable[[], AppConfig] = load_config,
    saver: Callable[[AppConfig], None] = save_config,
    api_key_resolver: Callable[..., Any] = resolve_api_key,
) -> dict[str, Any]:
    """Atomically activate an API profile and select its model; ConfigError when it cannot.

    The one implementation behind `alysis profile select-model` and the IDE bridge's
    `profile.selectModel`, which the desktop app asks its running settings engine instead of
    starting this CLI (a new process per choice), so the two can never disagree.
    """
    from ...profiles import get_profile, set_active_profile, update_profile

    profile_name = str(profile_name or "").strip()
    model_name = str(model_name or "").strip()
    if not profile_name or not model_name:
        raise ConfigError("Profile name and model are required.")
    with config_transaction(loader=loader, saver=saver) as cfg:
        profile = get_profile(cfg, profile_name)
        if profile is None:
            raise ConfigError(f"Profile not found: {profile_name}")
        if profile.auth_provider:
            raise ConfigError(
                "Subscription models must be selected with `alysis auth select-model`."
            )
        api_key = api_key_resolver(cfg, profile_name=profile.name)
        if _profile_requires_api_key(cfg, profile) and not api_key.key:
            raise ConfigError(
                f"API key is missing for hosted profile {profile.name!r}. "
                "Configure its API key before selecting this model."
            )

        # Provider activation, model selection, and the execution route are
        # serialized into exactly one persistent write. This prevents the App
        # from reporting an API selection while execution still delegates to
        # the previously selected subscription runtime.
        update_profile(cfg, profile.name, default_model=model_name)
        set_active_profile(cfg, profile.name)
        cfg.execution.backend = "native"
        cfg.execution.runtime = None
        # Subscription readiness belongs to that connection and must survive an
        # API-profile switch so returning to an unready subscription still fails
        # closed. The active API route itself is ready because its credential was
        # validated above (or it is an explicitly keyless loopback provider).
        cfg.extra_fields["onboarded"] = True
    return {
        "profile_name": profile.name,
        "model": model_name,
        "auth_provider": profile.auth_provider,
    }


@profile_app.command("select-model")
def profile_select_model(
    name: str = typer.Argument(..., help="Profile name."),
    model: str = typer.Argument(..., help="Model to select for this profile."),
    json_output: bool = typer.Option(False, "--json", help="Emit a JSON object."),
) -> None:
    """Atomically activate an API profile and select its model."""
    profile_name = str(name or "").strip()
    model_name = str(model or "").strip()
    if not profile_name or not model_name:
        _profile_selection_error(
            "Profile name and model are required.",
            json_output=json_output,
        )

    try:
        payload = select_api_profile_model(
            profile_name,
            model_name,
            loader=_patchable("load_config", load_config),
            saver=_patchable("save_config", save_config),
            api_key_resolver=_patchable("resolve_api_key", resolve_api_key),
        )
    except ConfigError as exc:
        _profile_selection_error(str(exc), json_output=json_output, cause=exc)

    if json_output:
        typer.echo(json.dumps(payload, sort_keys=True))
        return
    _console().print(f"Active profile: {payload['profile_name']} · model: {model_name}")


def _profile_requires_api_key(cfg: AppConfig, profile: Any) -> bool:
    """Require credentials for hosted API routes, while allowing local presets."""

    from ...profiles import resolve_effective_base_url

    base_url = resolve_effective_base_url(cfg=cfg, profile=profile)
    return not is_loopback_endpoint(base_url)


def _profile_selection_error(
    message: str,
    *,
    json_output: bool,
    cause: BaseException | None = None,
) -> NoReturn:
    if json_output:
        typer.echo(json.dumps({"ok": False, "error": message}, sort_keys=True))
    else:
        _console().print(f"[red]Profile error:[/red] {message}")
    if cause is None:
        raise typer.Exit(code=2)
    raise typer.Exit(code=2) from cause


@profile_app.command("rename")
def profile_rename(
    old: str = typer.Argument(..., help="Current profile name."),
    new: str = typer.Argument(..., help="New profile name."),
) -> None:
    """Rename a provider profile."""
    from ...profiles import rename_profile
    from ...subagent_settings import rename_subagent_profile

    console = _console()
    try:
        with config_transaction(
            loader=_patchable("load_config", load_config), saver=save_config
        ) as cfg:
            rename_profile(cfg, old, new)
            rename_persisted_profile_key(old, new)
        rename_subagent_profile(old, new)
    except ConfigError as exc:
        console.print(f"[red]Profile error:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    console.print(f"Renamed profile {old} to {new}.")


@profile_app.command("preset")
def profile_preset(
    preset_key: str = typer.Argument(..., help="Preset key."),
    profile_name_as: str | None = typer.Option(None, "--as", help="Profile name to create."),
    api_key: str | None = typer.Option(None, "--api-key", help="API key to store."),
    api_key_stdin: bool = typer.Option(False, "--api-key-stdin", help="Read API key from stdin."),
    yes: bool = typer.Option(False, "--yes", help="Overwrite without confirmation."),
) -> None:
    """Clone a provider preset into a profile."""
    from ...profile_presets import get_preset, make_profile_from_preset
    from ...profiles import add_profile, get_profile, update_profile

    console = _console()
    preset = get_preset(preset_key)
    if preset is None:
        console.print(f"[red]Unknown preset:[/red] {preset_key}")
        raise typer.Exit(code=2)
    loader = _patchable("load_config", load_config)
    name = str(profile_name_as or preset.key).strip().lower()
    base_url = preset.base_url
    try:
        existing = None
        if not yes or not base_url:
            preview = loader()
            _ensure_generic_profile_mutation_allowed(preview, name, operation="overwritten")
            existing = get_profile(preview, name)
        if (
            existing is not None
            and not yes
            and not typer.confirm(f"Overwrite profile {name}?", default=False)
        ):
            console.print("Cancelled.")
            return
        if not base_url:
            base_url = str(typer.prompt("Base URL", default="", show_default=False)).strip()
        profile = make_profile_from_preset(preset, name=name)
        with config_transaction(loader=loader, saver=save_config) as cfg:
            _ensure_generic_profile_mutation_allowed(cfg, name, operation="overwritten")
            if not yes and get_profile(cfg, name) != existing:
                raise ConfigError(
                    f"Profile {name!r} changed while you were editing it. Run the command again."
                )
            add_profile(cfg, profile)
            if base_url != profile.base_url:
                update_profile(cfg, profile.name, base_url=base_url)
        key_value = ""
        if api_key_stdin:
            key_value = sys.stdin.read().strip()
        elif api_key is not None:
            key_value = api_key.strip()
        if key_value:
            save_persisted_profile_key(profile.name, key_value)
    except ConfigError as exc:
        console.print(f"[red]Profile error:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    console.print(f"Added profile {name} from preset {preset.key}.")


@profile_app.command("convert")
def profile_convert(
    name: str | None = typer.Argument(
        None,
        help="Profile name. Defaults to the active profile.",
    ),
    target: str = typer.Option(
        ...,
        "--to",
        help="Conversion target: native or compatibility.",
    ),
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation."),
) -> None:
    """Convert a first-party profile between native and compatibility protocols."""
    from ...profile_presets import (
        convert_profile_to_preset,
        normalize_conversion_target,
        target_preset_for_profile_conversion,
    )
    from ...profiles import add_profile, get_profile, set_active_profile

    console = _console()
    loader = _patchable("load_config", load_config)
    cfg = loader()
    opened = config_snapshot(cfg)
    profile_name = str(name or (cfg.extra_fields or {}).get("active_profile") or "").strip()
    if not profile_name:
        console.print(
            "[red]Profile error:[/red] No profile name supplied and no active profile set."
        )
        raise typer.Exit(code=2)
    profile = get_profile(cfg, profile_name)
    if profile is None:
        console.print(f"[red]Profile not found:[/red] {profile_name}")
        raise typer.Exit(code=2)
    try:
        _ensure_generic_profile_mutation_allowed(cfg, profile.name, operation="converted")
        normalized_target = normalize_conversion_target(target)
    except (ConfigError, ValueError) as exc:
        console.print(f"[red]Profile error:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    preset = target_preset_for_profile_conversion(profile, target=normalized_target)
    if preset is None:
        console.print(
            "[red]Profile error:[/red] Only OpenAI, Anthropic, and Gemini profiles can be "
            "converted between native and compatibility protocols."
        )
        raise typer.Exit(code=2)
    converted = convert_profile_to_preset(profile, preset)
    if converted.to_dict() == profile.to_dict():
        console.print(
            f"Profile {profile.name} is already using the {normalized_target} preset "
            f"({preset.key})."
        )
        return

    table = _Table(title=f"Convert profile {profile.name}")
    table.add_column("field")
    table.add_column("before")
    table.add_column("after")
    table.add_row("preset", profile.name, preset.key)
    table.add_row("protocol", profile.protocol, converted.protocol)
    table.add_row("base_url", profile.base_url, converted.base_url)
    table.add_row(
        "default_model", profile.default_model or "(empty)", converted.default_model or "(empty)"
    )
    table.add_row("web_search_adapter", profile.web_search_adapter, converted.web_search_adapter)
    table.add_row(
        "web_search_model",
        profile.web_search_model or "(empty)",
        converted.web_search_model or "(empty)",
    )
    table.add_row(
        "api_key",
        _profile_api_key_status(cfg, profile.name),
        _profile_api_key_status(cfg, profile.name),
    )
    console.print(table)

    if not yes and not typer.confirm(
        f"Convert profile {profile.name} to {normalized_target}?", default=False
    ):
        console.print("Cancelled.")
        return

    add_profile(cfg, converted)
    if str((cfg.extra_fields or {}).get("active_profile") or "") == profile.name:
        set_active_profile(cfg, profile.name)
    save_config_changes(cfg, since=opened, loader=loader, saver=save_config)
    console.print(f"Converted profile {profile.name} to {normalized_target} ({preset.key}).")


@profile_app.command("presets")
def profile_presets(
    json_output: bool = typer.Option(False, "--json", help="Emit a JSON array."),
) -> None:
    """List available provider presets."""
    from ...llm.factory import resolve_model_protocol
    from ...model_reasoning import contract_reasoning_capabilities
    from ...model_registry import catalog_model_capabilities
    from ...profile_presets import (
        PROFILE_PRESETS,
        model_options_for_preset,
        preset_protocol_kind,
        preset_selection_label,
    )
    from ...reasoning_contracts import reasoning_contract_for

    if json_output:
        typer.echo(
            json.dumps(
                [
                    {
                        "key": preset.key,
                        "label": preset_selection_label(preset),
                        "protocol": preset.protocol,
                        "kind": preset_protocol_kind(preset),
                        "base_url": preset.base_url,
                        "api_key_env": preset.api_key_env,
                        "requires_api_key": bool(preset.api_key_env),
                        "setup_warning": preset.setup_warning,
                        "connection_description": preset.connection_description,
                        "models": [
                            {
                                "id": model_id,
                                "label": label,
                                "description": description,
                                "protocol": resolve_model_protocol(
                                    provider_key=preset.provider_key,
                                    model=model_id,
                                    protocol=preset.protocol,
                                ),
                                **catalog_model_capabilities(
                                    model_id, preset.provider_key, protocol=preset.protocol
                                ),
                                **contract_reasoning_capabilities(
                                    reasoning_contract_for(
                                        preset.provider_key, model_id, preset_key=preset.key
                                    )
                                ),
                            }
                            for model_id, label, description in model_options_for_preset(preset)
                        ],
                        "default_model": (
                            preset.suggested_models[0] if preset.suggested_models else ""
                        ),
                    }
                    for preset in PROFILE_PRESETS
                ],
                sort_keys=True,
            )
        )
        return

    table = _Table(title="Provider Presets")
    table.add_column("key")
    table.add_column("label")
    table.add_column("kind")
    table.add_column("protocol")
    table.add_column("base_url")
    table.add_column("web_search")
    for preset in PROFILE_PRESETS:
        table.add_row(
            preset.key,
            preset_selection_label(preset),
            preset_protocol_kind(preset),
            preset.protocol,
            preset.base_url,
            preset.web_search_adapter,
        )
    _console().print(table)


@profile_app.command("set-key")
def profile_set_key(
    name: str = typer.Argument(..., help="Profile name."),
    stdin: bool = typer.Option(False, "--stdin", help="Read API key from stdin."),
    from_env: str | None = typer.Option(None, "--from-env", help="Copy key from env var."),
    key: str | None = typer.Option(None, "--key", help="Inline key; avoid shell history."),
) -> None:
    """Store an API key for one profile."""
    from ...profiles import get_profile

    console = _console()
    cfg = _patchable("load_config", load_config)()
    profile = get_profile(cfg, name)
    if profile is None:
        console.print(f"[red]Profile not found:[/red] {name}")
        raise typer.Exit(code=2)
    sources = sum(1 for value in (stdin, bool(from_env), key is not None) if value)
    if sources > 1:
        console.print("[red]Profile error:[/red] Use only one key source.")
        raise typer.Exit(code=2)
    if stdin:
        key_value = sys.stdin.read().strip()
    elif from_env:
        key_value = str(os.environ.get(from_env) or "").strip()
        if not key_value:
            console.print(f"[red]Profile error:[/red] Environment variable {from_env} is not set.")
            raise typer.Exit(code=2)
    elif key is not None:
        key_value = key.strip()
        console.print("[yellow]Warning:[/yellow] inline keys may be stored in shell history.")
    else:
        key_value = typer.prompt("API key", hide_input=True).strip()
    try:
        save_persisted_profile_key(profile.name, key_value)
    except ConfigError as exc:
        console.print(f"[red]Profile error:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    console.print(f"Saved API key for profile {profile.name}.")


@profile_app.command("clear-key")
def profile_clear_key(name: str = typer.Argument(..., help="Profile name.")) -> None:
    """Remove a stored API key for one profile."""
    removed = clear_persisted_profile_key(name)
    if removed:
        _console().print(f"Removed API key for profile {name}.")
        return
    _console().print(f"No stored API key found for profile {name}.")


@profile_app.command("protect-keys")
def profile_protect_keys(
    remove_plain: bool = typer.Option(
        False,
        "--remove-plain",
        help="Also take each key out of the plain file once the protected store holds it.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit a JSON object."),
) -> None:
    """Copy the API keys saved in the plain credentials file into the protected store.

    Each copy is checked. The plain file stays as it is, for earlier versions on this computer,
    unless --remove-plain is given.
    """
    from ...config import protect_persisted_profile_keys

    console = _console()
    try:
        result = protect_persisted_profile_keys(remove_plain=remove_plain)
    except ConfigError as exc:
        console.print(f"[red]Profile error:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "protected": list(result.protected),
                    "removed_from_plain": list(result.removed_from_plain),
                },
                sort_keys=True,
            )
        )
        return
    if not result.protected:
        console.print("No API keys are saved in the plain file.")
        return
    console.print(f"Protected the API keys of: {', '.join(result.protected)}.")
    if not result.removed_from_plain:
        console.print(
            "[dim]The plain file still has them, for earlier versions on this computer. "
            "Run again with --remove-plain to take them out.[/dim]"
        )


@profile_app.command("check")
def profile_check(
    name: str = typer.Argument(..., help="Profile name or preset key."),
    api_key_stdin: bool = typer.Option(
        False, "--api-key-stdin", help="Check the API key read from stdin, not the saved one."
    ),
    base_url: str | None = typer.Option(None, "--base-url", help="Check against this base URL."),
    protocol: str | None = typer.Option(
        None,
        "--protocol",
        help="With --base-url: check an endpoint that is not saved yet, on this protocol.",
    ),
    model: str | None = typer.Option(None, "--model", help="Ask this model."),
    json_output: bool = typer.Option(False, "--json", help="Emit a JSON object."),
) -> None:
    """Check an API key with one small request to the provider, as `alysis setup` does.

    Nothing is saved. Exits 1 when the provider rejects the key.
    """
    from dataclasses import replace

    from ...profile_presets import (
        canonical_model_alias_for_preset,
        get_preset,
        make_profile_from_preset,
    )
    from ...profiles import ProfileSpec, get_profile, validate_base_url
    from ..setup_wizard import _validate_api_key

    profile_name = str(name or "").strip()
    cfg = _patchable("load_config", load_config)()
    profile = get_profile(cfg, profile_name)
    preset = get_preset(profile.name if profile is not None else profile_name)
    if profile is None and preset is None and protocol and base_url:
        try:
            profile = ProfileSpec(
                name=profile_name, protocol=protocol, base_url=validate_base_url(base_url)
            )
        except ConfigError as exc:
            _profile_selection_error(str(exc), json_output=json_output, cause=exc)
    if profile is None:
        if preset is None:
            _profile_selection_error(
                f"Unknown profile or preset: {profile_name}", json_output=json_output
            )
        profile = make_profile_from_preset(preset, name=preset.key)
    if profile.auth_provider:
        _profile_selection_error(
            "Subscription connections are checked with `alysis auth status`.",
            json_output=json_output,
        )
    if base_url is not None and base_url.strip():
        profile = replace(profile, base_url=base_url.strip())
    if api_key_stdin:
        key_value = sys.stdin.read().strip()
    else:
        key_value = str(resolve_profile_api_key(cfg, profile.name).key or "").strip()

    # The same request as the setup wizard's key step: the preset's small validation model.
    suggested: tuple[str, ...] = ()
    validation_model = ""
    if preset is not None:
        suggested = tuple(
            str(item).strip() for item in preset.suggested_models if str(item).strip()
        )
        hint = str(preset.validation_model or "").strip()
        if hint:
            validation_model = canonical_model_alias_for_preset(preset, hint)
    result = _validate_api_key(
        profile=profile,
        api_key=key_value,
        model=model,
        suggested_models=suggested,
        validation_model=validation_model or None,
    )
    rejected = result.status == "failed"
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "ok": not rejected,
                    "profile": profile.name,
                    "status": result.status,
                    "reason": result.reason,
                    "message": result.message,
                },
                sort_keys=True,
            )
        )
    else:
        style = "red" if rejected else "green" if result.status == "validated" else "yellow"
        _console().print(f"[{style}]{result.status}[/{style}] {result.message}".rstrip())
    if rejected:
        raise typer.Exit(code=1)


@profile_app.command("models")
def profile_models(
    name: str = typer.Argument(..., help="Profile name or preset key."),
    base_url: str | None = typer.Option(None, "--base-url", help="Ask this base URL."),
    json_output: bool = typer.Option(False, "--json", help="Emit a JSON object."),
) -> None:
    """List the models that a connection's server has, those for chats first."""
    from dataclasses import asdict, replace

    from ...profile_presets import get_preset, make_profile_from_preset
    from ...profiles import get_profile
    from ...provider_model_catalog import ProviderModelCatalogError
    from ...server_models import server_models

    profile_name = str(name or "").strip()
    cfg = _patchable("load_config", load_config)()
    profile = get_profile(cfg, profile_name)
    if profile is None and (preset := get_preset(profile_name)) is not None:
        profile = make_profile_from_preset(preset, name=preset.key)
    if profile is None or profile.auth_provider:
        _profile_selection_error(
            f"Unknown profile or preset: {profile_name}"
            if profile is None
            else "Subscription models are listed with `alysis auth models`.",
            json_output=json_output,
        )
    if base_url is not None and base_url.strip():
        profile = replace(profile, base_url=base_url.strip())
    try:
        models = server_models(profile, resolve_profile_api_key(cfg, profile.name).key)
    except ProviderModelCatalogError as exc:
        if json_output:
            typer.echo(json.dumps({"ok": False, "error": str(exc), "reason": exc.reason}))
        else:
            _console().print(f"[red]Profile error:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    if json_output:
        listed = [asdict(model) for model in models]
        typer.echo(json.dumps({"ok": True, "profile": profile.name, "models": listed}))
        return
    for model in models:
        note = "" if model.chat is not False else " [dim](not for chats)[/dim]"
        _console().print(f"{model.id}{note}")
