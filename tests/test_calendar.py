"""The clocked-hours calendar: what counts, what is flagged, and which day."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from app.models import AttendanceEvent, ShiftPattern
from app.services import clock_calendar
from app.services.timesheet import get_timezone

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
