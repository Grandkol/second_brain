import re
from base64 import b32encode
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg

from second_brain import task_files
from second_brain.calendar_series import CALENDAR
from second_brain.occurrences import occurrences
from second_brain.series import paused
from second_brain.summary_pages import Entry, render, split_pages
from second_brain.tasks import Task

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
    if task.occurrence:
        key = sha256(key + task.occurrence.encode()).digest()[:16]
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
        return [
            task
            for doc in task_files.documents(vault)
            if (task := doc.task)
            and task.status == "active"
            and versions.get(task.id) == task.version
        ]
    except OSError:
        return []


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


def views(tasks: list[Task], now: datetime) -> dict[str, list[Task]]:
    today = now.date()
    result: dict[str, list[Task]] = {key: [] for key in VIEWS}
    items = []
    suspended: dict[UUID, Task] = {}
    for series in tasks:
        for item in occurrences(series, now):
            if item.status == "active":
                items.append(item)
            elif item.status == "paused" and paused(
                series.properties, now.astimezone(ZoneInfo(series.schedule.zone))
            ):
                suspended.setdefault(item.id, item)
    upcoming: set[UUID] = set()
    for task in sorted(items, key=lambda t: str(local_due(t, now) or "9999")):
        day = due_day(task, now)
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


def line(task: Task, now: datetime) -> str:
    due = local_due(task, now)
    label = "без срока"
    if isinstance(due, datetime):
        label = f"{due:%d.%m.%Y %H:%M}"
    elif due:
        label = f"{due:%d.%m.%Y}"
    if task.status == "paused":
        label = "Серия на паузе"
    label = (
        task.schedule.event_label()
        if task.schedule.event_end
        else deadline_label(task, now, label)
    )
    if task.occurrence and not task.properties.get("missed_policy"):
        label += " · Настройка серии не завершена"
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
    if task.status == "paused":
        label = "Серия на паузе"
    label = (
        task.schedule.event_label()
        if task.schedule.event_end
        else deadline_label(task, now, label)
    )
    if task.occurrence and not task.properties.get("missed_policy"):
        label += " · Настройка серии не завершена"
    body = " ".join(task.text.split())
    if len(body) > 180:
        body = body[:179] + "…"
    return Entry(f"{flag}{label}\n{body}", command=open_command(task), section=section)


def telegram_list(
    title: str, items: list[Task], now: datetime, *, today: bool = False
) -> list[Entry]:
    if not items:
        return [render([Entry("Нет задач")], title=title, menu=True)]
    entries = [telegram_entry(task, now, today=today) for task in items]
    pages = split_pages(entries, min(3850, 4000 - len(title)))
    return [
        render(
            page,
            title=title if len(pages) == 1 else f"{title} · {i}/{len(pages)}",
            menu=True,
        )
        for i, page in enumerate(pages, 1)
    ]
