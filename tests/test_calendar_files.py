"""Calendar and contact files open in the programs people use, which hold to the format."""

from __future__ import annotations

import re

import pytest

from alysis_code.calendar_files import ready_to_open, unfolded

EVENT = """BEGIN:VEVENT
DTSTART;TZID=Europe/Athens:20270105T090000
DTEND;TZID=Europe/Athens:20270105T100000
SUMMARY:Οδοντίατρος, δεύτερος όροφος; με κάρτα
END:VEVENT"""


def calendar(*events):
    return "\n".join(["BEGIN:VCALENDAR", *events, "END:VCALENDAR"])


def test_what_a_calendar_asks_for_and_nobody_writes_is_added():
    made = ready_to_open(calendar(EVENT, EVENT.replace("0105", "0106")), "VCALENDAR")
    lines = unfolded(made)
    assert {"VERSION:2.0", "PRODID:-//Alysis//Owls//EN"} <= set(lines[1:3])
    assert "SUMMARY:Οδοντίατρος\\, δεύτερος όροφος\\; με κάρτα" in lines
    ids = [line for line in lines if line.startswith("UID:")]
    assert len(ids) == len(set(ids)) == 2
    assert sum(bool(re.fullmatch(r"DTSTAMP:\d{8}T\d{6}Z", line)) for line in lines) == 2
    assert "\n" not in made.replace("\r\n", "") and made.endswith("END:VCALENDAR\r\n")
    assert ready_to_open("\n".join(lines), "VCALENDAR") == made


def test_a_long_line_is_folded_between_its_characters():
    summary = "Συνάντηση με τον 建筑师 " * 12
    made = ready_to_open(calendar(EVENT.replace("Οδοντίατρος", summary)), "VCALENDAR")
    assert max(len(line) for line in made.encode().split(b"\r\n")) <= 75
    assert any(summary in line for line in unfolded(made))


def test_a_day_is_marked_as_one_and_an_id_used_twice_is_not():
    day = "BEGIN:VEVENT\nUID:1\nDTSTART:20270105\nSUMMARY:Geburtstag\nEND:VEVENT"
    lines = unfolded(ready_to_open(calendar(day, day.replace("0105", "0106")), "VCALENDAR"))
    assert "DTSTART;VALUE=DATE:20270105" in lines
    assert lines.count("UID:1") == 1 and sum(line.startswith("UID:") for line in lines) == 2
    # One date of a series that differs keeps the id of the series.
    moved = day.replace("SUMMARY", "RECURRENCE-ID:20270112\nSUMMARY")
    assert unfolded(ready_to_open(calendar(day, moved), "VCALENDAR")).count("UID:1") == 2


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Zahnarzt am 5. Januar", "BEGIN:VCALENDAR"),
        (calendar(), "no entry"),
        (calendar(EVENT).removesuffix("\nEND:VCALENDAR"), "END:VCALENDAR is missing"),
        (calendar(EVENT.replace("END:VEVENT", "")), "VEVENT is still open"),
        (calendar(EVENT.replace("20270105T09", "2027-01-05T09")), "isn't a date"),
        (calendar(EVENT.replace("20270105", "20270231")), "isn't a date"),
        (calendar(EVENT.replace("T100000", "T080000")), "ends before"),
        (calendar(EVENT.replace("DTSTART", "X-START")), "no DTSTART"),
        (calendar(EVENT.replace("δεύτερος", "\nδεύτερος")), "line break"),
        (
            calendar("BEGIN:VEVENT\nDTSTART:20270105\nDTEND:20270105\nEND:VEVENT"),
            "day after the last",
        ),
    ],
)
def test_a_mistake_only_the_writer_can_put_right_is_named(text, reason):
    with pytest.raises(ValueError, match=reason):
        ready_to_open(text, "VCALENDAR")


def test_times_that_cannot_be_compared_are_left_alone():
    flight = EVENT.replace(
        "DTEND;TZID=Europe/Athens:20270105T100000", "DTEND;TZID=America/New_York:20270105T060000"
    )
    assert "DTEND;TZID=America/New_York:20270105T060000" in ready_to_open(
        calendar(flight), "VCALENDAR"
    )


def test_contacts_get_what_phones_need():
    cards = "BEGIN:VCARD\nFN:Εύα Μπ\nitem1.TEL;TYPE=cell:+30 694\nEND:VCARD\n" * 2
    lines = unfolded(ready_to_open(cards, "VCARD"))
    assert lines.count("VERSION:3.0") == lines.count("N:Εύα Μπ;;;;") == 2
    with pytest.raises(ValueError, match="no FN"):
        ready_to_open("BEGIN:VCARD\nTEL:1\nEND:VCARD", "VCARD")
