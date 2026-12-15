from __future__ import annotations

import hashlib

import pytest
from openpyxl import load_workbook

from alysis_code.office import sheets


@pytest.fixture
def workbook(tmp_path):
    source = tmp_path / "source.xlsx"
    sheets.create(
        {
            "sheets": [
                {
                    "name": "Plan",
                    "rows": [["Cost", 25, None], ["Total"]],
                    "cells": {"B2": {"formula": "=B1*2"}, "C2": {"value": "Note"}},
                    "page_setup": {"orientation": "portrait", "print_area": "A1:B2"},
                },
                {
                    "name": "Archive",
                    "rows": [["Preserve", 100], ["History"]],
                    "cells": {"B2": {"formula": "=B1+1"}},
                    "page_setup": {
                        "orientation": "landscape",
                        "fit_to_pages": [2, 3],
                        "print_area": "A1:B2",
                    },
                },
            ]
        },
        source,
        tmp_path,
    )
    return source, hashlib.sha256(source.read_bytes()).hexdigest()


def test_edit_print_setup_keeps_source_archive_and_formulas(workbook, tmp_path):
    source, digest = workbook
    output = tmp_path / "result.xlsx"
    result = sheets.edit(
        source,
        {
            "expected_source_sha256": digest,
            "changes": [
                {"sheet": "Plan", "cell": "B1", "value": 30},
                {
                    "sheet": "Plan",
                    "page_setup": {"orientation": "landscape", "fit_to_pages": [1, 0]},
                },
            ],
        },
        output,
        tmp_path,
    )
    assert result["status"] == "edited"
    assert result["original_sha256"] == digest
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
    book = load_workbook(output)
    try:
        assert book.sheetnames == ["Plan", "Archive"]
        plan, archive = book["Plan"], book["Archive"]
        assert plan["B1"].value == 30
        assert plan["B2"].value == "=B1*2"
        assert plan["C2"].value == "Note"
        assert plan.print_area == "'Plan'!$A$1:$B$2"
        assert plan.page_setup.orientation == "landscape"
        assert plan.sheet_properties.pageSetUpPr.fitToPage is True
        assert (plan.page_setup.fitToWidth, plan.page_setup.fitToHeight) == (1, 0)
        assert archive["A2"].value == "History"
        assert archive["B2"].value == "=B1+1"
        assert archive.print_area == "'Archive'!$A$1:$B$2"
        assert archive.page_setup.orientation == "landscape"
        assert archive.sheet_properties.pageSetUpPr.fitToPage is True
        assert (archive.page_setup.fitToWidth, archive.page_setup.fitToHeight) == (2, 3)
    finally:
        book.close()


@pytest.mark.parametrize(
    ("setup", "error"),
    [
        ({"orientation": "sideways"}, "page_setup.orientation"),
        ({"fit_to_pages": [True, 1]}, "page_setup.fit_to_pages"),
        ({"fit_to_pages": [0, 11]}, "page_setup.fit_to_pages"),
        ({"fit_to_pages": [1]}, "page_setup.fit_to_pages"),
        ({"print_area": "A1:A1"}, "Unsupported page_setup keys"),
        ({}, "at least one field"),
    ],
)
def test_invalid_edit_print_setup_does_not_save_other_changes(workbook, tmp_path, setup, error):
    source, digest = workbook
    output = tmp_path / "result.xlsx"
    with pytest.raises(ValueError, match=error):
        sheets.edit(
            source,
            {
                "expected_source_sha256": digest,
                "changes": [
                    {"sheet": "Plan", "cell": "B1", "value": 99},
                    {"sheet": "Plan", "page_setup": setup},
                ],
            },
            output,
            tmp_path,
        )
    assert not output.exists()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest


def test_orientation_only_preserves_existing_fit(workbook, tmp_path):
    source, digest = workbook
    output = tmp_path / "result.xlsx"
    sheets.edit(
        source,
        {
            "expected_source_sha256": digest,
            "changes": [{"sheet": "Archive", "page_setup": {"orientation": "portrait"}}],
        },
        output,
        tmp_path,
    )
    book = load_workbook(output)
    try:
        archive = book["Archive"]
        assert archive.page_setup.orientation == "portrait"
        assert archive.sheet_properties.pageSetUpPr.fitToPage is True
        assert (archive.page_setup.fitToWidth, archive.page_setup.fitToHeight) == (2, 3)
    finally:
        book.close()


def test_print_setup_does_not_make_protected_source_editable(tmp_path):
    from xlsxwriter import Workbook

    source = tmp_path / "protected.xlsx"
    with Workbook(source) as book:
        sheet = book.add_worksheet("Sheet1")
        sheet.write("A1", "Do not touch")
        sheet.protect("sample-password")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    output = tmp_path / "result.xlsx"
    with pytest.raises(ValueError, match="sheetProtection"):
        sheets.edit(
            source,
            {
                "expected_source_sha256": digest,
                "changes": [{"sheet": "Sheet1", "page_setup": {"fit_to_pages": [1, 1]}}],
            },
            output,
            tmp_path,
        )
    assert not output.exists()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
