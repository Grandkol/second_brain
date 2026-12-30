from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple
from uuid import UUID
from zoneinfo import ZoneInfo

from second_brain.calendar_series import CALENDAR, calendar_dates
from second_brain.dates import Clarify, local_time
from second_brain.reminder_rules import is_relative_rule
from second_brain.series import (
    DAYS,
    completion_chain,
    exception_map,
    normalized,
    paused,
    periods,
    strings,
)
from second_brain.tasks import Task, schedule


def stamp(due: date) -> str:
    if isinstance(due, datetime):
        return due.replace(tzinfo=None).isoformat(
            timespec="seconds" if due.second else "minutes"
        )
    return due.isoformat()


class OccurrenceKey(NamedTuple):
    series: UUID
    zone: str
    original: str

    def __str__(self) -> str:
        return f"{self.series} {self.zone} {self.original}"

    @classmethod
    def parse(cls, key: str) -> "OccurrenceKey":
        identifier, zone, original = key.split()
        return cls(UUID(identifier), zone, normalized(original))


def identity(task: Task, due: date) -> str:
    return str(
        OccurrenceKey(
            UUID(str(task.properties["series_id"])), task.schedule.zone, stamp(due)
        )
    )


def occurrence_key(task: Task) -> str:
    if not task.occurrence and "series_id" in task.properties and task.schedule.due:
        return identity(task, task.schedule.due)
    return task.occurrence


def occurrences(
    task: Task,
    now: datetime,
    unclear: list[date] | None = None,
    *,
    extra_days: frozenset[date] = frozenset(),
) -> list[Task]:
    props = task.properties
    start = task.schedule.due
    if "series_id" not in props or not start or task.occurrence:
        return [task]
    zone = ZoneInfo(task.schedule.zone)
    today = now.astimezone(zone).date()
    first = start.date() if isinstance(start, datetime) else start
    end = max(first, today + timedelta(days=8))
    exceptions = exception_map(props)
    calendar = periods(props)

    def rule(day: date) -> tuple[str, str]:
        return next(
            (policy, days) for through, policy, days in calendar if day <= through
        )

    candidates = []
    originals = {stamp(start)}
    suffix = stamp(start)[10:]
    moment = datetime.fromisoformat(stamp(start))
    since = first
    for through, policy, repeat in calendar:
        if repeat == "completion":
            originals = completion_chain(props, exceptions)
        elif repeat.startswith("hourly "):
            end_at = datetime.fromisoformat(str(props["until"]))
            while moment < end_at and moment.date() <= through:
                if moment.date() >= since:
                    originals.add(stamp(moment))
                moment += timedelta(hours=int(repeat.split()[1]))
        elif repeat in CALENDAR:
            for day in calendar_dates(repeat, first, since, props):
                if day > through:
                    break
                originals.add(day.isoformat() + suffix)
                if (
                    day > end
                    and not paused(props, day)
                    and not exceptions.get(day.isoformat() + stamp(start)[10:])
                ):
                    break
        else:
            for n in range(since.toordinal(), min(end, through).toordinal() + 1):
                day = date.fromordinal(n)
                if repeat == "daily" or DAYS[day.weekday()] in repeat.split():
                    originals.add(day.isoformat() + suffix)
        if through >= end:
            break
        since = max(first, through + timedelta(days=1))
    # Resolve distant reminders without materializing every intervening day.
    # Hourly intervals and completion chains are already enumerated in full.
    for day in extra_days:
        if day <= end:
            continue
        _, repeat = rule(day)
        if repeat in CALENDAR:
            matches = next(calendar_dates(repeat, first, day, props), None) == day
        else:
            matches = repeat == "daily" or DAYS[day.weekday()] in repeat.split()
        if matches:
            originals.add(day.isoformat() + suffix)
    for key, entry in exceptions.items():
        effective = date.fromisoformat(entry.get("moved", key)[:10])
        if (
            effective <= end
            or effective in extra_days
            or date.fromisoformat(key[:10]) in extra_days
        ):
            originals.add(key)
    for original in sorted(originals):
        day = date.fromisoformat(original[:10])
        policy, _ = rule(day)
        due: date = datetime.fromisoformat(original) if "T" in original else day
        key = identity(task, due)
        change = exceptions.get(stamp(due), {})
        rules = [
            rule
            for rule in task.schedule.reminders
            if original == stamp(start) or is_relative_rule(rule)
        ]
        actual = change.get("moved", stamp(due))
        if "moved" in change:
            if "T" in actual and "reminders" not in props:
                rules.append("due")
        elif isinstance(due, datetime):
            try:
                local_time(due, zone)
            except Clarify:
                if unclear is not None:
                    unclear.append(day)
                continue
        try:
            finish = None
            if task.schedule.event_end:
                if "T" not in actual:
                    raise Clarify(day)
                finish = task.schedule.event_finish(datetime.fromisoformat(actual))
            plan = schedule(
                {
                    "due": actual,
                    "due_kind": props.get("due_kind"),
                    "event_end": finish,
                    "timezone": task.schedule.zone,
                    "reminders": rules,
                    "snoozed_until": change.get("snoozed"),
                    "snoozed_from": change.get("snoozed_from"),
                }
            )
        except Clarify:
            if unclear is not None:
                unclear.append(day)
            continue
        effective = date.fromisoformat(actual[:10])
        if task.active_from:
            cutoff = task.active_from.astimezone(zone)
            if isinstance(plan.due, datetime):
                if plan.due <= cutoff:
                    continue
            elif plan.due and plan.due < cutoff.date():
                continue
        status = task.status
        closed = ""
        for state in ("completed", "cancelled", "skipped"):
            if state in change:
                status = state
                closed = change[state]
        if status == "active" and paused(props, datetime.fromisoformat(actual)):
            status = "paused"
        item = replace(task, status=status, occurrence=key, schedule=plan)
        candidates.append((effective, item, closed))
        if not policy:
            break

    occupied = date.min
    items = []
    for day, item, closed in sorted(candidates, key=lambda x: str(x[1].schedule.due)):
        policy, _ = rule(day)
        status = item.status
        if policy == "one" and day <= occupied and status != "paused":
            continue
        if status == "active" and day < today and policy == "skip":
            continue
        if day < today and policy:
            if status == "active":
                occupied = date.max
            elif closed and status != "skipped" and props["repeat"] != "completion":
                occupied = max(
                    occupied, datetime.fromisoformat(closed).astimezone(zone).date()
                )
        items.append(item)
    return items


def selected(task: Task, key: str, now: datetime) -> Task:
    if not key:
        return task
    original = date.fromisoformat(OccurrenceKey.parse(key).original[:10])
    items = occurrences(task, now, extra_days=frozenset({original}))
    return next(
        (item for item in items if item.occurrence == key),
        replace(task, status="skipped"),
    )


def change_occurrence(
    task: Task, action: str, changes: dict[str, object], now: datetime
) -> dict[str, object]:
    original = OccurrenceKey.parse(task.occurrence).original
    kind = action
    value = now.astimezone(UTC).isoformat()
    if "due" in changes:
        kind, value = "moved", str(changes["due"])
    elif changes.get("snoozed_until"):
        kind, value = "snoozed", str(changes["snoozed_until"])
    entries = [
        line
        for line in strings(task.properties, "exceptions")
        if normalized(line.split()[0]) != original
        or line.split()[1] not in ("snoozed", "snoozed_from", kind)
    ]
    entries.append(f"{original} {kind} {value}")
    if kind == "snoozed":
        source = changes.get("snoozed_from", task.schedule.snoozed_from)
        if isinstance(source, datetime):
            source = source.isoformat()
        if source:
            entries.append(f"{original} snoozed_from {source}")
    return {"exceptions": entries}
