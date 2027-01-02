"""A path with ``..`` outside the project is judged and shown as the real place it leads to."""

import json
import os

import pytest
from pypdf import PdfWriter
from test_full_access_outside_files import _tools
from test_full_access_outside_files import place as _place
from test_one_card_for_a_new_outside_file import _Chat, _Person

from alysis_code.agent.errors import AgentRuntimeError, ApprovalDeclinedError

place = _place


def _shown(person) -> str:
    return "\n".join(str(card) for card in person.requests)


def test_the_file_tools_reach_the_folder_next_door_and_the_card_names_it(
    tmp_path, monkeypatch
) -> None:
    person = _Person()
    chat = _Chat(tmp_path, monkeypatch, person)
    target = chat.outside / "Αναφορά.txt"

    chat.write("../Έγγραφα/Αναφορά.txt")
    assert "Πρώτη γραμμή" in chat.read("../Έγγραφα/Αναφορά.txt")["content"]
    chat.edit(chat.outside / ".." / "Έγγραφα" / "Αναφορά.txt", "Πρώτη", "Zweite")
    assert "Zweite" in target.read_text(encoding="utf-8")
    listed = chat.tools["fs_list"].run({"root_path": "../Έγγραφα"})
    assert target.name in json.dumps(listed, ensure_ascii=False)
    found = chat.tools["search_rg"].run({"root_path": "../Έγγραφα", "pattern": "Zweite"})
    assert target.name in json.dumps(found, ensure_ascii=False)
    chat.tools["fs_delete"].run({"path": "../Έγγραφα/Αναφορά.txt"})
    assert not target.exists()

    assert str(target) in person.requests[0].files
    assert ".." not in _shown(person)


def test_no_on_the_card_changes_nothing(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person(allow=lambda request: False))
    with pytest.raises(ApprovalDeclinedError):
        chat.write("../Έγγραφα/x.txt")
    assert not list(chat.outside.iterdir()) and len(chat.person.requests) == 1


@pytest.mark.skipif(os.name == "nt", reason="Links need a privilege on Windows")
def test_a_step_up_behind_a_link_is_shown_as_the_place_it_really_leads_to(
    tmp_path, monkeypatch
) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    (chat.outside / "sub").mkdir()
    (chat.outside / "x.txt").write_text("δικό του", encoding="utf-8")
    (chat.root / "link").symlink_to(chat.outside / "sub")

    assert chat.read("link/../x.txt")["content"].strip().endswith("δικό του")
    assert str(chat.outside / "x.txt") in chat.person.requests[0].files
    assert ".." not in _shown(chat.person)


def test_a_folder_that_stays_closed_is_closed_by_a_detour_too(place, tmp_path) -> None:
    root, outside, home = place
    (outside / ".git").mkdir()
    (outside / ".git" / "config").write_text("x", encoding="utf-8")
    tools, _ = _tools(root, tmp_path)
    for path in ("../Λογιστικά 2026/.git/config", "../private-data/chat.json"):
        with pytest.raises(AgentRuntimeError):
            tools["fs_read"].run({"path": path})


@pytest.mark.parametrize("path", ["../Λογιστικά 2026/a.txt", "../Λογιστικά 2026/b/../a.txt"])
def test_a_rule_reads_the_real_path(place, tmp_path, path) -> None:
    root, outside, _ = place
    (outside / "b").mkdir()
    (outside / "a.txt").write_text("ένα", encoding="utf-8")
    seen: list[str] = []

    def standing(request):
        seen.extend(request.files)

    tools, surface = _tools(root, tmp_path)
    surface.standing_approval = standing
    assert "ένα" in json.dumps(tools["fs_read"].run({"path": path}), ensure_ascii=False)
    assert str(outside / "a.txt") in seen and not any(".." in name for name in seen)


def test_what_is_read_or_copied_from_next_door_works_for_documents_too(place, tmp_path) -> None:
    root, outside, _ = place
    (outside / "a.txt").write_text("ένα", encoding="utf-8")
    tools, _ = _tools(root, tmp_path)
    tools["fs_copy"].run(
        {"source_path": "../Λογιστικά 2026/a.txt", "destination_path": "sub/../b.txt"}
    )
    assert (root / "b.txt").read_text(encoding="utf-8") == "ένα"
    pdf = PdfWriter()
    pdf.add_blank_page(100, 100)
    pdf.write(outside / "x.pdf")
    made = tools["document_operation"].run({"action": "read", "source": "../Λογιστικά 2026/x.pdf"})
    assert "x.pdf" in json.dumps(made, ensure_ascii=False)
