""" "Ask first" asks once about deleting files outside the project, and allows no more than before."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_one_card_for_a_new_outside_file import _Chat, _Person

from alysis_code.agent.errors import AgentRuntimeError, ApprovalDeclinedError
from alysis_code.surface import StandingApproval


def _chat(tmp_path, monkeypatch, person: _Person | None = None, **options) -> _Chat:
    return _Chat(tmp_path, monkeypatch, person or _Person(), **options)


def _file(chat: _Chat, name: str, text: str = "κείμενο\n") -> Path:
    path = chat.outside / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _delete(chat: _Chat, *paths: Path):
    named = {"path": str(paths[0])} if len(paths) == 1 else {"paths": [str(p) for p in paths]}
    return chat.tools["fs_delete"].run(named)


@pytest.mark.parametrize(
    "names", [["note3.txt"], ["Σημείωση.txt"], ["a.txt", "Größe.txt", "旧/報告.txt"]]
)
def test_deleting_takes_one_card_that_names_every_file(tmp_path, monkeypatch, names) -> None:
    chat = _chat(tmp_path, monkeypatch)
    kept = _file(chat, "stays.txt")
    paths = [_file(chat, name) for name in names]
    _delete(chat, *paths)

    assert not any(path.exists() for path in paths) and kept.exists()
    [card] = chat.person.requests
    assert card.kind == "sandbox_access"
    assert card.metadata["deletes"]["files"] == [str(path) for path in paths]
    assert card.metadata["deletes"]["count"] == len(paths)
    assert card.reason.startswith("Deletes ")
    assert all(str(path) in card.files for path in paths)
    assert f"change files in: {chat.outside}" in card.reason
    assert card.metadata["allow_for_session_disabled"] is True


def test_many_files_with_long_names_still_take_one_card(tmp_path, monkeypatch) -> None:
    chat = _chat(tmp_path, monkeypatch)
    files = [_file(chat, f"Τιμολόγιο πελάτη αριθμός {number}.txt") for number in range(150)]
    _delete(chat, *files)
    [card] = chat.person.requests
    assert not any(path.exists() for path in files)
    assert {str(path) for path in files} <= set(card.files)


def test_deny_deletes_nothing(tmp_path, monkeypatch) -> None:
    chat = _chat(tmp_path, monkeypatch, _Person(allow=lambda request: False))
    path = _file(chat, "note.txt")
    with pytest.raises(ApprovalDeclinedError):
        _delete(chat, path)
    assert path.exists() and len(chat.person.requests) == 1


def test_the_answer_covers_one_call(tmp_path, monkeypatch) -> None:
    chat = _chat(tmp_path, monkeypatch)
    first, second = _file(chat, "a.txt"), _file(chat, "b.txt")
    _delete(chat, first)
    _delete(chat, second)
    # The same name again is another file.
    _delete(chat, _file(chat, "a.txt"))
    assert chat.person.kinds == ["sandbox_access"] * 3


@pytest.mark.parametrize("what", ["changed", "replaced"])
def test_a_file_that_changes_while_the_card_is_open_is_asked_about(
    tmp_path, monkeypatch, what
) -> None:
    person = _Person(allow=lambda request: request.kind == "sandbox_access")
    chat = _chat(tmp_path, monkeypatch, person)
    path, other = _file(chat, "a.txt"), _file(chat, "b.txt")

    def meanwhile() -> None:
        if what == "changed":
            path.write_text("work of the last minute\n")
        else:
            new = _file(chat, "new.txt")
            os.replace(new, path)

    person.during = meanwhile
    with pytest.raises(ApprovalDeclinedError):
        _delete(chat, path, other)
    assert person.kinds == ["sandbox_access", "fs_delete"]
    assert path.exists() and other.exists()


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links")
def test_a_link_never_turns_the_answer_into_another_file(tmp_path, monkeypatch) -> None:
    chat = _chat(tmp_path, monkeypatch, _Person(allow=lambda r: r.kind == "sandbox_access"))
    path, target = _file(chat, "a.txt"), _file(chat, "target.txt")

    def swap() -> None:
        path.unlink()
        path.symlink_to(target)

    chat.person.during = swap
    with pytest.raises(AgentRuntimeError):
        _delete(chat, path)
    assert target.exists() and path.is_symlink()


@pytest.mark.parametrize("name", [".env", "id_rsa"])
def test_a_file_with_passwords_keeps_its_own_question(tmp_path, monkeypatch, name) -> None:
    chat = _chat(tmp_path, monkeypatch)
    _delete(chat, _file(chat, "a.txt"), _file(chat, name))
    assert chat.person.kinds == ["sandbox_access", "fs_delete", "fs_delete"]


@pytest.mark.parametrize("outcome", ["allow", "ask_person", "deny"])
@pytest.mark.parametrize("kind", ["sandbox_access", "fs_delete"])
def test_a_rule_about_either_kind_decides_what_it_decided_before(
    tmp_path, monkeypatch, kind, outcome
) -> None:
    person = _Person(rule=lambda r: StandingApproval(outcome, "rule") if r.kind == kind else None)
    chat = _chat(tmp_path, monkeypatch, person)
    path = _file(chat, "a.txt")
    if outcome == "deny":
        with pytest.raises(AgentRuntimeError):
            _delete(chat, path)
        assert path.exists()
        assert person.kinds == ([] if kind == "sandbox_access" else ["sandbox_access"])
    else:
        _delete(chat, path)
        assert person.kinds == ["sandbox_access", "fs_delete"]


def test_a_rule_that_starts_while_the_card_is_open_still_counts(tmp_path, monkeypatch) -> None:
    rules = []
    person = _Person(rule=lambda r: rules[0] if rules and r.kind == "fs_delete" else None)
    chat = _chat(tmp_path, monkeypatch, person)
    path = _file(chat, "a.txt")
    person.during = lambda: rules.append(StandingApproval("deny", "rule"))
    with pytest.raises(AgentRuntimeError):
        _delete(chat, path)
    assert path.exists()


def test_a_file_in_the_project_is_asked_about_as_before(tmp_path, monkeypatch) -> None:
    chat = _chat(tmp_path, monkeypatch)
    path = chat.root / "a.txt"
    path.write_text("x")
    _delete(chat, path)
    assert chat.person.kinds == ["fs_delete"]


def test_a_changed_outside_file_still_asks_for_folder_and_change(tmp_path, monkeypatch) -> None:
    chat = _chat(tmp_path, monkeypatch)
    chat.edit(_file(chat, "a.txt"), "κείμενο", "neu")
    assert chat.person.kinds == ["sandbox_access", "fs_edit"]
