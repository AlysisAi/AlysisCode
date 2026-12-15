"""Conditional-format comparisons are preserved for text in any language and any Excel row."""

from __future__ import annotations

import hashlib
import json
import zipfile
from types import SimpleNamespace

import pytest
from lxml import etree
from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import PatternFill

from alysis_code.office import __main__ as native
from alysis_code.office import calculation, preserved_cells

NS = "{" + calculation.NS + "}"
UNSUPPORTED = "Only ordinary local conditional-format comparisons are preserved"
OUTSIDE = "outside the preserved-cells profile"


def _conditional_format(formula: str):
    element = etree.Element(NS + "conditionalFormatting", sqref="C2:C20")
    rule = etree.SubElement(element, NS + "cfRule", type="expression", priority="1", dxfId="0")
    etree.SubElement(rule, NS + "formula").text = formula
    return element


@pytest.mark.parametrize(
    "formula",
    [
        '$C2="Καθυστέρηση"',
        '$C2="Überfällig"',
        '$C2="延迟"',
        '$C2="متأخر"',
        '$C2="Say ""hi"" first"',
        '$C2<>"YES"',
        "$C$1048576>=1.5E+3",
        "$C2<2.5e-4",
        "C2>=-40",
    ],
)
def test_comparison_with_one_constant_is_admitted(formula):
    preserved_cells._check_conditional_format(_conditional_format(formula), dxf_count=1)


@pytest.mark.parametrize(
    ("formula", "message"),
    [
        ('$C2="Καθυστέρηση"&"!"', UNSUPPORTED),
        ('SUM($C2:$C9)>"延迟"', UNSUPPORTED),
        ('Archive!$C2="Überfällig"', UNSUPPORTED),
        ("$C2:$C3=1", UNSUPPORTED),
        ('$C2 = "x"', UNSUPPORTED),
        ("$C2=TRUE", UNSUPPORTED),
        ("$C2=inf", UNSUPPORTED),
        ("$C2=1e999", UNSUPPORTED),
        ('$C2=""', UNSUPPORTED),
        ('$C2="unterminated', UNSUPPORTED),
        ("$C$1048577=1", OUTSIDE),
        ('$IW2="Καθυστέρηση"', OUTSIDE),
    ],
)
def test_other_rule_shapes_are_still_refused(formula, message):
    with pytest.raises(ValueError, match=message):
        preserved_cells._check_conditional_format(_conditional_format(formula), dxf_count=1)


def _workbook(path, rules):
    book = Workbook()
    sheet = book.active
    sheet.title = "Εργασίες"
    sheet.append(["Κατάσταση", "Ποσό"])
    sheet.append(["Καθυστέρηση", 1500])
    sheet.append(["延迟", 20])
    for formula in rules:
        sheet.conditional_formatting.add(
            "A2:B3",
            FormulaRule(formula=[formula], fill=PatternFill("solid", fgColor="00A02020")),
        )
    book.save(path)
    book.close()
    return path


def _edit(source, monkeypatch):
    monkeypatch.setattr(
        native, "office_capability_status", lambda: {"calculation": {"state": "unavailable"}}
    )
    spec = source.parent / "edit.json"
    spec.write_text(
        json.dumps(
            {
                "expected_source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "profile": preserved_cells.PROFILE,
                "changes": [{"sheet": "Εργασίες", "cell": "B2", "value": 1750}],
            }
        ),
        encoding="utf-8",
    )
    return native.run(
        SimpleNamespace(
            command="edit",
            source=source.name,
            spec=spec.name,
            output="new.xlsx",
            workspace=str(source.parent),
        )
    )


def _conditional_formats(path):
    with zipfile.ZipFile(path) as archive:
        sheet = etree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    return list(sheet.iter(NS + "conditionalFormatting"))


def test_edit_keeps_rules_with_text_in_other_languages(tmp_path, monkeypatch):
    rules = ['$A2="Καθυστέρηση"', '$A2="延迟"', '$A2="Say ""hi"""', "$B2>=1.5E+3"]
    source = _workbook(tmp_path / "source.xlsx", rules)

    receipt = _edit(source, monkeypatch)

    output = tmp_path / receipt["output"]
    assert receipt["details"]["changes_applied"] == 1
    before, after = _conditional_formats(source), _conditional_formats(output)
    assert [f.text for e in before for f in e.iter(NS + "formula")] == rules
    assert [etree.tostring(e) for e in after] == [etree.tostring(e) for e in before]


def test_edit_still_refuses_a_rule_outside_the_profile(tmp_path, monkeypatch):
    source = _workbook(tmp_path / "source.xlsx", ['$A2="Καθυστέρηση"&"!"'])

    with pytest.raises(ValueError, match=UNSUPPORTED):
        _edit(source, monkeypatch)
    assert not (tmp_path / "new.xlsx").exists()
