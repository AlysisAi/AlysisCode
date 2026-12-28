from __future__ import annotations

import json
import logging
import os
import stat
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_wire_request_diagnostics import _capturing_client

from alysis_code.llm import request_capture
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.request_capture import CAPTURE_ENV, record_provider_request
from alysis_code.logging_redaction import reset_default_redactor
from alysis_code.provider_telemetry import reset_provider_telemetry_for_tests

_SECRET = "sk-test-0123456789abcdefABCDEF0123456789"


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv(CAPTURE_ENV, raising=False)
    monkeypatch.setattr(request_capture, "_warned_paths", set())
    reset_default_redactor()
    reset_provider_telemetry_for_tests()
    yield
    reset_default_redactor()
    reset_provider_telemetry_for_tests()


def _records(folder: Path) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for path in sorted(folder.glob("requests-*.jsonl")):
        lines.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())
    return lines


def _messages() -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "Σύνοψη: answer briefly."},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "¿Qué dice esta imagen?"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 900}},
            ],
        },
    ]


def test_nothing_is_written_unless_capture_is_configured(tmp_path: Path) -> None:
    requests: list[dict[str, Any]] = []
    client = _capturing_client("compat", requests)
    client.chat(messages=_messages())
    assert requests
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("protocol", ["compat", "responses", "anthropic"])
def test_each_sent_request_is_copied_as_prepared_for_the_provider(
    protocol: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "captures"
    monkeypatch.setenv(CAPTURE_ENV, str(folder))
    requests: list[dict[str, Any]] = []
    client = _capturing_client(protocol, requests)
    client.chat(messages=_messages())
    client.chat(messages=[*_messages(), {"role": "user", "content": "Und jetzt?"}])

    records = _records(folder)
    assert len(records) == len(requests) == 2
    expected_protocol = {
        "compat": "openai_compat",
        "responses": "openai_responses",
        "anthropic": "anthropic_messages",
    }[protocol]
    for record, sent in zip(records, requests, strict=True):
        assert record["schema_version"] == 1
        assert record["protocol"] == expected_protocol
        assert record["model"] == "test-model"
        assert record["process"] == os.getpid()
        # The copy is the adapted wire payload (not the engine's message list),
        # with inline image data replaced by its size.
        sent_text = json.dumps(sent, ensure_ascii=False)
        copy_text = json.dumps(record["payload"], ensure_ascii=False)
        assert "base64," + "A" * 900 not in copy_text
        assert "inline data omitted" in copy_text
        for phrase in ("Σύνοψη: answer briefly.", "¿Qué dice esta imagen?"):
            assert phrase in sent_text
            assert phrase in copy_text
    assert "Und jetzt?" in json.dumps(records[1]["payload"], ensure_ascii=False)


def test_gemini_requests_are_copied_with_the_model_from_the_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CAPTURE_ENV, str(tmp_path))
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": "Hola."}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
            },
        )

    client = GeminiGenerateContentClient(
        base_url="https://example.test/v1beta",
        api_key="",
        model="gemini-test",
        transport=httpx.MockTransport(handler),
    )
    client.chat(messages=[{"role": "user", "content": "Hola, ¿qué tal?"}])
    records = _records(tmp_path)
    assert len(records) == len(sent) == 1
    assert records[0]["protocol"] == "gemini_generate_content"
    assert records[0]["model"] == "gemini-test"
    assert "Hola, ¿qué tal?" in json.dumps(records[0]["payload"], ensure_ascii=False)


def test_credentials_in_content_are_masked_and_files_are_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", _SECRET)
    monkeypatch.setenv(CAPTURE_ENV, str(tmp_path / "captures"))
    reset_default_redactor()
    record_provider_request(
        "openai_compat",
        {"model": "m", "messages": [{"role": "tool", "content": f"token={_SECRET}"}]},
    )
    path = next((tmp_path / "captures").glob("requests-*.jsonl"))
    text = path.read_text(encoding="utf-8")
    assert _SECRET not in text
    assert "OPENAI_API_KEY" in text
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_a_failed_copy_never_stops_the_request_and_is_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("occupied", encoding="utf-8")
    monkeypatch.setenv(CAPTURE_ENV, str(blocker))
    requests: list[dict[str, Any]] = []
    client = _capturing_client("compat", requests)
    with caplog.at_level(logging.WARNING, logger=request_capture.__name__):
        client.chat(messages=_messages())
        client.chat(messages=_messages())
    assert len(requests) == 2
    warnings = [r for r in caplog.records if r.name == request_capture.__name__]
    assert len(warnings) == 1
    assert "Could not save a copy of a model request" in warnings[0].getMessage()
