"""A folder a person opens in the app may hold any number of files."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import alysis_code.workspace_binding as workspace_binding_mod
from alysis_code.config import AppConfig
from alysis_code.ide import stdio_bridge
from alysis_code.ide.management_common import _workspace_root_from_params
from alysis_code.ide.protocol import ProtocolError
from alysis_code.ide.stdio_bridge import StdioBridge

NAMES = ("Τιμολόγια 2026", "Documents", "Desktop", "Downloads", "請求書")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "users" / "person"
    home.mkdir(parents=True)
    monkeypatch.setattr(workspace_binding_mod, "_home_directory", lambda: home.resolve())
    return home


def _fill(folder: Path, count: int = 40) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(count):
        (folder / f"τιμολόγιο {number}.pdf").write_bytes(b"%PDF-1.4\n")
    return folder


@pytest.mark.parametrize("name", NAMES)
def test_a_crowded_folder_the_host_names_is_opened(home: Path, name: str) -> None:
    folder = _fill(home / name)

    binding = stdio_bridge._resolve_workspace(folder, request_id="chat")
    root = _workspace_root_from_params(
        {"workspace": os.fspath(folder)}, request_id="plugins", required=True
    )

    assert binding.workspace_context.workspace_root == folder.resolve()
    assert root == folder.resolve()


def test_a_folder_stays_open_while_it_fills_up(home: Path) -> None:
    folder = home / "task"
    folder.mkdir()
    for count in (0, 11, 12, 300):
        _fill(folder, count)
        assert stdio_bridge._resolve_workspace(folder, request_id="chat")


@pytest.mark.parametrize("place", [".", ".."])
def test_the_home_folder_and_what_holds_it_stay_guarded(home: Path, place: str) -> None:
    folder = _fill(home / place)

    with pytest.raises(ProtocolError) as chat:
        stdio_bridge._resolve_workspace(folder, request_id="chat")
    with pytest.raises(ProtocolError) as plugins:
        _workspace_root_from_params(
            {"workspace": os.fspath(folder)}, request_id="plugins", required=True
        )

    assert chat.value.code == "workspace_rejected"
    assert plugins.value.code == "workspace_binding_error"


def test_the_root_of_the_disk_stays_blocked(home: Path) -> None:
    with pytest.raises(ProtocolError) as refused:
        stdio_bridge._resolve_workspace(Path(os.path.abspath(os.sep)), request_id="chat")

    assert refused.value.code == "workspace_rejected"


def test_the_folder_a_command_happened_to_start_in_is_still_a_guess(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(_fill(home / "Documents"))

    with pytest.raises(ProtocolError):
        _workspace_root_from_params({}, request_id="plugins", required=False)


def test_a_chat_starts_in_a_crowded_folder(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _fill(home / "Τιμολόγια")
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: AppConfig(model="test-model"))
    opened: list[Any] = []

    def create(**kwargs: Any) -> Any:
        opened.append(SimpleNamespace(**kwargs))
        raise RuntimeError("far enough")

    out = io.StringIO()
    StdioBridge(stdout=out, create_session_fn=create).process_line(
        json.dumps(
            {
                "id": "chat",
                "protocol_version": "1",
                "method": "session.create",
                "params": {"workspace": os.fspath(folder), "mode": "readonly"},
            }
        )
        + "\n"
    )

    assert opened, out.getvalue()
