"""How a table's columns share its width in the PDFs and Word files that owls make."""

from __future__ import annotations

import pytest

from alysis_code.documents.__main__ import _story
from alysis_code.office.column_widths import share_width


def test_short_columns_keep_their_text_on_one_line_and_the_longest_wraps():
    widths = share_width([5, 12, 90, 10], [5, 6, 12, 10], 60, 6000)
    assert sum(widths) == 6000
    assert widths[0] >= 500 and widths[1] >= 1200 and widths[3] >= 1000
    assert widths[2] == max(widths)


def test_when_not_every_longest_word_fits_the_short_ones_stay_whole():
    widths = share_width([30, 8, 8, 25], [22, 8, 8, 22], 46, 4600)
    assert sum(widths) == 4600
    assert widths[1] >= 800 and widths[2] >= 800
    assert widths[0] == pytest.approx(widths[3], abs=1)


@pytest.mark.parametrize(
    ("header", "short", "long"),
    [
        ("Task", "Book the ferry", "Ask for the early boat, as the later one is full. " * 4),
        ("Εργασία", "Κλείσε το πλοίο", "Ζήτα το πρωινό, γιατί το επόμενο είναι γεμάτο. " * 4),
        ("名称", "苹果", "这是一个非常长的说明文字没有空格所以必须在字符之间换行" * 4),
    ],
)
@pytest.mark.parametrize("size", [10.5, 18])
def test_a_pdf_tables_columns_follow_what_they_hold(header, short, long, size):
    story = _story(
        f"| {header} | {header} |\n| --- | --- |\n| {short} | {long} |", {"body": {"size": size}}
    )
    table = next(part for part in story if hasattr(part, "_cellvalues"))
    first, second = table._colWidths
    assert first + second == pytest.approx(595.28 - 120, abs=0.1)
    assert second > first
    cell = table._cellvalues[1][0]
    cell.wrap(first - 14, 1e6)
    assert len(cell.blPara.lines) == 1
