from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import datetime
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import PatternFill
from openpyxl.workbook.protection import WorkbookProtection

from alysis_code.office import __main__ as native
from alysis_code.office import calculation, preserved_cells

NS = "{" + calculation.NS + "}"


@pytest.fixture
def book_path(tmp_path):
    p = tmp_path / "source.xlsx"
    book = Workbook()
    active = book.active
    active.title = "Work"
    active.append(["Budget", "Approved"])
    active.append([25, '=IF(A2>=50,"YES","NO")'])
    active.freeze_panes = "B2"
    active.page_setup.orientation = "landscape"
    active.print_area = "A1:B2"
    active.conditional_formatting.add(
        "B2",
        FormulaRule(formula=['$B2="YES"'], fill=PatternFill("solid", fgColor="00A02020")),
    )
    downstream = book.create_sheet("Summary")
    downstream.append(["Total", "=Work!A2*2"])
    downstream.append(["Flag", '=Work!B2="YES"'])
    archive = book.create_sheet("Archive")
    archive.append(["Original records", 17])
    book.security = WorkbookProtection()
    book.save(p)
    book.close()
    # Add representative caches without changing formulas.
    replacements = {}
    with zipfile.ZipFile(p) as z:
        for index, values in (
            (1, [("B2", "str", "NO")]),
            (2, [("B1", "n", "50"), ("B2", "b", "0")]),
        ):
            part = f"xl/worksheets/sheet{index}.xml"
            t = calculation._xml(z.read(part))
            for ref, type_, v in values:
                cell = next(e for e in t.iter(NS + "c") if e.get("r") == ref)
                cell.set("t", type_)
                cell.find(NS + "v").text = v
            from lxml import etree

            replacements[part] = etree.tostring(t)
    state = tmp_path / "cached.xlsx"
    calculation._write_parts(p.read_bytes(), replacements, state)
    return state


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _args(source, *, profile=preserved_cells.PROFILE, changes=None, **extra):
    d = source.parent
    spec = d / "edit.json"
    values = {
        "expected_source_sha256": _digest(source),
        "changes": changes
        if changes is not None
        else [{"sheet": "Work", "cell": "A2", "value": 55}],
        **extra,
    }
    if profile is not None:
        values["profile"] = profile
    spec.write_text(json.dumps(values), encoding="utf-8")
    return SimpleNamespace(
        command="edit",
        source=source.name,
        spec=spec.name,
        output="new.xlsx",
        workspace=str(d),
    )


def _member_map(path):
    with zipfile.ZipFile(path) as a:
        return {name: a.read(name) for name in a.namelist()}


def _alter(source, part, action):
    parts = _member_map(source)
    t = calculation._xml(parts[part])
    action(t)
    from lxml import etree

    altered = source.parent / "altered.xlsx"
    calculation._write_parts(source.read_bytes(), {part: etree.tostring(t)}, altered)
    return altered


def _without_converter(monkeypatch):
    monkeypatch.setattr(
        native,
        "office_capability_status",
        lambda: {"calculation": {"state": "unavailable"}},
    )


def test_native_edit_invalidates_cached_formulas_across_tabs(book_path, monkeypatch):
    _without_converter(monkeypatch)
    before = _digest(book_path)
    receipt = native.run(_args(book_path))
    result = book_path.parent / receipt["output"]
    source_members, output_members = _member_map(book_path), _member_map(result)
    assert source_members.keys() == output_members.keys()
    assert {name for name in source_members if source_members[name] != output_members[name]} == {
        "xl/workbook.xml",
        "xl/worksheets/sheet1.xml",
        "xl/worksheets/sheet2.xml",
    }
    assert _digest(book_path) == before and receipt["sha256"] == _digest(result)
    assert receipt["calculation"]["state"] == "passed"  # Worked out anew, without LibreOffice.
    assert receipt["details"]["formula_caches_invalidated"] == 3
    assert receipt["content"]["formula_count"] == 3
    part = "xl/worksheets/sheet1.xml"

    def cf(data):
        return ET.tostring(ET.fromstring(data).find(NS + "conditionalFormatting"))

    assert cf(source_members[part]) == cf(output_members[part])
    for data_only in (True, False):
        inspected = load_workbook(result, data_only=data_only)
        try:
            assert inspected["Work"]["A2"].value == 55
            assert inspected["Work"]["B2"].value == (
                "YES" if data_only else '=IF(A2>=50,"YES","NO")'
            )
            assert inspected["Summary"]["B1"].value == (110 if data_only else "=Work!A2*2")
            assert inspected["Summary"]["B2"].value == (True if data_only else '=Work!B2="YES"')
            assert inspected["Archive"]["B1"].value == 17
            assert inspected["Work"].freeze_panes == "B2"
            assert inspected["Work"].page_setup.orientation == "landscape"
            assert inspected.calculation.forceFullCalc is True
        finally:
            inspected.close()


@pytest.mark.parametrize(
    ("part", "action", "message"),
    [
        (
            "xl/workbook.xml",
            lambda t: t.find(NS + "workbookProtection").set("lockStructure", "1"),
            "workbookProtection",
        ),
        (
            "xl/workbook.xml",
            lambda t: t.find(NS + "calcPr").set("calcMode", "manual"),
            "Manual",
        ),
        (
            "xl/workbook.xml",
            lambda t: t.find(NS + "calcPr").set("iterate", "1"),
            "iterative",
        ),
        (
            "xl/worksheets/sheet1.xml",
            lambda t: t.find(NS + "conditionalFormatting")[0].set("type", "colorScale"),
            "Conditional",
        ),
        (
            "xl/worksheets/sheet1.xml",
            lambda t: t.find(NS + "conditionalFormatting")[0].set("dxfId", "7"),
            "Conditional",
        ),
        (
            "xl/_rels/workbook.xml.rels",
            lambda t: t[0].set("TargetMode", "External"),
            "External",
        ),
        (
            "xl/_rels/workbook.xml.rels",
            lambda t: t[1].set("Id", t[0].get("Id")),
            "duplicate",
        ),
    ],
)
def test_preserved_profile_refuses_instead_of_silently_losing_features(
    book_path, part, action, message
):
    p = _alter(book_path, part, action)
    with pytest.raises(ValueError, match=message):
        native.run(_args(p))
    assert not (p.parent / "new.xlsx").exists()


@pytest.mark.parametrize("part", ["xl/vbaProject.bin", "xl/unknown.xml", "xl/../../bad.xml"])
def test_profile_keeps_package_blockers(book_path, part):
    with zipfile.ZipFile(book_path, "a") as z:
        z.writestr(part, "<bad/>")
    with pytest.raises(ValueError, match="Macro|Unsupported package part|invalid entries"):
        native.run(_args(book_path))
    assert not (book_path.parent / "new.xlsx").exists()


def test_explicit_and_never_overwrite(book_path, monkeypatch):
    _without_converter(monkeypatch)
    # Without the profile the cells are changed in place, and other changes are refused by name.
    merge = [{"sheet": "Work", "merge": "A1:B1"}]
    with pytest.raises(ValueError, match="conditionalFormatting"):
        native.run(_args(book_path, profile=None, changes=merge))
    with pytest.raises(ValueError, match="Unknown XLSX edit profile"):
        native.run(_args(book_path, profile="unknown"))
    with pytest.raises(ValueError, match="Source changed"):
        native.run(_args(book_path, expected_source_sha256="0" * 64))
    with pytest.raises(ValueError, match="only existing"):
        native.run(_args(book_path, changes=[{"sheet": "Work", "cell": "E3", "value": 1}]))
    assert not (book_path.parent / "new.xlsx").exists()
    with pytest.raises(ValueError, match="existing files"):
        (book_path.parent / "new.xlsx").write_bytes(b"untouched")
        native.run(_args(book_path))
    assert (book_path.parent / "new.xlsx").read_bytes() == b"untouched"


def test_failed_configured_conversion_not_published(book_path, monkeypatch):
    monkeypatch.setattr(
        native,
        "office_capability_status",
        lambda: {"calculation": {"state": "configured"}},
    )
    monkeypatch.setattr(calculation, "recalculate", lambda *args, **kwargs: {"state": "failed"})
    with pytest.raises(ValueError, match="not published"):
        native.run(_args(book_path))
    assert not (book_path.parent / "new.xlsx").exists()


def test_tool_guards_and_fresh_receipt(book_path, monkeypatch):
    from alysis_code.office.operations import run_operation

    _without_converter(monkeypatch)
    args = _args(book_path)
    calls = []
    actual = run_operation(
        book_path.parent,
        {
            "action": "edit",
            "source": args.source,
            "spec": args.spec,
            "output": args.output,
        },
        read_guard=lambda p: calls.append(("read", p)),
        write_guard=lambda p: calls.append(("write", p)),
    )
    assert calls == [("read", args.source), ("read", args.spec), ("write", args.output)]
    assert actual["status"] == "edited"
    assert actual["details"]["revision_evidence"]["source_sha256"] == _digest(book_path)
    assert actual["details"]["revision_evidence"]["output_sha256"] == actual["sha256"]
    assert actual["preview"]["visual_review"] == "not_performed"


def test_no_op_edit_does_not_inherit_cached_calculation_evidence(book_path, monkeypatch):
    _without_converter(monkeypatch)
    # Results that don't belong to the cells: they are worked out anew, not taken over.
    book_path = _alter(
        book_path,
        "xl/worksheets/sheet2.xml",
        lambda t: next(t.iter(NS + "v")).__setattr__("text", "999"),
    )
    req = _args(book_path, changes=[{"sheet": "Work", "cell": "A2", "value": 25}])
    receipt = native.run(req)
    assert receipt["details"]["revision_evidence"]["cell_edits"]["changed"] == 0
    assert receipt["details"]["formula_caches_invalidated"] == 3
    assert receipt["calculation"]["state"] == "passed"
    assert "kept_from_source" not in receipt["calculation"]
    output = load_workbook(book_path.parent / req.output, data_only=True)
    try:
        assert output["Work"]["B2"].value == "NO"
        assert output["Summary"]["B1"].value == 50
    finally:
        output.close()


def test_preserves_unedited_shared_strings_and_refuses_shared_string_target(tmp_path, monkeypatch):
    from xlsxwriter import Workbook as StreamWorkbook

    _without_converter(monkeypatch)
    src = tmp_path / "shared.xlsx"
    with StreamWorkbook(str(src)) as book:
        ws = book.add_worksheet("Work")
        ws.write("A1", "Budget")
        ws.write("A2", 25)
        ws.write("B2", "Keep this")
    req = _args(src, changes=[{"sheet": "Work", "cell": "B2", "value": "No replacement"}])
    with pytest.raises(ValueError, match="Shared-string target"):
        native.run(req)
    assert not (tmp_path / "new.xlsx").exists()

    receipt = native.run(_args(src))
    out = tmp_path / receipt["output"]
    members = _member_map(out)
    assert members["xl/sharedStrings.xml"] == _member_map(src)["xl/sharedStrings.xml"]
    book = load_workbook(out)
    try:
        assert book["Work"]["A2"].value == 55
        assert book["Work"]["B2"].value == "Keep this"
    finally:
        book.close()


@pytest.fixture
def table_source(tmp_path):
    from openpyxl.worksheet.table import Table

    source = tmp_path / "with-table.xlsx"
    book = Workbook()
    active = book.active
    active.title = "Work"
    active.append(["Budget", "Approved"])
    active.append([25, '=IF(A2>=50,"YES","NO")'])
    active.add_table(Table(displayName="BudgetTable", ref="A1:B2"))
    book.save(source)
    book.close()
    return source


def test_keeps_well_formed_table_relationship_and_metadata(table_source, monkeypatch):
    _without_converter(monkeypatch)
    receipt = native.run(_args(table_source))
    before = _member_map(table_source)
    after = _member_map(table_source.parent / receipt["output"])
    for part in ("xl/worksheets/_rels/sheet1.xml.rels", "xl/tables/table1.xml"):
        assert after[part] == before[part]


@pytest.mark.parametrize(
    ("part", "action", "message"),
    [
        (
            "_rels/.rels",
            lambda tree: setattr(tree, "tag", "{urn:test-relationships}Relationships"),
            "relationship root",
        ),
        (
            "_rels/.rels",
            lambda tree: tree[0].set("Target", "docProps/core.xml"),
            "relationship type or target",
        ),
        (
            "xl/_rels/workbook.xml.rels",
            lambda tree: tree[0].set("Target", "/xl/styles.xml"),
            "relationship type or target",
        ),
        (
            "xl/worksheets/_rels/sheet1.xml.rels",
            lambda tree: setattr(tree, "tag", "{urn:test-relationships}Relationships"),
            "relationship root",
        ),
        (
            "xl/worksheets/_rels/sheet1.xml.rels",
            lambda tree: tree[0].set("Type", calculation.REL + "/styles"),
            "relationship type or target",
        ),
        (
            "xl/worksheets/_rels/sheet1.xml.rels",
            lambda tree: tree[0].set("Target", "../tables/table2.xml"),
            "Missing or duplicate",
        ),
        (
            "xl/worksheets/sheet1.xml",
            lambda tree: setattr(tree, "tag", NS + "notWorksheet"),
            "worksheet XML root",
        ),
        (
            "xl/worksheets/sheet1.xml",
            lambda tree: tree.remove(tree.find(NS + "tableParts")),
            "explicit worksheet tables",
        ),
        (
            "xl/tables/table1.xml",
            lambda tree: setattr(tree, "tag", NS + "notTable"),
            "wrong XML root",
        ),
        (
            "xl/styles.xml",
            lambda tree: setattr(tree, "tag", NS + "notStyles"),
            "resource root",
        ),
        (
            "docProps/app.xml",
            lambda tree: setattr(tree, "tag", "{urn:test-relationships}Properties"),
            "resource root",
        ),
    ],
)
def test_relationship_role_root_and_targets_are_validated(table_source, part, action, message):
    p = _alter(table_source, part, action)
    with pytest.raises(ValueError, match=message):
        native.run(_args(p))
    assert not (p.parent / "new.xlsx").exists()


def test_a_date_written_over_a_date_stays_a_date(tmp_path, monkeypatch):
    _without_converter(monkeypatch)
    source = tmp_path / "source.xlsx"
    book = Workbook()
    book.active.title = "Λήξεις"
    book.active["A1"] = datetime(2026, 1, 9)
    book.active["A1"].number_format = "dd/mm/yyyy"
    book.active["B1"] = "=A1+1"
    book.save(source)
    changes = [{"sheet": "Λήξεις", "cell": "A1", "value": "2026-02-20"}]
    receipt = native.run(_args(source, changes=changes))
    assert load_workbook(tmp_path / receipt["output"]).active["A1"].value == datetime(2026, 2, 20)
    example = receipt["details"]["revision_evidence"]["cell_edits"]["examples"][0]
    assert example["current"]["value"] == "2026-02-20T00:00:00"
