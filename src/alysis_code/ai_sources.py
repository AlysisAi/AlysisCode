"""What an agent can think with: the Alysis plan, an account the person has elsewhere, or an API key.

Each is one of the provider profiles the person connected, so Work, Code and every agent a host
runs share them, and the sign-ins and keys stay where they are. A host that runs several agents
(``alysis acp``) picks a source for each. A pick always names its source, and nothing here falls
through from one source to another: a source that isn't connected is refused.

On the Alysis plan, Auto and Maxi resolve against the account's current catalog. The host
keeps the mode as the pick even when two modes use the same model with different effort.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from .config import (
    AppConfig,
    ConfigError,
    load_config,
    load_persisted_profile_keys,
    resolve_profile_api_key,
)
from .profiles import ProfileSpec, list_profiles

SourceKind = Literal["plan", "account", "key"]

AUTO = "auto"
MAXI = "maxi"
# Between a source and its model in a pick: "openai::gpt-…". The plan's models have no prefix, as
# they were saved before there were other sources.
SEPARATOR = "::"
# The price tier of a plan's everyday models. Every other tier it declares is above it.
_EVERYDAY_TIER = "economy"
# A running host can rejoin an unfinished read. A one-shot probe gets the full window.
_SESSION_READ_SECONDS = 5.0
_READ_SECONDS = 12.0
_LIMIT_RECHECK_SECONDS = 30.0


@dataclass(frozen=True)
class SourceModel:
    id: str
    name: str
    window: int | None = field(default=None, kw_only=True)
    provider_max_input: int | None = field(default=None, kw_only=True)
    output: int | None = field(default=None, kw_only=True)
    efforts: tuple[str, ...] = field(default=(), kw_only=True)
    default_effort: str | None = field(default=None, kw_only=True)
    vision: bool | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class PlanModel(SourceModel):
    tier: str | None = None
    max_input: int | None = field(default=None, kw_only=True)
    plan_id: str | None = field(default=None, kw_only=True)
    plan_max_output: int | None = field(default=None, kw_only=True)
    reads_images: bool = False
    # The plan's credits for a million tokens of each kind, in its ledger's millionths.
    rates: Mapping[str, int] | None = None

    @property
    def cost(self) -> int | None:
        return None if self.rates is None else self.rates["input"] + self.rates["output"]


@dataclass(frozen=True)
class AiSource:
    """One connected source."""

    profile: str
    kind: SourceKind
    name: str
    models: tuple[SourceModel, ...] = ()
    default_model: str = ""
    discovery_incomplete: bool = field(default=False, kw_only=True)
    discovery_pending: bool = field(default=False, kw_only=True)
    discovery_limit: Literal["rateLimited", "usageLimit"] | None = field(default=None, kw_only=True)
    account_scope: str = field(default="", kw_only=True, repr=False)

    def has(self, model: str) -> bool:
        return any(one.id == model for one in self.models)


@dataclass(frozen=True)
class Choice:
    """A model on a source, as a host picked it (``value``) and as it runs right now."""

    value: str
    source: AiSource
    model: str


class SourceNotConnected(Exception):
    """The source a pick names isn't connected, or no source is (``name`` is None)."""

    def __init__(self, name: str | None, *, profile: str = "") -> None:
        super().__init__(
            f"{name} isn't connected any more. Connect it again, or choose another model."
            if name
            else "No AI is connected. Sign in to Alysis, or add an API key."
        )
        self.name = name
        self.profile = profile


class ModelNotOffered(Exception):
    """The source is connected and doesn't offer that model."""


@dataclass(frozen=True)
class AiSources:
    """The connected sources, the plan first."""

    sources: tuple[AiSource, ...] = ()
    active: str = ""
    # Only for displaying choices while the same account's lookup is incomplete.
    previous_plan: AiSource | None = field(default=None, kw_only=True, repr=False)

    @property
    def plan(self) -> AiSource | None:
        return next((source for source in self.sources if source.kind == "plan"), None)

    def get(self, profile: str) -> AiSource | None:
        return next((source for source in self.sources if source.profile == profile), None)

    def first(self) -> Choice:
        """What an agent thinks with until someone picks: the plan, else the source the person
        uses themselves, else the first one connected."""
        if self.plan is not None:
            return self.pick(AUTO)
        source = self.get(self.active) or next(iter(self.sources), None)
        if source is None:
            raise SourceNotConnected(None)
        model = source.default_model or next((one.id for one in source.models), "")
        if not model:
            raise ModelNotOffered(source.name)
        return Choice(value_of(source, model), source, model)

    def pick(self, value: str, *, images: bool = False) -> Choice:
        """The model a pick runs on. Raises rather than run on any other source."""
        profile, separator, model = value.partition(SEPARATOR)
        if not separator:
            plan = self.plan
            if plan is None:
                raise SourceNotConnected("Alysis", profile=_plan_profile())
            if value in (AUTO, MAXI):
                routed = route_plan(plan, value, images=images)
                if routed is None:
                    raise ModelNotOffered(value)
                return Choice(value, plan, routed)
            if not plan.has(value):
                raise ModelNotOffered(value)
            return Choice(value, plan, value)
        source = self.get(profile)
        if source is None:
            raise SourceNotConnected(profile, profile=profile)
        if source.kind == "plan" or not model:
            raise ModelNotOffered(value)
        return Choice(value, source, model)

    def offers_maxi(self) -> bool:
        plan = self.plan
        return plan is not None and route_plan(plan, MAXI) is not None


def value_of(source: AiSource, model: str) -> str:
    """The pick that names a model on a source."""
    return model if source.kind == "plan" else f"{source.profile}{SEPARATOR}{model}"


@dataclass(frozen=True)
class OwlRoute:
    model: str
    tier: str


@dataclass(frozen=True)
class OwlMode:
    main: OwlRoute
    effort: str
    alternates: tuple[OwlRoute, ...]
    worker_only: tuple[OwlRoute, ...] = ()

    def available(
        self, plan_id: str | None, models: Sequence[SourceModel], *, for_workers: bool = False
    ) -> list[PlanModel]:
        """Product preferences never grant access or follow a model into a higher tier."""
        offered = {
            (m.id, m.tier): m
            for m in models
            if isinstance(m, PlanModel) and m.plan_id == plan_id and m.cost is not None
        }
        routes = (self.main, *self.alternates)
        if for_workers:
            routes += self.worker_only
        return [
            model
            for route in routes
            if (model := offered.get((route.model, route.tier))) is not None
        ]


_LUNA = OwlRoute("gpt-6-luna", "economy")
_HAIKU = OwlRoute("claude-haiku-5-5", "economy")
_TERRA = OwlRoute("gpt-6.1-terra", "standard")
_FLASH = OwlRoute("deepseek-v4.1-flash", "economy")
_SONNET = OwlRoute("claude-sonnet-5-5", "premium")
_SOL = OwlRoute("gpt-6.2-sol", "premium")
_NEON = OwlRoute("gemini-4-neon", "premium")

_HIGHEST_PLAN = "plan_15"
OWL_MODES = {
    ("plan_5", AUTO): OwlMode(_LUNA, "medium", (_HAIKU,)),
    ("plan_5", MAXI): OwlMode(_LUNA, "high", (_HAIKU, _TERRA), worker_only=(_FLASH,)),
    ("plan_15", AUTO): OwlMode(_LUNA, "high", (_HAIKU, _TERRA, _FLASH)),
    ("plan_15", MAXI): OwlMode(_TERRA, "medium", (_LUNA, _HAIKU, _SONNET, _SOL, _NEON)),
}


def higher_plan_allows_more(source: AiSource, per: str) -> bool:
    """Whether a higher Alysis plan raises the account's limit of requests ``per`` minute or
    ``at_once``. Every plan allows more a minute than the one below it, and every paid plan
    runs the same number at once."""
    if source.kind != "plan":
        return False
    plan = next((m.plan_id for m in source.models if isinstance(m, PlanModel) and m.plan_id), None)
    return plan is None or (per == "minute" and plan != _HIGHEST_PLAN)


def route_plan(plan: AiSource, pick: str, *, images: bool = False) -> str | None:
    """Prefer the mode's main model, then an available everyday alternative.

    Keep catalog-based routing for older plans and catalogs without a compatible choice.
    """
    priced = sorted(
        (one for one in plan.models if isinstance(one, PlanModel) and one.cost is not None),
        key=lambda one: (one.cost, one.id),
    )
    plan_id = priced[0].plan_id if priced else None
    mode = OWL_MODES.get((plan_id, pick))
    if mode:
        # Premium specialists need a deliberate selection. Losing the normal
        # routes must not promote one to the main Owl through the price fallback.
        priced = [m for m in priced if m.plan_id == plan_id and m.tier != "premium"]
        if not priced:
            return None
        need_vision = images and any(m.reads_images for m in priced)
        for model in mode.available(plan_id, priced):
            if need_vision and not model.reads_images:
                continue
            if model.id == mode.main.model or model.tier == _EVERYDAY_TIER:
                return model.id
    everyday = [one for one in priced if one.tier == _EVERYDAY_TIER]
    if everyday:
        above = [one for one in priced if one.tier not in (None, _EVERYDAY_TIER)]
    else:
        middle = (len(priced) + 1) // 2
        everyday = priced[:middle]
        dearest = everyday[-1].cost if everyday else None
        above = [one for one in priced[middle:] if dearest is not None and one.cost > dearest]
    pool = above if pick == MAXI else everyday
    if not pool:
        if pick == MAXI:
            return None
        # Nothing is known about the plan's models: its own default, which the gateway checks.
        return plan.default_model or next((one.id for one in plan.models), None)
    if images:
        reads = next((one for one in pool if one.reads_images), None)
        if reads is None and pick == AUTO:
            reads = next((one for one in priced if one.reads_images), None)
        if reads is not None:
            return reads.id
    return pool[0].id


def credits_spent(
    source: AiSource, before: Sequence[Mapping[str, Any]], after: Sequence[Mapping[str, Any]]
) -> int | None:
    """The plan credits (in its ledger's millionths) the calls between two usage reports cost, at
    the plan's own rates. None when the plan doesn't pay, or a model's rates aren't known: an
    amount is never guessed."""
    if source.kind != "plan":
        return None
    rates = {one.id: one.rates for one in source.models if isinstance(one, PlanModel)}
    earlier = {str(row.get("model")): row for row in before}
    total = 0.0
    for row in after:
        model = str(row.get("model"))
        was = earlier.get(model, {})

        def grew(name: str, row: Mapping[str, Any] = row, was: Mapping[str, Any] = was) -> int:
            return max(0, _tokens(row.get(name)) - _tokens(was.get(name)))

        prompt, output = grew("prompt_tokens"), grew("completion_tokens")
        if not prompt and not output:
            continue
        rate = rates.get(model)
        if rate is None:
            return None
        cached, written = grew("cache_read_input_tokens"), grew("cache_creation_input_tokens")
        fresh = max(0, prompt - cached - written)
        total += (
            fresh * rate["input"]
            + cached * rate["cached_input"]
            + written * rate["cache_write"]
            + output * rate["output"]
        )
    return round(total / 1_000_000)


def _tokens(value: Any) -> int:
    return value if type(value) is int else 0


# Reading them ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Connection:
    """A source that is connected, before its models are read."""

    profile: ProfileSpec
    kind: SourceKind
    name: str
    secret: str = field(default="", repr=False)

    @property
    def account_scope(self) -> str:
        from .llm.metadata import credential_scope_fingerprint

        return credential_scope_fingerprint(self.secret) if self.kind == "plan" else ""


def _plan_profile() -> str:
    from .alysis_cloud import PROFILE_KEY

    return PROFILE_KEY


def saved_kind(name: str) -> SourceKind | None:
    """What a source is that isn't connected any more: how it is connected again depends on it."""
    if name == _plan_profile():
        return "plan"
    profile = next((one for one in list_profiles(load_config()) if one.name == name), None)
    if profile is None:
        return None
    return "account" if profile.auth_provider else "key"


def connections(cfg: AppConfig | None = None) -> tuple[Connection, ...]:
    """The connected sources, the plan first. Reads this computer only, never the network."""
    from .alysis_cloud import PROFILE_KEY

    cfg = cfg or load_config()
    saved = load_persisted_profile_keys()
    found: list[Connection] = []
    for profile in list_profiles(cfg):
        if profile.name == PROFILE_KEY:
            key = saved.get(PROFILE_KEY)
            if key:
                found.append(Connection(profile, "plan", "Alysis", key))
        elif profile.auth_provider:
            name = _account_name(profile.auth_provider)
            if name is not None:
                found.append(Connection(profile, "account", name))
        elif _has_own_key(cfg, profile):
            found.append(Connection(profile, "key", _key_name(profile)))
    order = {"plan": 0, "account": 1, "key": 2}
    found.sort(key=lambda one: (order[one.kind], one.name.casefold(), one.profile.name))
    names = [one.name for one in found]
    return tuple(
        one
        if names.count(one.name) == 1
        else Connection(one.profile, one.kind, f"{one.name} ({one.profile.name})", one.secret)
        for one in found
    )


def read_sources(
    seconds: float | None = None,
    *,
    pending: dict[str, Future[AiSource]] | None = None,
) -> AiSources:
    """Read independent sources within one deadline. A running plan query can finish later."""
    cfg = load_config()
    found = connections(cfg)
    readers: dict[str, Future[AiSource]] = {}

    def read(one: Connection, result: Future[AiSource]) -> None:
        result.set_result(_read_models(one))

    if seconds is None:
        seconds = _SESSION_READ_SECONDS if pending is not None else _READ_SECONDS
    deadline = time.monotonic() + seconds
    for one in found:
        scope = one.account_scope
        reader = pending.get(scope) if pending is not None and scope else None
        if reader is None:
            reader = Future()
            if scope and pending is not None:
                pending[scope] = reader
            threading.Thread(
                target=read, args=(one, reader), name="alysis-ai-source", daemon=True
            ).start()
        readers[one.profile.name] = reader
    sources = []
    for one in found:
        try:
            source = readers[one.profile.name].result(timeout=max(0.0, deadline - time.monotonic()))
        except TimeoutError:
            source = _offline(one)
            if source.discovery_incomplete and pending is not None and one.account_scope:
                # The next read in this process joins the same account's future.
                source = replace(source, discovery_pending=True)
        else:
            if pending is not None:
                pending.pop(one.account_scope, None)
        sources.append(source)
    return AiSources(
        tuple(sources), active=str((cfg.extra_fields or {}).get("active_profile") or "").strip()
    )


class SourceCatalog:
    """Cache complete catalogs and briefly remember throttling. Refusals grant no routes."""

    def __init__(
        self,
        *,
        read: Callable[[], AiSources] | None = None,
        connected: Callable[[], frozenset[str]] | None = None,
        keep_seconds: float = 300.0,
        read_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._pending: dict[str, Future[AiSource]] = {}
        self._read = read or (lambda: read_sources(read_seconds, pending=self._pending))
        self._connected = connected
        self._keep_seconds = keep_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._known: tuple[frozenset[str], float, AiSources] | None = None
        self._scope = ""

    def _identity(self) -> tuple[frozenset[str], str]:
        if self._connected is not None:
            return self._connected(), ""
        found = connections()
        return frozenset(one.profile.name for one in found), next(
            (one.account_scope for one in found if one.kind == "plan"), ""
        )

    def sources(self, *, retry_limit: bool = False) -> AiSources:
        with self._lock:
            connected, scope = self._identity()
            if self._scope != scope:
                self._pending.clear()
                self._known = None
                self._scope = scope
            now = self._clock()
            previous = None
            if self._known is not None:
                names, read_at, cached = self._known
                if cached.plan and cached.plan.discovery_incomplete:
                    if (
                        cached.plan.discovery_limit
                        and not retry_limit
                        and names == connected
                        and now - read_at < min(self._keep_seconds, _LIMIT_RECHECK_SECONDS)
                    ):
                        return cached
                    previous = cached.previous_plan
                elif names == connected and now - read_at < self._keep_seconds:
                    return cached
                else:
                    previous = cached.plan
            sources = self._read()
            if (
                sources.plan
                and sources.plan.account_scope
                and sources.plan.account_scope != self._identity()[1]
            ):
                # Credentials changed during discovery. Do not expose the old account's choices.
                self._pending.clear()
                self._known = None
                return AiSources(
                    tuple(_offline(one) for one in connections()), active=sources.active
                )
            if sources.plan and sources.plan.discovery_limit:
                # Keep only the refusal for this account, never the previous plan's routes.
                now = self._clock()
            elif sources.plan and sources.plan.discovery_incomplete:
                if previous and previous.account_scope == sources.plan.account_scope:
                    sources = replace(sources, previous_plan=previous)
            elif self._known is not None and any(
                not source.models and (prior := cached.get(source.profile)) and prior.models
                for source in sources.sources
            ):
                # An empty listing after a populated one can be transient. Drop the old
                # routes immediately and check once more before caching an empty result.
                self._known = None
                return sources
            self._known = (connected, now, sources)
            return sources

    def signed_in(self) -> bool:
        """Whether the Alysis plan is connected right now."""
        from .alysis_cloud import PROFILE_KEY

        return PROFILE_KEY in self._identity()[0]

    def require(self, source: AiSource) -> None:
        """An existing session must not use a disconnected or replaced account."""
        connected, scope = self._identity()
        if source.profile not in connected or (
            source.account_scope and source.account_scope != scope
        ):
            raise SourceNotConnected(source.name, profile=source.profile)


def _account_name(provider_id: str) -> str | None:
    """The account's name when it is signed in."""
    from .provider_auth import ProviderAuthError, create_provider_auth
    from .provider_auth.store import load_provider_token

    try:
        if load_provider_token(provider_id) is None:
            return None
        return create_provider_auth(provider_id).display_name
    except (ProviderAuthError, ValueError):
        return None


def _has_own_key(cfg: AppConfig, profile: ProfileSpec) -> bool:
    """Whether the profile has a key saved for it or set in its own variable: not the key saved
    for no provider in particular, which must never reach an address it wasn't meant for."""
    try:
        source = resolve_profile_api_key(cfg, profile.name).source
    except ConfigError:
        return False
    return (
        source == f"stored:profile={profile.name}"
        or source.startswith("env:ALYSIS_IDE_PROFILE_")
        or bool(profile.api_key_env)
        and source == f"env:{profile.api_key_env}"
    )


def _key_name(profile: ProfileSpec) -> str:
    from .profile_presets import find_preset_for_profile

    preset = find_preset_for_profile(profile)
    return preset.label if preset is not None else profile.name


def _key_model(model: SourceModel, profile: ProfileSpec, preset: Any) -> SourceModel:
    """Only trusted, offline facts for this route. Unknown endpoints inherit defaults."""
    from .llm.factory import resolve_model_protocol
    from .model_reasoning import contract_reasoning_capabilities, route_reasoning_contract
    from .model_registry import catalog_model_capabilities

    provider = preset.provider_key
    capacity = catalog_model_capabilities(model.id, provider, protocol=profile.protocol)
    protocol = resolve_model_protocol(
        provider_key=provider, model=model.id, protocol=profile.protocol
    )
    levels = ()
    default = None
    # Gateways can override the native API and adapters can change the protocol.
    if provider != "openrouter" and profile.reasoning_trace_adapter == "auto":
        contract = route_reasoning_contract(provider, model.id, protocol, preset.key)
        choices = contract_reasoning_capabilities(contract)
        levels = tuple(item["id"] for item in choices["reasoning_efforts"])
        default = choices.get("default_reasoning_effort") or None
    return SourceModel(
        model.id,
        model.name,
        efforts=levels,
        default_effort=default,
        window=capacity.get("context_window_tokens"),
        provider_max_input=capacity.get("provider_max_input_tokens"),
        output=capacity.get("max_output_tokens"),
        vision=capacity.get("supports_vision"),
    )


def _offline(one: Connection) -> AiSource:
    """The source with the models known without asking anyone."""
    from .profile_presets import (
        find_preset_for_profile,
        model_display_name,
        model_options_for_preset,
    )

    default = one.profile.default_model
    models = [SourceModel(default, model_display_name(default))] if default else []
    if one.kind == "key":
        preset = find_preset_for_profile(one.profile)
        if preset is not None:
            models += [SourceModel(i, n) for i, n, _ in model_options_for_preset(preset)]
            models = [_key_model(model, one.profile, preset) for model in models]
    elif one.kind == "plan":
        models = []
    seen: set[str] = set()
    unique = [m for m in models if not (m.id in seen or seen.add(m.id))]
    return AiSource(
        one.profile.name,
        one.kind,
        one.name,
        tuple(unique),
        default,
        discovery_incomplete=one.kind == "plan",
        account_scope=one.account_scope,
    )


def _read_models(one: Connection) -> AiSource:
    offline = _offline(one)
    try:
        if one.kind == "plan":
            from .account_login import ModelListRateLimited

            try:
                models: tuple[SourceModel, ...] | None = _plan_models(one.secret)
            except ModelListRateLimited as limit:
                return replace(
                    offline, discovery_limit="usageLimit" if limit.plan_limit else "rateLimited"
                )
        elif one.kind == "account":
            models = _account_models(one.profile.auth_provider or "")
        else:
            return offline
    except Exception:  # noqa: BLE001 - a list that can't be read never stops a session
        return offline
    if models is None or (not models and one.kind != "plan"):
        return offline
    default = offline.default_model
    if not any(model.id == default for model in models):
        default = models[0].id if one.kind == "account" else ""
    return replace(offline, models=models, default_model=default, discovery_incomplete=False)


def _account_models(provider_id: str) -> tuple[SourceModel, ...]:
    from .provider_auth import create_provider_auth

    models = create_provider_auth(provider_id).list_models()
    ordered = sorted(models, key=lambda model: not model.is_default)
    return tuple(
        SourceModel(
            model.id,
            model.label or model.id,
            window=model.context_window_tokens,
            output=model.max_output_tokens,
            efforts=tuple(item.id for item in model.reasoning_efforts),
            default_effort=model.default_reasoning_effort,
            vision="image" in model.input_modalities,
        )
        for model in ordered
    )


def _plan_models(key: str) -> tuple[SourceModel, ...] | None:
    from .account_login import account_model_rows
    from .model_reasoning import hosted_model_capabilities

    rows = account_model_rows(key)
    if rows is None:
        return None
    models: list[SourceModel] = []
    for row in rows:
        if row["unavailable"] is not None:
            continue
        plan = row["plan"] or {}
        rates = plan.get("microusd_per_million")
        cap = plan.get("max_input_tokens")
        output = plan.get("plan_max_output_tokens")
        if type(output) is not int or output <= 0:
            output = None
        capabilities = hosted_model_capabilities(
            row["model"],
            plan_max_output_tokens=output,
            route_max_output_tokens=plan.get("max_output_tokens"),
        )
        models.append(
            PlanModel(
                row["model"],
                row["label"],
                tier=plan.get("price_tier"),
                plan_id=plan.get("plan_id"),
                max_input=cap if type(cap) is int and cap > 0 else None,
                plan_max_output=output,
                window=capabilities.get("context_window_tokens"),
                output=capabilities.get("max_output_tokens"),
                efforts=tuple(item["id"] for item in capabilities["reasoning_efforts"]),
                default_effort=capabilities.get("default_reasoning_effort"),
                reads_images=_reads_images(plan),
                rates=rates if isinstance(rates, dict) else None,
            )
        )
    if not models and any(row["unavailable"] == "unchecked" for row in rows):
        return None
    return tuple(models)


def _reads_images(plan: Mapping[str, Any]) -> bool:
    """Whether the hosted route takes pictures for a model: what it declares of the route first,
    since a model that could read them may not be given any there."""
    route = plan.get("image_input")
    if route is not None:
        return route != "none"
    return "image" in (plan.get("input_modalities") or ())
