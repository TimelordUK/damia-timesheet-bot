"""Hydration orchestrator + projection.

hydrate(): walk the timesheet driver backwards from the current week, building one WeekRecord
per week (portal truth) and archiving PDFs + attachments. With `known` records it stops once
everything older is settled (a delta walk); without them it walks to the job's first week.

build_view(): pure projection over the records + config → a single render-state dict
(written as cache/view.json). This is the ONLY thing the future Textual TUI reads — the
TUI stays a dumb renderer with no knowledge of Damia, Outlook, or the cache layout.
Revenue stats and action items are computed here, not in the UI.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .bot import derive_nudge, next_signal_from, pending_human
from .config import Config
from .models import WeekRecord
from .paths import DataPaths
from .state import derive_events, reconcile_week_state, state_label, state_tone, WeekState
from .weekplan import sunday_of

if TYPE_CHECKING:
    from .ports import TimesheetDriver


# An unfilled sheet this far back is leave or a gap, not a week still in progress.
_EMPTY_WEEK_SETTLES_AFTER_DAYS = 35


def is_settled(record: WeekRecord, *, today: date | None = None) -> bool:
    """Can a walk skip this week? True once nothing further can happen to it: Approved with its
    PDF archived (without the PDF it still needs a visit), or an old sheet left empty, so that a
    single leave week doesn't drag every walk back behind it."""
    status = record.status.lower()
    if status == "approved":
        return record.pdf_path is not None and Path(record.pdf_path).exists()
    age = ((today or date.today()) - record.week_start).days
    return (status in ("new", "draft") and record.total_units == 0
            and age > _EMPTY_WEEK_SETTLES_AFTER_DAYS)


def sweep_floor(known: list[WeekRecord], *, today: date | None = None) -> date | None:
    """The oldest week a delta walk must re-read: the first that is unsettled or follows a hole in
    the cache, or the newest cached week when all are settled. None (no cache) means a full walk."""
    by_week = {r.week_start: r for r in known}
    if not by_week:
        return None
    weeks = sorted(by_week)
    for prev, wk in zip([None, *weeks], weeks):
        if (prev is not None and wk - prev != timedelta(days=7)) \
                or not is_settled(by_week[wk], today=today):
            return wk
    return weeks[-1]


def hydrate(
    driver: "TimesheetDriver",
    paths: DataPaths,
    *,
    download_pdf: bool = True,
    pull_attachments: bool = True,
    max_weeks: int = 260,
    known: list[WeekRecord] | None = None,
    log: Callable[[str], None] = print,
) -> list[WeekRecord]:
    """Walk back from the current week, recording each, and return the whole job's records.
    Pass the cached records as `known` to stop at `sweep_floor` and keep the older rows as they
    are; otherwise the walk runs until the driver refuses to step before the contract start
    (step_to_prev_week returns False). Read-only: navigates and downloads only."""
    paths.ensure_cache()
    floor = sweep_floor(known or [])
    driver.navigate_to_current_week()
    now = datetime.now()
    records: list[WeekRecord] = []

    for _ in range(max_weeks):
        start, end = driver.current_week_range()
        status = driver.status_word()
        week = driver.read_week()
        downloadable = driver.has_download_button()

        pdf_path: Path | None = None
        atts: list = []
        if downloadable:
            if download_pdf:
                try:
                    pdf_path = Path(driver.download_week_pdf(paths.pdf_dir / f"{start.isoformat()}.pdf"))
                except Exception as e:
                    log(f"   [warn] PDF download failed for {start}: {e}")
            if pull_attachments:
                try:
                    atts = driver.pull_attachments(paths.attachments_for(start), log=log)
                except Exception as e:
                    log(f"   [warn] attachment pull failed for {start}: {e}")

        records.append(WeekRecord(
            week_start=start,
            week_end=end,
            status=status,
            total_units=week.total_units,
            worked_days=week.worked_days,
            day_units=tuple(d.units for d in week.days),
            portal_timesheet_id=getattr(driver, "timesheet_id", None),
            pdf_path=pdf_path,
            attachment_paths=list(atts),
            hydrated_at=now,
        ))
        log(f"  {start} → {end}  {status:10} {week.total_units:>4g}d  "
            f"pdf={'y' if pdf_path else '-'}  att={len(atts)}")

        if floor is not None and start <= floor:
            log(f">>> Older weeks are settled; stopped at {start}.")
            break
        if not driver.step_to_prev_week():
            log(f">>> Reached the job start ({start}); walk complete.")
            break
    else:
        log(f"[warn] hit max_weeks={max_weeks} without reaching the job start.")

    oldest_walked = records[-1].week_start
    kept = {r.week_start: r for r in (known or []) if r.week_start < oldest_walked}
    return sorted([*kept.values(), *records], key=lambda r: r.week_start)


def _all_targets(today: date | None, extra: list[date] | None) -> set[date]:
    """The last completed week, plus any the caller knows are ready early."""
    return {sunday_of(today or date.today()) - timedelta(days=7), *(extra or ())}


def _derive_actions(records: list[WeekRecord], *, today: date | None = None,
                    target_weeks: list[date] | None = None) -> list[dict]:
    """The 'what do I still owe?' list. Pure function over the records.

    The actionable weeks are the last COMPLETED one (`sunday_of(today) - 7`) plus any extra
    `target_weeks`, i.e. the current week once the rest of it is booked off. Otherwise the
    in-progress week is deliberately silent: you cannot fill or submit days that have not happened
    yet, and nagging about it every tick from Sunday onwards buried the real signal — the previous
    week still needing work.
    """
    actions: list[dict] = []
    if not records:
        return actions
    target_set = _all_targets(today, target_weeks)
    # Anything at or before the newest target is fair game; later weeks are still in progress.
    settled = [r for r in records if r.week_start <= max(target_set)]
    targets = [r for r in settled if r.week_start in target_set]

    for r in settled:
        if r.status.lower() in ("draft", "rejected") and r.total_units > 0 \
                and r.week_start not in target_set:
            actions.append({
                "kind": "unsubmitted_filled_week",
                "week": r.week_start.isoformat(),
                "message": f"Week {r.week_start} is filled ({r.total_units:g}d) but still "
                           f"{r.status} — not submitted.",
            })

    for target in targets:
        if target.status.lower() not in ("draft", "rejected"):
            continue
        if target.total_units == 0:
            actions.append({
                "kind": "current_week_empty",
                "week": target.week_start.isoformat(),
                "message": f"Week {target.week_start} is empty — needs filling.",
            })
        else:
            actions.append({
                "kind": "current_week_ready",
                "week": target.week_start.isoformat(),
                "message": f"Week {target.week_start} is filled "
                           f"({target.total_units:g}d, {target.status}) — ready to submit.",
            })

    for r in records:
        if r.status.lower() == "approved" and not r.attachment_paths:
            actions.append({
                "kind": "approved_no_attachment",
                "week": r.week_start.isoformat(),
                "message": f"Approved week {r.week_start} has no approval screenshot archived.",
            })
    return actions


def build_view(
    records: list[WeekRecord],
    config: Config,
    paths: DataPaths,
    *,
    submissions: dict | None = None,
    billable_by_week: dict | None = None,
    now: datetime | None = None,
    bot: dict | None = None,
    today: date | None = None,
    target_weeks: list[date] | None = None,
) -> dict:
    rate = config.day_rate
    submissions = submissions or {}
    billable_by_week = billable_by_week or {}
    now = now or datetime.now()
    weeks: list[dict] = []
    total_units = 0.0
    total_rev = 0.0
    approved_rev = 0.0
    pending_rev = 0.0
    by_status: dict[str, int] = {}

    for r in records:
        rev = round(r.total_units * rate, 2)
        total_units += r.total_units
        total_rev += rev
        by_status[r.status] = by_status.get(r.status, 0) + 1
        if r.status.lower() == "approved":
            approved_rev += rev
        else:
            pending_rev += rev

        sub = submissions.get(r.week_start)
        state = reconcile_week_state(
            portal=r, submission=sub, now=now,
            billable_days=billable_by_week.get(r.week_start),
        )
        events = derive_events(r, sub)
        # Bot enrichment: the open human gate, its standing nudge, who moves the week next, the
        # manager's query text (only meaningful on MGR_QUERY), and the most recent thing to happen.
        since = sub.updated_at if sub else None
        nudge = derive_nudge(state, since, now)
        query_text = (sub.last_reply_text if sub and state is WeekState.MGR_QUERY else None)
        last_action = ({"when": events[-1].when.isoformat(timespec="minutes") if events[-1].when
                        else None, "text": events[-1].text} if events else None)
        weeks.append({
            "week_start": r.week_start.isoformat(),
            "week_end": r.week_end.isoformat(),
            "status": r.status,
            "worked_days": r.worked_days,
            "units": r.total_units,
            "revenue": rev,
            "pdf": r.pdf_path.name if r.pdf_path else None,
            "attachments": [p.name for p in r.attachment_paths],
            "state": state.value,
            "state_label": state_label(state),
            "state_tone": state_tone(state),
            "tracking_id": sub.tracking_id if sub else None,
            "events": [{"when": e.when.isoformat(timespec="minutes") if e.when else None,
                        "text": e.text} for e in events],
            "pending_human": pending_human(state),
            "nudge": nudge.to_dict() if nudge else None,
            "query_text": query_text,
            "last_action": last_action,
            "next_signal_from": next_signal_from(state),
        })

    # 'focus' = the most recent week still needing a human — the "Now" tab. Restricted to weeks
    # at or before the newest target (see _derive_actions): a week in progress is always empty and so
    # always NEEDS_FILLING, which otherwise wins `reversed()` every time and pins the Now tab to
    # a week whose days have not happened yet. Same rule as _derive_actions.
    target_set = _all_targets(today, target_weeks)
    settled = [w for w in weeks if date.fromisoformat(w["week_start"]) <= max(target_set)]
    focus = None
    for w in reversed(settled):
        if WeekState(w["state"]).needs_human:
            focus = w
            break
    if focus is None and settled:
        focus = settled[-1]

    generated = records[0].hydrated_at if records and records[0].hydrated_at else datetime.now()
    view = {
        "generated_at": generated.isoformat(timespec="seconds"),
        "data_root": str(paths.root),
        "contractor": {"name": config.name, "day_rate": rate, "currency": config.currency},
        "job": {
            "first_week": records[0].week_start.isoformat() if records else None,
            "last_week": records[-1].week_start.isoformat() if records else None,
            "num_weeks": len(records),
        },
        "stats": {
            "total_units": round(total_units, 2),
            "total_revenue": round(total_rev, 2),
            "approved_revenue": round(approved_rev, 2),
            "pending_revenue": round(pending_rev, 2),
            "currency": config.currency,
            "weeks_by_status": by_status,
        },
        "weeks": weeks,
        "focus": focus["week_start"] if focus else None,
        "target_weeks": [w.isoformat() for w in sorted(target_set)],
        "actions": _derive_actions(records, today=today, target_weeks=target_weeks),
    }
    # The bot runtime block (last tick, health, messages) is produced by the poll loop and passed
    # in; when build_view runs outside the loop (status/hydrate/tui) it's simply absent.
    if bot is not None:
        view["bot"] = bot
    return view


def write_view(view: dict, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(view, indent=2, default=str), encoding="utf-8")
