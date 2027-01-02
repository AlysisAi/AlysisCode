"""Dedicated configured provider ownership for TUI structured reviews."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from ...cancellation import EventCancellationToken
from ...code_review import ChatReviewerClient, CodeReviewEngine, InvalidReviewRequest
from ...config import (
    AppConfig,
    ConfigError,
    clone_cfg,
    resolve_llm_timeout_s,
    resolve_model_access_api_key,
    resolve_prompt_cache_key,
    resolve_prompt_cache_retention,
)
from ...llm.factory import make_llm_client
from ...llm.types import LLMError
from ...model_metadata_policy import ActiveModelRef, evaluate_active_model_metadata_policy
from ...model_reasoning import model_reasoning_capabilities
from ...model_registry import ModelRegistry
from ...model_router import (
    ROLE_REVIEW,
    allowed_model_for_active_profile,
    model_named_for_this_run,
    resolve_model_for_role,
)
from ...profiles import get_active_profile
from ...provider_auth.base import ProviderAuthError
from ...review_choice import ReviewerChoice
from ...review_service import ReviewCancellationToken
from ...workspace_context import resolve_workspace_context

_LOGGER = logging.getLogger(__name__)


def _close_client(client) -> None:
    # Current HTTP clients own request-scoped transports. Accommodate clients
    # with explicit resources without reaching into a shared session/transport.
    close = getattr(client, "close", None)
    if callable(close):
        close()


class DedicatedReviewEngine(CodeReviewEngine):
    """Owns the clients of its reviewers. One that no review is given to is never made."""

    def __init__(self, workspace, client, token, *, stream=True, choices=()):
        self.owned_clients = [client]

        def opened(make):
            other = make()
            self.owned_clients.append(other)
            return ChatReviewerClient(other, cancellation_token=token, stream=stream)

        super().__init__(
            workspace,
            ChatReviewerClient(client, cancellation_token=token, stream=stream),
            choices=[
                ReviewerChoice(name, partial(opened, make), use_for)
                for name, use_for, make in choices
            ],
        )

    def close(self) -> None:
        for client in self.owned_clients:
            _close_client(client)


@dataclass(frozen=True)
class _OfferedModel:
    """One entry of the ``review_models`` setting."""

    model: str
    effort: str | None = None
    use_for: str = ""

    @property
    def name(self) -> str:
        return f"{self.model}, thinking level {self.effort}" if self.effort else self.model


def _has_level(cfg: AppConfig, model: str, effort: str) -> bool:
    probe = clone_cfg(cfg)
    probe.model = model
    try:
        offered = model_reasoning_capabilities(probe).get("reasoning_efforts") or []
    except (ConfigError, LLMError, ProviderAuthError):
        return False
    return effort in {str(item.get("id")) for item in offered}


def _offered_model(cfg: AppConfig, entry: object) -> _OfferedModel | None:
    if not isinstance(entry, dict):
        return None
    model = allowed_model_for_active_profile(cfg, str(entry.get("model") or ""))
    if not model:
        return None
    effort = str(entry.get("effort") or "").strip().casefold() or None
    if effort in {"auto", "default"}:
        effort = None
    # A level that the model doesn't have would be refused, so its usual one is kept.
    if effort and not _has_level(cfg, model, effort):
        _LOGGER.warning(
            "Effort %r in review_models is not known for %s; falling back to its usual one.",
            effort,
            model,
        )
        effort = None
    return _OfferedModel(model, effort, str(entry.get("use_for") or "").strip())


def _offered_models(cfg: AppConfig) -> list[_OfferedModel]:
    """The models that reviews can be given to, the ordinary one first. Empty without the setting."""
    saved = cfg.extra_fields.get("review_models") if isinstance(cfg.extra_fields, dict) else None
    if not isinstance(saved, list) or not saved:
        return []
    if named := model_named_for_this_run(cfg, ROLE_REVIEW):
        return [_OfferedModel(named)]
    first, *others = (_offered_model(cfg, entry) for entry in saved)
    offered = [one for one in (first, *others) if one is not None]
    if first is None and offered:
        # The ordinary one is missing, such as a model that the account lacks. The next one can
        # cost much more, so the model that reviews without the setting takes its place.
        usual = _OfferedModel(resolve_model_for_role(cfg=cfg, role=ROLE_REVIEW))
        offered.insert(0, next((one for one in offered if one.name == usual.name), usual))
    return list(dict.fromkeys(offered))


def create_review_engine(
    workspace: Path,
    cfg: AppConfig,
    token: ReviewCancellationToken,
    *,
    api_key_override: str | None = None,
) -> DedicatedReviewEngine:
    """Called only by the serialized review worker after explicit Start."""
    token.throw_if_cancelled()
    repository = resolve_workspace_context(workspace).git_root
    if repository is None:
        raise InvalidReviewRequest("Structured review requires a Git repository.")
    snapshot = clone_cfg(cfg)
    key = resolve_model_access_api_key(snapshot, override=api_key_override)
    offered = _offered_models(snapshot)
    if not offered:
        offered = [_OfferedModel(resolve_model_for_role(cfg=snapshot, role=ROLE_REVIEW))]
    return _engine_with(offered, repository, snapshot, key, token)


def create_engine_for_review_models(
    repository: Path, cfg: AppConfig, token: EventCancellationToken, *, api_key: str
) -> DedicatedReviewEngine | None:
    """The engine that the ``review_models`` setting asks for, or None without the setting.

    For a host that otherwise reviews with the chat's own client.
    """
    snapshot = clone_cfg(cfg)
    offered = _offered_models(snapshot)
    return _engine_with(offered, repository, snapshot, api_key, token) if offered else None


def _engine_with(
    offered: list[_OfferedModel],
    repository: Path,
    snapshot: AppConfig,
    key: str,
    token: ReviewCancellationToken | EventCancellationToken,
) -> DedicatedReviewEngine:
    profile = get_active_profile(snapshot)
    evaluate_active_model_metadata_policy(
        cfg=snapshot,
        registry=ModelRegistry(cfg=snapshot, api_key=key),
        active_models=[
            ActiveModelRef(role=ROLE_REVIEW, model_name=model)
            for model in dict.fromkeys(one.model for one in offered)
        ],
    )
    token.throw_if_cancelled()

    def client_for(one: _OfferedModel):
        return make_llm_client(
            cfg=snapshot,
            api_key=key,
            model=one.model,
            profile=profile,
            timeout_s=resolve_llm_timeout_s(snapshot),
            temperature=0.0,
            prompt_cache_key=resolve_prompt_cache_key(snapshot),
            prompt_cache_retention=resolve_prompt_cache_retention(snapshot),
            fixed_reasoning_effort=one.effort,
        )

    client = client_for(offered[0])
    try:
        token.throw_if_cancelled()
        return DedicatedReviewEngine(
            repository,
            client,
            token,
            stream=snapshot.stream,
            choices=[(one.name, one.use_for, partial(client_for, one)) for one in offered],
        )
    except BaseException:
        _close_client(client)
        raise


def dispose_review_engine(engine: CodeReviewEngine) -> None:
    close = getattr(engine, "close", None)
    if callable(close):
        close()
