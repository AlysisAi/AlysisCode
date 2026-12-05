"""A model's protocol comes from what the model catalog declares for it on its provider's route.

The factory names no model: a model the catalog declares for another protocol on a route gets that
protocol, every other model keeps the route's own, and a model added to the catalog needs no code.
"""

from __future__ import annotations

import inspect
import re

import pytest

from alysis_code import model_registry
from alysis_code.llm import factory
from alysis_code.llm.factory import resolve_model_protocol
from alysis_code.llm.protocols import SUPPORTED_LLM_PROTOCOLS
from alysis_code.model_registry import declared_model_protocol


def _declared() -> list[tuple[str, str, str]]:
    return [
        (provider, model, protocol)
        for provider, models in model_registry._MODEL_ROUTE_PROTOCOLS.items()
        for model, protocol in models.items()
    ]


@pytest.mark.parametrize(("provider", "model", "protocol"), _declared())
def test_every_declared_model_gets_its_declared_protocol(
    provider: str, model: str, protocol: str
) -> None:
    assert protocol in SUPPORTED_LLM_PROTOCOLS
    for route in ("openai_compat", "openai_responses"):
        assert (
            resolve_model_protocol(provider_key=provider, model=model, protocol=route) == protocol
        )
    # Case and surrounding spaces don't change the model.
    assert declared_model_protocol(provider.upper(), f" {model.upper()} ") == protocol


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("alysis", "kimi-k3"),
        ("alysis", "deepseek-v4-pro"),
        ("openrouter", "claude-haiku-5-5"),
        (None, "gpt-6-luna"),
    ],
)
def test_a_model_the_catalog_declares_nothing_for_keeps_the_routes_protocol(
    provider: str | None, model: str
) -> None:
    assert declared_model_protocol(provider, model) is None
    for route in ("openai_compat", "anthropic_messages"):
        assert resolve_model_protocol(provider_key=provider, model=model, protocol=route) == route


def test_a_model_added_to_the_catalog_needs_no_code(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = {
        provider: dict(models) for provider, models in model_registry._MODEL_ROUTE_PROTOCOLS.items()
    }
    routes["alysis"]["example-model-9"] = "anthropic_messages"
    monkeypatch.setattr(model_registry, "_MODEL_ROUTE_PROTOCOLS", routes)
    assert (
        resolve_model_protocol(
            provider_key="alysis", model="example-model-9", protocol="openai_compat"
        )
        == "anthropic_messages"
    )
    # Declared for one provider's route only: the same name elsewhere keeps that route's protocol.
    assert (
        resolve_model_protocol(
            provider_key="together", model="example-model-9", protocol="openai_compat"
        )
        == "openai_compat"
    )


def test_the_factory_names_no_model() -> None:
    source = inspect.getsource(factory.resolve_model_protocol)
    assert not re.search(r"claude-|gpt-|kimi|deepseek|haiku|sonnet", source)
