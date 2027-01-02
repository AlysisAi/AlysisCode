"""What a chat stores outside its log holds no secrets the chat itself would hide."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from alysis_code.compaction.tool_output_offload import OffloadResult, ToolOutputOffloader
from alysis_code.ide.protocol import REDACTED_VALUE, redact_secrets
from alysis_code.message_redaction import HIDDEN_IN_COPY
from alysis_code.session_artifacts import SessionArtifactLayout
from alysis_code.tools.artifacts import session_artifact_read

# In pieces, so that no scan for keys stops at this file.
KEYS = {
    "openai": "sk-proj-aB3dE5gH7jK9mN1pQ3rS5tU7",
    "github": "ghp_" + "R4nd0mLettersForThisTest0nly1234567",
    "amazon": "AKIA" + "IOSFODNN7EXAMPLE",
}


def _store(tmp_path: Path, result: Any, *, tool: str = "shell_run") -> tuple[OffloadResult, Path]:
    root = tmp_path / "session"
    root.mkdir()
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=root),
        workspace_root=None,
        threshold_chars=200,
        preview_chars=50,
    )
    saved = offloader.maybe_offload(
        tool_name=tool,
        tool_call_id="call",
        step=1,
        result=result,
        content_json=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
    )
    assert saved.offloaded, saved.error
    return saved, root


@pytest.mark.parametrize("key", KEYS.values(), ids=KEYS)
def test_a_stored_result_holds_no_key_and_keeps_the_rest(tmp_path: Path, key: str) -> None:
    lines = "Γραμμή με κείμενο\n" * 20
    result = {"exit_code": 0, "stdout": f"{lines}{key}\nπαραγγελία 100200300\n{lines}"}
    saved, _ = _store(tmp_path, result)

    stored = Path(str(saved.artifact_fs_path)).read_text(encoding="utf-8")
    assert key not in stored
    kept = json.loads(json.loads(stored)["content_json"])
    assert kept == {**result, "stdout": result["stdout"].replace(key, REDACTED_VALUE)}
    # The model must not write the mark back into a file as if it stood there.
    assert HIDDEN_IN_COPY in json.loads(saved.content_for_message)["full_output"]


@pytest.mark.parametrize("key", KEYS.values(), ids=KEYS)
def test_no_page_of_a_stored_result_shows_a_part_of_a_key(tmp_path: Path, key: str) -> None:
    result = {"exit_code": 0, "stdout": "αρχή\n" * 40 + f"API_KEY={key}\n" + "τέλος\n" * 40}
    saved, root = _store(tmp_path, result)
    layout = SessionArtifactLayout(filesystem_root=root)

    for offset in range(200, 700):
        page = session_artifact_read(
            artifact_layout=layout,
            locator=str(saved.artifact_locator),
            offset=offset,
            max_bytes=300,
        )
        assert key[-8:] not in page["content"]


def test_a_value_under_a_secret_name_is_not_stored(tmp_path: Path) -> None:
    result = {
        "entries": [{"password": "Καλοκαίρι 2026", "max_tokens": 4096, "name": "Μαρία"}],
        "text": "κείμενο " * 60,
    }
    saved, _ = _store(tmp_path, result, tool="lookup")
    stored = json.loads(Path(str(saved.artifact_fs_path)).read_text(encoding="utf-8"))
    entry = json.loads(stored["content_json"])["entries"][0]
    assert entry == {"password": REDACTED_VALUE, "max_tokens": 4096, "name": "Μαρία"}


def test_a_stored_result_without_secrets_is_stored_as_it_was(tmp_path: Path) -> None:
    result = {"content": "def read(token: str) -> None:\n    # σχόλιο 3f786850e387\n" * 20}
    saved, _ = _store(tmp_path, result, tool="lookup")
    stored = json.loads(Path(str(saved.artifact_fs_path)).read_text(encoding="utf-8"))
    assert json.loads(stored["content_json"]) == result
    assert redact_secrets(stored["content_json"]) == stored["content_json"]
    assert REDACTED_VALUE not in saved.content_for_message
