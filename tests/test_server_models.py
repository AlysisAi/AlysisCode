"""A server on the person's computer has the models they put there, not the ones Alysis knows."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from alysis_code.capabilities import build_capabilities_payload
from alysis_code.cli import app as alysis_app
from alysis_code.profile_presets import get_preset, make_profile_from_preset
from alysis_code.profiles import ProfileSpec
from alysis_code.provider_model_catalog import ProviderModelCatalogError
from alysis_code.server_models import ServerModel, server_models


def _profile(key: str) -> ProfileSpec:
    return make_profile_from_preset(get_preset(key), name=key)


def _names(*ids: str) -> httpx.Response:
    return httpx.Response(200, json={"object": "list", "data": [{"id": item} for item in ids]})


def test_ollama_says_which_models_chat_and_use_tools() -> None:
    capabilities = {
        "my-embedder": ["embedding"],
        "κείμενο:7b": ["completion"],
        "mine:latest": ["completion", "tools", "vision"],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return _names(*capabilities, "from-an-older-version")
        assert request.url.path == "/api/show"
        shown = capabilities.get(json.loads(request.content)["model"])
        return httpx.Response(200, json={"capabilities": shown} if shown else {})

    models = server_models(_profile("ollama"), None, transport=httpx.MockTransport(handler))
    assert [(model.id, model.chat, model.tools) for model in models] == [
        ("mine:latest", True, True),
        ("from-an-older-version", None, None),
        ("κείμενο:7b", True, False),
        ("my-embedder", False, False),
    ]


def test_lm_studio_puts_the_loaded_model_first() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return _names("text-embedding", "big", "small")
        assert request.url.path == "/api/v0/models"
        kinds = {"text-embedding": ("embeddings", "loaded"), "big": ("llm", "not-loaded")}
        kinds |= {"small": ("vlm", "loaded")}
        data = [{"id": item, "type": kind, "state": state} for item, (kind, state) in kinds.items()]
        return httpx.Response(200, json={"data": data})

    models = server_models(_profile("lm-studio"), None, transport=httpx.MockTransport(handler))
    assert [model.id for model in models] == ["small", "big", "text-embedding"]


@pytest.mark.parametrize("key", ["ollama", "lm-studio", "vllm"])
def test_names_alone_will_do(key: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _names("b", "a") if request.url.path == "/v1/models" else httpx.Response(404)

    models = server_models(_profile(key), None, transport=httpx.MockTransport(handler))
    assert models == (ServerModel("b", "b"), ServerModel("a", "a"))


def test_a_server_without_a_model_has_an_empty_list() -> None:
    answer = httpx.Response(200, json={"object": "list", "data": None})
    transport = httpx.MockTransport(lambda _request: answer)
    assert server_models(_profile("ollama"), None, transport=transport) == ()


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (httpx.ConnectError("refused"), "unreachable"),
        (httpx.ReadTimeout("slow"), ""),
        (httpx.Response(401), "refused"),
        (httpx.Response(404), "address_not_found"),
        (httpx.Response(200, text="<html>"), "address_not_found"),
        (httpx.Response(500), ""),
    ],
)
def test_a_server_that_gives_no_list_says_why(
    answer: httpx.Response | Exception, reason: str
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    with pytest.raises(ProviderModelCatalogError) as failure:
        server_models(_profile("vllm"), None, transport=httpx.MockTransport(handler))
    assert failure.value.reason == reason


def test_the_command_lists_them_for_a_program(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = {"ALYSIS_CONFIG_DIR": str(tmp_path), "ALYSIS_DATA_DIR": str(tmp_path)}
    asked: list[tuple[str, str]] = []

    def listed(profile: ProfileSpec, _key: str | None) -> tuple[ServerModel, ...]:
        asked.append((profile.name, profile.base_url))
        if "nowhere" in profile.base_url:
            raise ProviderModelCatalogError("No answer.", reason="unreachable")
        return (ServerModel("mine", "Mine", chat=True),)

    monkeypatch.setattr("alysis_code.server_models.server_models", listed)
    command = ["profile", "models", "ollama", "--json"]
    result = CliRunner().invoke(alysis_app, command, env=env)
    assert result.exit_code == 0
    assert json.loads(result.output)["models"] == [
        {"id": "mine", "label": "Mine", "chat": True, "tools": None, "loaded": None}
    ]
    failed = CliRunner().invoke(alysis_app, [*command, "--base-url", "http://nowhere/v1"], env=env)
    assert failed.exit_code == 1
    assert json.loads(failed.output) == {
        "ok": False,
        "error": "No answer.",
        "reason": "unreachable",
    }
    assert asked == [("ollama", "http://localhost:11434/v1"), ("ollama", "http://nowhere/v1")]
    unknown = CliRunner().invoke(alysis_app, ["profile", "models", "nope", "--json"], env=env)
    assert unknown.exit_code == 2
    assert build_capabilities_payload()["features"]["profile.models-json"] is True
