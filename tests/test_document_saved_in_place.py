"""Changing a document needs no working copies: it is saved in place, or again under its name."""

import hashlib
import json
import os
import stat

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from pptx import Presentation

from alysis_code.agent.tools_assembly import AgentRuntimeError
from alysis_code.tools import fs
from tests.test_document_operations import Surface, tools_for


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def word(path, text):
    document = Document()
    document.add_paragraph(text)
    document.save(path)


def change_of(tool, path):
    """A spec that writes «Νέο κείμενο» or 42 into the file, and what reads it back."""
    inspected = tool.run({"action": "inspect", "source": path.name})
    spec = {"expected_source_sha256": inspected["source_sha256"]}
    if path.suffix == ".xlsx":
        spec["changes"] = [{"sheet": "Τιμές", "cell": "B2", "value": 42}]
        return spec, lambda: load_workbook(path)["Τιμές"]["B2"].value == 42
    if path.suffix == ".docx":
        paragraph = inspected["content"]["paragraphs"][0]
        spec["edits"] = [
            {
                "locator": paragraph["locator"],
                "expected_text_sha256": paragraph["text_sha256"],
                "find": "Παλιό",
                "replace": "Νέο",
            }
        ]
        return spec, lambda: Document(path).paragraphs[0].text == "Νέο κείμενο"
    spec["edits"] = [{"add_slide": {"after": 1, "copy_of": 1}}]
    return spec, lambda: len(Presentation(path).slides) == 2


@pytest.fixture(params=["xlsx", "docx", "pptx"])
def file(tmp_path, request):
    path = tmp_path / f"Τιμοκατάλογος.{request.param}"
    if request.param == "xlsx":
        book = Workbook()
        book.active.title = "Τιμές"
        book.active.append(["Προϊόν", "Τιμή"])
        book.active.append(["Καρέκλα", 45])
        book.save(path)
    elif request.param == "docx":
        word(path, "Παλιό κείμενο")
    else:
        deck = Presentation()
        deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = "Παλιό κείμενο"
        deck.save(path)
    return path


@pytest.mark.parametrize("named", [True, False], ids=["named again", "not named again"])
def test_an_edit_changes_the_file_itself_and_leaves_nothing_beside_it(tmp_path, file, named):
    if os.name != "nt":
        file.chmod(0o640)
    tool = tools_for(tmp_path)["document_operation"]
    before = {path.name for path in tmp_path.iterdir()}
    spec, changed = change_of(tool, file)
    result = tool.run(
        {
            "action": "edit",
            "source": file.name,
            "spec": json.dumps(spec, ensure_ascii=False),
            **({"output": file.name} if named else {}),
        }
    )
    assert result["status"] == "edited" and result["output"] == file.name
    assert result["sha256"] == sha(file)
    assert changed()
    assert {path.name for path in tmp_path.iterdir()} == before
    if os.name != "nt":
        assert stat.S_IMODE(file.stat().st_mode) == 0o640


def test_an_edit_for_another_version_of_the_file_changes_nothing(tmp_path, file):
    tool = tools_for(tmp_path)["document_operation"]
    spec, _ = change_of(tool, file)
    spec["expected_source_sha256"] = "0" * 64
    standing = file.read_bytes()
    with pytest.raises(ValueError, match="Source"):
        tool.run(
            {
                "action": "edit",
                "source": file.name,
                "spec": json.dumps(spec),
                "output": file.name,
            }
        )
    assert file.read_bytes() == standing


def test_a_change_made_while_the_edit_was_saved_wins(tmp_path, file, monkeypatch):
    tool = tools_for(tmp_path)["document_operation"]
    spec, _ = change_of(tool, file)
    commit = fs._commit_staged_regular_file

    def someone_saves_first(**arguments):
        file.write_bytes(b"saved by the person")
        commit(**arguments)

    monkeypatch.setattr(fs, "_commit_staged_regular_file", someone_saves_first)
    with pytest.raises(fs.StaleFileError):
        tool.run(
            {"action": "edit", "source": file.name, "spec": json.dumps(spec), "output": file.name}
        )
    assert file.read_bytes() == b"saved by the person"


def test_a_file_that_is_open_elsewhere_is_named_and_kept(tmp_path, file, monkeypatch):
    tool = tools_for(tmp_path)["document_operation"]
    spec, _ = change_of(tool, file)
    standing = file.read_bytes()

    def in_use(**_arguments):
        raise PermissionError(13, "The process cannot access the file")

    monkeypatch.setattr(fs, "_commit_staged_regular_file", in_use)
    with pytest.raises(ValueError, match="another program has it open"):
        tool.run(
            {"action": "edit", "source": file.name, "spec": json.dumps(spec), "output": file.name}
        )
    assert file.read_bytes() == standing
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(".")]


def test_an_edit_never_takes_the_place_of_another_file(tmp_path, file):
    tool = tools_for(tmp_path)["document_operation"]
    other = tmp_path / f"Άλλο{file.suffix}"
    other.write_bytes(file.read_bytes())  # Even one with the same bytes.
    spec, _ = change_of(tool, file)
    with pytest.raises(ValueError, match="left as it is"):
        tool.run(
            {"action": "edit", "source": file.name, "spec": json.dumps(spec), "output": other.name}
        )
    assert sha(other) == sha(file)


@pytest.mark.parametrize("named", [True, False], ids=["named again", "not named again"])
def test_the_approval_for_a_change_says_that_it_changes_the_file(tmp_path, file, named):
    surface = Surface(allow=False)
    tool = tools_for(tmp_path, surface=surface, mode="review")["document_operation"]
    spec, _ = change_of(tool, file)
    standing = file.read_bytes()
    with pytest.raises(AgentRuntimeError):
        tool.run(
            {
                "action": "edit",
                "source": file.name,
                "spec": json.dumps(spec),
                **({"output": file.name} if named else {}),
            }
        )
    assert [request.preview for request in surface.requests] == [f"Change document: {file.name}"]
    assert surface.requests[0].files == [file.name]
    assert file.read_bytes() == standing


def create(tool, text, name="Αναφορά.docx"):
    spec = {"blocks": [{"kind": "paragraph", "text": text}]}
    return tool.run(
        {"action": "create", "format": "docx", "spec": json.dumps(spec), "output": name}
    )


def test_a_document_made_here_can_be_made_again_until_someone_changes_it(tmp_path):
    tool = tools_for(tmp_path)["document_operation"]
    made = create(tool, "Πρώτη μορφή")
    # Told right there, or models delete the file first, which costs a review and two more rounds.
    assert "create it again with the same output" in made["next"]
    create(tool, "Δεύτερη μορφή")
    path = tmp_path / "Αναφορά.docx"
    assert Document(path).paragraphs[0].text == "Δεύτερη μορφή"
    word(path, "Του ανθρώπου")
    with pytest.raises(ValueError, match="left as it is"):
        create(tool, "Τρίτη μορφή")
    assert Document(path).paragraphs[0].text == "Του ανθρώπου"


def test_a_document_from_before_this_conversation_is_not_made_again(tmp_path):
    create(tools_for(tmp_path)["document_operation"], "Παλιό")
    with pytest.raises(ValueError, match="left as it is"):
        create(tools_for(tmp_path)["document_operation"], "Νέο")
    assert Document(tmp_path / "Αναφορά.docx").paragraphs[0].text == "Παλιό"


def test_a_pdf_can_be_made_again_from_its_corrected_text(tmp_path):
    tool = tools_for(tmp_path)["document_operation"]
    call = {"action": "create", "format": "pdf", "source": "draft.md", "output": "Αναφορά.pdf"}
    (tmp_path / "draft.md").write_text("# Αναφορά\n\nΠρώτη μορφή.\n", encoding="utf-8")
    tool.run(call)
    (tmp_path / "draft.md").write_text("# Αναφορά\n\nΔεύτερη μορφή.\n", encoding="utf-8")
    tool.run(call)
    found = tool.run({"action": "inspect", "source": "Αναφορά.pdf", "find": "Δεύτερη"})
    assert "Δεύτερη" in json.dumps(found, ensure_ascii=False)
    (tmp_path / "Αναφορά.pdf").write_bytes(b"%PDF from the person")
    with pytest.raises(ValueError, match="left as it is"):
        tool.run(call)
    assert (tmp_path / "Αναφορά.pdf").read_bytes() == b"%PDF from the person"


def test_a_broken_request_in_the_call_is_refused_as_json(tmp_path):
    tool = tools_for(tmp_path)["document_operation"]
    with pytest.raises(ValueError, match="duplicate keys"):
        tool.run(
            {
                "action": "create",
                "format": "docx",
                "spec": '{"blocks": [], "blocks": []}',
                "output": "a.docx",
            }
        )
    assert not (tmp_path / "a.docx").exists()
