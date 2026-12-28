from __future__ import annotations

import ast
import gc
import hashlib
import json
import socket
import threading
import warnings
import zipfile
from contextlib import closing
from copy import copy
from datetime import datetime, time
from itertools import pairwise
from pathlib import Path

import openpyxl
import pytest
import xlsxwriter
from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900

from alysis_code.artifact_checks import ArtifactChecks
from alysis_code.office import sheets


def create(root: Path, spec: dict | None = None) -> tuple[Path, dict]:
    source = root / "source.xlsx"
    result = sheets.create(spec or sheets.example_spec(), source, root)
    return source, result


def edit(root: Path, source: Path, digest: str, changes: list) -> tuple[Path, dict]:
    output = root / "revised.xlsx"
    return output, sheets.edit(
        source, {"expected_source_sha256": digest, "changes": changes}, output, root
    )


def replace_part(path: Path, name: str, transform) -> None:
    with zipfile.ZipFile(path) as archive:
        parts = {item.filename: archive.read(item) for item in archive.infolist()}
    parts[name] = transform(parts.get(name, b""))
    with zipfile.ZipFile(path, "w") as archive:
        for item, data in parts.items():
            archive.writestr(item, data)


@pytest.mark.parametrize(
    "extra",
    [
        {"merge_ranges": ["A1:A2"]},
        {"merge_ranges": ["A1:C1", "B1:C1"]},
        {"merge_ranges": ["A1:C1"], "cells": {"B1": "0002"}},
        {"merge_ranges": ["A1:C1"], "cells": {"C1": {"formula": "=1+2"}}},
        {"merge_ranges": ["A1:C1"], "cells": {"B1": {"value": 0, "format": {"bold": True}}}},
        {"merge_ranges": ["A1:C1"], "tables": [{"name": "Cases", "range": "A1:A2"}]},
        {"row_heights": {"1": False}},
        {"row_heights": {"9999": 16}},
        {"cells": {"C1": {"value": "x", "format": {"font_size": 1000}}}},
    ],
)
def test_unsafe_or_destructive_heading_geometry_fails_before_publication(tmp_path, extra):
    with pytest.raises(ValueError):
        create(tmp_path, {"sheets": [{"name": "Å", "rows": [["Étapes"], [2]], **extra}]})
    assert not (tmp_path / "source.xlsx").exists()


@pytest.mark.parametrize("filler", ["", None])
def test_a_title_may_span_the_empty_cells_that_fill_up_its_row(tmp_path, filler):
    rows = [["Σύνοψη τιμολογίων", filler, filler], ["Αρ.", "Ημ/νία", "Ποσό"], ["Τ-1", "", 12.5]]
    path, _ = create(tmp_path, {"sheets": [{"name": "Å", "rows": rows, "merge_ranges": ["A1:C1"]}]})
    with closing(openpyxl.load_workbook(path)) as book:
        assert str(book.active.merged_cells) == "A1:C1"
        assert book.active["A1"].value == "Σύνοψη τιμολογίων"
        assert book.active["C3"].value == 12.5


@pytest.mark.parametrize("covered", [" ", 0, False, "Σ", {"value": " ", "format": {"bold": True}}])
def test_a_merge_that_would_hide_something_names_the_cell(tmp_path, covered):
    rows = [["Titre", None, covered]]
    with pytest.raises(ValueError, match="cell with content: C1"):
        create(tmp_path, {"sheets": [{"name": "Å", "rows": rows, "merge_ranges": ["A1:C1"]}]})
    assert not (tmp_path / "source.xlsx").exists()


@pytest.mark.parametrize("empty", [None, ""])
def test_a_format_for_the_whole_range_of_a_merge_goes_to_the_merged_cell(tmp_path, empty):
    look = {"bold": True, "fill": "#DDEEFF"}
    rows = [
        [{"value": "Budget für März", "format": {"font_size": 16}}]
        + [{"value": empty, "format": look}] * 2,
        ["Miete", 800, "ok"],
    ]
    spec = {"name": "Å", "rows": rows, "merge_ranges": ["A1:C1"]}
    path, _ = create(tmp_path, {"sheets": [spec]})
    with closing(openpyxl.load_workbook(path)) as book:
        title = book.active["A1"]
        assert str(book.active.merged_cells) == "A1:C1"
        assert (title.value, title.font.sz, title.font.b) == ("Budget für März", 16, True)
        assert title.fill.fgColor.rgb == "FFDDEEFF"
        assert book.active["C2"].value == "ok"


@pytest.mark.parametrize("widths", [[30, 12, 12], {"A": 30, "B:C": 12}])
def test_widths_of_a_new_sheet_are_named_as_in_an_edit(tmp_path, widths):
    sheet = {"name": "Τιμές", "rows": [["Προϊόν", "2025", "2026", 123456789012345]]}
    sheets.create({"sheets": [{**sheet, "column_widths": widths}]}, tmp_path / "a.xlsx", tmp_path)
    columns = openpyxl.load_workbook(tmp_path / "a.xlsx").active.column_dimensions
    shown = {
        number: round(entry.width)
        for entry in columns.values()
        for number in range(entry.min, entry.max + 1)
    }
    assert [shown[1], shown[2], shown[3]] == [31, 13, 13]
    assert shown[4] > 13  # Without a given width a long number still gets its room.


@pytest.mark.parametrize("widths", [{"2": 9}, {"C:B": 9}, {"b": 9}, {"B": True}, [101], "B"])
def test_widths_that_name_no_column_or_size_are_refused(widths):
    with pytest.raises(ValueError, match="column"):
        sheets._create_spec({"sheets": [{"name": "A", "rows": [[1]], "column_widths": widths}]})


def test_a_merge_without_content_is_named():
    sheet = {"name": "数据", "rows": [["标题"], [], [1, 2]], "merge_ranges": ["A1:B1", "A2:B2"]}
    with pytest.raises(ValueError, match="A2:B2 has no content in A2"):
        sheets._create_spec({"sheets": [sheet]})


def test_a_range_can_be_formatted_and_merged_in_one_edit(tmp_path):
    rows = [["Προϋπολογισμός"], ["Ενοίκιο", 800, "ok"]]
    path, saved = create(tmp_path, {"sheets": [{"name": "Å", "rows": rows}]})
    changes = [
        {"sheet": "Å", "range": "A1:C1", "format": {"bold": True, "fill": "#DDEEFF"}},
        {"sheet": "Å", "merge_ranges": ["A1:C1"]},
    ]
    edit(tmp_path, path, saved["source_sha256"], changes)
    with closing(openpyxl.load_workbook(tmp_path / "revised.xlsx")) as book:
        assert str(book.active.merged_cells) == "A1:C1"
        assert book.active["A1"].value == "Προϋπολογισμός"
        assert book.active["A1"].fill.fgColor.rgb[-6:] == "DDEEFF"
        assert [cell.value for cell in book.active[2]] == ["Ενοίκιο", 800, "ok"]


def test_merged_multiline_heading_gets_native_height_and_leaves_header_cells_sortable(tmp_path):
    spec = {
        "sheets": [
            {
                "name": "Étapes",
                "rows": [
                    [
                        {
                            "value": "Trois contrôles\nrestent à planifier",
                            "format": {"font_size": 18, "wrap": True},
                        }
                    ],
                    ["Lot", "Étape"],
                    ["0002", "ouvert"],
                ],
                "column_widths": [13, 18],
                "merge_ranges": ["A1:B1"],
                "tables": [{"name": "Lots", "range": "A2:B3"}],
            }
        ]
    }
    path, _ = create(tmp_path, spec)
    with closing(openpyxl.load_workbook(path)) as book:
        assert book.active.row_dimensions[1].height >= 48
        assert book.active["A1"].font.sz == 18
        assert str(book.active.merged_cells) == "A1:B1"
        assert book.active.tables["Lots"].autoFilter.ref == "A2:B3"
        assert book.active["A3"].value == "0002"


def test_custom_heading_height_preserves_separation_between_native_charts(tmp_path):
    chart = {
        "chart": "column",
        "categories": "A2:A3",
        "series": [{"name": "Heures", "values": "B2:B3"}],
    }
    path, _ = create(
        tmp_path,
        {
            "sheets": [
                {
                    "name": "Évolution",
                    "rows": [["Secteurs", "Heures"], ["Q1", 3], ["Q2", 7]],
                    "row_heights": {"1": 72},
                    "charts": [chart] * 5,
                }
            ]
        },
    )
    with closing(openpyxl.load_workbook(path)) as book:
        ws = book.active
        anchors = [ch.anchor for ch in ws._charts]
        breaks = [br.id for br in ws.row_breaks.brk]
        assert breaks
        for earlier, later in pairwise(anchors):
            assert earlier.to.row < later._from.row
        for anchor in anchors:
            assert all(not anchor._from.row < row <= anchor.to.row for row in breaks)


@pytest.mark.parametrize(
    "layout",
    [
        {"merge_ranges": ["A2:B2"]},
        {"merge_ranges": ["B1:C1"]},
        {"merge_ranges": ["A3:B3"]},
        {"extend_print_area": "A1:B2"},
    ],
)
def test_edit_rejects_overlapping_layout_and_shrinking_print_area(tmp_path, layout):
    path, saved = create(
        tmp_path,
        {
            "sheets": [
                {
                    "name": "Données",
                    "rows": [["Examen"], ["Équipe", "Temps"], ["Est", 14]],
                    "merge_ranges": ["A1:B1"],
                    "page_setup": {"print_area": "A1:B3"},
                    "tables": [{"name": "Durees", "range": "A2:B3"}],
                }
            ]
        },
    )
    with pytest.raises(ValueError):
        edit(tmp_path, path, saved["source_sha256"], [{"sheet": "Données", **layout}])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == saved["source_sha256"]
    assert not (tmp_path / "revised.xlsx").exists()


def test_revision_examples_are_bounded_and_missing_previous_formula_display_is_unknown(tmp_path):
    for name, offset in [("source.xlsx", 0), ("final.xlsx", 1)]:
        with xlsxwriter.Workbook(tmp_path / name) as book:
            ws = book.add_worksheet("Mesure")
            unit = book.add_format({"num_format": '0.00 "h"'})
            for row in range(17):
                ws.write_formula(
                    row, 0, "=1+1", unit, "" if row == 0 and not offset else row + offset
                )
    result = sheets.formula_changes(
        tmp_path / "source.xlsx",
        tmp_path / "final.xlsx",
        {
            "formula_count": 17,
            "results": [{"sheet": "Mesure", "cell": f"A{row}"} for row in range(1, 18)],
        },
    )
    assert result["source_value_unavailable"] == 1 and result["changed"] == result["compared"] == 16
    assert result["unexamined"] == 0 and result["examples_truncated"]
    assert len(result["examples"]) == sheets.MAX_CHANGE_EXAMPLES
    assert result["examples"][0] == {
        "sheet": "Mesure",
        "cell": "A2",
        "numeric_difference": "1",
        "previous": {"type": "n", "value": 1, "number_format": '0.00 "h"'},
        "current": {"type": "n", "value": 2, "number_format": '0.00 "h"'},
    }


def test_overflowing_filled_heading_can_be_wrapped_without_replacing_cell_contents(tmp_path):
    title = "Disponibilité des bénévoles pour les permanences du samedi"
    source = tmp_path / "source.xlsx"
    with xlsxwriter.Workbook(source) as book:
        sheet = book.add_worksheet("Équipe")
        sheet.set_column("A:B", 14)
        header = book.add_format({"bold": True, "bg_color": "#183153", "font_color": "#FFFFFF"})
        sheet.write("A1", title, header)
        sheet.merge_range("A2:B2", "Ordre du jour", header)
        sheet.write_formula("A3", "=SUM(2,3)")
        sheet.set_row(3, None, None, {"hidden": True})
        sheet.write("A4", title, header)
    result = sheets.inspect(source)
    assert result["heading_fit"] == {"count": 1, "examples": [{"sheet": "Équipe", "cell": "A1"}]}
    revised, inspection = edit(
        tmp_path,
        source,
        result["source_sha256"],
        [
            {"sheet": "Équipe", "cell": "A1", "format": {"wrap": True}},
            {"sheet": "Équipe", "cell": "A3", "format": {"bold": True}},
        ],
    )
    assert inspection["heading_fit"]["count"] == 0
    with closing(openpyxl.load_workbook(revised)) as book:
        assert book.active["A1"].value == title
        assert book.active["A3"].data_type == "f" and book.active["A3"].value == "=SUM(2,3)"
    with pytest.raises(ValueError, match="nonempty format"):
        edit(tmp_path, source, result["source_sha256"], [{"sheet": "Équipe", "cell": "A1"}])


def test_table_header_wrap_survives_table_creation_and_inspection_locates_unwrapped_header(
    tmp_path,
):
    long_header = "Différence (compté − théorique)"
    source, result = create(
        tmp_path,
        {
            "sheets": [
                {
                    "name": "Écarts",
                    "rows": [["Inventaire"], ["Référence", long_header], ["0007", -3]],
                    "column_widths": [16, 24],
                    "tables": [{"name": "Inventaire", "range": "A2:B3"}],
                }
            ]
        },
    )
    assert result["heading_fit"]["count"] == 0
    with closing(openpyxl.load_workbook(source)) as book:
        sheet = book.active
        assert sheet["B2"].alignment.wrap_text and not sheet["A2"].alignment.wrap_text
        assert sheet["B2"].value == long_header and sheet.tables["Inventaire"].ref == "A2:B3"
        assert sheet["B2"].fill.patternType is None  # The table's theme still supplies the fill.
    _, inspection = edit(
        tmp_path,
        source,
        result["source_sha256"],
        [
            {"sheet": "Écarts", "cell": "B2", "format": {"wrap": False}},
        ],
    )
    assert inspection["heading_fit"] == {
        "count": 1,
        "examples": [{"sheet": "Écarts", "cell": "B2"}],
    }


def test_header_contrast_respects_direct_colors_and_native_table_theme(tmp_path, monkeypatch):
    def header(label, **style):
        return {"value": label, "format": style}

    source, result = create(
        tmp_path,
        {
            "sheets": [
                {
                    "name": "Stock",
                    "header_row": True,
                    "rows": [
                        [header("Stock report", fill="#FFF1BC")],
                        [
                            header("Pale", fill="#D9EAF7"),
                            header("Dark", fill="#17365D"),
                            header("Explicit", fill="#D9EAF7", font_color="#FFFFFF"),
                            "Themed",
                        ],
                        [1, 2, 3, 4],
                    ],
                    "tables": [{"name": "Inventory", "range": "A2:D3"}],
                }
            ]
        },
    )
    with closing(openpyxl.load_workbook(source)) as book:
        sheet = book.active
        assert [sheet[c].font.color.rgb[-6:] for c in ("A1", "A2", "B2", "C2")] == [
            "000000",
            "000000",
            "FFFFFF",
            "FFFFFF",
        ]
        assert sheet["D2"].fill.patternType is None
        assert sheet["D2"].font.color.type == "theme"
        # A workbook authored before the correction can have a solid custom fill
        # while its native table supplies the header font.
        sheet["A2"].font = copy(sheet["D2"].font)
        legacy = tmp_path / "legacy.xlsx"
        book.save(legacy)
    assert result["header_contrast"]["count"] == 1
    issue = result["header_contrast"]["examples"][0]
    assert issue["cell"] == "C2" and issue["reason"] == "low_contrast"
    assert 1.20 < issue["ratio"] < 1.30
    monkeypatch.setattr("alysis_code.office.renderer_path", lambda: None)
    report = ArtifactChecks(tmp_path).check(source.name)
    assert report["headerContrast"] == result["header_contrast"]
    check = next(entry for entry in report["items"] if entry["id"] == "header_contrast")
    assert check["status"] == "not_checked" and "Stock!C2" in check["detail"]
    assert "formatting-only font_color" in check["detail"]
    inspected = sheets.inspect(legacy)
    assert inspected["header_contrast"]["examples"][0] == {
        "sheet": "Stock",
        "cell": "A2",
        "reason": "theme_dependent",
        "fill": "#D9EAF7",
    }
    _, repaired = edit(
        tmp_path,
        legacy,
        inspected["source_sha256"],
        [
            {"sheet": "Stock", "cell": cell, "format": {"font_color": "#17365D"}}
            for cell in ("A2", "C2")
        ],
    )
    assert repaired["header_contrast"]["count"] == 0


def test_print_coverage_can_extend_a_table_filter_and_print_area_without_changing_cells(tmp_path):
    spec = {
        "sheets": [
            {
                "name": "Écarts",
                "rows": [
                    ["Ref", "Attendu", "Compté"],
                    ["0007", 18, 15],
                    ["0042", 6, 8],
                    ["Q-021", 14, 10],
                    [],
                    ["Note", "Texte"],
                ],
                "tables": [{"name": "Inventaire", "range": "A1:C3"}],
                "page_setup": {"print_area": "A1:C3", "orientation": "landscape"},
            }
        ]
    }
    source, result = create(tmp_path, spec)
    finding = result["print_coverage"]["examples"][0]
    assert finding["first_outside_row"] == finding["through_row"] == 4
    assert finding["extended_table"] == finding["extended_print_area"] == "A1:C4"
    output, repaired = edit(
        tmp_path,
        source,
        result["source_sha256"],
        [{"sheet": "Écarts", "extend_printed_table": "Inventaire"}],
    )
    assert repaired["print_coverage"]["count"] == 0
    with closing(openpyxl.load_workbook(output)) as book:
        ws = book.active
        assert ws.tables["Inventaire"].ref == ws.tables["Inventaire"].autoFilter.ref == "A1:C4"
        assert str(ws.print_area).endswith("$A$1:$C$4")
        assert ws["A2"].value == "0007" and ws["A4"].value == "Q-021"
        assert ws["B6"].value == "Texte"
    assert sheets.inspect(source)["print_coverage"]["count"] == 1


def test_greek_create_inspect_edit_preserves_original_styles_tables_and_formulas(
    tmp_path, monkeypatch
):
    def no_network(*args, **kwargs):
        raise AssertionError("Spreadsheet adapter must remain local")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    source, result = create(tmp_path)
    original = source.read_bytes()
    assert result["formula_count"] == 1
    assert result["needs_recalculation"] is True
    assert result["formula_results"] == "not_calculated"
    assert result["cached_values"] == "not_read_or_trusted"
    assert result["visual_review"] == "not_performed"
    assert result["editable"] is True
    output, changed = edit(
        tmp_path,
        source,
        result["source_sha256"],
        [
            {"sheet": "Έσοδα", "cell": "B2", "value": 195.5},
            {"sheet": "Έσοδα", "cell": "B4", "formula": "=SUM(B2:B3)", "format": {"italic": True}},
        ],
    )
    assert source.read_bytes() == original
    assert changed["changes_applied"] == 2
    assert changed["original_sha256"] == hashlib.sha256(original).hexdigest()
    with closing(openpyxl.load_workbook(output)) as book:
        ws = book["Έσοδα"]
        assert ws["A3"].value == "Θεσσαλονίκη"
        assert ws["B2"].value == 195.5
        assert ws["B4"].value == "=SUM(B2:B3)"
        assert ws["B4"].number_format == '#,##0.00 "€"'
        assert ws["B4"].font.bold and ws["B4"].font.italic
        assert ws.freeze_panes == "A2"
        assert ws.tables["Revenue"].ref == "A1:B3"
        assert book.calculation.fullCalcOnLoad and book.calculation.forceFullCalc
    json.dumps(changed, ensure_ascii=False, allow_nan=False)


def test_only_explicit_formula_objects_make_formulas_or_links(tmp_path):
    literals = [
        "=1+1",
        "+1+1",
        "-1+1",
        "@SUM(A1:A2)",
        "https://example.com",
        "mailto:a@example.com",
        "#N/A",
    ]
    source, result = create(
        tmp_path, {"sheets": [{"name": "Data", "rows": [literals + [{"formula": "=1+1"}]]}]}
    )
    with closing(openpyxl.load_workbook(source)) as book:
        for column, literal in enumerate(literals, 1):
            cell = book.active.cell(1, column)
            assert cell.value == literal
            assert cell.data_type == "s"
            assert cell.hyperlink is None
        assert book.active["H1"].data_type == "f"
    output, edited = edit(
        tmp_path,
        source,
        result["source_sha256"],
        [
            {"sheet": "Data", "cell": "H1", "value": '=HYPERLINK("https://example.com")'},
            {"sheet": "Data", "cell": "A2", "value": "https://example.com"},
        ],
    )
    with closing(openpyxl.load_workbook(output)) as book:
        assert book.active["H1"].data_type == "s"
        assert book.active["A2"].hyperlink is None
    assert edited["formula_count"] == 0 and not edited["needs_recalculation"]


def test_formulas_never_return_cached_results_as_calculated(tmp_path):
    source = tmp_path / "source.xlsx"
    with xlsxwriter.Workbook(source) as book:
        book.add_worksheet("Data").write_formula("A1", "=2+2", None, 999)
    result = sheets.inspect(source)
    assert result["sheets"][0]["cells"][0]["formula"] == "=2+2"
    # The cached result is reported nowhere. The source hash is left out: it is random hex
    # that can contain "999" by chance.
    reported = {key: value for key, value in result.items() if key != "source_sha256"}
    assert "999" not in json.dumps(reported)
    assert result["needs_recalculation"]
    output, _ = edit(
        tmp_path, source, result["source_sha256"], [{"sheet": "Data", "cell": "A2", "value": 3}]
    )
    with closing(openpyxl.load_workbook(output, data_only=True)) as book:
        assert book.active["A1"].value is None


@pytest.mark.parametrize(
    "formula",
    [
        "=cmd|' /C calc'!A1",
        "='[other.xlsx]Sheet1'!A1",
        "=Revenue[Amount]",
        "=NamedRange",
        "=SUM(A1:A10001)",
        "=SUM(IW:IW)",
        "=SUM(1:10001)",
        "=SUM(A1:A)",
        "=SUM(A:3)",
        "={1,2}",
        "=#REF!",
        "=",
        "SUM(A1:A2)",
        "='Missing'!A1",
    ],
)
def test_unsafe_or_unsupported_explicit_formulas_fail_before_write(tmp_path, formula):
    with pytest.raises(ValueError):
        create(tmp_path, {"sheets": [{"name": "Data", "rows": [[{"formula": formula}]]}]})
    assert not (tmp_path / "source.xlsx").exists()


def test_local_cross_sheet_formula_works_with_greek_and_quoted_apostrophe(tmp_path):
    source, result = create(
        tmp_path,
        {
            "sheets": [
                {"name": "Πωλήσεις", "rows": [[4], [6]]},
                {"name": "O'Brien", "rows": [[9]]},
                {"name": "Σύνοψη", "rows": [[{"formula": "=SUM('Πωλήσεις'!A1:A2)+'O''Brien'!A1"}]]},
            ]
        },
    )
    assert result["formula_count"] == 1 and result["editable"]


def test_stale_hash_and_original_alias_are_rejected(tmp_path):
    source, result = create(tmp_path)
    original = source.read_bytes()
    change = [{"sheet": "Έσοδα", "cell": "B2", "value": 10}]
    with pytest.raises(ValueError, match="stale"):
        edit(tmp_path, source, "0" * 64, change)
    with pytest.raises(ValueError, match="expected_source_sha256"):
        sheets.edit(source, {"changes": change}, tmp_path / "other.xlsx", tmp_path)
    with pytest.raises(ValueError, match="separate output"):
        sheets.edit(
            source,
            {"expected_source_sha256": result["source_sha256"], "changes": change},
            source,
            tmp_path,
        )
    alias = tmp_path / "alias.xlsx"
    alias.hardlink_to(source)
    with pytest.raises(ValueError, match="separate output"):
        sheets.edit(
            source,
            {"expected_source_sha256": result["source_sha256"], "changes": change},
            alias,
            tmp_path,
        )
    assert original == source.read_bytes()
    assert not (tmp_path / "revised.xlsx").exists()


def test_source_changed_during_validation_fails_without_output(tmp_path, monkeypatch):
    source, result = create(tmp_path)
    load = sheets._load

    def change_after_read(data):
        source.write_bytes(source.read_bytes() + b"changed")
        return load(data)

    monkeypatch.setattr(sheets, "_load", change_after_read)
    with pytest.raises(ValueError, match="changed during edit"):
        edit(
            tmp_path,
            source,
            result["source_sha256"],
            [{"sheet": "Έσοδα", "cell": "B2", "value": 10}],
        )
    assert not (tmp_path / "revised.xlsx").exists()


@pytest.mark.parametrize(
    "part",
    [
        "xl/drawings/drawing1.xml",
        "xl/pivotTables/pivotTable1.xml",
        "customXml/item1.xml",
        "xl/printerSettings/printerSettings1.bin",
    ],
)
def test_parts_of_other_programs_survive_a_cell_edit(tmp_path, part):
    source, _ = create(tmp_path)
    kept = b"<unsupported />" if part.endswith(".xml") else bytes(range(256))
    replace_part(source, part, lambda _: kept)
    original = source.read_bytes()
    output, result = edit(
        tmp_path,
        source,
        hashlib.sha256(original).hexdigest(),
        [{"sheet": "Έσοδα", "cell": "B2", "value": 10}],
    )
    assert original == source.read_bytes()
    assert result["edit_profile"] == "cells_in_place"
    with zipfile.ZipFile(source) as before, zipfile.ZipFile(output) as after:
        assert before.namelist() == after.namelist()
        changed = {name for name in before.namelist() if before.read(name) != after.read(name)}
    assert changed == {"xl/workbook.xml", "xl/worksheets/sheet1.xml"}
    with closing(openpyxl.load_workbook(output)) as book:
        assert book["Έσοδα"]["B2"].value == 10


def test_a_signature_rejects_an_edit_without_losing_source(tmp_path):
    source, _ = create(tmp_path)
    replace_part(source, "_xmlsignatures/sig1.xml", lambda _: b"<unsupported />")
    original = source.read_bytes()
    with pytest.raises(ValueError, match="safely edited"):
        edit(
            tmp_path,
            source,
            hashlib.sha256(original).hexdigest(),
            [{"sheet": "Έσοδα", "cell": "B2", "value": 10}],
        )
    assert original == source.read_bytes()
    assert not (tmp_path / "revised.xlsx").exists()


@pytest.mark.parametrize(
    "feature",
    [
        "<extLst />",
        "<conditionalFormatting />",
        "<dataValidations />",
        "<sheetProtection />",
        "<ignoredErrors />",
        "<unknownNewFeature />",
    ],
)
def test_sheet_features_the_editor_does_not_know_survive_a_cell_edit(tmp_path, feature):
    source, _ = create(tmp_path)
    replace_part(
        source,
        "xl/worksheets/sheet1.xml",
        lambda raw: raw.replace(b"</worksheet>", feature.encode() + b"</worksheet>"),
    )
    output, _ = edit(
        tmp_path,
        source,
        hashlib.sha256(source.read_bytes()).hexdigest(),
        [{"sheet": "Έσοδα", "cell": "B2", "value": 10}],
    )
    with zipfile.ZipFile(output) as package:
        saved = package.read("xl/worksheets/sheet1.xml").decode()
    assert feature.replace(" ", "") in saved.replace(" ", "")
    # What can't be kept in place is still refused, and says so.
    with pytest.raises(ValueError, match="Layout changes"):
        edit(
            tmp_path / "again",
            source,
            hashlib.sha256(source.read_bytes()).hexdigest(),
            [{"sheet": "Έσοδα", "row_heights": {"2": 40}}],
        )


def test_a_protected_sheet_rejects_edit(tmp_path):
    source, _ = create(tmp_path)
    replace_part(
        source,
        "xl/worksheets/sheet1.xml",
        lambda raw: raw.replace(b"</sheetData>", b'</sheetData><sheetProtection sheet="1"/>'),
    )
    with pytest.raises(ValueError, match="protected"):
        edit(
            tmp_path,
            source,
            hashlib.sha256(source.read_bytes()).hexdigest(),
            [{"sheet": "Έσοδα", "cell": "B2", "value": 10}],
        )


def test_a_workbook_with_web_links_is_edited_and_keeps_them(tmp_path):
    source = tmp_path / "source.xlsx"
    with xlsxwriter.Workbook(source) as book:
        book.add_worksheet("Data").write_url("A1", "https://example.com")
    result = sheets.inspect(source)
    assert not result["editable"]
    assert "External relationships are unsupported" in result["edit_blockers"]
    assert "cells can be changed" in result["editing"]
    output, _ = edit(
        tmp_path, source, result["source_sha256"], [{"sheet": "Data", "cell": "B2", "value": 10}]
    )
    with closing(openpyxl.load_workbook(output)) as book:
        assert book["Data"]["B2"].value == 10
        assert book["Data"]["A1"].hyperlink.target == "https://example.com"


@pytest.mark.parametrize(
    "spec",
    [
        {"sheets": []},
        {"sheets": [{"name": "Data", "rows": [[1]]}] * 17},
        {"sheets": [{"name": "Data"}, {"name": "data"}]},
        {"sheets": [{"name": "bad/name"}]},
        {"sheets": [{"name": "Data", "cells": {"IW1": 1}}]},
        {"sheets": [{"name": "Data", "cells": {"A10001": 1}}]},
        {"sheets": [{"name": "Data", "cells": {"IV10000": 1}}]},
        {"sheets": [{"name": "Data", "rows": [[float("nan")]]}]},
        {"sheets": [{"name": "Data", "rows": [[10**16]]}]},
        {"sheets": [{"name": "Data", "rows": [["a" * 32768]]}]},
        {"sheets": [{"name": "Data", "rows": [["a\x00b"]]}]},
        {"sheets": [{"name": "Data", "rows": [[{"value": 1, "formula": "=1"}]]}]},
        {"sheets": [{"name": "Data", "rows": [[{"value": 1, "format": {"align": []}}]]}]},
        {
            "sheets": [
                {
                    "name": "Data",
                    "rows": [[{"value": 1, "format": {"hyperlink": "https://example.com"}}]],
                }
            ]
        },
        {"sheets": [{"name": "Data", "rows": [[1]], "cells": {"A1": 2}}]},
        {"sheets": [{"name": "Data", "rows": [[1]], "column_widths": [float("nan")]}]},
        {"sheets": [{"name": "Data", "rows": [[1]], "unsupported": True}]},
    ],
)
def test_invalid_create_specs_fail_explicitly_without_output(tmp_path, spec):
    with pytest.raises(ValueError):
        create(tmp_path, spec)
    assert not (tmp_path / "source.xlsx").exists()


def test_package_dimension_and_merge_bombs_rejected_before_loader(tmp_path, monkeypatch):
    source, _ = create(tmp_path)
    replace_part(
        source,
        "xl/worksheets/sheet1.xml",
        lambda raw: raw.replace(b'ref="A1:B4"', b'ref="A1:IV10000"'),
    )
    monkeypatch.setattr(sheets, "_load", lambda *_: pytest.fail("must not reach loader"))
    with pytest.raises(ValueError, match="limits"):
        sheets.inspect(source)


def test_package_entity_and_duplicate_parts_rejected(tmp_path):
    source, _ = create(tmp_path)
    replace_part(
        source,
        "xl/worksheets/sheet1.xml",
        lambda raw: b'<!DOCTYPE worksheet [<!ENTITY bomb "unsafe">]>' + raw,
    )
    with pytest.raises(ValueError, match="DTDs"):
        sheets.inspect(source)


def test_duplicate_zip_parts_rejected(tmp_path):
    source, _ = create(tmp_path)
    with zipfile.ZipFile(source, "a") as archive, pytest.warns(UserWarning):
        archive.writestr("xl/workbook.xml", b"<workbook />")
    with pytest.raises(ValueError, match="duplicate package"):
        sheets.inspect(source)


def test_repeated_merge_expansion_rejected_before_loader(tmp_path, monkeypatch):
    source, _ = create(tmp_path)
    merges = b"<mergeCells>" + b'<mergeCell ref="A1:E10000"/>' * 2 + b"</mergeCells>"
    replace_part(
        source,
        "xl/worksheets/sheet1.xml",
        lambda raw: raw.replace(b"</worksheet>", merges + b"</worksheet>"),
    )
    monkeypatch.setattr(sheets, "_load", lambda *_: pytest.fail("must not reach loader"))
    with pytest.raises(ValueError, match="merged-cell area"):
        sheets.inspect(source)


def test_empty_create_and_excel_future_function_roundtrip(tmp_path):
    source, result = create(
        tmp_path,
        {
            "sheets": [
                {"name": "Empty"},
                {"name": "Data", "rows": [[{"formula": '=CONCAT("a","b")'}]]},
            ]
        },
    )
    assert result["editable"] and result["sheet_count"] == 2
    output, result = edit(
        tmp_path,
        source,
        result["source_sha256"],
        [{"sheet": "Empty", "cell": "A1", "value": "filled"}],
    )
    assert result["editable"] and result["formula_count"] == 1


@pytest.mark.parametrize(
    ("written", "stored"),
    [
        ('=IFS(A1>1,"Ναι",TRUE,"IFS(")', '=_xlfn.IFS(A1>1,"Ναι",TRUE,"IFS(")'),
        ("=stdev.s(A1:A3)*2", "=_xlfn.STDEV.S(A1:A3)*2"),
        ('=_xlfn.TEXTJOIN("-",TRUE,A1:A3)', '=_xlfn.TEXTJOIN("-",TRUE,A1:A3)'),
        ("=_xlfn.VAR.S(A1:A3)+MAXIFS(A1:A3,A1:A3,2)", None),
        ("=SUMIFS(A1:A3,A1:A3,2)+NETWORKDAYS.INTL(1,9)", None),
    ],
)
def test_functions_newer_than_excel_2007_are_stored_as_excel_stores_them(tmp_path, written, stored):
    if stored is None:
        stored = written.replace("MAXIFS", "_xlfn.MAXIFS")
    rows = [[1], [2], [3], [{"formula": written}]]
    source, result = create(tmp_path, {"sheets": [{"name": "Data", "rows": rows}]})
    with closing(openpyxl.load_workbook(source)) as book:
        assert book.active["A4"].value == stored
    # What inspection returns can be written back unchanged.
    output, _ = edit(
        tmp_path,
        source,
        result["source_sha256"],
        [
            {"sheet": "Data", "cell": "B1", "formula": written},
            {"sheet": "Data", "cell": "B2", "formula": stored},
        ],
    )
    with closing(openpyxl.load_workbook(output)) as book:
        assert [book.active[ref].value for ref in ("A4", "B1", "B2")] == [stored] * 3


def test_inspect_non_finite_values_stays_json_safe_and_a_cell_can_be_repaired(tmp_path):
    source, _ = create(tmp_path, {"sheets": [{"name": "Data", "rows": [[1]]}]})
    replace_part(
        source, "xl/worksheets/sheet1.xml", lambda raw: raw.replace(b"<v>1</v>", b"<v>1e999</v>")
    )
    result = sheets.inspect(source)
    json.dumps(result, allow_nan=False)
    assert not result["editable"]
    output, _ = edit(
        tmp_path, source, result["source_sha256"], [{"sheet": "Data", "cell": "A1", "value": 1}]
    )
    assert sheets.inspect(output)["editable"]


def test_edit_non_anchor_merge_rejected(tmp_path):
    source, result = create(tmp_path)
    with closing(openpyxl.load_workbook(source)) as book:
        book.active.merge_cells("A6:B6")
        book.save(source)
    digest = sheets.inspect(source)["source_sha256"]
    with pytest.raises(ValueError, match="merged cell"):
        edit(tmp_path, source, digest, [{"sheet": "Έσοδα", "cell": "B6", "value": "changed"}])


def test_inspection_is_bounded_and_json_serializable_for_dates(tmp_path):
    source = tmp_path / "source.xlsx"
    book = openpyxl.Workbook()
    book.active["A1"] = datetime(2026, 10, 6, 14, 0)
    for row in range(2, 1200):
        book.active.cell(row, 1, "Στοιχεία")
    book.save(source)
    result = sheets.inspect(source)
    assert result["cell_count"] == 1199
    assert len(result["sheets"][0]["cells"]) == sheets.MAX_PREVIEW_CELLS
    assert result["sheets"][0]["cells_truncated"]
    assert result["sheets"][0]["cells"][0]["value"] == "2026-10-06T14:00:00"
    json.dumps(result, allow_nan=False)


def test_formatting_and_literal_table_headers(tmp_path):
    source, result = create(
        tmp_path,
        {
            "sheets": [
                {
                    "name": "Data",
                    "rows": [
                        ["=Literal", "https://example.com"],
                        [
                            {
                                "value": "00123",
                                "format": {
                                    "fill": "#ffeeaa",
                                    "font_color": "#123456",
                                    "align": "center",
                                    "wrap": True,
                                },
                            },
                            True,
                        ],
                    ],
                    "tables": [{"range": "A1:B2", "name": "SafeTable"}],
                }
            ]
        },
    )
    with closing(openpyxl.load_workbook(source)) as book:
        assert book.active["A1"].data_type == "s"
        assert book.active["B1"].hyperlink is None
        cell = book.active["A2"]
        assert cell.value == "00123"
        assert cell.fill.fgColor.rgb == "FFFFEEAA"
        assert cell.font.color.rgb == "FF123456"
        assert cell.alignment.horizontal == "center" and cell.alignment.wrap_text
        assert book.active["B2"].value is True
    assert result["editable"] and not result["needs_recalculation"]


def test_print_layout_survives_creation_and_cell_revision(tmp_path):
    spec = sheets.example_spec()
    spec["sheets"][0]["page_setup"] = {
        "orientation": "landscape",
        "fit_to_pages": [1, 0],
        "print_area": "A1:B4",
    }
    source, result = create(tmp_path, spec)
    output, _ = edit(
        tmp_path, source, result["source_sha256"], [{"sheet": "Έσοδα", "cell": "B2", "value": 130}]
    )
    for path in (source, output):
        with closing(openpyxl.load_workbook(path)) as book:
            ws = book.active
            assert ws.page_setup.orientation == "landscape"
            # OOXML's default width is one page; XlsxWriter omits that attribute.
            assert ws.page_setup.fitToWidth in {None, 1}
            assert ws.page_setup.fitToHeight == 0
            assert ws.sheet_properties.pageSetUpPr.fitToPage
            assert "$A$1:$B$4" in str(ws.print_area)


@pytest.mark.parametrize(
    "setup",
    [
        {"fit_to_pages": [True, 0]},
        {"fit_to_pages": [-1, 0]},
        {"fit_to_pages": [1]},
        {"fit_to_pages": None},
        {"orientation": "diagonal"},
        {"orientation": []},
        {"print_area": "A1:C10"},
        {"extra": True},
    ],
)
def test_invalid_print_layout_does_not_create_output(tmp_path, setup):
    spec = sheets.example_spec()
    spec["sheets"][0]["page_setup"] = setup
    with pytest.raises(ValueError):
        create(tmp_path, spec)
    assert not (tmp_path / "source.xlsx").exists()


@pytest.mark.parametrize(
    "reference,attributes",
    [
        ("'[external.xlsx]Έσοδα'!$A$1:$B$4", {}),
        ("'Other sheet'!$A$1:$B$4", {}),
        ("'Έσοδα'!$A$1:$B$4", {"localSheetId": "1"}),
        ("'Έσοδα'!$A$1:$B$4", {"name": "BusinessFormula"}),
        ("OFFSET('Έσοδα'!$A$1,0,0,4,2)", {}),
        ("'Έσοδα'!$A$1:$B$4,'Έσοδα'!$D$1:$E$4", {}),
    ],
)
def test_other_defined_names_survive_a_cell_edit_unchanged(tmp_path, reference, attributes):
    from xml.etree import ElementTree as ET

    spec = sheets.example_spec()
    spec["sheets"][0]["page_setup"] = {"print_area": "A1:B4"}
    source, _ = create(tmp_path, spec)

    def alter(data):
        root = ET.fromstring(data)
        area = root.find("{*}definedNames/{*}definedName")
        area.text = reference
        area.attrib.update(attributes)
        return ET.tostring(root)

    replace_part(source, "xl/workbook.xml", alter)
    original = source.read_bytes()
    output, _ = edit(
        tmp_path,
        source,
        hashlib.sha256(original).hexdigest(),
        [{"sheet": "Έσοδα", "cell": "B2", "value": 130}],
    )
    assert source.read_bytes() == original
    with zipfile.ZipFile(output) as package:
        area = ET.fromstring(package.read("xl/workbook.xml")).find("{*}definedNames/{*}definedName")
    assert area.text == reference


@pytest.mark.parametrize(
    ("value", "number_format", "shown"),
    [
        (46000, "dd/mm/yyyy", "09/12/2025"),
        (46000, "[$-408]d mmmm yyyy;@", "30 Σεπτεμβρίου 2026"),
        (1234567.891, '#,##0.00 "€"', "1,234,567.89 €"),
        (-1234567, "€#,##0;[Red]-€#,##0", "-€1,234,567"),
        (0.12345, '0.000% "ΦΠΑ"', "12.345% ΦΠΑ"),
        (300012345678, None, "300012345678"),
        ("=A2*2", "#,##0.00 zł", "2,469,135.78 zł"),
    ],
)
def test_columns_without_a_width_show_their_numbers(tmp_path, value, number_format, shown):
    formatted = {"formula" if isinstance(value, str) else "value": value}
    if number_format:
        formatted["format"] = {"number_format": number_format}
    rows = [["Ποσό", "Ποσό"], [1234567.89, formatted]]
    source, _ = create(tmp_path, {"sheets": [{"name": "Α", "header_row": True, "rows": rows}]})
    with closing(openpyxl.load_workbook(source)) as book:
        widths = [d.width for d in book.active.column_dimensions.values() if d.min <= 2 <= d.max]
    assert widths and widths[0] >= len(shown) + 1
    # A width the request gives is kept, as is the ordinary width of short numbers.
    sheet = {"name": "Α", "column_widths": [5], "rows": [[formatted, 7, "Μακρύ κείμενο " * 9]]}
    given = tmp_path / "given.xlsx"
    if not isinstance(value, str):
        sheets.create({"sheets": [sheet]}, given, tmp_path)
        with closing(openpyxl.load_workbook(given)) as book:
            assert 5 <= book.active.column_dimensions["A"].width < 6
            assert "B" not in book.active.column_dimensions
            # A long text at the end of a row wraps, or a printed page would cut it off.
            assert book.active.column_dimensions["C"].width > 40
            assert book.active["C1"].alignment.wrap_text


@pytest.mark.parametrize(
    ("text", "number_format", "stored"),
    [
        ("2026-03-31", "dd/mm/yyyy", datetime(2026, 3, 31)),
        ("2026-03-31T00:00:00", "[$-408]d mmmm yyyy", datetime(2026, 3, 31)),
        ("2026-03-31 14:30", 'yyyy"年"m"月"d"日" hh:mm', datetime(2026, 3, 31, 14, 30)),
        ("14:30:00", "hh:mm", time(14, 30)),
        # Text that is not a whole date, has a time zone, or has no date format stays as written.
        ("2026-02-30", "dd/mm/yyyy", "2026-02-30"),
        ("31/03/2026", "dd/mm/yyyy", "31/03/2026"),
        ("2026-03-31T14:30:00Z", "dd/mm/yyyy hh:mm", "2026-03-31T14:30:00Z"),
        ("2026-03-31", "@", "2026-03-31"),
        ("2026-03-31", '0 "ημέρες"', "2026-03-31"),
        ("2026-03-31", None, "2026-03-31"),
    ],
)
@pytest.mark.parametrize("epoch", [CALENDAR_WINDOWS_1900, CALENDAR_MAC_1904])
def test_iso_text_in_a_cell_that_displays_dates_is_stored_as_a_date(
    tmp_path, text, number_format, stored, epoch
):
    style = {"format": {"number_format": number_format}} if number_format else {}
    created = tmp_path / "created.xlsx"
    sheets.create(
        {"sheets": [{"name": "Λήξεις", "rows": [["Λήξη"], [{"value": text, **style}]]}]},
        created,
        tmp_path,
    )
    source, edited = tmp_path / "source.xlsx", tmp_path / "edited.xlsx"
    book = openpyxl.Workbook()
    book.security = None
    book.epoch = epoch
    book.active.title = "Λήξεις"
    book.active["A2"] = 45000
    book.active["A2"].number_format = number_format or "General"
    book.active["B2"] = "2026-01-01"  # Already text; an ordinary new value keeps it so.
    book.active["B2"].number_format = "dd/mm/yyyy"
    book.save(source)
    changes = [
        {"sheet": "Λήξεις", "cell": "A2", "value": text},
        {"sheet": "Λήξεις", "cell": "B2", "value": "2026-01-02"},
        {"sheet": "Λήξεις", "cell": "C2", "value": text, **style},
    ]
    sheets.edit(
        source,
        {"expected_source_sha256": sheets.inspect(source)["source_sha256"], "changes": changes},
        edited,
        tmp_path,
    )
    assert openpyxl.load_workbook(created).active["A2"].value == stored
    result = openpyxl.load_workbook(edited).active
    assert [result[ref].value for ref in ("A2", "B2", "C2")] == [stored, "2026-01-02", stored]


def test_a_table_heading_that_is_a_date_stays_text(tmp_path):
    heading = {"value": "2026-03-31", "format": {"number_format": "yyyy-mm-dd"}}
    path = tmp_path / "table.xlsx"
    sheet = {"name": "S", "rows": [[heading], [1]], "tables": [{"range": "A1:A2", "name": "T"}]}
    sheets.create({"sheets": [sheet]}, path, tmp_path)
    assert openpyxl.load_workbook(path).active["A1"].value == "2026-03-31"


def _while_loading(monkeypatch, act) -> None:
    """Run ``act`` in the middle of every workbook openpyxl loads."""
    from openpyxl.reader import excel

    real = excel.apply_stylesheet

    def apply_stylesheet(*args):
        act()
        return real(*args)

    monkeypatch.setattr(excel, "apply_stylesheet", apply_stylesheet)


def _workbook_openpyxl_changes(root: Path) -> Path:
    """Its date is outside the limits: openpyxl reads #VALUE! and only a warning says so."""
    cell = {"value": 45000, "format": {"number_format": "yyyy-mm-dd"}}
    source, _ = create(root, {"sheets": [{"name": "Plan", "rows": [["Day"], [cell]]}]})
    replace_part(
        source,
        "xl/worksheets/sheet1.xml",
        lambda raw: raw.replace(b"<v>45000</v>", b"<v>99999999999</v>"),
    )
    return source


def _collect_unclosed_file():
    class Owner:
        pass

    owner = Owner()
    owner.itself, owner.file = owner, open(__file__, "rb")
    del owner
    gc.collect()


def _warn_in_another_thread():
    thread = threading.Thread(target=warnings.warn, args=("elsewhere", DeprecationWarning))
    thread.start()
    thread.join()


@pytest.mark.filterwarnings("always")
@pytest.mark.parametrize("unrelated", [_collect_unclosed_file, _warn_in_another_thread])
def test_an_unrelated_warning_does_not_make_a_workbook_uneditable(tmp_path, monkeypatch, unrelated):
    source, _ = create(tmp_path)
    _while_loading(monkeypatch, unrelated)
    with pytest.warns((ResourceWarning, DeprecationWarning)):  # it did come during the load
        report = sheets.inspect(source)
    assert report["editable"] and report["edit_blockers"] == []
    change = {"sheet": report["sheets"][0]["name"], "cell": "B2", "value": 5}
    with pytest.warns((ResourceWarning, DeprecationWarning)):
        output, _ = edit(tmp_path, source, report["source_sha256"], [change])
    assert output.is_file()


def test_openpyxls_notice_is_heard_whatever_other_threads_do_with_warnings(tmp_path, monkeypatch):
    source = _workbook_openpyxl_changes(tmp_path)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    # Another thread began to use the process's warning state before the load. It ends in the
    # middle of it and puts back what it found.
    others = []
    # An edit can load more than once; the other thread ends in the first of them.
    _while_loading(monkeypatch, lambda: others and others.pop().__exit__(None, None, None))

    def another_begins():
        others.append(warnings.catch_warnings())
        others[-1].__enter__()

    another_begins()
    report = sheets.inspect(source)
    assert report["edit_blockers"] == ["openpyxl reported unsupported or lossy content"]
    another_begins()
    # Such a workbook is edited in place, so what openpyxl would drop stays in the file.
    output, _ = edit(tmp_path, source, digest, [{"sheet": "Plan", "cell": "A1", "value": "Date"}])
    with zipfile.ZipFile(output) as package:
        assert b"<v>99999999999</v>" in package.read("xl/worksheets/sheet1.xml")


def test_two_workbooks_loading_at_once_keep_their_own_notices(tmp_path, monkeypatch):
    for name in ("changed", "good"):
        (tmp_path / name).mkdir()
    changed = _workbook_openpyxl_changes(tmp_path / "changed").read_bytes()
    good = create(tmp_path / "good")[0].read_bytes()
    both = threading.Barrier(2, timeout=30)
    _while_loading(monkeypatch, both.wait)
    found = {}
    threads = [
        threading.Thread(target=lambda n=n, d=d: found.update({n: sheets._load(d)[1]}))
        for n, d in (("changed", changed), ("good", good))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert found == {"changed": ["openpyxl reported unsupported or lossy content"], "good": []}


def test_every_openpyxl_module_with_a_notice_about_reading_is_heard():
    package = Path(openpyxl.__file__).parent
    speaking = set()
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and "warn" == (
                getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            ):
                speaking.add(
                    ".".join(("openpyxl", *path.relative_to(package).with_suffix("").parts))
                )
    not_about_reading = {
        "openpyxl.compat.__init__",  # a deprecated function was called
        "openpyxl.worksheet._writer",
        "openpyxl.worksheet.worksheet",  # tables of a write-only sheet
        "openpyxl.xml.__init__",  # the installed lxml is too old
    }
    assert speaking - not_about_reading == set(sheets._OPENPYXL_READERS)


def _saved(tmp_path, sheet):
    output = tmp_path / "made.xlsx"
    result = sheets.create({"sheets": [{"name": "Λίστα", **sheet}]}, output, tmp_path)
    return openpyxl.load_workbook(output)["Λίστα"], result


def test_columns_without_a_width_show_their_text(tmp_path):
    rows = [["Monthly orders of all our shops in every city, 2026"], ["Product", "City", "Units"]]
    rows += [
        ["Σοκολάτα γάλακτος με αμύγδαλα", "上海市浦东新区世纪大道一百号", 3],
        ["x " * 60, "y", 4],
    ]
    ws, _ = _saved(tmp_path, {"rows": rows})
    # The title runs over the empty cells beside it; the note wraps instead of a very wide column.
    assert 28 <= ws.column_dimensions["A"].width <= 46
    assert ws["A4"].alignment.wrap_text
    assert ws.column_dimensions["B"].width >= 25
    assert ws.column_dimensions["C"].width <= 13
    given, _ = _saved_in(tmp_path, "given", {"rows": rows, "column_widths": [12, 12, 12]})
    assert given.column_dimensions["A"].width == pytest.approx(12, abs=1)


def test_a_last_column_of_notes_stays_on_the_printed_page_and_clear_of_the_numbers(tmp_path):
    note = "Καλή προσέλευση, χρειάζονται περισσότερες καρέκλες"
    rows = [["Εκδήλωση", "Έσοδα", "Σημείωση"], ["Χορός", 150.5, note], ["Έκθεση", 99, None]]
    ws, _ = _saved(tmp_path, {"rows": rows, "header_row": True})
    assert ws.column_dimensions["C"].width > 40
    assert ws["C1"].alignment.indent == ws["C2"].alignment.indent == 1
    assert not ws["A2"].alignment.indent
    # A line alone in its row still runs over the empty cells beside it.
    alone, _ = _saved_in(tmp_path, "alone", {"rows": [[note], ["Χορός", 1]]})
    assert "A" not in alone.column_dimensions


def test_a_format_alone_is_laid_over_cells_that_are_filled_elsewhere(tmp_path):
    money = {"number_format": '#,##0.00 "€"'}
    rows = [
        ["Πόλη", "Ποσό", "Ημέρα"],
        [{"value": "Αθήνα", "format": {"bold": True}}, 3, "2026-06-05"],
    ]
    cells = {
        "A1:C1": {"format": {"fill": "#DDEEFF"}},
        "A2": {"format": {"italic": True}},
        "B2:B3": {"format": money},
        "B3": {"formula": "=SUM(B2:B2)", "format": {"bold": True}},
        "C2": {"format": {"number_format": "dd/mm/yyyy"}},
    }
    ws, _ = _saved(tmp_path, {"rows": rows, "header_row": True, "cells": cells})
    assert [cell.value for cell in ws[1]] == rows[0]
    assert {cell.fill.fgColor.rgb for cell in ws[1]} == {"FFDDEEFF"}
    assert ws["A2"].value == "Αθήνα" and ws["A2"].font.bold and ws["A2"].font.italic
    assert ws["B2"].value == 3 and ws["B2"].number_format == ws["B3"].number_format
    assert ws["B3"].value == "=SUM(B2:B2)" and ws["B3"].font.bold
    assert ws["C2"].value == datetime(2026, 6, 5)
    # Fitting one of the headings to its column leaves the others as they are.
    assert ws["B1"].alignment.horizontal == "right"
    assert ws["A1"].alignment.horizontal is None


def test_a_cell_given_twice_with_the_same_content_is_one_cell_with_both_formats(tmp_path):
    rows = [
        [{"value": "Προϋπολογισμός", "format": {"bold": True}}, "2025"],
        ["Miete", 800],
        ["Summe", {"formula": "=SUM(B2:B2)"}],
        [{"value": None, "format": {"italic": True}}, True],
    ]
    cells = {
        "A1": {"value": "Προϋπολογισμός", "format": {"fill": "#DDEEFF"}},
        "B2": {"value": 800.0, "format": {"number_format": "#,##0"}},
        "B3": {"formula": "=SUM(B2:B2)", "format": {"bold": True}},
        "A4": "Rest",
        "B4": True,
    }
    ws, _ = _saved(tmp_path, {"rows": rows, "cells": cells})
    assert ws["A1"].value == "Προϋπολογισμός"
    assert ws["A1"].font.bold and ws["A1"].fill.fgColor.rgb[-6:] == "DDEEFF"
    assert ws["B2"].value == 800 and ws["B2"].number_format == "#,##0"
    assert ws["B3"].value == "=SUM(B2:B2)" and ws["B3"].font.bold
    assert ws["A4"].value == "Rest" and ws["A4"].font.italic
    assert ws["B4"].value is True


def test_every_cell_given_two_contents_is_named_at_once(tmp_path):
    rows = [["Πόλη", 1], ["Αθήνα", 2], ["1", "=B1"]]
    cells = {"A1": "City", "B1": True, "B2": {"formula": "=B1"}, "A2": "Αθήνα", "A3": 1}
    with pytest.raises(ValueError, match="twice with different contents") as refused:
        _saved(tmp_path, {"rows": rows, "cells": cells})
    said = str(refused.value)
    for named in (
        'A1 ("Πόλη" and "City")',
        "B1 (1 and true)",
        'B2 (2 and "=B1")',
        'A3 ("1" and 1)',
    ):
        assert named in said
    assert "A2" not in said

    column = {f"A{row}": "x" * 500 for row in range(1, 31)}
    with pytest.raises(ValueError, match="and 20 more") as refused:
        _saved(tmp_path, {"rows": [["y"]] * 30, "cells": column})
    assert len(str(refused.value)) < 1500


@pytest.mark.parametrize(
    ("words", "from_right"),
    [
        (["الفعالية", "ID", "ملاحظة"], True),
        (["אירוע", "הכנסות", "2025"], True),
        (["Εκδήλωση", "Έσοδα", "ملاحظة"], False),
        ([1, 2, 3], False),
    ],
)
def test_a_sheet_in_a_right_to_left_script_starts_at_the_right(tmp_path, words, from_right):
    ws, _ = _saved(tmp_path, {"rows": [words, ["A-17", "Alysis", "Κείμενο"]]})
    assert bool(ws.sheet_view.rightToLeft) is from_right


def _saved_in(tmp_path, name, sheet):
    (tmp_path / name).mkdir()
    return _saved(tmp_path / name, sheet)


def test_headings_repeat_on_printed_pages_and_the_file_stays_editable(tmp_path):
    rows = [["Πόλη", "Ποσό"]] + [["Αθήνα", number] for number in range(80)]
    ws, result = _saved(tmp_path, {"rows": rows, "header_row": True})
    assert ws.print_title_rows == "$1:$1"
    assert ws["B1"].alignment.horizontal == "right"
    assert ws["A1"].alignment.horizontal is None
    assert result["editable"]
    tabled = {"rows": [["Report"], *rows], "tables": [{"range": "A2:B82", "name": "T"}]}
    ws, _ = _saved_in(tmp_path, "tabled", tabled)
    assert ws.print_title_rows == "$2:$2"


@pytest.mark.parametrize("columns", [2, 12])
def test_a_new_sheet_prints_on_a4_unless_another_paper_is_given(tmp_path, columns):
    rows = [[f"Überschrift {n}" for n in range(columns)]] * 3
    ws, _ = _saved_in(tmp_path, "plain", {"rows": rows})
    assert int(ws.page_setup.paperSize) == 9
    ws, _ = _saved_in(tmp_path, "letter", {"rows": rows, "page_setup": {"paper": "Letter"}})
    assert int(ws.page_setup.paperSize) == 1
    # Naming the paper alone still keeps a wide sheet on one page's width.
    assert bool(ws.sheet_properties.pageSetUpPr.fitToPage) is (columns > 2)


def test_a_wide_sheet_prints_with_all_its_columns_side_by_side(tmp_path):
    few = [[f"Heading number {n}" for n in range(6)]] * 3
    ws, _ = _saved_in(tmp_path, "few", {"rows": few})
    assert ws.page_setup.orientation == "portrait"
    assert (ws.page_setup.fitToWidth or 1, ws.page_setup.fitToHeight) == (1, 0)
    rows = [[f"Heading number {n}" for n in range(12)]] * 3
    ws, _ = _saved(tmp_path, {"rows": rows})
    assert ws.page_setup.orientation == "landscape"
    assert (ws.page_setup.fitToWidth or 1, ws.page_setup.fitToHeight) == (1, 0)
    assert ws.sheet_properties.pageSetUpPr.fitToPage
    ws, _ = _saved_in(tmp_path, "own", {"rows": rows, "page_setup": {"orientation": "portrait"}})
    assert ws.page_setup.orientation == "portrait"
    assert not (ws.sheet_properties.pageSetUpPr and ws.sheet_properties.pageSetUpPr.fitToPage)


@pytest.mark.parametrize(
    "name", ["Κινήσεις", "Übersicht_2026", "Sales2026", "支出", "बिक्री", "Q1.Ventas"]
)
def test_table_names_in_every_language_are_kept(tmp_path, name):
    rows = [["Τύπος", "Ποσό"], ["α", 3], ["β", 4]]
    table = {"name": name, "range": "A1:B3"}
    path, _ = create(tmp_path, {"sheets": [{"name": "Φύλλο", "rows": rows, "tables": [table]}]})
    with closing(openpyxl.load_workbook(path)) as book:
        assert [(t.name, t.displayName) for t in book.active.tables.values()] == [(name, name)]


@pytest.mark.parametrize(
    "name", ["B12", "xfd1", "R1C1", "r", "C5", "2026", "Δύο λέξεις", "a-b", ""]
)
def test_table_names_excel_refuses_are_named(tmp_path, name):
    table = {"name": name, "range": "A1:A2"}
    with pytest.raises(ValueError, match="without spaces"):
        create(tmp_path, {"sheets": [{"name": "S", "rows": [["x"], [1]], "tables": [table]}]})
