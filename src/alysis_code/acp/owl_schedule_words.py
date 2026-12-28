"""A routine's time as a person says it, for the card that asks about a change."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = (
    "January February March April May June July August September October November December"
).split()
_PLACES = {"1": "first", "2": "second", "3": "third", "4": "fourth", "5": "fifth", "L": "last"}
_ZONES = ("timeZone", "timezone", "time_zone", "zone")
_CLOCK = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")


def schedule_words(schedule: dict[str, Any]) -> str | None:
    """None for anything it can't say in full: the card then lists what was sent."""
    sent = {key: value for key, value in schedule.items() if value is not None}
    kind = sent.pop("type", None)
    zones = [sent.pop(key) for key in _ZONES if key in sent]
    try:
        words = _KINDS[kind](sent)
        # What is left was not said, so it may not be dropped either.
        if not words or sent or len(zones) > 1:
            return None
        return words + "".join(f" ({_zone(zone)})" for zone in zones)
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def _zone(name: str) -> str:
    place = name.rsplit("/", 1)[-1].replace("_", " ")
    return place if "/" not in name else f"{place} time"


def _time(value: str) -> str:
    clock = _CLOCK.fullmatch(value)
    if clock is None:
        raise ValueError(value)
    return f"{int(clock[1]):02}:{clock[2]}"


def _on_days(days: list[str]) -> str:
    chosen = {day.lower() for day in days}
    if not chosen or chosen - set(_DAYS):
        raise ValueError("days")
    if len(chosen) == 7:
        return "Every day"
    if chosen == set(_DAYS[:5]):
        return "Every weekday"
    names = [day.capitalize() for day in _DAYS if day in chosen]
    return "Every " + " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


def _clock(sent: dict[str, Any]) -> str:
    days = sent.pop("weekdays", None)
    return f"{_on_days(list(_DAYS) if days is None else days)} at {_time(sent.pop('time'))}"


def _moment(value: str) -> str:
    at = datetime.fromisoformat(value)
    offset = f" (UTC{at:%:z})" if at.utcoffset() is not None else ""
    return f"{at:%b} {at.day}, {at.year}, {at:%H:%M}{offset}".replace("(UTC+00:00)", "(UTC)")


def _once(sent: dict[str, Any]) -> str:
    return f"Once on {_moment(sent.pop('at'))}"


def _interval(sent: dict[str, Any]) -> str:
    if sent.get("every_minutes") == 1440 and "starts_at" in sent and "window_start" not in sent:
        return _once_a_day(sent)
    minutes = sent.pop("every_minutes", None)
    parts = []
    if minutes is not None:
        if type(minutes) is not int or minutes < 1:
            raise ValueError("minutes")
        hours, rest = divmod(minutes, 60)
        count, unit = (hours, "hour") if not rest else (minutes, "minute")
        parts.append(f"Every {unit}" if count == 1 else f"Every {count} {unit}s")
    if "weekdays" in sent:
        days = _on_days(sent.pop("weekdays"))
        parts.append("on " + days.removeprefix("Every ") if minutes is not None else days)
    if sent.pop("every_day", False) is True:
        parts.append("every day")
    if "window_start" in sent and "window_end" in sent:
        parts.append(f"from {_time(sent.pop('window_start'))} to {_time(sent.pop('window_end'))}")
    if sent.pop("all_day", False) is True:
        parts.append("all day")
    if "starts_at" in sent:
        parts.append(f"starting {_moment(sent.pop('starts_at'))}")
    if "ends_at" in sent:
        parts.append(f"until {_moment(sent.pop('ends_at'))}")
    if sent.pop("never_ends", False) is True:
        parts.append("without an end")
    words = ", ".join(parts)
    return words[:1].upper() + words[1:]


def _once_a_day(sent: dict[str, Any]) -> str:
    """Days with a start or an end can only be sent as an interval; nobody says "every 24 hours"."""
    del sent["every_minutes"]
    start = datetime.fromisoformat(sent.pop("starts_at"))
    words = f"{_on_days(sent.pop('weekdays', list(_DAYS)))} at {start:%H:%M}"
    words += f", starting {_moment(start.isoformat()).replace(f', {start:%H:%M}', '')}"
    if "ends_at" in sent:
        words += f", until {_moment(sent.pop('ends_at'))}"
    for flag in ("every_day", "all_day", "never_ends"):
        if sent.get(flag) is True:
            del sent[flag]
    return words


def _cron(sent: dict[str, Any]) -> str:
    minute, hour, day, month, weekday = sent.pop("expression").split()
    times = [_time(f"{each}:{int(minute):02}") for each in sorted(set(hour.split(",")), key=int)]
    at = "at " + " and ".join(filter(None, [", ".join(times[:-1]), times[-1]]))
    if weekday != "*":
        if (day, month) != ("*", "*"):
            raise ValueError("both")
        if nth := re.fullmatch(r"(\w+)#([1-5])|(\w+)L", weekday):
            name, place = (nth[1], nth[2]) if nth[1] else (nth[3], "L")
            return f"Monthly on the {_PLACES[place]} {_weekday(name).capitalize()} {at}"
        days: list[str] = []
        for part in weekday.split(","):
            first, _, last = part.partition("-")
            start = _DAYS.index(_weekday(first))
            end = _DAYS.index(_weekday(last)) if last else start
            days += [_DAYS[n % 7] for n in range(start, end + (7 if end < start else 0) + 1)]
        return f"{_on_days(days)} {at}"
    if month != "*":
        return f"Yearly on {_month(month)} {_day(day)} {at}"
    if day == "*":
        return f"Every day {at}"
    return f"Monthly on the last day {at}" if day == "L" else f"Monthly on day {_day(day)} {at}"


def _day(value: str) -> int:
    if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 31:
        raise ValueError(value)
    return int(value)


def _month(value: str) -> str:
    if value.isdigit():
        return dict(enumerate(_MONTHS, 1))[int(value)]
    return {name[:3].upper(): name for name in _MONTHS}[value.upper()]


def _weekday(value: str) -> str:
    if value.isdigit():
        return ("sunday", *_DAYS)[int(value)]
    return {day[:3].upper(): day for day in _DAYS}[value.upper()]


_KINDS = {
    "once": _once,
    "daily": _clock,
    "weekly": _clock,
    "interval": _interval,
    "cron": _cron,
}
