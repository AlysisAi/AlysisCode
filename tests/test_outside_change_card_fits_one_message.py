"""A long change outside the project takes the two questions it always took, not one the app can't take."""

from __future__ import annotations

import pytest
from test_one_card_for_a_new_outside_file import _Chat, _Person

from alysis_code.ide.approval_binding import build_approval_binding
from alysis_code.ide.protocol import dumps_message
from alysis_code.ide.stdio_bridge import PendingApprovalRecord, _approval_prompt_event

# The app stops an engine that sends a longer line (electron/runtime/ideBridgeProtocol.ts).
LONGEST_LINE = 1024 * 1024
LINE = "Παράγραφος με το κείμενο της αναφοράς\n"
ROWS = '{"rows":[' + ",".join(f'{{"id":{row},"name":"item"}}' for row in range(14_000))


def _line(root, request) -> int:
    """How long the line is in which the engine sends this question."""
    binding = build_approval_binding(
        request,
        project_root=root,
        runtime_fingerprint="",
        mode="review",
        allow_for_session_supported=False,
    )
    pending = PendingApprovalRecord(
        approval_id="card",
        session_id="chat",
        kind=request.kind,
        reason=request.reason,
        preview=request.preview,
        files=request.files,
        command=request.command,
        metadata=request.metadata,
        scope=None,
        scope_key=None,
        allow_for_session_supported=False,
        allow_for_session_warning=None,
        expires_at=None,
        deadline=0.0,
        binding=binding,
    )
    event = _approval_prompt_event(pending)
    return len(dumps_message({"type": "prompt_for_input", "payload": event.payload}))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(f'{ROWS}],"price":900}}\n', f'{ROWS}],"price":1200}}\n', id="one long line"),
        pytest.param(LINE * 800, LINE.upper() * 800, id="every line"),
        # A change that a card can show, in a file so long that the step's own text fills the message.
        pytest.param(LINE * 2_150, LINE.upper() * 240 + LINE * 1_910, id="some lines of many"),
        pytest.param(None, LINE * 1_500, id="a new file"),
    ],
)
def test_a_change_too_long_for_one_message_keeps_its_two_questions(
    tmp_path, monkeypatch, old, new
) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    path = chat.outside / "Αναφορά.json"
    if old is not None:
        path.write_text(old, encoding="utf-8")
        chat.read(path)
        chat.person.requests.clear()
    if old is not None and old.startswith(ROWS):
        chat.edit(path, '"price":900', '"price":1200')
        step = "fs_edit"
    else:
        chat.write(path, new)
        step = "fs_write"

    assert path.read_text(encoding="utf-8") == new
    assert max(_line(chat.root, request) for request in chat.person.requests) < LONGEST_LINE
    assert chat.person.kinds == ["sandbox_access", step]
    assert all("includes_change" not in request.metadata for request in chat.person.requests)


def test_a_change_that_a_card_showed_whole_before_takes_one(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    path = chat.outside / "😀.txt"
    # The signs that take the most room in a message.
    path.write_text("😀" * 9_900, encoding="utf-8")
    chat.read(path)
    chat.person.requests.clear()
    chat.edit(path, "😀" * 9_900, "😎" * 9_900)
    assert chat.person.kinds == ["sandbox_access"]
    assert _line(chat.root, chat.person.requests[0]) < LONGEST_LINE
