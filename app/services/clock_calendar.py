"""How long each person was clocked in, day by day, laid out as a calendar.

Two views share one day type: a month for one person, and a Monday-Sunday week
for everybody. Both show *clocked* time - the gap between scanning in and
scanning out - because the question is how long somebody was here. Paid hours,
with their shift band, rounding and breaks, stay on the timesheet.

Three things a plain sum of the log would get wrong are handled here:

* somebody on site now has no clock-out yet, so their time so far is counted
  and marked as still running;
* a forgotten clock-out has no honest length, so it adds nothing and is flagged.
  What counts as forgotten is the timesheet's rule, not a second one kept here;
* a night shift belongs to the day it started, so the log is read a day past
  each end of the range - otherwise a shift crossing the edge of the month
  would look like two missed scans.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ..extensions import db
from ..models import AttendanceEvent, Employee, utcnow, visible_employee_clause
from .timesheet import (
    WEEK_LENGTH,
    Shift,
    active_or_clocked,
    clock_in_is_stale,
    get_default_pattern,
    local_range_bounds,
    pair_events,
    week_end,
    week_start,
)

#: Hours that fill the bar in a day cell. A scale for the eye, not a limit.
FULL_BAR_HOURS = 12


@dataclass(frozen=True)
class Stint:
    """One spell in the building: in, out, and how long between."""

    start: dt.datetime | None
    end: dt.datetime | None
    hours: float
    running: bool = False
    #: What is wrong with it, or None. A stint with an issue has no hours.
    issue: str | None = None
    #: The direction a manual entry would need to put it right, if one would.
    missing: str | None = None


@dataclass
class Day:
    """One person's calendar day."""

    date: dt.date
    stints: list[Stint] = field(default_factory=list)
    is_today: bool = False
    is_future: bool = False
    #: Shown to complete a week, but belonging to the month either side.
    is_outside: bool = False

    @property
    def hours(self) -> float:
        return round(sum(stint.hours for stint in self.stints), 2)

    @property
    def running(self) -> bool:
        return any(stint.running for stint in self.stints)

    @property
    def issues(self) -> list[Stint]:
        return [stint for stint in self.stints if stint.issue]

    @property
    def has_time(self) -> bool:
        """True when there is a length to show, as opposed to only a problem."""
        return any(not stint.issue for stint in self.stints)

    @property
    def bar_percent(self) -> int:
        return min(100, round(100 * self.hours / FULL_BAR_HOURS))


@dataclass
class Totals:
    """The same summary for a week row, a person or a whole month."""

    hours: float
    days_worked: int
    issues: int

    @property
    def average(self) -> float:
        return round(self.hours / self.days_worked, 2) if self.days_worked else 0.0


def total(days: list[Day]) -> Totals:
    return Totals(
        hours=round(sum(day.hours for day in days), 2),
        days_worked=sum(1 for day in days if day.stints),
        issues=sum(len(day.issues) for day in days),
    )


@dataclass
class Row:
    """A line of the calendar: a week of the month, or one person's week."""

    days: list[Day]
    employee: Employee | None = None

    @property
    def totals(self) -> Totals:
        return total(self.days)


@dataclass
class Month:
    start: dt.date
    weeks: list[Row]

    @property
    def totals(self) -> Totals:
        """The month alone, leaving out the days borrowed to fill its weeks."""
        return total([d for week in self.weeks for d in week.days if not d.is_outside])


def _stint(shift: Shift, now: dt.datetime) -> Stint:
    start, end = shift.start_local, shift.end_local
    if shift.clock_in is None:
        return Stint(start, end, 0.0, issue="No clock-in", missing="in")
    if shift.clock_out is None:
        began = shift.clock_in.occurred_at
        # "Still clocked in" is what pair_events calls the last open entry; an
        # open entry followed by another clock-in is over, however recent.
        if (
            shift.issue == "Still clocked in"
            and began <= now
            and not clock_in_is_stale(began, now, shift.tz, shift.pattern)
        ):
            elapsed = (now - began).total_seconds() / 3600.0
            return Stint(start, end, round(elapsed, 2), running=True)
        return Stint(start, end, 0.0, issue="No clock-out", missing="out")
    if shift.duration is None:
        return Stint(start, end, 0.0, issue="Out before in")
    return Stint(start, end, shift.hours or 0.0)


def _days_by_employee(
    employees: list[Employee],
    start: dt.date,
    end: dt.date,
    tz: ZoneInfo,
    now: dt.datetime | None,
) -> dict[int, list[Day]]:
    """Every day from *start* to *end* for each employee, worked or not."""
    now = now or utcnow()
    today = now.replace(tzinfo=dt.timezone.utc).astimezone(tz).date()
    one_day = dt.timedelta(days=1)
    first, last = local_range_bounds(start - one_day, end + one_day, tz)

    # One query for everybody: the database is remote, so a query per person
    # would make the team view slower with every new starter.
    events: dict[int, list[AttendanceEvent]] = {e.id: [] for e in employees}
    if employees:
        rows = db.session.scalars(
            select(AttendanceEvent)
            .where(
                AttendanceEvent.employee_id.in_(list(events)),
                AttendanceEvent.is_voided.is_(False),
                AttendanceEvent.occurred_at >= first,
                AttendanceEvent.occurred_at < last,
            )
            .order_by(AttendanceEvent.occurred_at, AttendanceEvent.id)
        )
        for event in rows:
            events[event.employee_id].append(event)

    default_pattern = get_default_pattern()
    result: dict[int, list[Day]] = {}
    for employee in employees:
        # Only clockings from before shifts were stored on them fall back to this.
        pattern = employee.shift_pattern or default_pattern
        days = [
            Day(date, is_today=date == today, is_future=date > today)
            for date in (start + one_day * n for n in range((end - start).days + 1))
        ]
        by_date = {day.date: day for day in days}
        for shift in pair_events(employee, events[employee.id], tz, pattern=pattern):
            day = by_date.get(shift.date) if shift.date else None
            if day is not None:
                day.stints.append(_stint(shift, now))
        result[employee.id] = days
    return result


def month_calendar(
    employee: Employee, month: dt.date, tz: ZoneInfo, *, now: dt.datetime | None = None
) -> Month:
    """The whole Monday-Sunday weeks covering *month*, for one person."""
    first = month.replace(day=1)
    last = next_month(first) - dt.timedelta(days=1)
    days = _days_by_employee([employee], week_start(first), week_end(last), tz, now)[
        employee.id
    ]
    for day in days:
        day.is_outside = not first <= day.date <= last
    return Month(
        first,
        [Row(days[n : n + WEEK_LENGTH]) for n in range(0, len(days), WEEK_LENGTH)],
    )


def team_week(
    day: dt.date,
    tz: ZoneInfo,
    *,
    department: str | None = None,
    now: dt.datetime | None = None,
) -> list[Row]:
    """The week containing *day* for every active employee, by surname.

    People with nothing recorded are kept: an empty row is the answer to "was
    anybody missing", and dropping it would hide exactly that. A leaver is kept
    for the weeks they clocked in, as they are on the timesheet.
    """
    first, last = local_range_bounds(week_start(day), week_end(day), tz)
    stmt = (
        select(Employee)
        .where(active_or_clocked(first, last), visible_employee_clause())
        .order_by(Employee.last_name, Employee.first_name)
    )
    if department:
        stmt = stmt.where(Employee.department == department)
    employees = list(db.session.scalars(stmt).all())
    days = _days_by_employee(employees, week_start(day), week_end(day), tz, now)
    return [Row(days[employee.id], employee) for employee in employees]


def next_month(day: dt.date) -> dt.date:
    """The first of the month after *day*'s."""
    return (day.replace(day=1) + dt.timedelta(days=32)).replace(day=1)


def previous_month(day: dt.date) -> dt.date:
    """The first of the month before *day*'s."""
    return (day.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
