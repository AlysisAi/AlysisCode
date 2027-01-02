"""A command that saves a person's Office file anew never loses something in it silently."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import docx
import openpyxl
import pytest
from openpyxl.comments import Comment
from test_finish_facts import PYTHON, _Client, _run
from test_finish_facts import project as project  # noqa: PLC0414 - the fixture

from alysis_code.agent import office_originals
from alysis_code.agent.office_originals import OfficeOriginals, shown_in
from alysis_code.office.losses import contents, family, lost

SHAPES = b"""<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing">
<xdr:twoCellAnchor><xdr:sp/></xdr:twoCellAnchor><xdr:twoCellAnchor><xdr:sp/></xdr:twoCellAnchor>
</xdr:wsDr>"""


def _with_parts(data: bytes, **parts: bytes) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as old, zipfile.ZipFile(stream, "w") as new:
        for name in set(old.namelist()) - parts.keys():
            new.writestr(name, old.read(name))
        for name, part in parts.items():
            new.writestr(name, part)
    return stream.getvalue()


def _workbook(path: Path, *, macros: bool = True) -> bytes:
    """A workbook with macros and two text boxes, which a library doesn't write back."""
    book = openpyxl.Workbook()
    book.active["A1"], book.active["B1"] = "Miete März", 1200
    book.active["B2"] = "=B1*12"
    book.active["B1"].comment = Comment("bitte prüfen", "Zoë")
    stream = io.BytesIO()
    book.save(stream)
    parts = {"xl/drawings/drawing9.xml": SHAPES}
    if macros:
        parts["xl/vbaProject.bin"] = b"macro"
    data = _with_parts(stream.getvalue(), **parts)
    path.write_bytes(data)
    return data


SAVE = (
    "import sys, openpyxl\n"
    "book = openpyxl.load_workbook(sys.argv[1])\n"
    "book.active['B1'] = 1300\n"
    "book.save(sys.argv[2])\n"
)


@pytest.mark.parametrize(
    ("name", "of"),
    [
        ("Plan.XLSM", "excel"),
        ("a.docx", "word"),
        ("προσφορά.pptx", "powerpoint"),
        ("a.xls", None),
        ("a.pdf", None),
    ],
)
def test_the_kind_of_file_comes_from_its_name(name, of):
    assert family(name) == of


def test_a_workbook_saved_by_a_library_is_compared_by_what_it_held(tmp_path):
    before = _workbook(tmp_path / "Budget.xlsm")
    stream = io.BytesIO()
    openpyxl.load_workbook(io.BytesIO(before)).save(stream)
    missing = lost(contents(before, "excel"), contents(stream.getvalue(), "excel"), "excel")
    assert [tuple(item) for item in missing] == [
        ("macros", 1, 0),
        ("text boxes and shapes", 2, 0),
    ]
    assert lost(contents(before, "excel"), contents(before, "excel"), "excel") == []


def test_the_prefix_a_writer_gives_its_names_does_not_matter(tmp_path):
    data = _workbook(tmp_path / "a.xlsx", macros=False)
    renamed = _with_parts(data, **{"xl/drawings/drawing9.xml": SHAPES.replace(b"xdr:", b"ns0:")})
    assert contents(renamed, "excel") == contents(data, "excel")


def test_word_changes_and_notes_are_counted(tmp_path):
    document = docx.Document()
    paragraph = document.add_paragraph("Zahlung in 30 Tagen")
    paragraph._p.append(paragraph._p.makeelement(docx.oxml.ns.qn("w:ins"), {}))
    stream = io.BytesIO()
    document.save(stream)
    before = contents(stream.getvalue(), "word")
    fresh = io.BytesIO()
    new = docx.Document()
    new.add_paragraph("Zahlung in 45 Tagen")
    new.save(fresh)
    assert [item.what for item in lost(before, contents(fresh.getvalue(), "word"), "word")] == [
        "tracked changes"
    ]


@pytest.mark.parametrize("data", [b"", b"PK\x03\x04 cut off", b"plain text"])
def test_what_is_no_office_file_has_no_contents(data):
    assert contents(data, "word") is None


def test_a_loss_puts_the_original_beside_the_file_and_takes_it_back_once_repaired(tmp_path):
    path = tmp_path / "Budget.xlsm"
    before = _workbook(path)
    originals = OfficeOriginals()
    originals.keep([path], command="python save.py")
    openpyxl.load_workbook(path).save(path)
    (loss,) = originals.check(shown=shown_in(tmp_path))
    assert loss.file == "Budget.xlsm" and loss.original == "Budget (original).xlsm"
    assert "macros (1, now 0)" in str(loss)
    assert (tmp_path / loss.original).read_bytes() == before
    assert originals.check(shown=shown_in(tmp_path)) == []  # Told once.

    path.write_bytes(before)
    assert originals.still_lost(shown=shown_in(tmp_path)) == []
    assert not (tmp_path / loss.original).exists()


def test_a_loss_that_stays_is_told_again_at_the_end_once(tmp_path):
    path = tmp_path / "Budget.xlsm"
    _workbook(path)
    (tmp_path / "Budget (original).xlsm").write_bytes(b"the person's own")
    originals = OfficeOriginals()
    originals.keep([path], command="")
    openpyxl.load_workbook(path).save(path)
    originals.check(shown=shown_in(tmp_path))
    (loss,) = originals.still_lost(shown=shown_in(tmp_path))
    assert loss.original == "Budget (original 2).xlsm" and (tmp_path / loss.original).is_file()
    assert (tmp_path / "Budget (original).xlsm").read_bytes() == b"the person's own"
    assert originals.still_lost(shown=shown_in(tmp_path)) == []


@pytest.mark.parametrize("gone", [Path.unlink, lambda path: path.rename(path.parent / "Neu.xlsm")])
@pytest.mark.parametrize("opens", [True, False])
def test_the_original_of_a_damaged_file_that_is_moved_or_deleted_stays(tmp_path, gone, opens):
    path = tmp_path / "Budget.xlsm"
    before = _workbook(path)
    originals = OfficeOriginals()
    originals.keep([path], command="python save.py")
    if opens:
        openpyxl.load_workbook(path).save(path)
    else:
        path.write_bytes(before[:200])
    (told,) = originals.check(shown=shown_in(tmp_path))
    originals.keep([path], command="mv")
    gone(path)
    assert originals.check(shown=shown_in(tmp_path)) == []
    assert originals.still_lost(shown=shown_in(tmp_path)) == [told]
    assert (tmp_path / told.original).read_bytes() == before


def test_a_repaired_file_that_is_moved_is_not_called_damaged(tmp_path):
    path = tmp_path / "Budget.xlsm"
    before = _workbook(path)
    originals = OfficeOriginals()
    originals.keep([path], command="python save.py")
    openpyxl.load_workbook(path).save(path)
    (told,) = originals.check(shown=shown_in(tmp_path))
    originals.keep([path], command="cp")
    path.write_bytes(before)
    assert originals.check(shown=shown_in(tmp_path)) == []
    path.unlink()
    assert originals.still_lost(shown=shown_in(tmp_path)) == []
    assert (tmp_path / told.original).read_bytes() == before


def test_a_file_that_no_longer_opens_is_told_with_its_original(tmp_path):
    path = tmp_path / "Angebot.xlsx"
    before = _workbook(path, macros=False)
    originals = OfficeOriginals()
    originals.keep([path], command="")
    path.write_bytes(before[:200])
    (loss,) = originals.check(shown=shown_in(tmp_path))
    assert "can't be opened" in str(loss)
    assert (tmp_path / loss.original).read_bytes() == before


def test_ten_changes_in_a_row_leave_one_original(tmp_path):
    path = tmp_path / "Budget.xlsm"
    before = _workbook(path)
    originals = OfficeOriginals()
    for turn in range(4):
        originals.keep([path], command="")
        if turn == 0:
            openpyxl.load_workbook(path).save(path)  # Macros and text boxes go.
        elif turn == 2:
            book = openpyxl.load_workbook(path)
            book.active["B1"].comment = None  # Then a comment as well.
            book.save(path)
        assert len(originals.check(shown=shown_in(tmp_path))) == (turn in (0, 2))
        for loss in originals.still_lost(shown=shown_in(tmp_path)):
            assert loss.original == "Budget (original).xlsm"
            assert [item.what for item in loss.lost][0] == ("macros" if turn == 0 else "comments")
    assert (tmp_path / "Budget (original).xlsm").read_bytes() == before
    assert len(list(tmp_path.glob("*original*"))) == 1


def test_the_copies_go_with_the_turn_the_engine_and_after_a_crash(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    store = tmp_path / "data" / "office-originals"
    left = store / "crashed"
    left.mkdir(parents=True)
    (left / "in-use").touch()
    (left / "1.xlsm").write_bytes(b"a copy")
    path = tmp_path / "Budget.xlsm"
    _workbook(path)
    first, second = OfficeOriginals(), OfficeOriginals()
    first.keep([path], command="")
    assert not left.exists()
    second.keep([path], command="")  # Another chat leaves the copies of a running one alone.
    assert len(list(store.glob("*/*.xlsm"))) == 2
    first.still_lost(shown=str)
    assert len(list(store.glob("*/*.xlsm"))) == 1
    del first, second
    assert list(store.iterdir()) == []


def test_a_file_another_program_keeps_to_itself_neither_stops_nor_hides_anything(
    tmp_path, monkeypatch
):
    path = tmp_path / "Budget.xlsm"
    _workbook(path)
    real = Path.open

    def refused(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "The process cannot access the file")
        return real(self, *args, **kwargs)

    originals = OfficeOriginals()
    with monkeypatch.context() as locked:
        locked.setattr(Path, "open", refused)
        originals.keep([path], command="")
        assert originals.check(shown=str) == []
    openpyxl.load_workbook(path).save(path)
    (loss,) = originals.check(shown=shown_in(tmp_path))
    assert loss.unknown and "could not be checked" in str(loss)

    originals.keep([path], command="")
    path.write_bytes(path.read_bytes() + b" ")
    with monkeypatch.context() as locked:
        locked.setattr(Path, "read_bytes", lambda self: refused(self, "rb").read())
        (loss,) = originals.check(shown=shown_in(tmp_path))
    assert loss.unknown


def test_a_file_that_is_only_online_is_not_fetched_for_a_copy(tmp_path, monkeypatch):
    named, other = tmp_path / "Budget.xlsm", tmp_path / "Other.xlsm"
    for path in (named, other):
        _workbook(path)
    monkeypatch.setattr(office_originals, "_only_online", lambda info: True)
    originals = OfficeOriginals()
    originals.keep([named, other], command="python save.py Budget.xlsm")
    assert originals._kept[named].copy and not originals._kept[other].copy


def test_own_files_and_the_edit_tools_changes_are_left_alone(tmp_path):
    made, edited = tmp_path / "Neu.xlsm", tmp_path / "Budget.xlsm"
    for path in (made, edited):
        _workbook(path)
    originals = OfficeOriginals()
    originals.made([made])
    originals.keep([made, edited], command="")
    for path in (made, edited):
        openpyxl.load_workbook(path).save(path)
    originals.written(edited)
    assert originals.check(shown=shown_in(tmp_path)) == []


def test_where_there_was_no_room_for_a_copy_it_says_so(tmp_path, monkeypatch):
    named, other = tmp_path / "Zeta.xlsm", tmp_path / "Alpha.xlsm"
    for path in (named, other):
        _workbook(path)
    monkeypatch.setattr(office_originals, "MAX_COPIED_BYTES", int(named.stat().st_size * 1.5))
    originals = OfficeOriginals()
    originals.keep([other, named], command="python save.py zeta.xlsm")
    for path in (named, other):
        openpyxl.load_workbook(path).save(path)
    losses = {loss.file: loss for loss in originals.check(shown=shown_in(tmp_path))}
    assert losses["Zeta.xlsm"].original  # The one the command names goes first.
    assert losses["Alpha.xlsm"].unknown


# --- the turn -----------------------------------------------------------------


@pytest.mark.parametrize(
    "request_text", ["Set B1 in Budget.xlsm to 1300.", "Βάλε 1300 στο B1 του Budget.xlsm."]
)
def test_the_model_hears_of_a_loss_at_once_and_before_it_ends(project, request_text):
    before = _workbook(project / "Budget.xlsm")
    (project / "save.py").write_text(SAVE, encoding="utf-8")
    save = ("shell_run", {"cmd": f"{PYTHON} save.py Budget.xlsm Budget.xlsm"})
    client = _Client(save, "Done.", "Done. The macros are gone; see Budget (original).xlsm.")
    stated, final, _ = _run(project, request_text, client)
    (loss,) = stated[0]["office_losses"]
    assert "macros (1, now 0)" in loss and "Budget (original).xlsm" in loss
    assert (project / "Budget (original).xlsm").read_bytes() == before
    assert "macros are gone" in final[-1]


def test_a_new_copy_or_a_lossless_change_says_nothing(project):
    _workbook(project / "Budget.xlsm")
    openpyxl.Workbook().save(project / "Plain.xlsx")
    (project / "save.py").write_text(SAVE, encoding="utf-8")
    client = _Client(
        ("shell_run", {"cmd": f"{PYTHON} save.py Budget.xlsm New.xlsm"}),
        ("shell_run", {"cmd": f"{PYTHON} save.py Plain.xlsx Plain.xlsx"}),
        ("shell_run", {"cmd": f"{PYTHON} save.py New.xlsm New.xlsm"}),
        "Done.",
    )
    stated, final, _ = _run(project, "Fill in B1.", client)
    assert stated == [] and final[-1].startswith("Done.")
    assert not list(project.glob("*original*"))


def test_a_loss_that_is_put_right_leaves_nothing_behind(project):
    before = _workbook(project / "Budget.xlsm")
    (project / "save.py").write_text(SAVE, encoding="utf-8")
    (project / "back.py").write_text(
        "import shutil\nshutil.copyfile('Budget (original).xlsm', 'Budget.xlsm')\n",
        encoding="utf-8",
    )
    client = _Client(
        ("shell_run", {"cmd": f"{PYTHON} save.py Budget.xlsm Budget.xlsm"}),
        ("shell_run", {"cmd": f"{PYTHON} back.py"}),
        "I left the file as it was.",
    )
    stated, _, _ = _run(project, "Set B1 to 1300.", client)
    assert stated == [] and (project / "Budget.xlsm").read_bytes() == before
    assert not list(project.glob("*original*"))


def test_a_file_named_outside_the_task_folder_is_kept_too(project):
    folder = project.parent / "Έγγραφα"
    folder.mkdir()
    before = _workbook(folder / "Budget.xlsm")
    (project / "save.py").write_text(SAVE, encoding="utf-8")
    target = (folder / "Budget.xlsm").as_posix()
    client = _Client(
        ("shell_run", {"cmd": f'{PYTHON} save.py "{target}" "{target}"'}), "Done.", "Done; see it."
    )
    stated, _, _ = _run(project, f"Set B1 to 1300 in `{target}`.", client)
    assert "macros (1, now 0)" in stated[0]["office_losses"][0]
    assert (folder / "Budget (original).xlsm").read_bytes() == before
