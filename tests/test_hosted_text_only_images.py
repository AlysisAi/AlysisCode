from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from PIL import Image

from alysis_code.agent.llm_calls import (
    IMAGE_INPUT_UNSUPPORTED_CONTENT,
    _main_agent_chat,
    _without_image_parts,
)
from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.llm.factory import make_llm_client
from alysis_code.llm.image_input import reads_text_only
from alysis_code.llm.openai_compat import LLMResponse
from alysis_code.profile_presets import get_preset, make_profile_from_preset
from alysis_code.profiles import add_profile, set_active_profile

IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(
        "alysis_code.config.resolve_api_key",
        lambda _cfg: SimpleNamespace(key="slk_test", source="test"),
    )

    def deny_real_http(*args, **kwargs):
        pytest.fail("These tests must use MockTransport.")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny_real_http)


def preset_config(preset: str, model: str) -> AppConfig:
    profile = replace(
        make_profile_from_preset(get_preset(preset)),
        default_model=model,
        reasoning_effort="medium",
    )
    cfg = AppConfig(model=model, base_url=profile.base_url)
    add_profile(cfg, profile)
    set_active_profile(cfg, profile.name)
    return cfg


def client_for(preset: str, model: str, transport: httpx.BaseTransport | None = None) -> Any:
    return make_llm_client(
        cfg=preset_config(preset, model),
        api_key="slk_test",
        model=model,
        transport=transport or httpx.MockTransport(lambda _request: httpx.Response(500)),
        session_id="text-only-images",
    )


@pytest.mark.parametrize(
    ("model", "text_only"),
    [
        # The catalog declares these hosted routes text-only.
        ("gpt-oss-120b", True),
        ("mistral-small-4", True),
        # Native image input on the hosted route.
        ("gpt-6-luna", False),
        ("claude-haiku-5-5", False),
        # Assisted: the gateway describes the image before the model answers.
        ("glm-5.3", False),
    ],
)
def test_hosted_clients_follow_the_declared_image_capability(model, text_only):
    assert reads_text_only(client_for("alysis", model)) is text_only


def test_own_key_clients_follow_the_declared_capability_and_keep_images_for_unknown_models():
    # A model the registry declares text-only, on its own provider's key.
    assert reads_text_only(client_for("deepseek", "deepseek-chat")) is True
    # A model the registry knows nothing about: its provider decides.
    assert reads_text_only(client_for("openai", "my-own-model")) is False


def test_a_model_changed_in_place_without_binding_again_keeps_its_images():
    client = client_for("alysis", "gpt-oss-120b")
    client.model = "gpt-6-luna"
    assert reads_text_only(client) is False


def test_without_image_parts_leaves_one_note_and_keeps_text_and_other_messages():
    plain = {"role": "user", "content": "no images here"}
    attached = {
        "role": "user",
        "content": [IMAGE, IMAGE, {"type": "text", "text": "what is this?"}],
        "alysis_tool_context": {"kept": True},
    }
    messages = [plain, attached]
    before = copy.deepcopy(messages)

    projected = _without_image_parts(messages)

    assert projected[0] is plain
    assert projected[1]["content"] == [
        {"type": "text", "text": IMAGE_INPUT_UNSUPPORTED_CONTENT},
        {"type": "text", "text": "what is this?"},
    ]
    assert projected[1]["alysis_tool_context"] == {"kept": True}
    assert messages == before


@pytest.mark.parametrize("stream", [False, True])
def test_text_only_hosted_request_carries_the_note_instead_of_the_image(stream):
    bodies: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        assert request.url.path.endswith("/llm/v1/chat/completions")
        if body.get("stream"):
            chunks = [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "OK"}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]
            text = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            return httpx.Response(
                200, text=text + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    client = client_for("alysis", "gpt-oss-120b", httpx.MockTransport(handle))
    history = [{"role": "user", "content": [IMAGE, {"type": "text", "text": "describe it"}]}]

    response = _main_agent_chat(
        client=client, messages=history, tools=None, stream=stream, on_text_delta=None
    )

    assert response.content == "OK"
    wire = json.dumps(bodies[0]["messages"])
    assert "input_image" not in wire and "image_url" not in wire
    assert IMAGE_INPUT_UNSUPPORTED_CONTENT in wire
    # The session keeps the image for a later switch to a model with vision.
    assert history[0]["content"][0] == IMAGE


def test_a_vision_model_request_keeps_its_image():
    bodies: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    client = client_for("alysis", "glm-5.3-flash", httpx.MockTransport(handle))
    history = [{"role": "user", "content": [IMAGE, {"type": "text", "text": "describe it"}]}]
    _main_agent_chat(client=client, messages=history, tools=None, stream=False, on_text_delta=None)
    wire = json.dumps(bodies[0]["messages"])
    assert "image_url" in wire and IMAGE_INPUT_UNSUPPORTED_CONTENT not in wire


def test_run_turn_with_image_on_text_only_model_sends_the_note(tmp_path: Path) -> None:
    Image.new("RGB", (4, 4)).save(tmp_path / "sample.png")
    captured: dict[str, list[dict[str, Any]]] = {}

    class _TextOnlyClient:
        model = "gpt-oss-120b"
        temperature = 0.2
        _text_only_model = "gpt-oss-120b"

        def chat(self, *, messages, tools=None, stream=False, on_text_delta=None, temperature=None):
            _ = tools, stream, on_text_delta, temperature
            captured["messages"] = messages
            return LLMResponse(content="I can't view images.", tool_calls=[], raw={})

    session = create_session(
        cfg=AppConfig(model="test-model", stream=False),
        root=tmp_path,
        mode="review",
        yes=True,
        max_steps=1,
        no_log=True,
        api_key_override="override-key",
        verification_enabled=False,
    )
    session.client = _TextOnlyClient()  # type: ignore[assignment]
    try:
        assert session.run_turn("what is in this?", image_paths=["sample.png"]) == 0
        sent = json.dumps(captured["messages"])
        assert "image_url" not in sent
        assert IMAGE_INPUT_UNSUPPORTED_CONTENT in sent
        kept = [
            part
            for message in session.messages
            if isinstance(message.get("content"), list)
            for part in message["content"]
            if isinstance(part, dict) and part.get("type") == "image_url"
        ]
        assert len(kept) == 1
    finally:
        session.close()


def test_a_model_switch_in_the_same_chat_binds_the_new_models_image_capability(
    tmp_path, monkeypatch
):
    from alysis_code.cli_impl.chat import loop as chat_loop

    # Hooks the CLI entry point injects; they are unrelated to the retained client refreshed here.
    for name in (
        "_rebuild_session_tools_for_mode",
        "refresh_session_environment_context_message",
        "_refresh_chat_hud_context_cache",
    ):
        monkeypatch.setattr(chat_loop, name, lambda *args, **kwargs: None, raising=False)
    cfg = preset_config("alysis", "glm-5.3-flash")
    cfg.skills_enabled = False
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="readonly",
        yes=True,
        max_steps=1,
        no_log=True,
        api_key_override="slk_test",
        enable_compaction=False,
        subagents_enabled=False,
    )
    try:
        client = session.client
        assert reads_text_only(client) is False
        for model, text_only in (("gpt-oss-120b", True), ("glm-5.3-flash", False)):
            chat_loop._apply_config_menu_changes_to_session(
                session=session, cfg=session.cfg.model_copy(update={"model": model})
            )
            # The same client is changed in place, as the desktop model picker does.
            assert session.client is client and client.model == model
            assert reads_text_only(client) is text_only
    finally:
        session.close()
