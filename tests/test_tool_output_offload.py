from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

import alysis_code.compaction.tool_output_offload as offload_module
from alysis_code import private_artifact_io
from alysis_code.agent_loop import create_session
from alysis_code.compaction.settings import resolve_compaction_settings
from alysis_code.compaction.tool_output_offload import ToolOutputOffloader
from alysis_code.config import AppConfig
from alysis_code.ide.artifacts import ArtifactRoot, ArtifactStore
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.plan_limits import bind_plan_limits
from alysis_code.session_artifacts import SessionArtifactLayout
from alysis_code.session_store import read_session_events
from alysis_code.surface import ApprovalDecision, NoopSurface
from alysis_code.tools.artifacts import (
    SessionArtifactReadError,
    session_artifact_read,
)


class _ArtifactReaderClient:
    model = "test-model"
    temperature = 0.2

    def __init__(self, *, locator: str) -> None:
        self._locator = locator
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
        on_text_delta=None,  # type: ignore[no-untyped-def]
        temperature: float | None = None,
    ) -> LLMResponse:
        _ = stream, on_text_delta, temperature
        self.calls.append({"messages": list(messages), "tools": tools})
        if len(self.calls) == 1:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="read-artifact",
                        name="session_artifact_read",
                        arguments={"locator": self._locator, "offset": 2, "max_bytes": 10_000},
                    )
                ],
                raw={},
            )
        return LLMResponse(content="Artifact inspected.", tool_calls=[], raw={})


class _TerminalArtifactReaderClient:
    model = "test-model"
    temperature = 0.2

    def __init__(self, *, locator: str) -> None:
        self._locator = locator
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
        on_text_delta=None,  # type: ignore[no-untyped-def]
        temperature: float | None = None,
    ) -> LLMResponse:
        _ = stream, on_text_delta, temperature
        self.calls.append({"messages": list(messages), "tools": tools})
        if len(self.calls) == 1:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="read-parent-artifact",
                        name="session_artifact_read",
                        arguments={"locator": self._locator},
                    )
                ],
                raw={},
            )
        return LLMResponse(
            content="The artifact belongs to another session.",
            tool_calls=[],
            raw={},
        )


def test_compaction_settings_default_to_lighter_tool_output_retention() -> None:
    settings = resolve_compaction_settings(AppConfig(model="gpt-5-nano"))

    assert settings.tool_output_offload_threshold_chars == 6000
    assert settings.tool_output_preview_chars == 2000


def test_offloader_does_not_offload_small_output(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    session_artifact_root = tmp_path / "session-store" / "session-1"
    workspace_root.mkdir()
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=session_artifact_root),
        workspace_root=workspace_root,
        threshold_chars=200,
        preview_chars=50,
    )
    content_json = json.dumps({"ok": "small"}, ensure_ascii=True)
    result = offloader.maybe_offload(
        tool_name="shell_run",
        tool_call_id="call1",
        step=1,
        result={"ok": "small"},
        content_json=content_json,
    )

    assert result.offloaded is False
    assert result.transcript_shaped is False
    assert result.artifact_locator is None
    assert result.artifact_fs_path is None
    assert result.artifact_readable_via_fs is False
    assert result.message_chars == len(content_json)
    assert result.content_for_message == content_json
    assert not session_artifact_root.exists()


def test_offloader_shows_old_dead_band_output_in_full(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    session_artifact_root = tmp_path / "session-store" / "session-shaped"
    workspace_root.mkdir()
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=session_artifact_root),
        workspace_root=workspace_root,
        threshold_chars=6000,
        preview_chars=2000,
    )
    payload = {"path": "README.md", "content": "A" * 1800, "truncated": False}
    content_json = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))

    result = offloader.maybe_offload(
        tool_name="fs_read",
        tool_call_id="call-shaped",
        step=2,
        result=payload,
        content_json=content_json,
    )

    assert result.offloaded is False
    assert result.transcript_shaped is False
    assert result.artifact_locator is None
    assert result.artifact_fs_path is None
    assert result.artifact_readable_via_fs is False
    assert result.message_chars == result.original_chars
    assert result.content_for_message == content_json
    assert not session_artifact_root.exists()


def test_offloader_offloads_large_output_and_writes_artifact_in_session_root(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    session_artifact_root = tmp_path / "session-store" / "session_one"
    workspace_root.mkdir()
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=session_artifact_root),
        workspace_root=workspace_root,
        threshold_chars=50,
        preview_chars=40,
    )
    large_text = "x" * 500
    payload = {"stdout": large_text}
    content_json = json.dumps(payload, ensure_ascii=True)

    result = offloader.maybe_offload(
        tool_name="shell/run",
        tool_call_id="call:abc",
        step=3,
        result=payload,
        content_json=content_json,
    )

    assert result.offloaded is True
    assert result.transcript_shaped is True
    assert result.artifact_locator == (
        "session_artifacts/tool_outputs/step3_shell_run_call_abc.json"
    )
    assert result.artifact_fs_path is not None
    assert not str(result.artifact_locator).startswith("/")
    assert result.artifact_readable_via_fs is False
    assert result.artifact_location == "external_session_store"
    artifact_path = Path(result.artifact_fs_path)
    assert artifact_path.exists()
    assert artifact_path.is_absolute()
    assert artifact_path.is_relative_to(session_artifact_root.resolve())
    assert not (workspace_root / ".alysis").exists()

    saved = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert saved["tool_name"] == "shell/run"
    assert saved["tool_call_id"] == "call:abc"
    assert saved["step"] == 3
    assert "result" not in saved
    assert json.loads(saved["content_json"])["stdout"] == large_text
    assert artifact_path.read_text(encoding="utf-8").count(large_text) == 1

    stub = json.loads(result.content_for_message)
    assert stub["offloaded"] is True
    assert stub["artifact_locator"] == result.artifact_locator
    assert "artifact_path" not in stub
    assert stub["artifact_saved"] is True
    assert stub["artifact_readable_via_fs"] is False
    assert stub["artifact_location"] == "external_session_store"
    assert "fs_read_path" not in stub
    assert stub["full_output"] == (
        f"Truncated to 40 of {result.original_chars} chars. Full output saved as "
        f"{result.artifact_locator}; use session_artifact_read with that locator."
    )
    assert stub["raw_saved_in_session_log"] is False
    assert "summary" in stub
    assert "preview" in stub
    assert len(stub["preview"]) <= 40 + len("...(truncated)")
    assert result.error is None

    read = session_artifact_read(
        artifact_layout=SessionArtifactLayout(filesystem_root=session_artifact_root),
        locator=str(result.artifact_locator),
        max_bytes=20_000,
    )
    assert read["locator"] == result.artifact_locator
    assert read["truncated"] is False
    assert json.loads(read["content"])["content_json"] == content_json


@pytest.mark.parametrize(
    "locator",
    (
        "",
        "/session_artifacts/tool_outputs/output.json",
        "tool_outputs/output.json",
        "session_artifacts/../outside.json",
        "session_artifacts\\tool_outputs\\output.json",
    ),
)
def test_session_artifact_reader_rejects_malformed_or_escaping_locator(
    tmp_path: Path,
    locator: str,
) -> None:
    layout = SessionArtifactLayout(filesystem_root=tmp_path / "session")

    with pytest.raises(SessionArtifactReadError, match="locator") as exc_info:
        session_artifact_read(artifact_layout=layout, locator=locator)

    payload = exc_info.value.result_payload
    assert payload["error_code"] == "invalid_session_artifact_locator"
    assert payload["terminal"] is True
    assert payload["retryable"] is False
    assert "starts with session_artifacts/" in payload["error"]
    assert "Guessing a locator will not work" in payload["error"]


def test_session_artifact_reader_returns_clean_error_for_unknown_locator(
    tmp_path: Path,
) -> None:
    layout = SessionArtifactLayout(filesystem_root=tmp_path / "session")

    with pytest.raises(SessionArtifactReadError, match="not found in this session") as exc_info:
        session_artifact_read(
            artifact_layout=layout,
            locator="session_artifacts/tool_outputs/missing.json",
        )

    payload = exc_info.value.result_payload
    assert payload["error_code"] == "session_artifact_not_found"
    assert payload["terminal"] is True
    assert payload["retryable"] is False
    assert "other sessions are not authorized" in payload["error"]
    assert payload["available_handles"] == []


def test_child_runtime_rejects_parent_session_artifact_locator_terminally(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    cfg = AppConfig(model="test-model", routing_mode="code_only", stream=False, max_steps=3)
    cfg.extra_fields = {
        "model_metadata_overrides": {
            "models": {
                "test-model": {"context_window_tokens": 4096, "max_output_tokens": 512},
            },
            "default": {"context_window_tokens": 4096, "max_output_tokens": 512},
        }
    }
    parent = create_session(
        cfg=cfg,
        root=workspace_root,
        mode="auto",
        yes=True,
        max_steps=3,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="artifact-parent-runtime",
        enable_compaction=False,
    )
    parent_artifact = parent.store.session_artifact_layout.artifact_fs_path(
        "tool_outputs",
        "parent-only.txt",
    )
    parent_artifact.parent.mkdir(parents=True, exist_ok=True)
    parent_artifact.write_text("parent-only", encoding="utf-8")
    parent_locator = parent.store.session_artifact_layout.locator_for_path(parent_artifact)

    child = create_session(
        cfg=cfg,
        root=workspace_root,
        mode="readonly",
        yes=True,
        max_steps=3,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="artifact-child-runtime",
        enable_compaction=False,
        subagent_depth=1,
        runtime_kind="subagent",
    )
    client = _TerminalArtifactReaderClient(locator=parent_locator)
    child.client = client  # type: ignore[assignment]

    try:
        assert child.run_turn("Read the parent artifact.") == 0
        child_log_path = child.store.path
    finally:
        child.close()
        parent.close()

    assert len(client.calls) == 2
    tool_message = next(
        message for message in client.calls[1]["messages"] if message.get("role") == "tool"
    )
    result = json.loads(str(tool_message["content"]))
    assert result["error_code"] == "session_artifact_not_found"
    assert result["terminal"] is True
    assert result["retryable"] is False
    assert "other sessions are not authorized" in result["error"]
    assert result["available_handles"] == []
    assert "parent-only" not in str(result)

    mismatch_events = [
        event
        for event in read_session_events(child_log_path)
        if event.get("type") == "session_artifact_read_not_found"
    ]
    assert len(mismatch_events) == 1
    assert mismatch_events[0]["payload"] == {
        "locator": parent_locator,
        "runtime_kind": "subagent",
        "terminal": True,
    }


def test_session_artifact_reader_rejects_symlink_escape(tmp_path: Path) -> None:
    artifact_root = tmp_path / "session"
    outside = tmp_path / "outside.txt"
    artifact_root.mkdir()
    outside.write_text("outside", encoding="utf-8")
    try:
        (artifact_root / "escape.txt").symlink_to(outside)
    except OSError:
        pytest.skip("File symlinks are unavailable on this host")

    with pytest.raises(SessionArtifactReadError, match="outside"):
        session_artifact_read(
            artifact_layout=SessionArtifactLayout(filesystem_root=artifact_root),
            locator="session_artifacts/escape.txt",
        )


def test_session_artifact_reader_is_bounded_and_redacts_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "session-artifact-secret-canary"
    monkeypatch.setenv("ALYSIS_API_KEY", secret)
    layout = SessionArtifactLayout(filesystem_root=tmp_path / "session")
    artifact_path = layout.artifact_fs_path("tool_outputs", "large.txt")
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text(f"{secret}:" + "x" * 500, encoding="utf-8")

    result = session_artifact_read(
        artifact_layout=layout,
        locator=layout.locator_for_path(artifact_path),
        max_bytes=128,
    )

    assert result["truncated"] is True
    assert result["max_bytes"] == 128
    assert secret not in result["content"]
    assert "<redacted>" in result["content"]


def test_session_artifact_reader_pages_without_gaps_or_overlap(tmp_path: Path) -> None:
    layout = SessionArtifactLayout(filesystem_root=tmp_path / "session")
    artifact_path = layout.artifact_fs_path("tool_outputs", "paged.txt")
    artifact_path.parent.mkdir(parents=True)
    original = "".join(f"record-{index:04d}\n" for index in range(100))
    artifact_path.write_bytes(original.encode("utf-8"))
    locator = layout.locator_for_path(artifact_path)

    offset = 0
    pages: list[str] = []
    while True:
        page = session_artifact_read(
            artifact_layout=layout,
            locator=locator,
            offset=offset,
            max_bytes=37,
        )
        assert page["offset"] == offset
        assert page["bytes_returned"] == len(page["content"].encode("utf-8"))
        assert page["size"] == len(original.encode("utf-8"))
        pages.append(str(page["content"]))
        if not page["has_more"]:
            assert page["next_offset"] is None
            break
        assert page["next_offset"] == offset + page["bytes_returned"]
        offset = int(page["next_offset"])

    assert "".join(pages) == original


@pytest.mark.parametrize("offset", (-1, "not-an-integer"))
def test_session_artifact_reader_rejects_invalid_offset(
    tmp_path: Path,
    offset: object,
) -> None:
    layout = SessionArtifactLayout(filesystem_root=tmp_path / "session")
    artifact_path = layout.artifact_fs_path("tool_outputs", "offset.txt")
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text("payload", encoding="utf-8")

    with pytest.raises(SessionArtifactReadError, match="offset"):
        session_artifact_read(
            artifact_layout=layout,
            locator=layout.locator_for_path(artifact_path),
            offset=offset,
        )


def test_session_artifact_reader_past_end_returns_empty_page(tmp_path: Path) -> None:
    layout = SessionArtifactLayout(filesystem_root=tmp_path / "session")
    artifact_path = layout.artifact_fs_path("tool_outputs", "short.txt")
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text("short", encoding="utf-8")

    result = session_artifact_read(
        artifact_layout=layout,
        locator=layout.locator_for_path(artifact_path),
        offset=100,
        max_bytes=10,
    )

    assert result["offset"] == 100
    assert result["bytes_returned"] == 0
    assert result["size"] == 5
    assert result["content"] == ""
    assert result["has_more"] is False
    assert result["next_offset"] is None
    assert result["truncated"] is False


def test_artifact_read_stays_complete_during_the_turn_and_is_reopenable_later(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    cfg = AppConfig(model="test-model", routing_mode="code_only", stream=False, max_steps=4)
    cfg.extra_fields = {
        "model_metadata_overrides": {
            "models": {
                "test-model": {"context_window_tokens": 4096, "max_output_tokens": 512},
            },
            "default": {"context_window_tokens": 4096, "max_output_tokens": 512},
        },
        "compaction": {
            "enabled": True,
            "offload_tool_outputs": True,
            "tool_output_offload_threshold_chars": 6000,
            "tool_output_preview_chars": 2000,
            "summarize_conversation": False,
        },
    }
    session = create_session(
        cfg=cfg,
        root=workspace_root,
        mode="auto",
        yes=True,
        max_steps=4,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="artifact-reader-runtime",
        enable_compaction=False,
        enable_tool_output_offload=True,
        enable_conversation_summarization=False,
    )
    artifact_path = session.store.session_artifact_layout.artifact_fs_path(
        "tool_outputs",
        "large-source.txt",
    )
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    original = "σελίδα-文書:" + "x" * 8_000
    artifact_path.write_text("  " + original, encoding="utf-8")
    client = _ArtifactReaderClient(
        locator=session.store.session_artifact_layout.locator_for_path(artifact_path)
    )
    session.client = client  # type: ignore[assignment]

    try:
        assert session.run_turn("Inspect the saved artifact.") == 0
        log_path = session.store.path
        assert session.run_turn("Use what you saw in your answer.") == 0
        later_tool_message = next(
            message
            for message in client.calls[2]["messages"]
            if message.get("tool_call_id") == "read-artifact"
        )
        page_reference = json.loads(later_tool_message["content"])
        reopened = session_artifact_read(
            artifact_layout=session.store.session_artifact_layout,
            **page_reference["artifact_read"],
        )
        assert reopened["content"] == original
        artifact_path.unlink()
        assert session.run_turn("Review the retained artifact output.") == 0
    finally:
        session.close()

    assert len(client.calls) == 4
    followup_messages = client.calls[1]["messages"]
    tool_message = next(
        message for message in reversed(followup_messages) if message.get("role") == "tool"
    )
    read_result = json.loads(str(tool_message["content"]))
    assert read_result["content"] == original
    assert read_result["bytes_returned"] == len(original.encode("utf-8"))
    assert read_result["has_more"] is False
    assert "offloaded" not in read_result
    # Nothing of the page stands there as if it were all that came back: the model read it whole.
    assert original[:20] not in later_tool_message["content"]
    assert "truncated" not in page_reference
    assert next(iter(page_reference)) == "note"
    assert f"read all {read_result['bytes_returned']} bytes" in page_reference["note"]
    assert "goes on after this range" not in page_reference["note"]
    assert page_reference["artifact_read"] == {
        "locator": read_result["locator"],
        "offset": read_result["offset"],
        "max_bytes": read_result["max_bytes"],
    }
    assert page_reference["bytes_returned"] == read_result["bytes_returned"]
    assert page_reference["next_offset"] == read_result["next_offset"]
    missing_file_message = next(
        message
        for message in client.calls[3]["messages"]
        if message.get("tool_call_id") == "read-artifact"
    )
    assert missing_file_message == tool_message

    events = list(read_session_events(log_path))
    saved_read = next(
        event["payload"]
        for event in events
        if event.get("type") == "tool_result"
        and event["payload"].get("tool_call_id") == "read-artifact"
    )
    assert json.loads(saved_read["content"])["content"] == original
    reader_offloads = [
        event
        for event in events
        if event.get("type") == "tool_output_offloaded"
        and (event.get("payload") or {}).get("tool") == "session_artifact_read"
    ]
    assert reader_offloads == []


def test_a_page_read_in_part_says_where_the_content_goes_on(tmp_path: Path) -> None:
    layout = SessionArtifactLayout(filesystem_root=tmp_path / "session-store")
    saved = layout.artifact_fs_path("tool_outputs", "κείμενο.txt")
    saved.parent.mkdir(parents=True)
    saved.write_text("δοκιμή " * 2_000, encoding="utf-8")
    page = session_artifact_read(
        artifact_layout=layout, locator=layout.locator_for_path(saved), max_bytes=9_000
    )
    offloader = ToolOutputOffloader(
        artifact_layout=layout, workspace_root=tmp_path, threshold_chars=50, preview_chars=10
    )
    question = {"role": "user", "content": "Συνέχισε."}
    call = {"id": "read", "function": {"name": "session_artifact_read", "arguments": "{}"}}
    shown = {"role": "tool", "tool_call_id": "read", "content": json.dumps(page)}

    _, later, _ = offloader.project_completed_artifact_reads(
        [{"role": "assistant", "tool_calls": [call]}, shown, question],
        current_user_message=question,
    )

    reference = json.loads(later["content"])
    assert "content" not in reference and "δοκιμή" not in later["content"]
    assert f"from offset {page['next_offset']}." in reference["note"]


def test_offloaded_truncated_read_keeps_continuation_and_artifact_reference(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "session-store"),
        workspace_root=workspace_root,
        threshold_chars=50,
        preview_chars=20,
    )
    payload = {
        "path": "large.txt",
        "content": "x" * 500,
        "truncated": True,
        "total_lines": 20,
        "returned_range": {"start_line": 1, "end_line": 8},
        "next_range": {"start_line": 9, "end_line": 20},
    }

    result = offloader.maybe_offload(
        tool_name="fs_read",
        tool_call_id="continued-read",
        step=1,
        result=payload,
        content_json=json.dumps(payload, separators=(",", ":")),
    )

    assert result.offloaded is True
    stub = json.loads(result.content_for_message)
    assert stub["artifact_locator"] == result.artifact_locator
    assert stub["total_lines"] == 20
    assert stub["returned_range"] == {"start_line": 1, "end_line": 8}
    assert stub["next_range"] == {"start_line": 9, "end_line": 20}


@pytest.mark.parametrize("next_offset", [20000, None])
def test_offloaded_diff_preserves_pagination_and_full_patch(
    tmp_path: Path, next_offset: int | None
) -> None:
    layout = SessionArtifactLayout(filesystem_root=tmp_path / "session-store")
    offloader = ToolOutputOffloader(
        artifact_layout=layout, workspace_root=tmp_path, threshold_chars=50, preview_chars=20
    )
    payload = {
        "diff_id": "a" * 64,
        "offset": 0,
        "next_offset": next_offset,
        "total_chars": 40000,
        "truncated": next_offset is not None,
        "diff": "patch" * 4000,
    }
    result = offloader.maybe_offload(
        tool_name="git_diff",
        tool_call_id="diff-page",
        step=1,
        result=payload,
        content_json=json.dumps(payload),
    )
    stub = json.loads(result.content_for_message)
    assert stub["diff_id"] == payload["diff_id"]
    assert stub["next_offset"] == next_offset
    assert stub["total_chars"] == 40000
    assert stub["artifact_locator"]
    saved = json.loads(Path(result.artifact_fs_path).read_text(encoding="utf-8"))
    assert json.loads(saved["content_json"])["diff"] == payload["diff"]


@pytest.mark.parametrize(
    "tool_name",
    [
        "embedded_browser_open",
        "embedded_browser_read",
        "embedded_browser_navigate",
        "embedded_browser_back",
        "embedded_browser_forward",
        "embedded_browser_reload",
    ],
)
@pytest.mark.parametrize("next_offset", [6000, None])
def test_offloaded_browser_page_preserves_tab_and_continuation(
    tmp_path: Path,
    tool_name: str,
    next_offset: int | None,
) -> None:
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "session-store"),
        workspace_root=tmp_path,
        threshold_chars=6000,
        preview_chars=200,
    )
    payload = {
        "tab_id": "tab-1",
        "title": "Example page",
        "url": "https://example.com/",
        "text": "x" * 6000,
        "links": [],
        "next_offset": next_offset,
    }
    result = offloader.maybe_offload(
        tool_name=tool_name,
        tool_call_id="browser-page",
        step=1,
        result=payload,
        content_json=json.dumps(payload),
    )
    assert result.offloaded is True
    stub = json.loads(result.content_for_message)
    for key in ("tab_id", "title", "url", "next_offset"):
        assert stub[key] == payload[key]
    saved = json.loads(Path(result.artifact_fs_path).read_text(encoding="utf-8"))
    assert json.loads(saved["content_json"]) == payload


def test_session_data_dir_override_keeps_offloads_outside_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_root = tmp_path / "workspace"
    external_data_dir = tmp_path / "external-data"
    workspace_root.mkdir()
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(external_data_dir))
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=workspace_root,
        mode="auto",
        yes=True,
        max_steps=2,
        no_log=False,
        api_key_override="test-key",
        session_id_override="external-offload",
        enable_compaction=False,
        enable_tool_output_offload=True,
        enable_conversation_summarization=False,
    )
    try:
        offloader = session.tool_output_offloader
        assert offloader is not None
        content_json = json.dumps({"stdout": "x" * 8_000})
        result = offloader.maybe_offload(
            tool_name="shell_run",
            tool_call_id="external-call",
            step=1,
            result={},
            content_json=content_json,
        )

        assert result.offloaded is True
        assert Path(str(result.artifact_fs_path)).is_relative_to(
            session.store.session_artifact_root.resolve()
        )
        assert session.store.session_artifact_root.is_relative_to(external_data_dir.resolve())
        assert not (workspace_root / ".alysis").exists()
    finally:
        session.close()


def test_offloader_write_failure_returns_json_stub(tmp_path: Path, monkeypatch) -> None:
    workspace_root = tmp_path / "workspace"
    session_artifact_root = tmp_path / "session-store" / "session-fail"
    workspace_root.mkdir()
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=session_artifact_root),
        workspace_root=workspace_root,
        threshold_chars=50,
        preview_chars=40,
    )

    def _raise_write_error(*_args, **_kwargs) -> None:  # type: ignore[no-untyped-def]
        raise OSError("disk full")

    monkeypatch.setattr(offload_module, "_atomic_private_write_text", _raise_write_error)
    payload = {"stdout": "x" * 500}
    content_json = json.dumps(payload, ensure_ascii=True)

    result = offloader.maybe_offload(
        tool_name="shell_run",
        tool_call_id="call-fail",
        step=2,
        result=payload,
        content_json=content_json,
    )

    assert result.offloaded is False
    assert result.transcript_shaped is True
    assert result.artifact_locator is None
    assert result.artifact_fs_path is None
    assert result.artifact_readable_via_fs is False
    assert result.error is not None
    stub = json.loads(result.content_for_message)
    assert stub["offloaded"] is False
    assert stub["transcript_shaped"] is True
    assert stub["tool"] == "shell_run"
    assert stub["tool_call_id"] == "call-fail"
    assert stub["step"] == 2
    assert "preview" in stub
    assert "summary" in stub
    assert "error" in stub
    assert "the rest is not readable via fs" in stub["full_output"]
    assert "Re-run the command narrowed" in stub["full_output"]


def test_offloader_atomic_publish_preserves_old_artifact_after_replace_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_root = tmp_path / "workspace"
    session_artifact_root = tmp_path / "session-store" / "atomic-session"
    workspace_root.mkdir()
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=session_artifact_root),
        workspace_root=workspace_root,
        threshold_chars=50,
        preview_chars=40,
    )
    first_json = json.dumps({"stdout": "first-committed-" + "a" * 500})
    first = offloader.maybe_offload(
        tool_name="shell_run",
        tool_call_id="same-call",
        step=7,
        result={},
        content_json=first_json,
    )
    assert first.offloaded is True
    artifact_path = Path(str(first.artifact_fs_path))
    committed = artifact_path.read_bytes()

    def _crash_before_replace(_source: Path, _target: Path) -> None:
        raise OSError("simulated crash before rename")

    monkeypatch.setattr(private_artifact_io.os, "replace", _crash_before_replace)
    second = offloader.maybe_offload(
        tool_name="shell_run",
        tool_call_id="same-call",
        step=7,
        result={},
        content_json=json.dumps({"stdout": "second-uncommitted-" + "b" * 500}),
    )

    assert second.offloaded is False
    assert artifact_path.read_bytes() == committed
    assert not list(artifact_path.parent.glob(f".{artifact_path.name}.*.tmp"))


@pytest.mark.skipif(os.name == "nt", reason="Windows ACLs are not POSIX mode bits")
def test_offloader_artifact_is_private_on_posix(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(
            filesystem_root=tmp_path / "sessions" / "private-session"
        ),
        workspace_root=workspace_root,
        threshold_chars=10,
        preview_chars=5,
    )

    result = offloader.maybe_offload(
        tool_name="shell_run",
        tool_call_id="private",
        step=1,
        result={},
        content_json=json.dumps({"stdout": "private" * 100}),
    )

    artifact_path = Path(str(result.artifact_fs_path))
    assert artifact_path.stat().st_mode & 0o777 == 0o600
    assert artifact_path.parent.stat().st_mode & 0o777 == 0o700


def test_offloader_is_session_scoped_and_artifact_read_is_bounded_and_redacted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    secret = "secret-offload-read-canary"
    monkeypatch.setenv("ALYSIS_API_KEY", secret)
    outputs: list[tuple[ToolOutputOffloader, str]] = []
    for session_id, marker in (("session-a", "alpha"), ("session-b", "bravo")):
        offloader = ToolOutputOffloader(
            artifact_layout=SessionArtifactLayout(
                filesystem_root=tmp_path / "sessions" / session_id
            ),
            workspace_root=workspace_root,
            threshold_chars=20,
            preview_chars=10,
        )
        result = offloader.maybe_offload(
            tool_name="shell_run",
            tool_call_id="same-call",
            step=1,
            result={},
            content_json=json.dumps({"stdout": f"{marker}:{secret}:" + "x" * 500}),
        )
        assert result.offloaded is True
        assert secret not in result.content_for_message
        outputs.append((offloader, marker))

    assert outputs[0][0].artifact_root != outputs[1][0].artifact_root
    first_store = ArtifactStore([ArtifactRoot("session", outputs[0][0].artifact_root)])
    listed = first_store.list()
    tool_outputs = [
        artifact
        for artifact in listed["artifacts"]
        if str(artifact["path"]).startswith("tool_outputs/")
    ]
    assert len(tool_outputs) == 1
    artifact_id = str(tool_outputs[0]["artifact_id"])
    read = first_store.read(artifact_id, max_bytes=256)
    serialized = json.dumps(read)
    assert "alpha" in serialized
    assert "bravo" not in serialized
    assert secret not in serialized
    assert "<redacted>" in serialized
    assert read["truncated"] is True


def test_offloader_rejects_workspace_symlink_escape_and_falls_back_to_session_store(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    outside = tmp_path / "workspace-controlled-target"
    session_artifact_root = tmp_path / "trusted-session-store" / "escape-session"
    workspace_root.mkdir()
    outside.mkdir()
    try:
        (workspace_root / ".alysis").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable on this host")
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=session_artifact_root),
        workspace_root=workspace_root,
        threshold_chars=20,
        preview_chars=10,
    )

    result = offloader.maybe_offload(
        tool_name="shell_run",
        tool_call_id="escape-call",
        step=1,
        result={},
        content_json=json.dumps({"stdout": "contained" + "x" * 500}),
    )

    assert result.offloaded is True
    assert offloader.artifact_root == session_artifact_root.resolve()
    assert Path(str(result.artifact_fs_path)).is_relative_to(session_artifact_root.resolve())
    assert result.artifact_readable_via_fs is False
    assert list(outside.rglob("*")) == []


def test_offloader_non_fs_readable_stub_guides_to_session_artifact_reader(
    tmp_path: Path,
) -> None:
    session_artifact_root = tmp_path / "session-store" / "session-external"
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=session_artifact_root),
        workspace_root=None,
        threshold_chars=50,
        preview_chars=40,
    )
    payload = {"stdout": "x" * 500}
    content_json = json.dumps(payload, ensure_ascii=True)

    result = offloader.maybe_offload(
        tool_name="shell_run",
        tool_call_id="call-external",
        step=4,
        result=payload,
        content_json=content_json,
    )

    assert result.offloaded is True
    assert result.artifact_readable_via_fs is False
    assert result.artifact_location == "external_session_store"
    stub = json.loads(result.content_for_message)
    assert stub["artifact_readable_via_fs"] is False
    assert stub["artifact_location"] == "external_session_store"
    assert str(result.artifact_locator) in stub["full_output"]
    assert "use session_artifact_read with that locator" in stub["full_output"]


def test_create_session_disable_compaction_does_not_create_offloader(tmp_path: Path) -> None:
    cfg = AppConfig(model="gpt-5-nano")
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="readonly",
        yes=False,
        max_steps=1,
        no_log=True,
        api_key_override="test-key",
        enable_compaction=False,
    )
    try:
        assert session.tool_output_offloader is None
        assert session.conversation_compactor is None
    finally:
        session.close()


def test_create_session_can_enable_offload_without_conversation_summarization(
    tmp_path: Path,
) -> None:
    sessions_dir = tmp_path / "logs"
    cfg = AppConfig(model="gpt-5-nano")
    cfg.extra_fields = {
        "compaction": {
            "enabled": True,
            "offload_tool_outputs": True,
            "summarize_conversation": True,
        }
    }
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="readonly",
        yes=False,
        max_steps=1,
        no_log=False,
        api_key_override="test-key",
        session_log_dir_override=sessions_dir,
        session_id_override="split-offload",
        enable_compaction=False,
        enable_tool_output_offload=True,
        enable_conversation_summarization=False,
    )
    try:
        assert session.tool_output_offloader is not None
        assert session.conversation_compactor is None
        assert session.tool_output_offload_enabled is True
        assert session.conversation_summarization_enabled is False
    finally:
        session.close()

    events = list(read_session_events(sessions_dir / "split-offload.jsonl"))
    session_start = next(event for event in events if event.get("type") == "session_start")
    payload = dict(session_start.get("payload") or {})
    assert payload["requested_enable_compaction"] is False
    assert payload["requested_tool_output_offload"] is True
    assert payload["requested_conversation_summarization"] is False
    assert payload["logging_enabled"] is True
    assert payload["explicit_session_artifact_root"] is True
    assert payload["tool_output_offload_artifact_persistence_available"] is True
    assert payload["tool_output_offload_enabled"] is True
    assert payload["conversation_summarization_enabled"] is False


def test_create_session_no_log_without_explicit_artifact_root_disables_offload(
    tmp_path: Path,
) -> None:
    cfg = AppConfig(model="gpt-5-nano")
    cfg.extra_fields = {
        "compaction": {
            "enabled": True,
            "offload_tool_outputs": True,
            "summarize_conversation": False,
        }
    }
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="readonly",
        yes=False,
        max_steps=1,
        no_log=True,
        api_key_override="test-key",
        enable_compaction=False,
        enable_tool_output_offload=True,
        enable_conversation_summarization=False,
    )
    try:
        assert session.tool_output_offloader is None
        assert session.tool_output_offload_enabled is False
    finally:
        session.close()


def test_create_session_no_log_with_explicit_artifact_root_keeps_offload_enabled(
    tmp_path: Path,
) -> None:
    sessions_dir = tmp_path / "runtime" / "sessions"
    cfg = AppConfig(model="gpt-5-nano")
    cfg.extra_fields = {
        "compaction": {
            "enabled": True,
            "offload_tool_outputs": True,
            "summarize_conversation": False,
        }
    }
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="readonly",
        yes=False,
        max_steps=1,
        no_log=True,
        api_key_override="test-key",
        session_log_dir_override=sessions_dir,
        session_id_override="offload-runtime",
        enable_compaction=False,
        enable_tool_output_offload=True,
        enable_conversation_summarization=False,
    )
    try:
        assert session.tool_output_offloader is not None
        assert session.tool_output_offload_enabled is True
    finally:
        session.close()


@pytest.mark.parametrize(
    "tool_name",
    [
        "embedded_browser_snapshot",
        "embedded_browser_click",
        "embedded_browser_type",
        "embedded_browser_select",
        "embedded_browser_scroll",
        "embedded_browser_key",
    ],
)
def test_offloaded_browser_snapshot_keeps_observation_identity(tmp_path, tool_name):
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "session-store"),
        workspace_root=tmp_path,
        threshold_chars=6000,
        preview_chars=200,
    )
    payload = {
        "tab_id": "tab",
        "snapshot_id": "observed",
        "url": "https://example.com/",
        "text": "x" * 6000,
        "elements": [{"ref": "e1", "role": "textbox", "name": "Date", "input_type": "date"}],
        "focused_ref": "e1",
        "viewport": {"width": 800, "height": 600},
    }
    result = offloader.maybe_offload(
        tool_name=tool_name,
        tool_call_id="snapshot",
        step=1,
        result=payload,
        content_json=json.dumps(payload),
    )
    stub = json.loads(result.content_for_message)
    assert stub["snapshot_id"] == "observed"
    assert stub["elements"] == payload["elements"]
    assert stub["elements_truncated"] is False
    assert stub["viewport"] == payload["viewport"]
    assert stub["focused_ref"] == "e1"
    saved = json.loads(Path(result.artifact_fs_path).read_text())
    assert json.loads(saved["content_json"])["elements"] == payload["elements"]


def test_browser_offloaded_controls_are_bounded_and_preserve_real_refs(tmp_path):
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "session-store"),
        workspace_root=tmp_path,
        threshold_chars=6000,
        preview_chars=200,
    )
    elements = [{"ref": f"control-{i}", "role": "button", "name": "x" * 500} for i in range(80)]
    payload = {"tab_id": "tab", "snapshot_id": "observed", "text": "x" * 6000, "elements": elements}
    result = offloader.maybe_offload(
        tool_name="embedded_browser_snapshot",
        tool_call_id="bounded",
        step=1,
        result=payload,
        content_json=json.dumps(payload),
    )
    stub = json.loads(result.content_for_message)
    assert stub["elements_truncated"] is True
    assert 0 < len(stub["elements"]) < 20
    assert len(json.dumps(stub["elements"], ensure_ascii=False)) <= 3500
    assert all(element in elements for element in stub["elements"])
    assert "never guess" in stub["element_details"]


@pytest.mark.parametrize("words", ["Το σύνολο είναι 4.250 ευρώ. ", "发票总额为四千元。", "🎉🌻 "])
def test_a_shortened_output_stays_readable_and_short_in_every_script(
    tmp_path: Path, words: str
) -> None:
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path),
        workspace_root=None,
        threshold_chars=6000,
        preview_chars=2000,
    )
    content = json.dumps({"stdout": words * 2000}, ensure_ascii=False)
    shown = offloader.maybe_offload(
        tool_name="shell_run", tool_call_id="c1", step=1, result={}, content_json=content
    ).content_for_message
    assert words * 5 in shown
    assert len(shown) < 3500
    # A lone surrogate from an undecodable file name must not make the request unsendable.
    broken = offloader.maybe_offload(
        tool_name="fs_list", tool_call_id="c2", step=1, result={}, content_json="\udcff" + content
    ).content_for_message
    assert json.loads(broken.encode("utf-8"))["tool"] == "fs_list"


@pytest.mark.skipif(os.name == "nt", reason="The command is written for a POSIX shell")
def test_the_error_of_a_long_command_reaches_the_model(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")
    script = "\n".join(f"στήλη_{number} = {number}" for number in range(200))
    command = (
        f"'{sys.executable}' - <<'EOF'\n{script}\n"
        "raise ValueError('Λείπει η τελευταία γραμμή')\nEOF\necho τέλος"
    )

    class Approving(NoopSurface):
        def request_approval(self, request) -> ApprovalDecision:
            return ApprovalDecision(allow=True)

    class Client:
        model = "test-model"
        temperature = 0.2
        requests: list[list[dict[str, Any]]] = []

        def chat(self, *, messages, **_kwargs) -> LLMResponse:
            self.requests.append(list(messages))
            if len(self.requests) > 1:
                return LLMResponse(content="Done.", tool_calls=[], raw={})
            call = ToolCall(id="run", name="shell_run", arguments={"cmd": command})
            return LLMResponse(content="", tool_calls=[call], raw={})

    session = create_session(
        cfg=AppConfig(model="gpt-5-nano", stream=False, routing_mode="code_only"),
        root=tmp_path,
        mode="fullaccess",
        yes=True,
        max_steps=3,
        no_log=True,
        api_key_override="test-key",
        session_log_dir_override=tmp_path / "runtime" / "sessions",
        session_id_override="long-command",
        enable_compaction=False,
        enable_tool_output_offload=True,
        enable_conversation_summarization=False,
        verification_enabled=False,
        surface=Approving(),
    )
    session.client = client = Client()
    try:
        session.run_turn("Τρέξε το")
    finally:
        session.close()
    [message] = [item for item in client.requests[-1] if item.get("role") == "tool"]
    result = json.loads(message["content"])
    assert "Λείπει η τελευταία γραμμή" in result["stderr"]
    assert result["stdout"].strip() == "τέλος"
    assert result["exit_code"] == 0
    assert "στήλη_150" not in message["content"]


def test_a_shortened_shell_result_says_how_its_errors_begin_and_end() -> None:
    from alysis_code.tools.registry import _summary_shell_run

    trace = "Traceback (most recent call last):\n  File x\nValueError: 値がありません"
    summary = _summary_shell_run({"exit_code": 1, "stdout": "", "stderr": trace})
    assert "Traceback" in summary and "ValueError: 値がありません" in summary


def test_a_long_document_read_keeps_what_says_how_to_go_on(tmp_path: Path) -> None:
    offloader = ToolOutputOffloader(
        workspace_root=tmp_path,
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "session"),
        threshold_chars=6_000,
        preview_chars=2_000,
    )
    result = {
        "page_count": 40,
        "pages": [{"page": page, "content": "κείμενο " * 60} for page in range(1, 41)],
        "next_pages": "41-90",
        "look_at": list(range(1, 41)),
        "note": "look_at names the pages to look at with asset_view.",
    }
    content = json.dumps(result, ensure_ascii=False)
    kept = offloader.maybe_offload(
        tool_name="document_operation",
        tool_call_id="call",
        step=1,
        result=result,
        content_json=content,
    )
    seen = json.loads(kept.content_for_message)
    assert kept.offloaded and len(kept.content_for_message) < len(content) / 3
    assert {key: seen[key] for key in result if key != "pages"} == {
        key: value for key, value in result.items() if key != "pages"
    }
    assert "pages" not in seen


def _contract(script: str, characters: int) -> dict[str, object]:
    line = {
        "de": "§ 52 Bei einer Kündigung fällt eine Gebühr von 80 % der Miete an.\n",
        "el": "Άρθρο 52 Σε περίπτωση ακύρωσης οφείλεται το 80 % του μισθώματος.\n",
        "zh": "第五十二条 取消预订须支付租金的百分之八十。\n",
    }[script]
    return {"status": "read", "format": "Word document", "text": line * (characters // len(line))}


def _offload_documents(tmp_path: Path, *, room: int, results: list[dict[str, object]]):
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "session"),
        workspace_root=tmp_path,
        threshold_chars=6000,
        preview_chars=2000,
        document_room=lambda: room,
    )

    def shown(step: int, number: int, result: dict[str, object]):
        content = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        return offloader.maybe_offload(
            tool_name="document_operation",
            tool_call_id=f"call-{step}-{number}",
            step=step,
            result=result,
            content_json=content,
        )

    offloader.start_round()
    first = [shown(1, number, result) for number, result in enumerate(results)]
    offloader.start_round()
    return first, shown(1, 99, results[-1])


@pytest.mark.parametrize("script", ["de", "el", "zh"])
def test_a_document_reaches_the_model_whole(tmp_path: Path, script: str) -> None:
    contract = _contract(script, 30_000)
    (shown,), _again = _offload_documents(tmp_path, room=125_000, results=[contract])
    assert shown.offloaded is False
    assert json.loads(shown.content_for_message) == contract


@pytest.mark.parametrize(("characters", "stored"), [(9_000, False), (90_000, True)])
def test_a_check_is_shown_as_it_shortened_itself(
    tmp_path: Path, characters: int, stored: bool
) -> None:
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "session"),
        workspace_root=tmp_path,
        threshold_chars=6000,
        preview_chars=2000,
        document_room=lambda: 125_000,
    )
    result = {"status": "failed", "summary": "Σφάλμα " * (characters // 7)}
    content = json.dumps(result, ensure_ascii=False)
    shown = offloader.maybe_offload(
        tool_name="verify_run", tool_call_id="c", step=1, result=result, content_json=content
    )
    assert shown.offloaded is stored
    assert stored or shown.content_for_message == content


@pytest.mark.parametrize("word", ["error: missing ;", "σφάλμα: λείπει ;", "エラー"])
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("exit_code", [0, 2])
def test_a_long_command_output_is_shown_with_its_end(
    tmp_path: Path, word: str, stream: str, exit_code: int
) -> None:
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "session"),
        workspace_root=tmp_path,
        threshold_chars=6000,
        preview_chars=2000,
    )
    printed = "first line\n" + "compiling a module\n" * 900 + word + "\n"
    result = {"exit_code": exit_code, "stdout": "", "stderr": "", stream: printed}
    content = json.dumps(result, ensure_ascii=False)
    stub = json.loads(
        offloader.maybe_offload(
            tool_name="shell_run", tool_call_id="c", step=1, result=result, content_json=content
        ).content_for_message
    )
    preview = json.loads(stub["preview"])
    assert preview[stream].startswith("first line\n")
    assert preview[stream].endswith(word + "\n")
    assert preview["exit_code"] == exit_code
    assert stub["content_truncated"] is True and stub["artifact_saved"] is True
    assert len(stub["preview"]) < 5000


def test_documents_read_together_share_the_room_and_the_next_round_has_it_again(
    tmp_path: Path,
) -> None:
    contract = _contract("el", 20_000)
    shown, again = _offload_documents(tmp_path, room=60_000, results=[contract, contract])
    assert [one.offloaded for one in shown] == [False, True]
    assert again.offloaded is False


def test_what_a_change_to_a_document_reports_is_still_shortened(tmp_path: Path) -> None:
    edited = {**_contract("de", 30_000), "status": "edited"}
    (shown,), _again = _offload_documents(tmp_path, room=125_000, results=[edited])
    assert shown.offloaded is True


def test_a_chat_gives_documents_a_share_of_its_models_window(tmp_path: Path) -> None:
    cfg = AppConfig(model="gpt-5-nano")
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="readonly",
        yes=False,
        max_steps=1,
        no_log=False,
        api_key_override="test-key",
        enable_compaction=False,
        enable_tool_output_offload=True,
        enable_conversation_summarization=False,
    )
    try:
        contract = _contract("el", 40_000)
        shown = session.tool_output_offloader.maybe_offload(
            tool_name="document_operation",
            tool_call_id="call-1",
            step=1,
            result=contract,
            content_json=json.dumps(contract, ensure_ascii=False),
        )
        assert json.loads(shown.content_for_message) == contract
    finally:
        session.close()


def test_the_latest_saved_pages_stay_in_the_history_while_there_is_room(tmp_path: Path) -> None:
    layout = SessionArtifactLayout(filesystem_root=tmp_path / "session")
    pages, history = [], []
    for number in range(3):
        saved = layout.artifact_fs_path("tool_outputs", f"page{number}.txt")
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(f"Σελίδα {number}: " + "τιμή " * 2_000, encoding="utf-8")
        page = session_artifact_read(
            artifact_layout=layout, locator=layout.locator_for_path(saved), max_bytes=40_000
        )
        pages.append(json.dumps(page, ensure_ascii=False))
        call = {"id": f"read-{number}", "function": {"name": "session_artifact_read"}}
        history += [
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": f"read-{number}", "content": pages[-1]},
        ]
    question = {"role": "user", "content": "Τι έγραφε;"}

    def seen(room: int) -> list[bool]:
        offloader = ToolOutputOffloader(
            artifact_layout=layout,
            workspace_root=tmp_path,
            threshold_chars=6000,
            preview_chars=2000,
            document_room=lambda: room,
        )
        shown = offloader.project_completed_artifact_reads(
            [*history, question], current_user_message=question
        )
        return [
            message["content"] == page for message, page in zip(shown[1::2], pages, strict=False)
        ]

    size = len(pages[0].encode("utf-8"))
    assert seen(3 * size + 10) == [True, True, True]
    assert seen(2 * size + 10) == [False, True, True]
    assert seen(0) == [False, False, False]


def test_the_accounts_limit_holds_for_documents_and_saved_pages(tmp_path: Path) -> None:
    model = "claude-haiku-5-5"
    line = "Άρθρο 52 Σε περίπτωση ακύρωσης οφείλεται το 80 % του μισθώματος.\n"
    (tmp_path / "long.txt").write_text(line * 4_000, encoding="utf-8")
    session = create_session(
        cfg=AppConfig(model=model),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=1,
        no_log=False,
        api_key_override="test-key",
        session_log_dir_override=tmp_path / "runtime" / "sessions",
        enable_compaction=False,
        enable_tool_output_offload=True,
        enable_conversation_summarization=False,
    )

    def read() -> tuple[str, bool]:
        result = session.tools["document_operation"].run({"action": "read", "source": "long.txt"})
        content = json.dumps(result, ensure_ascii=False)
        shown = session.tool_output_offloader.maybe_offload(
            tool_name="document_operation",
            tool_call_id="call-1",
            step=1,
            result=result,
            content_json=content,
        )
        return content, shown.offloaded

    def together() -> int:
        session.tool_output_offloader.start_round()
        return [read()[1] for _ in range(6)].count(False)

    try:
        before = session.model_window()
        part, _ = read()
        bind_plan_limits(session, {model: 50_000}, None)
        # The account's limit is known only after the session and its tools were made.
        assert session.model_window() < 50_000 < before
        smaller, _ = read()
        assert len(smaller) < len(part) / 2
        whole = together()
        assert 0 < whole < 6
        assert whole * len(smaller.encode("utf-8")) < session.model_window()

        saved = session.store.session_artifact_layout.artifact_fs_path("tool_outputs", "page.txt")
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(line * 4_000, encoding="utf-8")
        locator = session.store.session_artifact_layout.locator_for_path(saved)
        page = session.tools["session_artifact_read"].run(
            {"locator": locator, "max_bytes": 400_000}
        )
        assert len(page["content"].encode("utf-8")) < session.model_window()
    finally:
        session.close()


@pytest.mark.parametrize("script", ["de", "el", "zh"])
def test_documents_of_earlier_turns_leave_room_for_the_rest_of_the_chat(
    tmp_path: Path, script: str
) -> None:
    contents, history = [], [{"role": "user", "content": "Mein Auto: ΙΚΡ 4821"}]
    for number in range(4):
        part = {**_contract(script, 20_000), "source": f"{number}.pdf", "next_pages": "18-112"}
        contents.append(json.dumps(part, ensure_ascii=False))
        call = {"id": f"read-{number}", "function": {"name": "document_operation"}}
        history += [
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": f"read-{number}", "content": contents[-1]},
        ]
    question = {"role": "user", "content": "…?"}
    size = len(contents[0].encode("utf-8"))

    def shown(room: int, current=question) -> list[dict[str, object]]:
        offloader = ToolOutputOffloader(
            artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "session"),
            workspace_root=tmp_path,
            threshold_chars=6000,
            preview_chars=2000,
            document_room=lambda: room,
        )
        return offloader.project_completed_artifact_reads(
            [*history, question], current_user_message=current
        )

    assert shown(5 * size) == [*history, question]
    kept = shown(2 * size + 10)
    assert [message == before for message, before in zip(kept, history, strict=False)] == [
        *[True, True, False, True, False],
        *[True, True, True, True],
    ]
    note = json.loads(kept[2]["content"])
    assert note["source"] == "0.pdf" and note["next_pages"] == "18-112"
    assert "text" not in note and "still holds" in note["left_out"]
    # What the running turn reads is never taken away from it.
    assert shown(0, current=history[0]) == [*history, question]
