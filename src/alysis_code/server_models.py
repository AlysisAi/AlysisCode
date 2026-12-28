"""The models a connected server has, in the order in which one is best taken for a chat.

Ollama, LM Studio and vLLM serve whatever the person put on them, so no list shipped with Alysis
can name their models. Their OpenAI-compatible ``/models`` answer gives only names. Ollama and
LM Studio also say, in an API of their own, which models hold a conversation and use tools.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

from .http_env import EnvProxyClient
from .profile_presets import find_preset_for_profile
from .profiles import ProfileSpec
from .provider_model_catalog import discover_provider_models

_TIMEOUT_S = 6.0
# Ollama is asked about each model. The rest keeps its place without these facts.
_DETAILS_LIMIT = 40


@dataclass(frozen=True, slots=True)
class ServerModel:
    """One model of a server. ``chat`` and ``tools`` are None where the server doesn't say."""

    id: str
    label: str
    chat: bool | None = None
    tools: bool | None = None
    loaded: bool | None = None

    @property
    def rank(self) -> tuple[bool, bool, bool]:
        return (self.chat is False, self.tools is False, self.loaded is not True)


def server_models(
    profile: ProfileSpec,
    api_key: str | None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[ServerModel, ...]:
    """The server's models, those it can chat with first; ProviderModelCatalogError when it can't be asked."""
    deadline = time.monotonic() + _TIMEOUT_S
    options = discover_provider_models(
        profile=profile, api_key=api_key, timeout_s=_TIMEOUT_S, transport=transport
    )
    facts: dict[str, dict[str, bool | None]] = {}
    preset = find_preset_for_profile(profile)
    ask = _FACTS.get(preset.provider_key) if preset is not None else None
    if ask is not None and options:
        root = str(profile.base_url).strip().rstrip("/").removesuffix("/v1")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            with EnvProxyClient(
                headers={**headers, **profile.extra_headers},
                transport=transport,
                follow_redirects=False,
            ) as client:
                ask(client, root, [option.id for option in options], deadline, facts)
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            pass  # An older version of the server, or one that only looks like it: names alone will do.
    models = [
        ServerModel(id=option.id, label=option.label, **facts.get(option.id, {}))
        for option in options
    ]
    return tuple(sorted(models, key=lambda model: model.rank))


def _json(response: httpx.Response) -> dict[str, Any]:
    data = response.raise_for_status().json()
    return data if isinstance(data, dict) else {}


def _ollama_facts(
    client: httpx.Client,
    root: str,
    ids: list[str],
    deadline: float,
    facts: dict[str, dict[str, bool | None]],
) -> None:
    for model_id in ids[:_DETAILS_LIMIT]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        shown = _json(client.post(f"{root}/api/show", json={"model": model_id}, timeout=remaining))
        capabilities = shown.get("capabilities")
        if isinstance(capabilities, list):
            facts[model_id] = {
                "chat": "completion" in capabilities,
                "tools": "tools" in capabilities,
            }


def _lm_studio_facts(
    client: httpx.Client,
    root: str,
    ids: list[str],
    deadline: float,
    facts: dict[str, dict[str, bool | None]],
) -> None:
    remaining = max(0.1, deadline - time.monotonic())
    listed = _json(client.get(f"{root}/api/v0/models", timeout=remaining)).get("data")
    for item in listed if isinstance(listed, list) else []:
        if isinstance(item, dict) and item.get("id") in ids and isinstance(item.get("type"), str):
            facts[item["id"]] = {
                "chat": item["type"] in ("llm", "vlm"),
                "loaded": item.get("state") == "loaded",
            }


_FACTS = {"ollama": _ollama_facts, "lm-studio": _lm_studio_facts}
