"""The pay problems found in the pre-production review, one test each.

* one forgotten clock-out flipped every later scan and paid huge overtime;
* two clock-ins in a row paid the day twice;
* changing somebody's shift (or a shift's times) repriced hours already worked;
* night shifts across the clock change were paid by wall-clock time;
* working past six hours could pay less than stopping at six (break cliff).

Times below are UTC unless they say otherwise. January is GMT, so local and UTC
agree there; the clock-change tests use the real 2026 change dates.
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from app.models import DIRECTION_IN, DIRECTION_OUT, AttendanceEvent, ShiftPattern
from app.services import attendance
from app.services.timesheet import ShiftRules, build_timesheet, pair_events, summarise

from .conftest import make_employee

LONDON = ZoneInfo("Europe/London")


def _day_shift(db, **kwargs) -> ShiftPattern:
    """07:30-16:00 with a 30-minute lunch after six hours, as the default."""
    values = dict(
        name="Days",
        start_time=dt.time(7, 30),
        end_time=dt.time(16, 0),
        unpaid_break_minutes=30,
        break_applies_after_minutes=360,
        is_default=True,
    )
    values.update(kwargs)
    pattern = ShiftPattern(**values)
    db.session.add(pattern)
    db.session.commit()
    return pattern


def _night_shift(db, **kwargs) -> ShiftPattern:
    values = dict(
        name="Nights",
        start_time=dt.time(22, 0),
        end_time=dt.time(7, 0),
        unpaid_break_minutes=30,
        break_applies_after_minutes=360,
    )
    values.update(kwargs)
    pattern = ShiftPattern(**values)
    db.session.add(pattern)
    db.session.commit()
    return pattern


def _scan(employee, when: dt.datetime, direction: str | None = None):
    """A kiosk scan at *when*, with the kiosk's guards switched on."""
    return attendance.record_clock(
        employee,
        direction=direction,
        occurred_at=when,
        cooldown_seconds=0,
        min_out_seconds=10,
        refuse_repeat_in=True,
    )


def _event(employee, direction, moment):
    return AttendanceEvent(employee_id=employee.id, direction=direction, occurred_at=moment)


# --------------------------------------------------------------------------
# Forgotten clock-outs
# --------------------------------------------------------------------------
def test_a_forgotten_clock_out_does_not_flip_the_rest_of_the_week(db):
    """Forgot to clock out on Monday; Tuesday to Friday must still pair up.

    Before the fix, Tuesday's arrival was recorded as OUT and every later scan
    was backwards: the week paid 67.75 hours with 27.75 overtime for 40 worked.
    """
    _day_shift(db)
    employee = make_employee(db)

    _scan(employee, dt.datetime(2026, 1, 12, 7, 28))  # Monday in, never out
    recorded = []
    for day in range(13, 17):  # Tuesday to Friday
        recorded.append(_scan(employee, dt.datetime(2026, 1, day, 7, 28)).direction)
        recorded.append(_scan(employee, dt.datetime(2026, 1, day, 16, 2)).direction)

    assert recorded == ["in", "out"] * 4

    shifts = build_timesheet(dt.date(2026, 1, 12), dt.date(2026, 1, 18), LONDON)
    assert max(shift.hours or 0 for shift in shifts) < 9
    monday = shifts[0]
    assert monday.clock_out is None
    assert monday.display_issue.startswith("Did not clock out")
    total = summarise(shifts)[0]
    assert total.paid_hours == pytest.approx(40.0)  # Monday assumed to 16:00
    assert total.overtime_hours == 0.0


def test_a_day_worker_is_clocked_in_the_morning_after_a_missed_clock_out(db):
    """Clocked in at 16:00, forgot to clock out: 07:30 next day is an arrival.

    Only 15.5 hours later, so the hour limit alone would not catch it.
    """
    _day_shift(db)
    employee = make_employee(db)
    _scan(employee, dt.datetime(2026, 1, 12, 16, 0))

    next_morning = dt.datetime(2026, 1, 13, 7, 30)
    assert attendance.next_direction(employee.id, at=next_morning) == "in"
    assert not attendance.is_clocked_in(employee.id, at=next_morning)


def test_a_night_worker_is_still_clocked_out_next_morning(db):
    """A shift crossing midnight is not cut off at midnight."""
    nights = _night_shift(db)
    employee = make_employee(db, shift_pattern_id=nights.id)
    _scan(employee, dt.datetime(2026, 1, 12, 21, 55))

    morning = dt.datetime(2026, 1, 13, 7, 2)
    assert attendance.next_direction(employee.id, at=morning) == "out"
    assert _scan(employee, morning).direction == "out"


def test_with_no_shift_a_clock_in_expires_after_max_shift_hours(db, app):
    employee = make_employee(db)
    _scan(employee, dt.datetime(2026, 1, 12, 7, 0))

    assert attendance.next_direction(employee.id, at=dt.datetime(2026, 1, 12, 22, 59)) == "out"
    assert attendance.next_direction(employee.id, at=dt.datetime(2026, 1, 12, 23, 0)) == "in"

    app.config["MAX_SHIFT_HOURS"] = 12
    assert attendance.next_direction(employee.id, at=dt.datetime(2026, 1, 12, 19, 0)) == "in"


def test_clockings_too_far_apart_are_never_paired_into_one_shift(db):
    """Old data already flipped by the toggle: IN Monday, OUT Tuesday morning."""
    pattern = _day_shift(db)
    employee = make_employee(db)
    events = [
        _event(employee, DIRECTION_IN, dt.datetime(2026, 1, 12, 7, 30)),
        _event(employee, DIRECTION_OUT, dt.datetime(2026, 1, 13, 7, 30)),
    ]
    shifts = pair_events(employee, events, LONDON, pattern=pattern)

    assert [shift.issue for shift in shifts] == ["No clock-out recorded", "No clock-in recorded"]
    assert all(shift.hours is None for shift in shifts)


# --------------------------------------------------------------------------
# Two clock-ins in a row
# --------------------------------------------------------------------------
def test_a_double_clock_in_is_paid_once(db):
    """Clock in pressed twice, 20 seconds apart: one day, not 15.75 hours."""
    pattern = _day_shift(db)
    employee = make_employee(db)
    events = [
        _event(employee, DIRECTION_IN, dt.datetime(2026, 1, 12, 7, 30)),
        _event(employee, DIRECTION_IN, dt.datetime(2026, 1, 12, 7, 30, 20)),
        _event(employee, DIRECTION_OUT, dt.datetime(2026, 1, 12, 16, 0)),
    ]
    shifts = pair_events(employee, events, LONDON, pattern=pattern)

    assert len(shifts) == 1
    assert shifts[0].issue is None
    assert shifts[0].paid_hours == pytest.approx(8.0)


def test_a_clock_in_after_the_shift_ended_starts_a_new_shift(db):
    """Forgot to clock out at 16:00, came back for an evening job at 17:00."""
    pattern = _day_shift(db)
    employee = make_employee(db)
    events = [
        _event(employee, DIRECTION_IN, dt.datetime(2026, 1, 12, 7, 30)),
        _event(employee, DIRECTION_IN, dt.datetime(2026, 1, 12, 17, 0)),
        _event(employee, DIRECTION_OUT, dt.datetime(2026, 1, 12, 20, 0)),
    ]
    shifts = pair_events(employee, events, LONDON, pattern=pattern)

    assert len(shifts) == 2
    assert shifts[0].display_issue.startswith("Did not clock out")
    assert shifts[0].paid_hours == pytest.approx(8.0)
    assert shifts[1].issue is None


def test_the_kiosk_refuses_a_second_clock_in(db):
    _day_shift(db)
    employee = make_employee(db)
    _scan(employee, dt.datetime(2026, 1, 12, 7, 30), direction="in")

    again = _scan(employee, dt.datetime(2026, 1, 12, 7, 35), direction="in")
    assert again.recorded is False
    assert again.message == "Already clocked in, Alice."


def test_an_office_correction_can_still_add_a_clock_in(db):
    """Manual entries are corrections and skip the kiosk guards."""
    _day_shift(db)
    employee = make_employee(db)
    _scan(employee, dt.datetime(2026, 1, 12, 7, 30), direction="in")

    result = attendance.record_clock(
        employee,
        direction="in",
        occurred_at=dt.datetime(2026, 1, 12, 7, 35),
        cooldown_seconds=0,
    )
    assert result.recorded is True


# --------------------------------------------------------------------------
# The 10-second rule
# --------------------------------------------------------------------------
def test_no_clock_out_within_ten_seconds_of_clocking_in(db):
    employee = make_employee(db)
    _scan(employee, dt.datetime(2026, 1, 12, 7, 30, 0))

    early = _scan(employee, dt.datetime(2026, 1, 12, 7, 30, 9))
    assert early.recorded is False
    assert early.direction == "in"

    later = _scan(employee, dt.datetime(2026, 1, 12, 7, 30, 10))
    assert later.recorded is True
    assert later.direction == "out"


def test_an_explicit_clock_out_press_waits_ten_seconds_too(db):
    employee = make_employee(db)
    _scan(employee, dt.datetime(2026, 1, 12, 7, 30, 0))

    pressed = _scan(employee, dt.datetime(2026, 1, 12, 7, 30, 3), direction="out")
    assert pressed.recorded is False


# --------------------------------------------------------------------------
# Shift changes do not reprice the past
# --------------------------------------------------------------------------
def test_moving_somebody_to_nights_keeps_their_day_shifts_paid(db):
    """Moved mid-period: Monday to Wednesday were worked on Days, paid on Days.

    Before the fix the whole period was repriced on Nights and those three
    days fell outside the night band - 24 hours became 0.
    """
    _day_shift(db)
    nights = _night_shift(db)
    employee = make_employee(db)
    for day in (12, 13, 14):
        _scan(employee, dt.datetime(2026, 1, day, 7, 30))
        _scan(employee, dt.datetime(2026, 1, day, 16, 0))

    employee.shift_pattern_id = nights.id
    db.session.commit()

    shifts = build_timesheet(dt.date(2026, 1, 12), dt.date(2026, 1, 18), LONDON)
    assert [shift.paid_hours for shift in shifts] == [8.0, 8.0, 8.0]
    assert all(shift.pattern.name == "Days" for shift in shifts)


def test_editing_a_shifts_times_only_affects_clockings_after_the_edit(db):
    days = _day_shift(db)
    employee = make_employee(db)
    _scan(employee, dt.datetime(2026, 1, 12, 7, 30))
    _scan(employee, dt.datetime(2026, 1, 12, 16, 0))

    days.start_time = dt.time(9, 0)  # now a 09:00 start
    db.session.commit()
    _scan(employee, dt.datetime(2026, 1, 13, 7, 30))
    _scan(employee, dt.datetime(2026, 1, 13, 16, 0))

    monday, tuesday = build_timesheet(dt.date(2026, 1, 12), dt.date(2026, 1, 13), LONDON)
    assert monday.paid_hours == pytest.approx(8.0)  # worked under 07:30 start
    assert tuesday.paid_hours == pytest.approx(6.5)  # paid from 09:00, as now set


def test_each_clocking_stores_the_shift_it_was_made_under(db):
    _day_shift(db)
    employee = make_employee(db)
    result = _scan(employee, dt.datetime(2026, 1, 12, 7, 30))

    rules = ShiftRules.from_json(result.event.shift_rules)
    assert rules == ShiftRules(
        name="Days",
        start_time=dt.time(7, 30),
        end_time=dt.time(16, 0),
        unpaid_break_minutes=30,
        break_applies_after_minutes=360,
        pay_beyond_end=True,
    )


def test_unreadable_stored_rules_fall_back_to_the_current_shift(db):
    pattern = _day_shift(db)
    employee = make_employee(db)
    clock_in = _event(employee, DIRECTION_IN, dt.datetime(2026, 1, 12, 7, 30))
    clock_in.shift_rules = "not json"
    events = [clock_in, _event(employee, DIRECTION_OUT, dt.datetime(2026, 1, 12, 16, 0))]

    shifts = pair_events(employee, events, LONDON, pattern=pattern)
    assert shifts[0].paid_hours == pytest.approx(8.0)


# --------------------------------------------------------------------------
# The clock change
# --------------------------------------------------------------------------
def test_a_night_shift_across_the_october_change_is_paid_the_extra_hour(db):
    """22:00 BST Saturday to 07:00 GMT Sunday is ten hours, not nine."""
    nights = _night_shift(db)
    employee = make_employee(db, shift_pattern_id=nights.id)
    events = [
        _event(employee, DIRECTION_IN, dt.datetime(2026, 10, 24, 21, 0)),  # 22:00 BST
        _event(employee, DIRECTION_OUT, dt.datetime(2026, 10, 25, 7, 0)),  # 07:00 GMT
    ]
    shift = pair_events(employee, events, LONDON, pattern=nights)[0]
    assert shift.hours == pytest.approx(10.0)
    assert shift.paid_hours == pytest.approx(9.5)  # ten hours less the break


def test_a_night_shift_across_the_march_change_is_paid_the_hour_short(db):
    """22:00 GMT Saturday to 07:00 BST Sunday is eight hours, not nine."""
    nights = _night_shift(db)
    employee = make_employee(db, shift_pattern_id=nights.id)
    events = [
        _event(employee, DIRECTION_IN, dt.datetime(2026, 3, 28, 22, 0)),  # 22:00 GMT
        _event(employee, DIRECTION_OUT, dt.datetime(2026, 3, 29, 6, 0)),  # 07:00 BST
    ]
    shift = pair_events(employee, events, LONDON, pattern=nights)[0]
    assert shift.hours == pytest.approx(8.0)
    assert shift.paid_hours == pytest.approx(7.5)
