import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot

from second_brain.digest_file import initialize_file, update_file
from second_brain.notifications import notify
from second_brain.preferences import preferences, read_preferences
from second_brain.series import paused
from second_brain.summary_pages import Entry, initialize_pages, paginate
from second_brain.task_lists import (
    active_tasks,
    due_day,
    overdue,
    telegram_entry,
    views,
)
from second_brain.tasks import Task


def initialize_digests(db: psycopg.Connection[tuple[object, ...]]) -> None:
    initialize_file(db)
    initialize_pages(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS daily_digests (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, day date NOT NULL,
            attempted_at timestamptz NOT NULL, state text NOT NULL DEFAULT 'unknown',
            PRIMARY KEY(bot_id,owner_id,day)
        )
    """)
    db.execute(
        "ALTER TABLE daily_digests ADD COLUMN IF NOT EXISTS outcomes text[] NOT NULL DEFAULT '{}'"
    )
    db.execute(
        "ALTER TABLE daily_digests ADD COLUMN IF NOT EXISTS retry_at timestamptz"
    )


def daily_lines(
    lists: dict[str, list[Task]],
    local: datetime,
    morning: datetime,
    *,
    recovered: bool = False,
) -> list[Entry]:
    def timely(task: Task) -> bool:
        if task.occurrence:
            zone = ZoneInfo(task.schedule.zone)
            if paused(task.properties, morning.astimezone(zone)) or paused(
                task.properties, local.astimezone(zone)
            ):
                return False
        created = task.properties.get("created")
        if not created:
            return True
        try:
            return datetime.fromisoformat(str(created)) <= morning
        except (ValueError, TypeError):
            return False

    lines: list[Entry] = []
    tomorrow = local.date() + timedelta(days=1)
    groups = {
        "Просроченные": [] if recovered else lists["/overdue"],
        "Сегодня": [
            item for item in lists["/today"] if recovered or not overdue(item, local)
        ],
        "⚠ Срок завтра": [
            item
            for item in lists["/week"]
            if due_day(item, local) == tomorrow
            and "prior_digest" in item.schedule.reminders
            and timely(item)
        ],
    }
    for item in lists["/tasks"]:
        day = due_day(item, local)
        if day and day > tomorrow and timely(item):
            distance = (day - local.date()).days
            if f"days_before {distance}" in item.schedule.reminders:
                groups.setdefault(f"⚠ Срок через {distance} дн.", []).append(item)
    for title, items in groups.items():
        for task in items:
            flag = (
                "⚠ Срок сегодня · "
                if "digest" in task.schedule.reminders
                and due_day(task, local) == local.date()
                and timely(task)
                else ""
            )
            lines.append(
                telegram_entry(
                    task, local, section=title, today=title == "Сегодня", flag=flag
                )
            )
    return lines


def daily_page(
    database: str,
    owner: tuple[int, int],
    lists: dict[str, list[Task]],
    local: datetime,
    warning: str,
) -> Entry:
    title = f"Сводка на {local:%d.%m.%Y}"
    if warning:
        title = f"{warning}\n{title}"
    lines = daily_lines(lists, local, local) or [Entry("Нет задач")]
    with psycopg.connect(database) as db:
        return paginate(db, owner, [Entry(title), *lines])


def claim_digest(
    database: str, bot_id: int, owner_id: int, now: datetime
) -> datetime | None:
    with psycopg.connect(database) as db:
        lock = db.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0))",
            (f"summary:{bot_id}:{owner_id}",),
        ).fetchone()
        if not lock or not lock[0]:
            return None
        prefs = read_preferences(db, bot_id, owner_id)
        local = now.astimezone(ZoneInfo(prefs.zone))
        retried = db.execute(
            """UPDATE daily_digests SET state='unknown',attempted_at=%s,outcomes=array_append(outcomes,'unknown')
            WHERE bot_id=%s AND owner_id=%s AND day=%s AND state='rejected' AND retry_at<=%s""",
            (now, bot_id, owner_id, local.date(), now),
        )
        if retried.rowcount:
            return local
        if local.time().replace(second=0, microsecond=0) != prefs.digest_time:
            return None
        inserted = db.execute(
            """INSERT INTO daily_digests(bot_id,owner_id,day,attempted_at,outcomes)
            VALUES (%s,%s,%s,%s,ARRAY['unknown']) ON CONFLICT DO NOTHING""",
            (bot_id, owner_id, local.date(), now),
        )
        if not inserted.rowcount:
            return None
        db.execute(
            """UPDATE task_recovery SET last_day=%s WHERE bot_id=%s AND owner_id=%s""",
            (local.date(), bot_id, owner_id),
        )
        return local


def finish_digest(
    database: str,
    bot_id: int,
    owner_id: int,
    local: datetime,
    state: str,
    retry_at: datetime | None,
) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE daily_digests SET state=%s,retry_at=%s,outcomes[cardinality(outcomes)]=%s
        WHERE bot_id=%s AND owner_id=%s AND day=%s""",
            (state, retry_at, state, bot_id, owner_id, local.date()),
        )


async def send_digest(
    bot: Bot,
    owner_id: int,
    vault: Path,
    database: str,
    now: datetime,
    allowed: set[UUID],
) -> None:
    local = await asyncio.to_thread(claim_digest, database, bot.id, owner_id, now)
    if local is None:
        return
    tasks = await asyncio.to_thread(active_tasks, vault, database, bot.id, owner_id)
    lists = views([task for task in tasks if task.id in allowed], local)
    warning = await asyncio.to_thread(
        update_file, database, bot.id, owner_id, vault, lists, local, background=True
    )
    tasks = await asyncio.to_thread(active_tasks, vault, database, bot.id, owner_id)
    lists = views([task for task in tasks if task.id in allowed], local)
    page = await asyncio.to_thread(
        daily_page, database, (bot.id, owner_id), lists, local, warning
    )
    state, retry_at = await notify(bot, owner_id, now, page.text, page.markup)
    if state != "unknown":
        await asyncio.to_thread(
            finish_digest, database, bot.id, owner_id, local, state, retry_at
        )


def refresh_digest_file(
    database: str, bot_id: int, owner_id: int, vault: Path, now: datetime
) -> str:
    local = now.astimezone(ZoneInfo(preferences(database, bot_id, owner_id).zone))
    lists = views(active_tasks(vault, database, bot_id, owner_id), local)
    return update_file(database, bot_id, owner_id, vault, lists, local, background=True)
