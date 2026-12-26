"""Half a character in a conversation (a lone surrogate) does not stop it.

One comes from a file name in an older encoding, and from a provider that cuts an emoji in two.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_output_limit_protocols import _compat, _completion, _session

from alysis_code.cli_impl.commands.chat_resume_helpers import _load_chat_resume_messages


def _answering(texts: list[str]) -> tuple[Any, list[dict[str, Any]]]:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        reply = _completion(finish_reason="stop", content=texts.pop(0), completion_tokens=2)
        # A provider sends half an emoji as an escape in its JSON.
        return httpx.Response(200, content=json.dumps(reply).encode("ascii"))

    return _compat(handler), requests


def test_a_file_name_in_an_older_encoding_does_not_stop_a_chat(tmp_path: Path) -> None:
    try:
        with open(os.fsencode(tmp_path) + b"/caf\xe9.txt", "wb") as file:
            file.write(b"menu")
    except OSError:
        pytest.skip("this file system only takes names in UTF-8")
    client, requests = _answering(["Hello."])
    session = _session(tmp_path)
    session.stream = False
    session.client = client
    try:
        assert session.run_turn("Hello") == 0
    finally:
        session.close()

    assert any("caf" in str(message.get("content")) for message in requests[0]["messages"])


def test_a_chat_goes_on_after_a_reply_with_half_an_emoji(tmp_path: Path) -> None:
    client, requests = _answering(["Hello \ud83d there", "Still here.", "Here again."])
    session = _session(tmp_path)
    session.stream = False
    session.client = client
    try:
        assert session.run_turn("Hello") == 0
        assert session.run_turn("And now?") == 0
    finally:
        session.close()
    client.chat(messages=_load_chat_resume_messages(session.store.path))

    replies = [m["content"] for m in requests[2]["messages"] if m["role"] == "assistant"]
    assert len(replies) == 2 and replies[0].startswith("Hello ")
