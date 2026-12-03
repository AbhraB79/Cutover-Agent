"""Unit tests for the small, pure parsing rules of FR-01 plan ingestion."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from cutover.engine.plan_import import (
    combine_datetime,
    find_cycle_members,
    parse_critical,
    parse_duration,
    parse_percent,
    split_predecessors,
)

IST = ZoneInfo("Asia/Kolkata")


# --- duration -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("0.5h", 30),
        ("1d", 1440),
        ("1.5d", 2160),
        ("11d", 11 * 1440),
        ("2h", 120),
        ("45m", 45),
        (" 1 d ", 1440),
        ("1D", 1440),
        ("3 hrs", 180),
        ("2 days", 2880),
    ],
)
def test_parse_duration_units(text, minutes):
    assert parse_duration(text, day_hours=24) == minutes


def test_parse_duration_respects_day_hours():
    # WHY: some programmes plan in 8h working days; DAY_HOURS makes that a setting.
    assert parse_duration("1d", day_hours=8) == 480
    assert parse_duration("1.5d", day_hours=8) == 720


def test_parse_duration_blank_is_none():
    assert parse_duration(None, day_hours=24) is None
    assert parse_duration("", day_hours=24) is None


@pytest.mark.parametrize("bad", ["abc", "1x", "-1d", "1", 5, "1.2.3h"])
def test_parse_duration_rejects_unclear_text(bad):
    # A bare number is ambiguous (hours? days?) -> refuse rather than guess.
    with pytest.raises(ValueError):
        parse_duration(bad, day_hours=24)


# --- predecessors -------------------------------------------------------------


def test_split_predecessors_comma_semicolon_and_spaces():
    assert split_predecessors("A, B;C ;; D,") == ["A", "B", "C", "D"]


def test_split_predecessors_blank_and_duplicates():
    assert split_predecessors(None) == []
    assert split_predecessors("  ") == []
    assert split_predecessors("A,A, B") == ["A", "B"]


# --- cycles -------------------------------------------------------------------


def test_no_cycle():
    assert find_cycle_members({"A": [], "B": ["A"], "C": ["A", "B"]}) == []


def test_simple_and_self_cycles():
    cycles = find_cycle_members({"A": ["C"], "B": ["A"], "C": ["B"], "D": ["D"], "E": ["A"]})
    as_sets = sorted(sorted(c) for c in cycles)
    assert as_sets == [["A", "B", "C"], ["D"]]  # E only depends on a cycle; not a member


def test_cycle_ignores_unknown_ids():
    assert find_cycle_members({"A": ["ZZZ"]}) == []


# --- dates and times ----------------------------------------------------------


def test_combine_date_and_time_in_timezone():
    dt = combine_datetime(date(2026, 12, 5), time(8, 30), IST)
    assert dt == datetime(2026, 12, 5, 8, 30, tzinfo=IST)


def test_combine_excel_datetime_and_string_time():
    dt = combine_datetime(datetime(2026, 12, 5, 0, 0), "14:15", IST)
    assert dt == datetime(2026, 12, 5, 14, 15, tzinfo=IST)


def test_combine_string_formats():
    assert combine_datetime("2026-12-05", "8:00 PM", IST) == datetime(2026, 12, 5, 20, 0, tzinfo=IST)
    assert combine_datetime("05.12.2026", "07:05", IST) == datetime(2026, 12, 5, 7, 5, tzinfo=IST)
    assert combine_datetime("05/12/2026", None, IST) == datetime(2026, 12, 5, 0, 0, tzinfo=IST)


def test_combine_date_with_embedded_time_and_blank_time():
    assert combine_datetime(datetime(2026, 12, 5, 9, 45), None, IST) == datetime(2026, 12, 5, 9, 45, tzinfo=IST)


def test_combine_missing_date_is_none():
    assert combine_datetime(None, time(8, 0), IST) is None


@pytest.mark.parametrize(("d", "t"), [("not a date", None), ("2026-12-05", "25:99")])
def test_combine_bad_values_raise(d, t):
    with pytest.raises(ValueError):
        combine_datetime(d, t, IST)


# --- percent and critical -----------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), (0.5, 50.0), (1, 100.0), (0, 0.0), (75, 75.0), ("40%", 40.0), ("40", 40.0)],
)
def test_parse_percent(value, expected):
    assert parse_percent(value) == expected


@pytest.mark.parametrize("bad", ["abc", 150, -5, "120%"])
def test_parse_percent_rejects(bad):
    with pytest.raises(ValueError):
        parse_percent(bad)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, False), ("Y", True), ("y", True), ("Yes", True), ("N", False), ("no", False), (True, True)],
)
def test_parse_critical(value, expected):
    assert parse_critical(value) is expected


def test_parse_critical_rejects_unclear():
    with pytest.raises(ValueError):
        parse_critical("maybe")
