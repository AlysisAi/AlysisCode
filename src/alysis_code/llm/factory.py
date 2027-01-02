from __future__ import annotations

import hmac
import json
from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from ..config import (
    resolve_prompt_cache_key,
    resolve_prompt_cache_mode,
    resolve_web_search_adapter,
    resolve_web_search_mode,
)
from ..model_reasoning import client_reasoning_settings
from ..model_registry import (
    ModelMeta,
    ModelRegistry,
    declared_model_protocol,
    resolve_model_provider_key,
)
from ..profile_presets import LOCAL_PROFILE_PRESET_KEYS, find_preset_for_profile
from ..profiles import (
    ProfileSpec,
    active_subscription_selection_ready,
    get_active_profile,
    resolve_effective_base_url,
)
from ..provider_auth import ProviderAuthError, create_provider_auth
from ..provider_url import is_loopback_endpoint, is_owned_alysis_gateway_url, is_together_api_url
from .base import ChatClient
from .cache_capabilities import resolve_effective_cache_capability
from .cache_policy import resolve_prompt_cache_policy
from .metadata import (
    build_provider_route_identity,
    canonicalize_extra_headers,
    credential_scope_fingerprint,
)
from .protocols import (
    ANTHROPIC_MESSAGES_PROTOCOL,
    GEMINI_GENERATE_CONTENT_PROTOCOL,
    GEMINI_INTERACTIONS_PROTOCOL,
    OPENAI_COMPAT_PROTOCOL,
    OPENAI_RESPONSES_PROTOCOL,
    UnsupportedProtocolError,
    default_usage_contract_for_protocol,
    get_provider_protocol_capabilities,
    resolve_reasoning_trace_capability,
)
from .provider_limits import resolve_provider_retry_settings
from .types import BillingMode

if TYPE_CHECKING:
    from ..config import AppConfig

_HOSTED_CACHE_SESSION_HEADER = "x-alysis-cache-session"


def make_llm_client(
    *,
    cfg: AppConfig,
    api_key: str,
    model: str,
    timeout_s: float | None = None,
    temperature: float = 0.2,
    prompt_cache_key: str | None = None,
    prompt_cache_retention: str | None = None,
    prompt_cache_namespace: str | None = None,
    disable_prompt_cache: bool = False,
    enable_thinking: bool | None = None,
    reasoning_effort: str | None = None,
    transport: httpx.BaseTransport | None = None,
    profile: ProfileSpec | None = None,
    session_id: str | None = None,
    fixed_reasoning_effort: str | None = None,
    model_registry: ModelRegistry | None = None,
) -> ChatClient:
    """Build an LLM client using the resolved provider profile protocol.

    ``fixed_reasoning_effort`` gives a role its own effort, whatever the chat
    uses: neither the saved setting nor the chat's per-run choice replaces it.
    The caller checks that the model offers it.
    """
    resolved_profile = profile or get_active_profile(cfg)
    protocol = str(resolved_profile.protocol or OPENAI_COMPAT_PROTOCOL).strip()
    base_url = _resolve_base_url(cfg=cfg, profile=resolved_profile)
    request_headers = _session_routing_headers(
        base_url=base_url,
        extra_headers=resolved_profile.extra_headers,
        session_id=session_id,
    )
    provider_auth = None
    if resolved_profile.auth_provider:
        provider_auth = create_provider_auth(resolved_profile.auth_provider, transport=transport)
        if protocol != str(provider_auth.protocol or "").strip():
            raise UnsupportedProtocolError(
                f"Subscription adapter {resolved_profile.auth_provider!r} requires protocol "
                f"{provider_auth.protocol!r}, not {protocol!r}. Reconnect it through setup."
            )
        if base_url.rstrip("/") != str(provider_auth.base_url or "").rstrip("/"):
            raise UnsupportedProtocolError(
                f"Subscription adapter {resolved_profile.auth_provider!r} owns its endpoint. "
                "Reconnect it through setup instead of overriding base_url."
            )
        if protocol != OPENAI_RESPONSES_PROTOCOL:
            raise UnsupportedProtocolError(
                f"Alysis Code does not yet inject subscription authentication into "
                f"protocol {protocol!r}."
            )
        active_profile = get_active_profile(cfg)
        selection_ready = (
            active_subscription_selection_ready(cfg)
            if active_profile.name == resolved_profile.name
            else bool(
                resolved_profile.default_model and resolved_profile.reasoning_effort is not None
            )
        )
        if not selection_ready:
            raise ProviderAuthError(
                "Choose the subscription model and reasoning effort in "
                "/config → Default Model before using this connection."
            )
    if fixed_reasoning_effort is not None:
        resolved_reasoning_effort: str | None = fixed_reasoning_effort
        resolved_enable_thinking: bool | None = (
            fixed_reasoning_effort not in {"none", "disabled"} if fixed_reasoning_effort else None
        )
    else:
        resolved_reasoning_effort, resolved_enable_thinking = client_reasoning_settings(
            cfg,
            model=model,
            profile=resolved_profile,
            reasoning_effort=reasoning_effort,
            enable_thinking=enable_thinking,
            transport=transport,
        )
    preset = find_preset_for_profile(resolved_profile, effective_base_url=base_url)
    provider_key = str(preset.provider_key or "").strip() if preset is not None else ""
    if not provider_key:
        provider_key = resolve_model_provider_key(
            cfg=cfg,
            model_name=model,
            base_url=base_url,
            profile_name=resolved_profile.name,
        )
    # An explicit connection can differ from the selected profile, even for
    # the same provider and model. Keep the active plan off that connection.
    registry = model_registry if profile is None else None
    registry = registry or ModelRegistry(cfg=cfg, api_key=api_key, profile=profile)
    model_meta = registry.get(model, include_provider_auth=False)
    protocol = resolve_model_protocol(
        provider_key=provider_key, model=model, protocol=protocol, model_meta=model_meta
    )
    capabilities = get_provider_protocol_capabilities(
        provider_key=provider_key,
        protocol=protocol,
    )
    usage_contract = (
        capabilities.usage_contract
        if capabilities is not None
        else default_usage_contract_for_protocol(protocol)
    )
    # A loopback base URL only implies a free local runtime when no credential is
    # configured. Keyed gateways (LiteLLM, corporate proxies) front paid upstream
    # APIs over localhost too, and suppressing their cost would under-report spend.
    unkeyed_loopback = is_loopback_endpoint(base_url) and not str(api_key or "").strip()
    if resolved_profile.auth_provider:
        billing_mode = BillingMode.SUBSCRIPTION
    elif (
        capabilities is not None
        and capabilities.usage_contract.billing_mode == BillingMode.SUBSCRIPTION
    ):
        billing_mode = BillingMode.SUBSCRIPTION
    elif provider_key in LOCAL_PROFILE_PRESET_KEYS or unkeyed_loopback:
        billing_mode = BillingMode.LOCAL
    elif provider_key == "alysis":
        billing_mode = BillingMode.INCLUDED
    elif provider_key:
        billing_mode = BillingMode.METERED_API
    else:
        billing_mode = BillingMode.UNKNOWN
    usage_contract = replace(usage_contract, billing_mode=billing_mode)
    model_supports_reasoning = model_meta.supports_reasoning
    model_capability_source = model_meta.field_sources.get("supports_reasoning")
    if resolved_profile.auth_provider and resolved_profile.reasoning_effort is not None:
        model_supports_reasoning = True
        model_capability_source = "profile:reasoning_effort"
    reasoning_trace_capability = resolve_reasoning_trace_capability(
        provider_key=provider_key,
        protocol=protocol,
        adapter_override=resolved_profile.reasoning_trace_adapter,
        model_supports_reasoning=model_supports_reasoning,
        model_capability_source=model_capability_source,
    )
    cache_capability = resolve_effective_cache_capability(
        provider_key=provider_key,
        protocol=protocol,
        model=model,
        base_url=base_url,
        transport_capabilities=capabilities,
        auth_cache_capability=getattr(provider_auth, "cache_capability", None),
        preset_cache_capability=(preset.cache_capability if preset is not None else None),
        profile_cache_capability=resolved_profile.cache_capability,
    )
    request_headers, prompt_cache_key, prompt_cache_namespace = _cache_affinity_for_connection(
        cfg=cfg,
        base_url=base_url,
        protocol=protocol,
        model=model,
        api_key=api_key,
        session_id=session_id,
        headers=request_headers,
        prompt_cache_key=prompt_cache_key,
        prompt_cache_namespace=prompt_cache_namespace,
        enabled=cache_capability.enabled and not disable_prompt_cache,
    )
    cache_policy = resolve_prompt_cache_policy(
        cfg=cfg,
        capabilities=capabilities,
        provider_key=provider_key,
        protocol=protocol,
        model=model,
        prompt_cache_key=prompt_cache_key,
        prompt_cache_retention=prompt_cache_retention,
        prompt_cache_namespace=prompt_cache_namespace,
        cache_capability=cache_capability,
        force_off=disable_prompt_cache,
    )
    cache_policy_metadata = cache_policy.telemetry_metadata()
    credential_scope = credential_scope_fingerprint(api_key)
    if provider_auth is not None:
        auth_scope = getattr(provider_auth, "route_credential_scope", None)
        if callable(auth_scope):
            credential_scope = str(auth_scope() or "").strip() or credential_scope
    protocol_revision = ""
    if protocol == ANTHROPIC_MESSAGES_PROTOCOL:
        from . import anthropic_messages

        protocol_revision = anthropic_messages.ANTHROPIC_MESSAGES_ROUTE_REVISION
    elif protocol == GEMINI_INTERACTIONS_PROTOCOL:
        from . import gemini_interactions

        protocol_revision = gemini_interactions.GEMINI_INTERACTIONS_ROUTE_REVISION
    route_identity = build_provider_route_identity(
        protocol=protocol,
        base_url=base_url,
        provider_key=provider_key,
        model=model,
        profile_name=resolved_profile.name,
        auth_provider=resolved_profile.auth_provider,
        credential_scope=credential_scope,
        routing_headers=request_headers,
        routing_fields=dict(cache_policy.request_field_values),
        reasoning_state_adapter=resolved_profile.reasoning_trace_adapter,
        protocol_revision=protocol_revision,
        session_scope=credential_scope_fingerprint(session_id),
    )
    if protocol == OPENAI_RESPONSES_PROTOCOL:
        from . import openai_responses

        return _finish_client(
            cfg,
            model_meta,
            openai_responses.OpenAIResponsesClient(
                base_url=base_url,
                api_key=api_key,
                model=model,
                timeout_s=60.0 if timeout_s is None else timeout_s,
                temperature=temperature,
                prompt_cache_key=cache_policy.prompt_cache_key,
                prompt_cache_retention=cache_policy.prompt_cache_retention,
                prompt_cache_policy_metadata=cache_policy_metadata,
                enable_thinking=resolved_enable_thinking,
                reasoning_effort=resolved_reasoning_effort,
                transport=transport,
                extra_headers=request_headers,
                provider_key=provider_key,
                web_search_mode=resolve_web_search_mode(cfg),
                web_search_adapter=resolve_web_search_adapter(cfg),
                provider_concurrency_caps=cfg.provider_concurrency_caps,
                provider_retry_settings=resolve_provider_retry_settings(cfg),
                provider_auth=provider_auth,
                session_id=session_id,
                usage_contract=usage_contract,
                route_identity=route_identity,
                stream_no_progress_timeout_s=cfg.llm_stream_no_progress_timeout_s,
                inflight_deadline_grace_s=(cfg.subagent_orchestration.inflight_deadline_grace_s),
                supports_prompt_parts=cache_policy.supports_prompt_parts,
            ),
            reasoning_trace_capability,
        )

    if protocol == ANTHROPIC_MESSAGES_PROTOCOL:
        return _finish_client(
            cfg,
            model_meta,
            anthropic_messages.AnthropicMessagesClient(
                base_url=base_url,
                api_key=api_key,
                model=model,
                default_max_tokens=model_meta.max_output_tokens,
                timeout_s=60.0 if timeout_s is None else timeout_s,
                stream_no_progress_timeout_s=cfg.llm_stream_no_progress_timeout_s,
                temperature=temperature,
                prompt_cache_key=cache_policy.prompt_cache_key,
                prompt_cache_retention=cache_policy.prompt_cache_retention,
                prompt_cache_policy_metadata=cache_policy_metadata,
                enable_thinking=resolved_enable_thinking,
                reasoning_effort=resolved_reasoning_effort,
                transport=transport,
                extra_headers=request_headers,
                provider_key=provider_key,
                web_search_mode=resolve_web_search_mode(cfg),
                web_search_adapter=resolve_web_search_adapter(cfg),
                prompt_cache_control_enabled=cache_policy.anthropic_cache_control_enabled,
                prompt_cache_control_ttl=cache_policy.anthropic_cache_control_ttl,
                provider_concurrency_caps=cfg.provider_concurrency_caps,
                provider_retry_settings=resolve_provider_retry_settings(cfg),
                usage_contract=usage_contract,
                route_identity=route_identity,
            ),
            reasoning_trace_capability,
        )

    if protocol == GEMINI_GENERATE_CONTENT_PROTOCOL:
        from . import gemini_generate_content

        search_mode = resolve_web_search_mode(cfg)
        # The gateway accepts function calls, not Google Search grounding.
        if provider_key == "alysis" and search_mode != "off":
            search_mode = "external"
        return _finish_client(
            cfg,
            model_meta,
            gemini_generate_content.GeminiGenerateContentClient(
                base_url=base_url,
                api_key=api_key,
                model=model,
                timeout_s=60.0 if timeout_s is None else timeout_s,
                stream_no_progress_timeout_s=cfg.llm_stream_no_progress_timeout_s,
                temperature=temperature,
                prompt_cache_key=cache_policy.prompt_cache_key,
                prompt_cache_retention=cache_policy.prompt_cache_retention,
                prompt_cache_policy_metadata=cache_policy_metadata,
                enable_thinking=resolved_enable_thinking,
                reasoning_effort=resolved_reasoning_effort,
                transport=transport,
                extra_headers=request_headers,
                provider_key=provider_key,
                web_search_mode=search_mode,
                web_search_adapter=resolve_web_search_adapter(cfg),
                explicit_cached_content_enabled=(
                    cache_policy.gemini_explicit_cached_content_enabled
                ),
                cached_content_ttl=cache_policy.gemini_cached_content_ttl,
                cached_content_min_tokens=cache_policy.min_cacheable_tokens,
                provider_concurrency_caps=cfg.provider_concurrency_caps,
                provider_retry_settings=resolve_provider_retry_settings(cfg),
                usage_contract=usage_contract,
                route_identity=route_identity,
            ),
            reasoning_trace_capability,
        )

    if protocol == GEMINI_INTERACTIONS_PROTOCOL:
        if not gemini_interactions.gemini_interactions_enabled(cfg):
            raise UnsupportedProtocolError(
                gemini_interactions.gemini_interactions_disabled_message()
            )
        return _finish_client(
            cfg,
            model_meta,
            gemini_interactions.GeminiInteractionsClient(
                base_url=base_url,
                api_key=api_key,
                model=model,
                timeout_s=60.0 if timeout_s is None else timeout_s,
                temperature=temperature,
                prompt_cache_key=cache_policy.prompt_cache_key,
                prompt_cache_retention=cache_policy.prompt_cache_retention,
                prompt_cache_policy_metadata=cache_policy_metadata,
                enable_thinking=resolved_enable_thinking,
                reasoning_effort=resolved_reasoning_effort,
                transport=transport,
                extra_headers=request_headers,
                provider_key=provider_key,
                provider_concurrency_caps=cfg.provider_concurrency_caps,
                provider_retry_settings=resolve_provider_retry_settings(cfg),
                usage_contract=usage_contract,
                route_identity=route_identity,
            ),
            reasoning_trace_capability,
        )

    if protocol != OPENAI_COMPAT_PROTOCOL:
        raise UnsupportedProtocolError(
            f"Profile {resolved_profile.name!r} uses recognized LLM protocol {protocol!r}, "
            "but Alysis Code does not implement a native chat client for that protocol yet. "
            "Use protocol='openai_compat', protocol='openai_responses', "
            "protocol='anthropic_messages', protocol='gemini_generate_content', or enable the "
            "experimental protocol='gemini_interactions' text-only prototype."
        )
    from . import openai_compat
    from .output_limit import catalogued_output_ceiling

    return _finish_client(
        cfg,
        model_meta,
        openai_compat.OpenAICompatClient(
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_s=60.0 if timeout_s is None else timeout_s,
            temperature=temperature,
            prompt_cache_key=cache_policy.prompt_cache_key,
            prompt_cache_retention=cache_policy.prompt_cache_retention,
            prompt_cache_request_field_values=dict(cache_policy.request_field_values),
            prompt_cache_policy_metadata=cache_policy_metadata,
            request_wide_system_notes_in_prefix=cache_policy.request_wide_system_notes_in_prefix,
            enable_thinking=resolved_enable_thinking,
            reasoning_effort=resolved_reasoning_effort,
            transport=transport,
            extra_headers=request_headers,
            provider_key=provider_key,
            reasoning_trace_adapter=resolved_profile.reasoning_trace_adapter,
            usage_contract=usage_contract,
            provider_concurrency_caps=cfg.provider_concurrency_caps,
            provider_retry_settings=resolve_provider_retry_settings(cfg),
            stream_no_progress_timeout_s=cfg.llm_stream_no_progress_timeout_s,
            inflight_deadline_grace_s=(cfg.subagent_orchestration.inflight_deadline_grace_s),
            route_identity=route_identity,
            stream_assembly=cfg.llm_stream_assembly,
            output_token_ceiling=catalogued_output_ceiling(model_meta),
        ),
        reasoning_trace_capability,
    )


def resolve_model_protocol(
    *, provider_key: str | None, model: str, protocol: str, model_meta: ModelMeta | None = None
) -> str:
    """Resolve model-specific transports for both initial connections and live switches: the
    protocol the model catalog declares for the model on this provider's route, else the route's
    own. Hosted models keep the managed endpoint and Alysis device credential on either."""
    if (
        provider_key == "alysis"
        and model_meta is not None
        and model_meta.provider_key == provider_key
        and model_meta.long_decode
    ):
        return GEMINI_GENERATE_CONTENT_PROTOCOL
    return declared_model_protocol(provider_key, model) or protocol


def _finish_client(
    cfg: AppConfig, model_meta: ModelMeta, client: ChatClient, capability: object
) -> ChatClient:
    """Attach the trace dialect, the output limit the route declares for the model, whether the
    model is declared to read text only, and how long it may take to answer."""
    from .answer_wait import bind_answer_wait
    from .image_input import bind_image_input
    from .output_limit import bind_request_context, declared_output_limit

    bind_request_context(client, model_meta)
    bind_image_input(client, model_meta)
    bind_answer_wait(client, cfg, base_url=getattr(client, "base_url", None))
    if getattr(client, "provider_key", None) == "alysis" and model_meta.plan_output_ceiling:
        client._plan_output_limit = client.model, model_meta.effective_max_output_tokens
    set_limit = getattr(client, "set_declared_output_limit", None)
    if callable(set_limit):
        set_limit(declared_output_limit(model_meta))
    return _attach_reasoning_trace_capability(client, capability)


def _attach_reasoning_trace_capability(client: ChatClient, capability: object) -> ChatClient:
    """Expose the resolved trace dialect without widening every client constructor."""

    client.reasoning_trace_capability = capability  # type: ignore[attr-defined]
    return client


def _resolve_base_url(*, cfg: AppConfig, profile: ProfileSpec) -> str:
    return resolve_effective_base_url(cfg=cfg, profile=profile)


def _session_routing_headers(
    *, base_url: str, extra_headers: dict[str, str], session_id: str | None
) -> dict[str, str]:
    """Apply endpoint requirements without persisting per-conversation state.

    OpenCode Zen/Go requires session affinity across every supported protocol.
    Main and child sessions supply their own retained identity. A standalone
    auxiliary client gets one identity for its lifetime, including retries.
    Explicit user headers remain overrides. Profile names do not identify hosts.
    https://opencode.ai/docs/go/#where-can-i-use-it
    """
    headers = canonicalize_extra_headers(extra_headers)
    endpoint = urlparse(base_url)
    if (
        endpoint.scheme == "https"
        and endpoint.hostname == "opencode.ai"
        and endpoint.path.rstrip("/") in {"/zen/v1", "/zen/go/v1"}
    ):
        identity = credential_scope_fingerprint(session_id) or uuid4().hex
        headers.setdefault("x-opencode-session", f"alysis-{identity}")
    return headers


def _cache_affinity_for_connection(
    *,
    cfg: AppConfig,
    base_url: str,
    protocol: str,
    model: str,
    api_key: str,
    session_id: str | None,
    headers: dict[str, str],
    prompt_cache_key: str | None,
    prompt_cache_namespace: str | None,
    enabled: bool,
) -> tuple[dict[str, str], str | None, str | None]:
    headers = dict(headers)
    headers.pop(_HOSTED_CACHE_SESSION_HEADER, None)
    if protocol != OPENAI_COMPAT_PROTOCOL:
        return headers, prompt_cache_key, prompt_cache_namespace

    together = is_together_api_url(base_url)
    hosted = is_owned_alysis_gateway_url(base_url)
    if not (together or hosted):
        return headers, prompt_cache_key, prompt_cache_namespace

    mode = resolve_prompt_cache_mode(cfg)
    configured_key = resolve_prompt_cache_key(cfg)
    identity = (configured_key or session_id) if together else session_id
    affinity = None
    if (
        enabled
        and mode != "off"
        and cfg.cache.prompt_cache_key_enabled
        and (mode == "auto" or configured_key)
        and api_key
        and identity
    ):
        scope = json.dumps(
            ["alysis-cache-affinity:v1", base_url, model, identity], separators=(",", ":")
        )
        affinity = hmac.digest(api_key.encode(), scope.encode(), "sha256").hex()
    if together:
        # Together keys are opaque even when a session supplied a raw stream key.
        return headers, affinity, None
    if affinity is not None:
        headers[_HOSTED_CACHE_SESSION_HEADER] = affinity
    return headers, prompt_cache_key, prompt_cache_namespace
