"""The clocked-hours calendar: what counts, what is flagged, and which day."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from app.models import AttendanceEvent, ShiftPattern
from app.services import attendance, clock_calendar
from app.services.timesheet import build_timesheet, get_timezone

from .conftest import make_employee

LONDON = ZoneInfo("Europe/London")
#: Wednesday 14 January 2026, 12:00. Winter, so local time is UTC.
NOW = dt.datetime(2026, 1, 14, 12, 0)


def clock(db, employee, direction, *when, voided=False):
    db.session.add(
        AttendanceEvent(
            employee_id=employee.id,
            direction=direction,
            occurred_at=dt.datetime(*when),
            method="manual",
            is_voided=voided,
        )
    )
    db.session.commit()


def month_days(employee, month=dt.date(2026, 1, 1), now=NOW):
    month = clock_calendar.month_calendar(employee, month, LONDON, now=now)
    return month, {day.date: day for week in month.weeks for day in week.days}


def test_two_stints_in_a_day_are_added_together(db):
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 1, 12, 8, 0)
    clock(db, alice, "out", 2026, 1, 12, 12, 0)
    clock(db, alice, "in", 2026, 1, 12, 13, 0)
    clock(db, alice, "out", 2026, 1, 12, 16, 30)
    month, days = month_days(alice)
    assert days[dt.date(2026, 1, 12)].hours == 7.5
    assert month.totals.hours == 7.5
    assert month.totals.days_worked == 1


def test_somebody_on_site_shows_their_time_so_far(db):
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 1, 14, 7, 30)
    day = month_days(alice)[1][dt.date(2026, 1, 14)]
    assert day.running and day.is_today
    assert day.hours == 4.5
    assert not day.issues


def test_a_forgotten_clock_out_is_flagged_and_adds_nothing(db):
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 1, 12, 8, 0)
    clock(db, alice, "in", 2026, 1, 13, 8, 0)  # the last entry, but too old
    month, days = month_days(alice)
    for date in (dt.date(2026, 1, 12), dt.date(2026, 1, 13)):
        assert days[date].issues[0].missing == "out"
        assert days[date].hours == 0
        assert not days[date].running
    assert month.totals.issues == 2


def test_a_missing_clock_in_is_flagged(db):
    alice = make_employee(db)
    clock(db, alice, "out", 2026, 1, 12, 16, 0)
    day = month_days(alice)[1][dt.date(2026, 1, 12)]
    assert day.issues[0].missing == "in"


def test_voided_entries_do_not_count(db):
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 1, 12, 8, 0, voided=True)
    assert not month_days(alice)[1][dt.date(2026, 1, 12)].stints


def test_a_night_shift_across_the_edge_of_the_grid_stays_whole(db):
    """January 2026 is drawn to Sunday 1 February; this one ends on the Monday."""
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 2, 1, 22, 0)
    clock(db, alice, "out", 2026, 2, 2, 6, 0)
    later = dt.datetime(2026, 2, 10, 12, 0)
    days = month_days(alice, now=later)[1]
    assert days[dt.date(2026, 2, 1)].hours == 8
    assert not days[dt.date(2026, 2, 1)].issues

    # Seen from the week after, its clock-out is not an orphan either.
    row = clock_calendar.team_week(dt.date(2026, 2, 2), LONDON, now=later)[0]
    assert row.totals.issues == 0 and row.totals.hours == 0


def test_the_month_total_leaves_out_borrowed_days_but_the_week_keeps_them(db):
    alice = make_employee(db)
    clock(db, alice, "in", 2025, 12, 31, 8, 0)  # same week as 1 January
    clock(db, alice, "out", 2025, 12, 31, 16, 0)
    clock(db, alice, "in", 2026, 1, 2, 8, 0)
    clock(db, alice, "out", 2026, 1, 2, 14, 0)
    month, days = month_days(alice)
    assert days[dt.date(2025, 12, 31)].is_outside
    assert month.totals.hours == 6
    assert month.weeks[0].totals.hours == 14


def test_the_day_the_clocks_change_counts_real_hours(db):
    """Spring forward 2026-03-29: 00:00 to 04:00 on the wall is three hours."""
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 3, 29, 0, 0)
    clock(db, alice, "out", 2026, 3, 29, 3, 0)
    day = month_days(alice, dt.date(2026, 3, 1), dt.datetime(2026, 4, 2))[1][
        dt.date(2026, 3, 29)
    ]
    assert day.hours == 3
    assert day.stints[0].end.strftime("%H:%M") == "04:00"


def test_the_team_week_keeps_people_with_nothing_recorded(db):
    make_employee(db, department="Joinery")
    make_employee(db, ref="E002", first="Bob", last="Shaw", department="Office")
    make_employee(db, ref="E003", first="Claude", last="AI")  # never listed
    make_employee(db, ref="E004", first="Left", last="Already", is_active=False)
    rows = clock_calendar.team_week(dt.date(2026, 1, 14), LONDON, now=NOW)
    assert [row.employee.last_name for row in rows] == ["Shaw", "Turner"]
    assert rows[0].days[0].date == dt.date(2026, 1, 12)
    office = clock_calendar.team_week(
        dt.date(2026, 1, 14), LONDON, department="Office", now=NOW
    )
    assert [row.employee.last_name for row in office] == ["Shaw"]


# --- agreeing with the timesheet ----------------------------------------------
# What counts as a forgotten clock-out, and who is listed, are the timesheet's
# rules. These hold the calendar to them: two pages giving different answers
# about the same day would leave the office guessing which one gets paid.
DAYS = (dt.time(7, 30), dt.time(16, 0))
NIGHTS = (dt.time(22, 0), dt.time(6, 0))


def add_shift(db, times, *, default=True):
    shift = ShiftPattern(
        name=f"{times[0]:%H:%M}", start_time=times[0], end_time=times[1], is_default=default
    )
    db.session.add(shift)
    db.session.commit()
    return shift


def test_a_day_worker_is_not_still_in_the_next_morning(db):
    """Fifteen hours is under the limit, but a day shift does not run overnight."""
    add_shift(db, DAYS)
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 1, 13, 16, 0)
    day = month_days(alice, now=dt.datetime(2026, 1, 14, 7, 0))[1][dt.date(2026, 1, 13)]
    assert not day.running
    assert day.issues[0].missing == "out"


def test_a_night_worker_is_still_in_after_midnight(db):
    add_shift(db, NIGHTS)
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 1, 13, 22, 0)
    day = month_days(alice, now=dt.datetime(2026, 1, 14, 2, 0))[1][dt.date(2026, 1, 13)]
    assert day.running
    assert day.hours == 4


def test_arriving_after_a_forgotten_clock_out_is_a_new_day(db):
    """Not a second press of the same clock-in, which would hide the new day."""
    add_shift(db, DAYS)
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 1, 13, 16, 0)
    clock(db, alice, "in", 2026, 1, 14, 7, 30)
    days = month_days(alice)[1]
    assert days[dt.date(2026, 1, 13)].issues[0].missing == "out"
    assert days[dt.date(2026, 1, 14)].running
    assert days[dt.date(2026, 1, 14)].hours == 4.5


def test_the_longest_shift_is_the_configured_one(db, app):
    app.config["MAX_SHIFT_HOURS"] = 10
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 1, 14, 1, 0)  # eleven hours before NOW
    assert not month_days(alice)[1][dt.date(2026, 1, 14)].running


def test_a_leaver_stays_on_the_weeks_they_worked(logged_in, db):
    zoe = make_employee(db, ref="E009", first="Zoe", last="Gone", is_active=False)
    clock(db, zoe, "in", 2026, 1, 12, 8, 0)
    clock(db, zoe, "out", 2026, 1, 12, 16, 0)
    worked = clock_calendar.team_week(dt.date(2026, 1, 14), LONDON, now=NOW)
    assert [row.employee.last_name for row in worked] == ["Gone"]
    assert clock_calendar.team_week(dt.date(2026, 1, 21), LONDON, now=NOW) == []
    page = logged_in.get("/admin/calendar?day=2026-01-14").data.decode()
    assert ">Inactive</span>" in page


def test_the_calendar_and_the_timesheet_give_the_same_hours(db):
    """One awkward week, read through both."""
    add_shift(db, DAYS)
    nights = add_shift(db, NIGHTS, default=False)
    alice = make_employee(db)
    bob = make_employee(db, ref="E002", first="Bob", last="Shaw", shift_pattern_id=nights.id)
    zoe = make_employee(db, ref="E003", first="Zoe", last="Gone", is_active=False)
    for who, direction, *when in (
        (alice, "in", 5, 7, 31), (alice, "out", 5, 16, 4),
        (alice, "in", 6, 16, 0),  # forgot to clock out, then in again at 07:28
        (alice, "in", 7, 7, 28), (alice, "in", 7, 7, 29), (alice, "out", 7, 16, 0),
        (alice, "in", 8, 8, 0), (alice, "out", 8, 12, 0),
        (alice, "in", 8, 13, 0), (alice, "out", 8, 17, 15),
        (bob, "in", 5, 21, 55), (bob, "out", 6, 6, 5),
        (bob, "out", 8, 6, 0),  # forgot to clock in
        (zoe, "in", 9, 7, 30), (zoe, "out", 9, 12, 0),
    ):
        clock(db, who, direction, 2026, 1, *when)

    timesheet: dict = {}
    for shift in build_timesheet(dt.date(2026, 1, 5), dt.date(2026, 1, 11), LONDON):
        key = (shift.employee.first_name, shift.date.day)
        hours, issues = timesheet.get(key, (0, 0))
        timesheet[key] = (round(hours + (shift.hours or 0), 2), issues + bool(shift.issue))
    calendar = {
        (row.employee.first_name, day.date.day): (day.hours, len(day.issues))
        for row in clock_calendar.team_week(dt.date(2026, 1, 7), LONDON, now=NOW)
        for day in row.days
        if day.stints
    }
    assert calendar == timesheet
    assert timesheet[("Alice", 7)] == (8.53, 0) and timesheet[("Alice", 6)] == (0, 1)


# --- pages --------------------------------------------------------------------
def test_the_calendar_needs_a_login(client):
    assert client.get("/admin/calendar").status_code == 302


def test_the_calendar_pages_show_the_hours(logged_in, db):
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 1, 12, 8, 0)
    clock(db, alice, "out", 2026, 1, 12, 16, 15)
    team = logged_in.get("/admin/calendar?day=2026-01-14").data.decode()
    assert "Alice Turner" in team and "8h 15m" in team
    person = logged_in.get(
        f"/admin/calendar?day=2026-01-14&employee_id={alice.id}"
    ).data.decode()
    assert "January 2026" in person and "8h 15m" in person


@pytest.mark.parametrize("day", ["nonsense", "0001-01-01", "9999-12-31", "2026-02-30"])
def test_an_unusable_date_falls_back_to_today(logged_in, db, day):
    alice = make_employee(db)
    for query in (f"day={day}", f"day={day}&employee_id={alice.id}"):
        assert logged_in.get(f"/admin/calendar?{query}").status_code == 200


@pytest.mark.parametrize("employee_id", ["999", "x"])
def test_an_unknown_employee_is_not_found(logged_in, employee_id):
    response = logged_in.get(f"/admin/calendar?employee_id={employee_id}")
    assert response.status_code == 404


def test_the_employee_page_carries_this_month(logged_in, db):
    alice = make_employee(db)
    today = dt.datetime.now(get_timezone("Europe/London")).date()
    body = logged_in.get(f"/admin/employees/{alice.id}").data.decode()
    assert f"{today:%B %Y}: 0h 00m clocked in" in body


def test_a_missed_scan_links_to_a_form_already_filled_in(logged_in, db):
    alice = make_employee(db)
    clock(db, alice, "in", 2026, 1, 12, 8, 0)
    body = logged_in.get("/admin/calendar?day=2026-01-14").data.decode()
    link = f"/admin/events/manual?employee_id={alice.id}&amp;direction=out&amp;day=2026-01-12"
    assert link in body

    form = logged_in.get(link.replace("&amp;", "&")).data.decode()
    assert f'<option selected value="{alice.id}">' in form
    assert '<option selected value="out">' in form


@pytest.mark.parametrize(
    "end, expected", [(dt.time(16, 0), "2026-01-12 16:00"), (dt.time(6, 0), "2026-01-13 06:00")]
)
def test_the_suggested_leaving_time_is_the_shift_end(logged_in, db, end, expected):
    """Never the time it is now, which would be saved as a wrong clock-out."""
    alice = make_employee(db)
    db.session.add(
        ShiftPattern(name="Shift", start_time=dt.time(7, 30), end_time=end, is_default=True)
    )
    db.session.commit()
    form = logged_in.get(
        f"/admin/events/manual?employee_id={alice.id}&direction=out&day=2026-01-12"
    ).data.decode()
    assert f'value="{expected}"' in form


def test_manual_entry_accepts_what_the_date_picker_sends(logged_in, db):
    alice = make_employee(db)
    logged_in.post(
        "/admin/events/manual",
        data={
            "employee_id": alice.id,
            "direction": "in",
            "occurred_at": "2026-01-12T08:05",
            "note": "Camera down",
        },
    )
    event = db.session.query(AttendanceEvent).one()
    assert event.occurred_at == dt.datetime(2026, 1, 12, 8, 5)


def test_the_suggested_time_is_for_the_shift_worked_that_day(logged_in, db):
    """Moved to nights since, but the scan was missed on a day shift."""
    days, nights = add_shift(db, DAYS), add_shift(db, NIGHTS, default=False)
    alice = make_employee(db, shift_pattern_id=days.id)
    attendance.record_clock(
        alice, direction="in", occurred_at=dt.datetime(2026, 1, 12, 7, 30)
    )
    alice.shift_pattern_id = nights.id
    db.session.commit()
    form = logged_in.get(
        f"/admin/events/manual?employee_id={alice.id}&direction=out&day=2026-01-12"
    ).data.decode()
    assert 'value="2026-01-12 16:00"' in form


def test_a_missing_night_clock_in_is_suggested_for_the_evening_before(logged_in, db):
    add_shift(db, NIGHTS)
    alice = make_employee(db)
    clock(db, alice, "out", 2026, 1, 13, 6, 0)
    form = logged_in.get(
        f"/admin/events/manual?employee_id={alice.id}&direction=in&day=2026-01-13"
    ).data.decode()
    assert 'value="2026-01-12 22:00"' in form
