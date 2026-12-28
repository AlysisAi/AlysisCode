"""Pictures a person sends an owl: what the host may send, and what reaches the model."""

from __future__ import annotations

import base64
import io
import json
import random

import pytest
from PIL import Image

from alysis_code.acp import agent as agent_module
from alysis_code.acp.prompt import (
    MAX_PROMPT_CHARS,
    MAX_PROMPT_IMAGES,
    MAX_PROMPT_IMAGES_BYTES,
    read_prompt,
)
from tests.test_acp_agent import host_for  # noqa: F401

# What the Owls app allows in one message (server/turn-images.ts): 10 pictures, 40 MB together.
OWLS_IMAGES = 10
OWLS_IMAGE_BYTES = 40 * 1024 * 1024


def _picture(size: tuple[int, int], kind: str = "JPEG", quality: int = 95) -> bytes:
    noise = random.Random(7).randbytes(size[0] * size[1] * 3)
    output = io.BytesIO()
    Image.frombytes("RGB", size, noise).save(output, format=kind, quality=quality)
    return output.getvalue()


def _block(data: bytes, mime: str = "image/jpeg") -> dict[str, str]:
    return {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": mime}


def _send(host, *blocks: dict[str, str], words: str = "Τι δείχνουν οι φωτογραφίες;"):
    session_id = host.new_session()
    host.call(
        "session/prompt",
        {"sessionId": session_id, "prompt": [{"type": "text", "text": words}, *blocks]},
    )
    return host.sessions[-1]


def test_a_message_takes_every_picture_owls_lets_a_person_attach() -> None:
    assert MAX_PROMPT_IMAGES >= OWLS_IMAGES
    assert MAX_PROMPT_IMAGES_BYTES >= OWLS_IMAGE_BYTES
    images = [_block(_picture((8, 8)))] * OWLS_IMAGES
    assert len(read_prompt(images).images) == OWLS_IMAGES
    encoded = OWLS_IMAGE_BYTES // 3 * 4 + MAX_PROMPT_CHARS
    assert agent_module.MAX_LINE_CHARS > encoded


@pytest.mark.parametrize(("kind", "mime"), [("JPEG", "image/jpeg"), ("PNG", "image/png")])
def test_a_cut_off_picture_is_named_not_sent(host_for, monkeypatch, kind, mime) -> None:  # noqa: F811
    monkeypatch.setenv("ALYSIS_SUPPORTS_VISION", "true")
    messages: list[str] = []
    host = host_for(lambda session, message, token: messages.append(message) or 0)
    whole = _picture((64, 64), kind)
    session = _send(host, _block(whole[: len(whole) // 2], mime), _block(whole, mime))
    assert len(session.image_paths) == 1
    assert (host.workspace / session.image_paths[0]).read_bytes() == whole
    assert "Damaged, so you can't see them: .alysis_images/" in messages[0]
    alone = _send(host, _block(whole[: len(whole) // 2], mime))
    assert not alone.image_paths


def test_a_request_too_long_to_read_is_refused_by_its_id(host_for, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(agent_module, "MAX_LINE_CHARS", 4096)
    host = host_for(lambda session, message, token: 0)
    session_id = host.new_session()
    long = {"sessionId": session_id, "prompt": [{"type": "text", "text": "γ" * 5000}]}
    line = {"jsonrpc": "2.0", "id": "prompt-7", "method": "session/prompt", "params": long}
    host._to_agent.write(json.dumps(line, separators=(",", ":")) + "\n")
    host._to_agent.flush()
    refused = host.out.wait_for(lambda m: m.get("id") == "prompt-7")
    assert refused["error"] == {"code": -32600, "message": "The message is too large."}
    # An answer to the agent's own request is never mistaken for a request.
    answer = {"jsonrpc": "2.0", "id": 9, "result": {"text": "γ" * 5000}}
    host._to_agent.write(json.dumps(answer) + "\n")
    host._to_agent.flush()
    assert host.out.wait_for(lambda m: "error" in m and m.get("id") is None)
