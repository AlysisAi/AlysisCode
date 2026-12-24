from __future__ import annotations

from pathlib import Path

import pytest

from alysis_code.config import AppConfig, set_config_value
from alysis_code.session_store import resolve_sessions_dir


def test_a_log_folder_under_the_home_folder_is_found_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    cfg = set_config_value(AppConfig(), "session_log_dir", "~/alysis-logs")

    assert resolve_sessions_dir(cfg) == tmp_path / "alysis-logs"
