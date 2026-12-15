"""Bind the active Alysis account's limits to one session, never to saved profiles."""

from __future__ import annotations

import copy
import threading
import time
from typing import Any

from .model_registry import ModelRegistry, catalog_model_capabilities


def _limited_client(client: Any, registry: ModelRegistry) -> Any:
    from .llm.protocols import GEMINI_GENERATE_CONTENT_PROTOCOL, OPENAI_COMPAT_PROTOCOL

    current = getattr(getattr(client, "route_identity", None), "protocol", None)
    native = current == GEMINI_GENERATE_CONTENT_PROTOCOL
    limit = None
    if getattr(client, "provider_key", None) == "alysis" and (
        registry.plan_max_output_tokens or registry.plan_output_limits or native
    ):
        meta = registry.get(client.model, include_provider_auth=False)
        if meta.plan_output_ceiling:
            limit = (client.model, meta.effective_max_output_tokens)
        # A paid grant can arrive after construction or disappear on refresh.
        # Only the managed route may switch between Chat and GenerateContent.
        if (
            meta.provider_key == "alysis"
            and current in (OPENAI_COMPAT_PROTOCOL, GEMINI_GENERATE_CONTENT_PROTOCOL)
            and native != meta.long_decode
        ):
            client = _rebuild_plan_client(client, registry)
    if getattr(client, "_plan_output_limit", None) != limit:
        client = copy.copy(client)
        client._plan_output_limit = limit
    return client


def _rebuild_plan_client(client: Any, registry: ModelRegistry) -> Any:
    """Change wire format without transferring credentials or dropping session restrictions."""
    from .llm import base
    from .llm.factory import make_llm_client
    from .profiles import resolve_effective_base_url

    cfg = registry._cfg
    if resolve_effective_base_url(cfg=cfg) != client.base_url:
        raise ValueError("The plan client no longer matches the configured endpoint.")
    replacement = make_llm_client(
        cfg=cfg,
        model_registry=registry,
        model=client.model,
        api_key=client.api_key,
        timeout_s=client.timeout_s,
        temperature=client.temperature,
        transport=client._transport,
        fixed_reasoning_effort=client.reasoning_effort or "",
    )
    replacement.enable_thinking = client.enable_thinking
    if names := base.required_tool_names_for_client(client):
        base.require_tool_calling(replacement, names)
    if base.serial_tool_calls_required(client):
        base.require_serial_tool_calls(replacement)
    if base.omitted_reasoning_display_required(client):
        base.require_omitted_reasoning_display(replacement)
    if base.stateless_responses_required(client):
        base.require_stateless_responses(replacement)
    return replacement


def bind_plan_limits(
    engine: Any, inputs: dict[str, int], output: int | None, outputs: dict[str, int] | None = None
) -> None:
    registry = getattr(engine, "model_registry", None)
    if registry is None:
        return
    outputs = outputs or {}
    if (
        registry.plan_input_limits != inputs
        or registry.plan_max_output_tokens != output
        or registry.plan_output_limits != outputs
    ):
        registry = copy.copy(registry)
        registry.plan_input_limits = inputs
        registry.plan_max_output_tokens = output
        registry.plan_output_limits = outputs
        engine.model_registry = registry
    if getattr(engine, "client", None) is not None:
        engine.client = _limited_client(engine.client, registry)
    # A model or provider switch may have rebuilt the registry while retaining the compactor.
    compactor = getattr(engine, "conversation_compactor", None)
    if hasattr(compactor, "update_model_registry"):
        compactor.update_model_registry(registry)
        compactor.update_main_client(engine.client, stream=getattr(engine, "stream", True))
        compactor.compactor_client = _limited_client(compactor.compactor_client, registry)


def _snapshot_output(row: dict[str, Any]) -> int | None:
    cap = row.get("max_output_tokens")
    if type(cap) is not int or cap <= 0:
        return None
    if row.get("available") is False:
        # A pending route cannot enable a new protocol. Preserve lower ceilings.
        default = catalog_model_capabilities(row["model"], "alysis").get("max_output_tokens")
        return min(cap, default) if default else cap
    return cap


class DesktopPlanLimits:
    """One short-lived status snapshot per bridge or CLI session, scoped to the account."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._scope = ""
        self._read_at = 0.0
        self._inputs: dict[str, int] = {}
        self._output: int | None = None
        self._outputs: dict[str, int] = {}

    def apply_cli(self, engine: Any) -> None:
        """Only discover a plan when a standalone client can change wire format."""
        registry = getattr(engine, "model_registry", None)
        if not isinstance(registry, ModelRegistry):
            return
        compactor = getattr(engine, "conversation_compactor", None)
        for client in (
            getattr(engine, "client", None),
            getattr(compactor, "compactor_client", None),
        ):
            if getattr(client, "provider_key", None) != "alysis":
                continue
            meta = registry.get(client.model, include_provider_auth=False)
            if meta.raw_metadata.get("supports_long_decode") is True:
                self.apply(engine)
                return
        if self._scope:
            # A switch away from native generation also replaces the main
            # client and registry. Release the compactor's previous binding.
            bind_plan_limits(engine, {}, None)

    def apply(self, engine: Any) -> None:
        from .alysis_cloud import PROFILE_KEY
        from .llm.metadata import credential_scope_fingerprint
        from .provider_url import is_owned_alysis_gateway_url

        client = getattr(engine, "client", None)
        cfg = getattr(engine, "cfg", None)
        registry = getattr(engine, "model_registry", None)
        if not isinstance(registry, ModelRegistry):
            return
        key = getattr(client, "api_key", None)
        if not (
            key
            and getattr(client, "provider_key", None) == PROFILE_KEY
            and (getattr(cfg, "extra_fields", None) or {}).get("active_profile") == PROFILE_KEY
            and is_owned_alysis_gateway_url(getattr(client, "base_url", None))
        ):
            # A profile change can leave the old registry on a retained compactor.
            bind_plan_limits(engine, {}, None)
            return
        scope = credential_scope_fingerprint(key)
        with self._lock:
            now = time.monotonic()
            if scope != self._scope or now - self._read_at >= 300:
                from .account_login import fetch_trial_status

                status = fetch_trial_status(cfg, key=key)
                # Retain known limits across a transient failure only for the same account.
                if status is not None or scope != self._scope:
                    paid = (status.billing or {}).get("paid") if status else None
                    paid = paid if isinstance(paid, dict) else {}
                    models = paid.get("models")
                    self._inputs = {
                        row["model"]: cap
                        for row in (models if isinstance(models, list) else ())
                        if isinstance(row, dict)
                        and isinstance(row.get("model"), str)
                        and type(cap := row.get("max_input_tokens")) is int
                        and cap > 0
                    }
                    self._outputs = {
                        row["model"]: cap
                        for row in (models if isinstance(models, list) else ())
                        if isinstance(row, dict)
                        and isinstance(row.get("model"), str)
                        and (cap := _snapshot_output(row)) is not None
                    }
                    output = paid.get("max_output_tokens")
                    self._output = output if type(output) is int and output > 0 else None
                self._scope, self._read_at = scope, now
            inputs, output, outputs = self._inputs, self._output, self._outputs
        bind_plan_limits(engine, inputs, output, outputs)
