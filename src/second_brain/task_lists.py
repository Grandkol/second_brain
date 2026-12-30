import re
from base64 import b32encode
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg

from second_brain import task_files
from second_brain.archive_tasks import scheduled
from second_brain.calendar_series import CALENDAR
from second_brain.occurrences import occurrence_key, occurrences
from second_brain.series import paused
from second_brain.summary_pages import Entry
from second_brain.tasks import Task, task_title

DIGEST_PATH = task_files.DIGEST_PATH

VIEWS = {
    "/today": "Сегодня",
    "/week": "Семь дней",
    "/overdue": "Просроченные",
    "/undated": "Без срока",
    "/tasks": "Все активные",
}
OPEN = re.compile(r"/open_[a-z2-7]{26}")


def open_command(task: Task) -> str:
    # A Telegram command is limited to 32 lowercase letters, digits and underscores.
    key = task.id.bytes
    if occurrence := occurrence_key(task):
        key = sha256(key + occurrence.encode()).digest()[:16]
    return "/open_" + b32encode(key).decode().lower().rstrip("=")


def active_tasks(vault: Path, database: str, bot_id: int, owner_id: int) -> list[Task]:
    with psycopg.connect(database) as db:
        versions: dict[UUID, str] = dict(
            db.execute(
                """SELECT task_id,version FROM task_heads
            WHERE bot_id=%s AND owner_id=%s AND conflict IS NULL""",
                (bot_id, owner_id),
            ).fetchall()
        )
        try:
            files = scheduled(db, vault, (bot_id, owner_id))
        except OSError:
            return []
        return [
            task
            for doc in files
            if (task := doc.task)
            and task.status == "active"
            and versions.get(task.id) == task.version
        ]


def local_due(task: Task, now: datetime) -> date | None:
    due = task.schedule.due
    return due.astimezone(now.tzinfo) if isinstance(due, datetime) else due


def due_day(task: Task, now: datetime) -> date | None:
    due = local_due(task, now)
    return due.date() if isinstance(due, datetime) else due


def overdue(task: Task, now: datetime) -> bool:
    due = task.schedule.due
    if isinstance(due, datetime):
        return due.astimezone(UTC) < now.astimezone(UTC)
    return due is not None and due < now.date()


def reminder_days(task: Task, now: datetime) -> frozenset[date]:
    days: set[date] = set()
    for rule in task.schedule.reminders:
        if not rule.startswith("days_before "):
            continue
        day = now.date() + timedelta(days=int(rule.split()[1]))
        days.add(day)
        # A timed occurrence may fall on another date in the series zone.
        if isinstance(task.schedule.due, datetime):
            zone = ZoneInfo(task.schedule.zone)
            for boundary in (time.min, time.max):
                days.add(
                    datetime.combine(day, boundary, now.tzinfo).astimezone(zone).date()
                )
    return frozenset(days)


def views(tasks: list[Task], now: datetime) -> dict[str, list[Task]]:
    today = now.date()
    result: dict[str, list[Task]] = {key: [] for key in VIEWS}
    result["advance"] = []
    items = []
    suspended: dict[UUID, Task] = {}
    for series in tasks:
        for item in occurrences(series, now, extra_days=reminder_days(series, now)):
            if item.status == "active":
                items.append(item)
            elif item.status == "paused" and paused(
                series.properties, now.astimezone(ZoneInfo(series.schedule.zone))
            ):
                suspended.setdefault(item.id, item)
    upcoming: set[UUID] = set()
    for task in sorted(items, key=lambda t: str(local_due(t, now) or "9999")):
        day = due_day(task, now)
        if day and f"days_before {(day - today).days}" in task.schedule.reminders:
            result["advance"].append(task)
        if (
            task.occurrence
            and day
            and day >= today + timedelta(days=7)
            and day.isoformat() != str(task.properties["due"])[:10]
            and (
                task.properties["repeat"] not in (*CALENDAR, "completion")
                or task.id in upcoming
            )
        ):
            continue
        if day and day >= today:
            upcoming.add(task.id)
        result["/tasks"].append(task)
        if day is None:
            result["/undated"].append(task)
        elif today <= day < today + timedelta(days=7):
            result["/week"].append(task)
            if day == today:
                result["/today"].append(task)
        if overdue(task, now):
            result["/overdue"].append(task)
    visible = {t.id for t in result["/tasks"]}
    result["/tasks"].extend(
        item for key, item in suspended.items() if key not in visible
    )
    return result


def deadline_label(task: Task, now: datetime, label: str) -> str:
    due = local_due(task, now)
    if not task.schedule.deadline or not due:
        return label
    if isinstance(due, datetime):
        delta = due.astimezone(UTC) - now.astimezone(UTC)
        hours, minutes = divmod(int(abs(delta).total_seconds()) // 60, 60)
        amount = f"{hours} ч {minutes} мин" if hours else f"{minutes} мин"
        if delta and not (hours or minutes):
            amount = "менее минуты"
        status = ("просрочено на " if delta.days < 0 else "осталось ") + amount
    else:
        days = (due - now.date()).days
        n = abs(days)
        unit = "дней"
        if not 11 <= n % 100 <= 14:
            if n % 10 == 1:
                unit = "день"
            elif n % 10 in (2, 3, 4):
                unit = "дня"
        prefix = (
            "просрочено на" if days < 0 else "остался" if unit == "день" else "осталось"
        )
        status = f"{prefix} {n} {unit}" if days else "сегодня"
    return f"Крайний срок · {label} · {status}"


def task_label(task: Task, now: datetime, label: str) -> str:
    if task.status == "paused":
        return "Серия на паузе"
    if task.schedule.event_end:
        label = task.schedule.event_label(now.tzinfo)
    else:
        label = deadline_label(task, now, label)
    if task.occurrence and not task.properties.get("missed_policy"):
        label += " · Настройка серии не завершена"
    return label


def line(task: Task, now: datetime) -> str:
    due = local_due(task, now)
    label = "без срока"
    if isinstance(due, datetime):
        label = f"{due:%d.%m.%Y %H:%M}"
    elif due:
        label = f"{due:%d.%m.%Y}"
    label = task_label(task, now, label)
    return f"{label} · {' '.join(task.text.split())[:180]}"


def telegram_entry(
    task: Task, now: datetime, *, section: str = "", today: bool = False, flag: str = ""
) -> Entry:
    due = local_due(task, now)
    label = "Без срока"
    if isinstance(due, datetime):
        label = due.strftime("%H:%M" if today else "%d.%m.%Y %H:%M")
    elif due:
        label = "Без времени" if today else due.strftime("%d.%m.%Y")
    name = task_title(task, first_line=True)
    marker = ("⏰ " if overdue(task, now) else "") + (
        "🔒 " if task.properties.get("private") else ""
    )
    button = marker + (f"{label} · {name}" if due and label != "Без времени" else name)
    label = task_label(task, now, label)
    body = " ".join(task.text.split())
    if len(body) > 180:
        body = body[:179] + "…"
    return Entry(
        f"{flag}{marker}{label}\n{body}",
        command=open_command(task),
        section=section,
        label=button,
        compact=not (
            marker
            or flag
            or task.occurrence
            or task.schedule.deadline
            or task.schedule.event_end
            or "\n" in task.text.strip()
        ),
    )
