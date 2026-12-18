from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from second_brain.dates import Clarify, local_time
from second_brain.series import DAYS, exception_map, periods, strings
from second_brain.tasks import Task, schedule


def stamp(due: date) -> str:
    if isinstance(due, datetime):
        return due.replace(tzinfo=None).isoformat(
            timespec="seconds" if due.second else "minutes"
        )
    return due.isoformat()


def identity(task: Task, due: date) -> str:
    return f"{task.properties['series_id']} {task.schedule.zone} {stamp(due)}"


def occurrence_key(task: Task) -> str:
    if not task.occurrence and "series_id" in task.properties and task.schedule.due:
        return identity(task, task.schedule.due)
    return task.occurrence


def occurrences(task: Task, now: datetime) -> list[Task]:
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

    def rule(day: date) -> tuple[str, list[str]]:
        return next(
            (policy, days) for through, policy, days in calendar if day <= through
        )

    candidates = []
    for ordinal in range(first.toordinal(), end.toordinal() + 1):
        day = date.fromordinal(ordinal)
        policy, days = rule(day)
        due: date = day
        if isinstance(start, datetime):
            try:
                due = local_time(datetime.combine(day, start.time()), zone)
            except Clarify:
                continue
        if (
            day != first
            and days
            and DAYS[day.weekday()] not in days
            and stamp(due) not in exceptions
        ):
            continue
        key = identity(task, due)
        change = exceptions.get(stamp(due), {})
        rules = [
            rule
            for rule in task.schedule.reminders
            if day == first or rule in ("due", "prior_digest", "digest")
        ]
        actual = change.get("moved", stamp(due))
        if "moved" in change:
            rules = [rule for rule in rules if rule != "due"]
            if "T" in actual:
                rules.insert(0, "due")
        plan = schedule(
            {
                "due": actual,
                "timezone": task.schedule.zone,
                "reminders": rules,
                "snoozed_until": change.get("snoozed"),
            }
        )
        effective = date.fromisoformat(actual[:10])
        status = task.status
        closed = ""
        for state in ("completed", "cancelled"):
            if state in change:
                status = state
                closed = change[state]
        item = replace(task, status=status, occurrence=key, schedule=plan)
        candidates.append((effective, item, closed))
        if not policy:
            break

    occupied = date.min
    items = []
    for day, item, closed in sorted(candidates, key=lambda x: str(x[1].schedule.due)):
        policy, _ = rule(day)
        status = item.status
        if policy == "one" and day <= occupied:
            continue
        if status == "active" and day < today and policy == "skip":
            continue
        if day < today and policy:
            if status == "active":
                occupied = date.max
            elif closed:
                occupied = max(
                    occupied, datetime.fromisoformat(closed).astimezone(zone).date()
                )
        items.append(item)
    return items


def selected(task: Task, key: str, now: datetime) -> Task:
    if not key:
        return task
    return next(
        (item for item in occurrences(task, now) if item.occurrence == key),
        replace(task, status="skipped"),
    )


def change_occurrence(
    task: Task, action: str, changes: dict[str, object], now: datetime
) -> dict[str, object]:
    original = task.occurrence.split()[-1]
    kind = action
    value = now.astimezone(UTC).isoformat()
    if action in ("tomorrow", "apply"):
        kind, value = "moved", str(changes["due"])
    if action == "snooze":
        kind, value = "snoozed", str(changes["snoozed_until"])
    entries = [
        line
        for line in strings(task.properties, "exceptions")
        if not line.startswith((f"{original} snoozed ", f"{original} {kind} "))
    ]
    entries.append(f"{original} {kind} {value}")
    return {"exceptions": entries}
