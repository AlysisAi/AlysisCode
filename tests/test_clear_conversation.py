"""A cleared conversation starts over completely, whichever surface cleared it."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console
from test_batching_guidance_delivery import (
    _isolated_offline_environment as _isolated_offline_environment,
)
from test_ide_stdio_bridge import _send_bridge_request
from test_read_ledger_compaction_lifecycle import _final, _RecordingClient
from test_read_ledger_delivery_boundary import _read, _response, _session

from alysis_code import cli as cli_mod
from alysis_code.agent.plan_tool import PLAN_TOOL_ENV, PLAN_TOOL_NAME
from alysis_code.cli_impl.chat.loop import _handle_chat_command_impl
from alysis_code.cli_impl.commands.chat_resume_helpers import _load_chat_resume_messages
from alysis_code.ide import stdio_bridge

NOTES = "Ποτίζω τον κήπο κάθε Τρίτη.\n" * 20


@pytest.mark.parametrize("surface", ["terminal", "app"])
def test_a_cleared_chat_starts_over_with_its_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    monkeypatch.setenv(PLAN_TOOL_ENV, "on")
    client = _RecordingClient(
        [_response(_read("before", {"path": "σημειώσεις.txt"})), _final(), _final()]
    )
    session = _session(tmp_path, monkeypatch, client)
    (session.root / "σημειώσεις.txt").write_bytes(NOTES.encode("utf-8"))
    session.tools[PLAN_TOOL_NAME].run({"items": [{"text": "Αγόρασε λίπασμα"}]})
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: session.cfg)
    out = io.StringIO()
    bridge = stdio_bridge.StdioBridge(stdout=out, create_session_fn=lambda **_: session)
    try:
        assert session.run_turn("Με λένε Μαρία. Διάβασε τις σημειώσεις.") == 0
        # The context parts are written anew, so compare how each one begins.
        prefix = len(session.startup_messages)
        instructions = [(m["role"], m["content"][:20]) for m in client.requests[0][:prefix]]
        if surface == "terminal":
            _handle_chat_command_impl(
                cli_mod,
                input_text="/clear",
                root=session.root,
                session=session,
                pending_images=[],
                console=Console(file=io.StringIO(), force_terminal=False),
            )
        else:
            created = _send_bridge_request(
                bridge, out, "session.create", {"workspace": str(session.root), "mode": "auto"}
            )
            reply = _send_bridge_request(
                bridge, out, "session.clear", {"session_id": created["result"]["session_id"]}
            )
            assert reply["result"]["cleared"] is True
        assert session.run_turn("Τι ξέρεις για μένα;") == 0

        request = client.requests[-1]
        assert [(m["role"], m["content"][:20]) for m in request[:prefix]] == instructions
        text = json.dumps(request, ensure_ascii=False)
        assert "Μαρία" not in text and "Ποτίζω" not in text and "λίπασμα" not in text
        assert not session.plan_wiring.store.state.items
        # Its text is gone from the conversation, so the file can be read again.
        reread = session.tools["fs_read"].run({"path": "σημειώσεις.txt"})
        assert reread["content"] == NOTES
        # A reopened chat does not bring the cleared part back.
        saved = json.dumps(_load_chat_resume_messages(session.store.path), ensure_ascii=False)
        assert "Μαρία" not in saved and "Τι ξέρεις" in saved
    finally:
        session.close()
