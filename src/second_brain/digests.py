import asyncio
from datetime import datetime
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot

from second_brain.digest_file import initialize_file, update_file
from second_brain.notifications import notify
from second_brain.preferences import preferences, read_preferences
from second_brain.summary_pages import initialize_pages
from second_brain.task_lists import (
    active_tasks,
    views,
)
from second_brain.task_versions import TaskSession
from second_brain.task_views import list_page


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
    page = list_page(lists, local, "morning", 0, warning)
    from second_brain.review import count

    text = page.text
    try:
        if pending := await asyncio.to_thread(
            count, TaskSession(database, vault, bot.id, owner_id)
        ):
            text += f"\n\nПредложения · {pending} — /review"
    except (OSError, psycopg.Error):
        pass
    state, retry_at = await notify(bot, owner_id, now, text, page.markup)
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
