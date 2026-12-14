"""What an agent can think with: the Alysis plan, an account the person has elsewhere, or an API key.

Each is one of the provider profiles the person connected, so Work, Code and every agent a host
runs share them, and the sign-ins and keys stay where they are. A host that runs several agents
(``alysis acp``) picks a source for each. A pick always names its source, and nothing here falls
through from one source to another: a source that isn't connected is refused.

Two picks on the Alysis plan aren't one model. ``auto`` is the plan's everyday model and ``maxi``
a stronger one; which model that is comes from the plan's own catalog (its price tiers, its rates
and what each model reads), never from a model's name.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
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
# A model list is read over the network when a session opens; past this the session opens with
# what is known offline. The gateway's listing regularly takes 3-11 seconds, so a shorter deadline
# opened sessions with no models to pick from.
_READ_SECONDS = 12.0


@dataclass(frozen=True)
class SourceModel:
    id: str
    name: str


@dataclass(frozen=True)
class PlanModel(SourceModel):
    tier: str | None = None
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

    def __init__(self, name: str | None) -> None:
        super().__init__(
            f"{name} isn't connected any more. Connect it again, or choose another model."
            if name
            else "No AI is connected. Sign in to Alysis, or add an API key."
        )
        self.name = name


class ModelNotOffered(Exception):
    """The source is connected and doesn't offer that model."""


@dataclass(frozen=True)
class AiSources:
    """The connected sources, the plan first."""

    sources: tuple[AiSource, ...] = ()
    active: str = ""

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
                raise SourceNotConnected("Alysis")
            if value in (AUTO, MAXI):
                routed = route_plan(plan, value, images=images)
                if routed is None:
                    raise ModelNotOffered(value)
                return Choice(value, plan, routed)
            # The plan's list may not have been readable just now; the gateway then decides.
            if plan.models and not plan.has(value):
                raise ModelNotOffered(value)
            return Choice(value, plan, value)
        source = self.get(profile)
        if source is None:
            raise SourceNotConnected(profile)
        if source.kind == "plan" or not model:
            raise ModelNotOffered(value)
        return Choice(value, source, model)

    def offers_maxi(self) -> bool:
        plan = self.plan
        return plan is not None and route_plan(plan, MAXI) is not None


def value_of(source: AiSource, model: str) -> str:
    """The pick that names a model on a source."""
    return model if source.kind == "plan" else f"{source.profile}{SEPARATOR}{model}"


def route_plan(plan: AiSource, pick: str, *, images: bool = False) -> str | None:
    """The plan's model for ``auto`` or ``maxi``; None when it has none to offer.

    Auto is the cheapest everyday model, Maxi the cheapest one above those, and with a picture in
    the message the cheapest of them that reads pictures. A plan that declares no tiers is split
    at the middle of its prices. Where even the prices aren't known, Auto is the plan's default
    model and there is no Maxi.
    """
    priced = sorted(
        (one for one in plan.models if isinstance(one, PlanModel) and one.cost is not None),
        key=lambda one: (one.cost, one.id),
    )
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


def connected_profiles() -> frozenset[str]:
    return frozenset(one.profile.name for one in connections())


def read_sources(seconds: float = _READ_SECONDS) -> AiSources:
    """The connected sources with their models, read side by side within ``seconds``."""
    cfg = load_config()
    found = connections(cfg)
    results: dict[str, AiSource] = {}

    def read(one: Connection) -> None:
        source = _read_models(one)
        results[one.profile.name] = source

    readers = [
        threading.Thread(target=read, args=(one,), name="alysis-ai-source", daemon=True)
        for one in found
    ]
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + seconds
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))
    return AiSources(
        tuple(results.get(one.profile.name) or _offline(one) for one in found),
        active=str((cfg.extra_fields or {}).get("active_profile") or "").strip(),
    )


def _lost_models(before: AiSources, after: AiSources) -> bool:
    """Whether ``after`` knows fewer models than ``before`` for a source that is still connected.

    A listing that timed out comes back with an empty list; a source that really lost its models
    is rare and the next read settles it. Either way the fresh read is the one to use.
    """
    for source in after.sources:
        was = before.get(source.profile)
        if was is not None and was.models and not source.models:
            return True
    return False


class SourceCatalog:
    """The sources as a running host sees them: read again when one is connected or removed, and
    from time to time for their models."""

    def __init__(
        self,
        *,
        read: Callable[[], AiSources] = read_sources,
        connected: Callable[[], frozenset[str]] = connected_profiles,
        keep_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = read
        self._connected = connected
        self._keep_seconds = keep_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._known: tuple[frozenset[str], float, AiSources] | None = None

    def sources(self) -> AiSources:
        with self._lock:
            connected = self._connected()
            now = self._clock()
            if self._known is not None:
                names, read_at, sources = self._known
                if names == connected and now - read_at < self._keep_seconds:
                    return sources
            sources = self._read()
            # A read that came back with no models for a source that had them is a listing that
            # timed out, not a source that lost its models. Keeping it would hide every model from
            # the host for the whole keep window, so the next call reads again.
            if self._known is not None and _lost_models(self._known[2], sources):
                return sources
            self._known = (connected, now, sources)
            return sources

    def signed_in(self) -> bool:
        """Whether the Alysis plan is connected right now."""
        from .alysis_cloud import PROFILE_KEY

        return PROFILE_KEY in self._connected()

    def require(self, source: AiSource) -> None:
        """Refuse a source that has been disconnected since it was picked."""
        if source.profile not in self._connected():
            raise SourceNotConnected(source.name)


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
    elif one.kind == "plan":
        models = []
    seen: set[str] = set()
    unique = [m for m in models if not (m.id in seen or seen.add(m.id))]
    return AiSource(one.profile.name, one.kind, one.name, tuple(unique), default)


def _read_models(one: Connection) -> AiSource:
    offline = _offline(one)
    try:
        if one.kind == "plan":
            models: tuple[SourceModel, ...] | None = _plan_models(one.secret)
        elif one.kind == "account":
            models = _account_models(one.profile.auth_provider or "")
        else:
            return offline
    except Exception:  # noqa: BLE001 - a list that can't be read never stops a session
        return offline
    if not models:
        return offline
    default = offline.default_model
    if not any(model.id == default for model in models):
        default = models[0].id if one.kind == "account" else ""
    return AiSource(one.profile.name, one.kind, one.name, models, default)


def _account_models(provider_id: str) -> tuple[SourceModel, ...]:
    from .provider_auth import create_provider_auth

    models = create_provider_auth(provider_id).list_models()
    ordered = sorted(models, key=lambda model: not model.is_default)
    return tuple(SourceModel(model.id, model.label or model.id) for model in ordered)


def _plan_models(key: str) -> tuple[SourceModel, ...] | None:
    from .account_images import picture_models
    from .account_login import account_model_rows

    rows = account_model_rows(key)
    if rows is None:
        return None
    pictures = picture_models(key) if any(row["plan"] is None for row in rows) else frozenset()
    models: list[SourceModel] = []
    for row in rows:
        # The models the account makes pictures with are not models to think with.
        if row["model"] in pictures:
            continue
        # "pending" is the plan saying this account can't use the model yet. "unchecked" is only
        # the availability check failing just now, which is not the same thing: dropping it hid
        # every model from the host whenever the gateway's listing couldn't be read, and a session
        # opened with nothing but Auto to pick. The gateway is the judge of a model it is asked for.
        if row["unavailable"] == "pending":
            continue
        plan = row["plan"] or {}
        rates = plan.get("microusd_per_million")
        models.append(
            PlanModel(
                row["model"],
                row["label"],
                tier=plan.get("price_tier"),
                reads_images=_reads_images(plan),
                rates=rates if isinstance(rates, dict) else None,
            )
        )
    return tuple(models)


def _reads_images(plan: Mapping[str, Any]) -> bool:
    """Whether the hosted route takes pictures for a model: what it declares of the route first,
    since a model that could read them may not be given any there."""
    route = plan.get("image_input")
    if route is not None:
        return route != "none"
    return "image" in (plan.get("input_modalities") or ())
