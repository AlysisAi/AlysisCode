"""Shared test helpers: synthetic provider reply bodies and isolated user paths."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def text_body(protocol: str, stream: bool, text: str = "Finished.") -> bytes:
    """A plain text reply as the provider's wire bytes (Responses or Chat Completions)."""
    if protocol == "responses":
        final = {
            "id": "resp-t",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                }
            ],
        }
        if not stream:
            return json.dumps(final).encode()
        events = [
            {"type": "response.output_text.delta", "output_index": 0, "delta": text},
            {"type": "response.completed", "response": final},
        ]
        return "".join("data: " + json.dumps(e) + "\n\n" for e in events).encode()
    if not stream:
        return json.dumps(
            {
                "choices": [
                    {"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
                ]
            }
        ).encode()
    events = [
        {"choices": [{"delta": {"content": text}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]
    return (
        "".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n"
    ).encode()


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Keep config, data and skill discovery inside the test's own folder."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for key, folder in (
        ("ALYSIS_CONFIG_DIR", "config"),
        ("ALYSIS_DATA_DIR", "data"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_DATA_HOME", "data"),
    ):
        monkeypatch.setenv(key, str(tmp_path / folder))
    # Discovery uses branding's platform config path independently of load_config.
    monkeypatch.setattr(
        "alysis_code.skills.discovery.canonical_user_config_dir", lambda: tmp_path / "config"
    )


def tool_call_body(protocol: str, stream: bool, name: str, args: str) -> bytes:
    """One function call named ``name`` as the provider's wire bytes."""
    if protocol == "responses":
        call = {
            "type": "function_call",
            "id": "fc-1",
            "call_id": "call-1",
            "name": name,
            "arguments": args,
        }
        final = {"id": "resp-fixture", "status": "completed", "output": [call]}
        if not stream:
            return json.dumps(final).encode()
        events = [
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {**call, "arguments": ""},
            },
            {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": args},
            {"type": "response.completed", "response": final},
        ]
        return "".join("data: " + json.dumps(e) + "\n\n" for e in events).encode()
    call = {"id": "call-1", "type": "function", "function": {"name": name, "arguments": args}}
    if not stream:
        return json.dumps(
            {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                        "finish_reason": "tool_calls",
                    }
                ]
            }
        ).encode()
    events = [
        {"choices": [{"delta": {"tool_calls": [{**call, "index": 0}]}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]
    return (
        "".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n"
    ).encode()
