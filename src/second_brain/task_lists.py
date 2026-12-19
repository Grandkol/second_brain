import re
from base64 import b32encode
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import psycopg

from second_brain import task_files
from second_brain.occurrences import occurrences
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
    items = [
        item
        for task in tasks
        for item in occurrences(task, now)
        if item.status == "active"
    ]
    for task in sorted(items, key=lambda t: str(local_due(t, now) or "9999")):
        day = due_day(task, now)
        if (
            task.occurrence
            and day
            and day >= today + timedelta(days=7)
            and day.isoformat() != str(task.properties["due"])[:10]
        ):
            continue
        result["/tasks"].append(task)
        if day is None:
            result["/undated"].append(task)
        elif today <= day < today + timedelta(days=7):
            result["/week"].append(task)
            if day == today:
                result["/today"].append(task)
        if overdue(task, now):
            result["/overdue"].append(task)
    return result


def line(task: Task, now: datetime) -> str:
    due = local_due(task, now)
    label = "без срока"
    if isinstance(due, datetime):
        label = f"{due:%d.%m.%Y %H:%M}"
    elif due:
        label = f"{due:%d.%m.%Y}"
    if task.occurrence and not task.properties.get("missed_policy"):
        label += " · Настройка серии не завершена"
    return f"{label} · {' '.join(task.text.split())[:180]}"


def telegram_list(title: str, items: list[Task], now: datetime) -> list[str]:
    parts = [title if items else f"{title} · Нет задач"]
    for task in items:
        entry = f"\n{line(task, now)} {open_command(task)}"
        if len(parts[-1]) + len(entry) > 4000:
            parts.append(title)
        parts[-1] += entry
    return parts
