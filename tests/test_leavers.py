"""Leavers: somebody made inactive is still paid for the weeks they worked.

A leaver is usually unticked "Active" on their last day, which is before the
payroll for their final weeks is run. Every pay sheet therefore includes anyone
who clocked in the range, active or not; inactive staff who did not clock stay
off, as before.
"""

from __future__ import annotations

import datetime as dt
import io
from zoneinfo import ZoneInfo

import openpyxl
import pytest

from app.models import (
    DIRECTION_IN,
    DIRECTION_OUT,
    PAY_SALARY,
    AttendanceEvent,
    ShiftPattern,
    WorkingWeek,
)
from app.services.dashboard import payroll
from app.services.payroll_sheet import (
    FIRST_DATA_ROW,
    build_master_workbook,
    excluded_salaried,
    sheet_employees,
)
from app.services.timesheet import build_timesheet, summarise

from .conftest import make_employee

LONDON = ZoneInfo("Europe/London")
# Payroll period 6, counted from the 30 March 2026 anchor.
PERIOD_START = dt.date(2026, 8, 17)
PERIOD_END = dt.date(2026, 9, 13)
ANCHOR = dt.date(2026, 3, 30)
PERIOD = {"start": PERIOD_START, "end": PERIOD_END, "tz": LONDON}


@pytest.fixture
def leaver_db(db):
    """The default shift (07:30-16:00, 30 min break) and a 40-hour week."""
    db.session.add(
        ShiftPattern(
            name="Standard day",
            start_time=dt.time(7, 30),
            end_time=dt.time(16, 0),
            unpaid_break_minutes=30,
            is_default=True,
        )
    )
    db.session.add(WorkingWeek(name="40-hour week", hours=40.0, is_default=True))
    db.session.commit()
    return db


def _work(db, employee, day: dt.date, *, voided: bool = False) -> None:
    """07:30-16:00 UK time on *day* (August, so BST: 06:30-15:00 UTC as stored)."""
    db.session.add_all(
        [
            AttendanceEvent(
                employee_id=employee.id,
                direction=DIRECTION_IN,
                occurred_at=dt.datetime.combine(day, dt.time(6, 30)),
                is_voided=voided,
            ),
            AttendanceEvent(
                employee_id=employee.id,
                direction=DIRECTION_OUT,
                occurred_at=dt.datetime.combine(day, dt.time(15, 0)),
                is_voided=voided,
            ),
        ]
    )
    db.session.commit()


def _leaver(db, *days: dt.date, **kwargs):
    """Zoe Gone: worked *days*, then made inactive."""
    zoe = make_employee(db, ref="999", first="Zoe", last="Gone", **kwargs)
    for day in days:
        _work(db, zoe, day)
    zoe.is_active = False
    db.session.commit()
    return zoe


FINAL_WEEK = [PERIOD_START + dt.timedelta(days=n) for n in range(3)]  # Mon-Wed


# --- the timesheet ------------------------------------------------------------
def test_a_leaver_who_clocked_in_the_range_stays_on_the_timesheet(leaver_db):
    _leaver(leaver_db, *FINAL_WEEK)

    totals = summarise(build_timesheet(PERIOD_START, PERIOD_END, LONDON))
    assert [t.employee.first_name for t in totals] == ["Zoe"]
    assert totals[0].paid_hours == pytest.approx(24.0)  # 3 x 8.0


def test_a_leaver_who_clocked_only_before_the_range_is_left_off(leaver_db):
    _leaver(leaver_db, PERIOD_START - dt.timedelta(days=7))
    assert build_timesheet(PERIOD_START, PERIOD_END, LONDON) == []


def test_a_voided_clocking_does_not_keep_a_leaver_on(leaver_db):
    """A struck-out clocking is not work, so it is no reason to list them."""
    zoe = make_employee(leaver_db, ref="999", first="Zoe", last="Gone", is_active=False)
    _work(leaver_db, zoe, PERIOD_START, voided=True)
    assert build_timesheet(PERIOD_START, PERIOD_END, LONDON) == []


# --- the master sheet ---------------------------------------------------------
def test_the_master_sheet_lists_a_leaver_with_their_hours(leaver_db):
    make_employee(leaver_db, ref="519", first="Abu", last="Saab")
    _leaver(leaver_db, *FINAL_WEEK)

    people = sheet_employees(**PERIOD)
    assert [e.first_name for e in people] == ["Abu", "Zoe"]

    workbook = build_master_workbook(
        summarise(build_timesheet(PERIOD_START, PERIOD_END, LONDON)),
        PERIOD_START,
        PERIOD_END,
        employees=people,
        anchor=ANCHOR,
    )
    sheet = workbook["Sheet1"]
    zoe_row = FIRST_DATA_ROW + 1
    assert sheet[f"A{zoe_row}"].value == "Zoe"
    assert sheet[f"J{zoe_row}"].value == pytest.approx(24.0)
    # No leaving date is held, so the sheet asks for one rather than guessing.
    assert sheet[f"AC{zoe_row}"].value is None
    assert sheet[f"AD{zoe_row}"].value == "Marked inactive: add leaving date"
    # Somebody still active gets no such note.
    assert sheet[f"AD{FIRST_DATA_ROW}"].value is None


def test_a_leaver_who_did_not_clock_in_the_period_stays_off_the_sheet(leaver_db):
    make_employee(leaver_db, ref="519", first="Abu", last="Saab")
    _leaver(leaver_db, PERIOD_START - dt.timedelta(days=1))
    assert [e.first_name for e in sheet_employees(**PERIOD)] == ["Abu"]


def test_without_a_period_only_active_staff_can_be_named(leaver_db):
    make_employee(leaver_db, ref="519", first="Abu", last="Saab")
    _leaver(leaver_db, *FINAL_WEEK)
    assert [e.first_name for e in sheet_employees()] == ["Abu"]


def test_a_salaried_leaver_who_clocked_is_listed_as_excluded(leaver_db):
    """Their hours are on the timesheet, so the "left off" note must name them."""
    _leaver(leaver_db, *FINAL_WEEK, pay_basis=PAY_SALARY)
    assert [e.first_name for e in excluded_salaried(**PERIOD)] == ["Zoe"]
    assert sheet_employees(**PERIOD) == []


# --- the dashboard ------------------------------------------------------------
def test_the_payroll_card_counts_a_leaver_who_clocked_this_period(leaver_db):
    make_employee(leaver_db, ref="519", first="Abu", last="Saab")
    _leaver(leaver_db, *FINAL_WEEK)

    card = payroll(PERIOD_START + dt.timedelta(days=10), LONDON, ANCHOR)
    assert card.period == 6
    assert card.on_sheet == 2


# --- the office pages ---------------------------------------------------------
def test_the_downloaded_master_sheet_includes_the_leaver(logged_in, leaver_db):
    make_employee(leaver_db, ref="519", first="Abu", last="Saab")
    _leaver(leaver_db, *FINAL_WEEK)

    response = logged_in.get("/admin/timesheets/master.xlsx?start=2026-08-17&end=2026-09-13")
    assert response.status_code == 200
    sheet = openpyxl.load_workbook(io.BytesIO(response.data))["Sheet1"]
    names = [sheet[f"A{FIRST_DATA_ROW + n}"].value for n in range(3)]
    assert names == ["Abu", "Zoe", None]
    assert sheet[f"J{FIRST_DATA_ROW + 1}"].value == pytest.approx(24.0)


def test_the_timesheet_page_marks_the_leaver_inactive(logged_in, leaver_db):
    _leaver(leaver_db, *FINAL_WEEK)

    page = logged_in.get("/admin/timesheets?start=2026-08-17&end=2026-09-13")
    assert page.status_code == 200
    assert b"Zoe Gone" in page.data
    assert b"their hours are still owed" in page.data


def test_an_active_employee_is_not_marked_inactive(logged_in, leaver_db):
    abu = make_employee(leaver_db, ref="519", first="Abu", last="Saab")
    _work(leaver_db, abu, PERIOD_START)

    page = logged_in.get("/admin/timesheets?start=2026-08-17&end=2026-09-13")
    assert b"Abu Saab" in page.data
    assert b"their hours are still owed" not in page.data
