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
from second_brain.task_lists import (
    active_tasks,
    due_day,
    line,
    open_command,
    overdue,
    views,
)
from second_brain.tasks import Task


def initialize_digests(db: psycopg.Connection[tuple[object, ...]]) -> None:
    initialize_file(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS daily_digests (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, day date NOT NULL,
            attempted_at timestamptz NOT NULL, state text NOT NULL DEFAULT 'unknown',
            PRIMARY KEY(bot_id,owner_id,day)
        )
    """)
    db.execute(
        "ALTER TABLE daily_digests ADD COLUMN IF NOT EXISTS retry_at timestamptz"
    )


def daily_text(lists: dict[str, list[Task]], local: datetime) -> str:
    lines = [f"Сводка на {local:%d.%m.%Y} · {local.tzinfo}"]
    tomorrow = local.date() + timedelta(days=1)
    groups = {
        "Просроченные": lists["/overdue"],
        "Сегодня": [item for item in lists["/today"] if not overdue(item, local)],
        "⚠ Срок завтра": [
            item
            for item in lists["/week"]
            if due_day(item, local) == tomorrow
            and "prior_digest" in item.schedule.reminders
        ],
    }
    for title, items in groups.items():
        if items:
            lines.append(title)
        for task in items:
            flag = (
                "⚠ Срок сегодня · "
                if "digest" in task.schedule.reminders
                and due_day(task, local) == local.date()
                else ""
            )
            lines.append(f"{flag}{line(task, local)} {open_command(task)}")
    if len(lines) == 1:
        lines.append("Нет задач")
    text = "\n".join(lines)
    if len(text) > 3800:
        return text[:3800].rsplit("\n", 1)[0] + "\nВсе активные задачи — /tasks"
    return text


def claim_digest(
    database: str, bot_id: int, owner_id: int, now: datetime
) -> datetime | None:
    with psycopg.connect(database) as db:
        prefs = read_preferences(db, bot_id, owner_id)
        local = now.astimezone(ZoneInfo(prefs.zone))
        retried = db.execute(
            """UPDATE daily_digests SET state='unknown',attempted_at=%s
            WHERE bot_id=%s AND owner_id=%s AND day=%s AND state='rejected' AND retry_at<=%s""",
            (now, bot_id, owner_id, local.date(), now),
        )
        if retried.rowcount:
            return local
        if local.time().replace(second=0, microsecond=0) != prefs.digest_time:
            return None
        inserted = db.execute(
            """INSERT INTO daily_digests(bot_id,owner_id,day,attempted_at)
            VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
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
            """UPDATE daily_digests SET state=%s,retry_at=%s
        WHERE bot_id=%s AND owner_id=%s AND day=%s""",
            (state, retry_at, bot_id, owner_id, local.date()),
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
    text = daily_text(lists, local)
    if warning:
        text = f"{warning}\n{text}"
    state, retry_at = await notify(bot, owner_id, now, text)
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
