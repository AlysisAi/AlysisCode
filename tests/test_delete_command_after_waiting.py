"""A yes to a command that deletes is about the files as they were when the question was shown."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_one_card_for_a_new_outside_file import _Chat, _Person

from alysis_code.agent.errors import AgentRuntimeError

if os.name == "nt":
    DELETE, DELETE_TEXTS = "del {}", "del *.txt"
    # `rd /s /q` is refused outside the sandbox, and without `/q` it asks in the terminal.
    DELETE_FOLDER = 'powershell -NoProfile -Command "Remove-Item -Recurse παλιά"'
else:
    DELETE, DELETE_TEXTS, DELETE_FOLDER = "rm {}", "rm *.txt", "rm -r παλιά"


@pytest.fixture
def chat(tmp_path, monkeypatch) -> _Chat:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    (chat.root / "σημείωση.txt").write_text("παλιό", encoding="utf-8")
    (chat.root / "b.txt").write_text("b", encoding="utf-8")
    (chat.root / "παλιά").mkdir()
    return chat


def _replace(path: Path) -> None:
    new = path.with_suffix(".new")
    new.write_text("παλιό", encoding="utf-8")
    os.replace(new, path)


@pytest.mark.parametrize(
    ("command", "meanwhile"),
    [
        (
            DELETE.format("σημείωση.txt b.txt"),
            lambda root: (root / "σημείωση.txt").write_text("η δουλειά μου", encoding="utf-8"),
        ),
        (DELETE.format("σημείωση.txt"), lambda root: _replace(root / "σημείωση.txt")),
        (DELETE_TEXTS, lambda root: (root / "νέο.txt").write_text("new", encoding="utf-8")),
    ],
    ids=["changed", "replaced", "added to what the pattern names"],
)
def test_what_changed_while_the_card_was_open_is_not_deleted(chat, command, meanwhile) -> None:
    chat.person.during = lambda: meanwhile(chat.root)
    with pytest.raises(AgentRuntimeError, match="Nothing was deleted: .*txt was changed") as error:
        chat.tools["shell_run"].run({"cmd": command})
    assert error.value.result_payload["dispatch_state"] == "not_dispatched"
    assert (chat.root / "σημείωση.txt").exists() and (chat.root / "b.txt").exists()

    # Asked again about what is there now, the same command runs.
    chat.tools["shell_run"].run({"cmd": command})
    assert not (chat.root / "σημείωση.txt").exists()
    assert len(chat.person.requests) == 2


@pytest.mark.parametrize(
    ("command", "meanwhile"),
    [
        (DELETE.format("b.txt"), lambda root: (root / "other.txt").write_text("x")),
        (DELETE_TEXTS, lambda root: (root / "b.txt").unlink()),
        # The card named the folder with everything in it; programs write in such folders.
        (DELETE_FOLDER, lambda root: (root / "παλιά" / "server.log").write_text("line")),
    ],
    ids=["another file", "one is gone already", "inside a folder that goes"],
)
def test_what_the_answer_covers_is_deleted_without_a_second_question(
    chat, command, meanwhile
) -> None:
    chat.person.during = lambda: meanwhile(chat.root)
    chat.tools["shell_run"].run({"cmd": command})
    assert len(chat.person.requests) == 1
    assert not (chat.root / ("παλιά" if command == DELETE_FOLDER else "b.txt")).exists()
