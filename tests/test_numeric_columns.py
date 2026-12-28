"""Which cells and columns of a table count as numbers."""

import pytest

from alysis_code.office.numeric_columns import is_number, number_columns


@pytest.mark.parametrize(
    "text",
    "12|1,234|1.234,50 €|€ 1.234,50|$12.5|-4.2 %|+13.4%|(1,200)|USD 12|12 EUR|1 234 567|1'234.50|−7|¥5000".split(
        "|"
    ),
)
def test_amounts_are_numbers(text):
    assert is_number(text)


@pytest.mark.parametrize(
    "text",
    "2026-03-31|31/12/2026|1.2.3.4|+30 210 1234567|A12|12 Main St|Q1|14:30|3 kg of tea|12.03.2026|".split(
        "|"
    ),
)
def test_dates_codes_and_text_are_not(text):
    assert not is_number(text)


def test_a_gap_does_not_change_a_column_of_numbers():
    rows = [["Αθήνα", "12", "x"], ["上海", "–", "3"], ["", "", ""]]
    assert number_columns(rows) == {1}
