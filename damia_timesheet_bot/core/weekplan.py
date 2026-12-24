"""Pure week planning: what SHOULD a given week contain?

build_week_plan() walks a Damia week (Sun..Sat) and, for each Mon–Fri, decides whether it
is a worked day (1.0 unit), a bank holiday (gov.uk), or personal leave (the ledger).
Weekends are never billable. The result drives both the timesheet fill (`day_units`,
Sun..Sat) and the approval-email subject.

This module is pure — it takes the holiday/leave providers as arguments and touches no I/O,
no portal, no Outlook — so the whole leave/holiday/0-day story is unit-testable in isolation.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from .models import DayKind, ExcludedDay, WeekPlan

if TYPE_CHECKING:
    from .ports import HolidayProvider, LeaveProvider

# Python date.weekday(): Mon=0 .. Sun=6. Working days are Mon–Fri.
_WORKING_WEEKDAYS = frozenset({0, 1, 2, 3, 4})


def build_week_plan(
    week_start: date,
    holidays: "HolidayProvider",
    leave: "LeaveProvider",
) -> WeekPlan:
    """Build the plan for the Damia week beginning `week_start` (a Sunday).

    Precedence on a working day: bank holiday first (it's a fact about the calendar), then
    personal leave, otherwise worked. A day that is both is reported as a bank holiday —
    you don't burn annual leave on a day that's already off."""
    week_end = week_start + timedelta(days=6)
    worked: list[date] = []
    excluded: list[ExcludedDay] = []
    units: list[float] = []

    for i in range(7):
        d = week_start + timedelta(days=i)
        if d.weekday() not in _WORKING_WEEKDAYS:
            units.append(0.0)
            continue

        hol = next((h for h in holidays.holidays_in_range(d, d)), None)
        if hol is not None:
            excluded.append(ExcludedDay(date=d, kind=DayKind.BANK_HOLIDAY, label=hol.title))
            units.append(0.0)
            continue

        lv = leave.leave_on(d)
        if lv is not None:
            excluded.append(ExcludedDay(date=d, kind=lv.type.day_kind,
                                        label=lv.note or f"{lv.type.value} leave"))
            units.append(0.0)
            continue

        worked.append(d)
        units.append(1.0)

    return WeekPlan(
        week_start=week_start,
        week_end=week_end,
        worked_dates=tuple(worked),
        excluded=tuple(excluded),
        day_units=tuple(units),
    )


def trailing_days_off(plan: WeekPlan) -> tuple[ExcludedDay, ...]:
    """The weekdays off after the week's last worked day. Empty if Friday is worked, and for a week
    with no worked days at all."""
    if not plan.worked_dates:
        return ()
    return tuple(e for e in plan.excluded if e.date > plan.worked_dates[-1])


def target_weeks(today: date, holidays: "HolidayProvider", leave: "LeaveProvider") -> list[date]:
    """The weeks whose timesheet can be done now, oldest first: always the last completed week,
    plus the current one once its last worked day is behind us and the rest of it is booked off
    (leave or bank holiday). A normal week, worked to Friday, still waits until it is over."""
    this_week = sunday_of(today)
    weeks = [this_week - timedelta(days=7)]
    plan = build_week_plan(this_week, holidays, leave)
    if trailing_days_off(plan) and today > plan.worked_dates[-1]:
        weeks.append(this_week)
    return weeks


def early_submission_note(plan: WeekPlan, today: date) -> str:
    """The sentence telling the approver why a week arrives before it has ended, or "" if it isn't
    early. Leave is named by type only: the ledger's free-text note is private."""
    off = trailing_days_off(plan)
    if not off or today > plan.week_end:
        return ""
    days = ", ".join(
        f"{e.date.strftime('%A')} {_dmy(e.date)} "
        f"({e.label if e.kind == DayKind.BANK_HOLIDAY else _LEAVE_WORDING[e.kind]})" for e in off)
    return (f"I am submitting this week early as I have no further working days in it. "
            f"Entered as 0: {days}.")


_LEAVE_WORDING = {
    DayKind.ANNUAL_LEAVE: "annual leave",
    DayKind.SICK: "sick leave",
    DayKind.NOT_WORKED: "unpaid leave",
}


def approval_subject(plan: WeekPlan, tracking_id: str) -> str:
    """Render the approval-request subject in the real Damia grammar:

        please approve timesheet DD/MM/YYYY - DD/MM/YYYY (N days)
          [ - excluding bank holiday DD/MM/YYYY (Name)]... [TS:...]

    Only bank holidays are named (matching the existing prototype mail); personal leave just
    reduces N. Caller is responsible for never invoking this on a 0-day week."""
    n = plan.billable_days
    day_word = "day" if n == 1 else "days"
    parts = [
        f"please approve timesheet {_dmy(plan.week_start)} - {_dmy(plan.week_end)} "
        f"({n} {day_word})"
    ]
    for bh in plan.bank_holidays:
        parts.append(f" - excluding bank holiday {_dmy(bh.date)} ({bh.label})")
    parts.append(f" [{tracking_id}]")
    return "".join(parts)


# Max on-screen width (CSS px) for the inline timesheet image. Kept well inside a typical
# Outlook compose pane so the Word engine never zooms the whole message down to fit a wide image.
_EMAIL_IMG_MAX_W = 680


def approval_body_html(plan: WeekPlan, contractor_name: str, cid: str,
                       img_width: int | None = None, note: str = "") -> str:
    """The approval-request email body, with the timesheet screenshot referenced inline by
    content-id (`cid`). Pure text; the email adapter attaches the actual image under that cid.

    The screenshot is captured at 2x device pixels for crispness. Outlook's Word engine ignores
    `max-width` and sizes the image purely from the `width` attribute — and uses that to set the
    document width, then zooms the WHOLE message (text included) to fit the compose pane. So we
    must cap the displayed width to something that fits a normal pane (`_EMAIL_IMG_MAX_W`); the
    2x source keeps it crisp even when downscaled. Pass `img_width` (the logical CSS width)."""
    n = plan.billable_days
    day_word = "day" if n == 1 else "days"
    excl = ""
    if plan.bank_holidays:
        items = "; ".join(f"{_dmy(b.date)} ({b.label})" for b in plan.bank_holidays)
        excl = f" (excluding bank holiday {items})"
    w = min(img_width, _EMAIL_IMG_MAX_W) if img_width else _EMAIL_IMG_MAX_W
    img = (f'<img src="cid:{cid}" width="{w}" '
           f'style="width:{w}px;max-width:100%;height:auto;border:1px solid #ccc">')
    return (
        '<div style="font-family:Calibri,Arial,sans-serif;font-size:11pt">'
        "<p>Hi,</p>"
        f"<p>Please could you approve my timesheet for "
        f"<b>{_dmy(plan.week_start)} &#8211; {_dmy(plan.week_end)}</b> &#8211; "
        f"<b>{n} {day_word}</b>{excl}.</p>"
        + (f"<p>{note}</p>" if note else "")
        + "<p>Screenshot for reference:</p>"
        f"<p>{img}</p>"
        f"<p>Thanks,<br>{contractor_name}</p>"
        "</div>"
    )


def sunday_of(d: date) -> date:
    """The Damia week-start (Sunday) for the week containing `d`. Python weekday(): Mon=0..Sun=6,
    so days since the most recent Sunday is (weekday()+1) % 7."""
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _dmy(d: date) -> str:
    return d.strftime("%d/%m/%Y")
