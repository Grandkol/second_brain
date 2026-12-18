import asyncio
from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError

from second_brain.digests import initialize_digests, send_digest
from second_brain.occurrences import occurrences, selected
from second_brain.task_conflicts import Notice, conflict_notice
from second_brain.task_sync import synchronize
from second_brain.task_versions import initialize_versions
from second_brain.tasks import InvalidTask, Task, read_task


def initialize_queue(db: psycopg.Connection[tuple[object, ...]]) -> None:
    initialize_digests(db)
    initialize_versions(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_signals (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, task_id uuid NOT NULL,
            occurrence text NOT NULL DEFAULT '', kind text NOT NULL, at timestamptz NOT NULL,
            path text NOT NULL, version text NOT NULL,
            state text NOT NULL DEFAULT 'pending', attempted_at timestamptz,
            UNIQUE(bot_id,owner_id,task_id,occurrence,kind,at)
        )
    """)
    db.execute(
        "ALTER TABLE task_signals ADD COLUMN IF NOT EXISTS deferred boolean NOT NULL DEFAULT false"
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_calendars (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, task_id uuid NOT NULL,
            path text NOT NULL, version text NOT NULL, zone text NOT NULL, day date,
            PRIMARY KEY (bot_id,owner_id,task_id)
        )
    """)


def reconcile(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    task: Task,
    now: datetime | None = None,
) -> None:
    key = (bot_id, owner_id, task.id)
    if task.status == "active" and "series_id" in task.properties:
        zone = task.schedule.zone
        day = now.astimezone(ZoneInfo(zone)).date() if now else None
        db.execute(
            """INSERT INTO task_calendars VALUES (%s,%s,%s,%s,%s,%s,%s)
          ON CONFLICT (bot_id,owner_id,task_id) DO UPDATE SET
          path=excluded.path,version=excluded.version,zone=excluded.zone,day=excluded.day""",
            (*key, str(task.path), task.version, zone, day),
        )
    else:
        db.execute(
            "DELETE FROM task_calendars WHERE bot_id=%s AND owner_id=%s AND task_id=%s",
            key,
        )
    db.execute(
        """DELETE FROM task_signals
        WHERE bot_id=%s AND owner_id=%s AND task_id=%s AND state='pending'""",
        key,
    )
    if task.status != "active":
        return
    if now is None and "series_id" in task.properties:
        return
    for item in occurrences(task, now) if now else [task]:
        if item.status != "active":
            continue
        for at, kind in item.schedule.signals():
            db.execute(
                """INSERT INTO task_signals(bot_id,owner_id,task_id,kind,at,path,version,occurrence)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (
                    *key,
                    kind,
                    at,
                    str(task.path),
                    item.schedule.version,
                    item.occurrence,
                ),
            )


def refresh_calendars(
    database: str, bot_id: int, owner_id: int, vault: Path, now: datetime
) -> None:
    with psycopg.connect(database) as db:
        rows = db.execute(
            """SELECT task_id,path,version,day,zone FROM task_calendars
            WHERE bot_id=%s AND owner_id=%s ORDER BY task_id""",
            (bot_id, owner_id),
        ).fetchall()
        for task_id, path, version, day, zone in rows:
            today = now.astimezone(ZoneInfo(zone)).date()
            if day == today:
                continue
            try:
                task = read_task(vault, Path(path))
            except (InvalidTask, OSError):
                continue
            if task.id != task_id or task.version != version:
                continue
            reserved = db.execute(
                """UPDATE task_calendars SET day=%s WHERE bot_id=%s AND owner_id=%s
               AND task_id=%s AND version=%s AND day IS DISTINCT FROM %s""",
                (today, bot_id, owner_id, task_id, version, today),
            )
            if reserved.rowcount:
                reconcile(db, bot_id, owner_id, task, now)


class Signal(NamedTuple):
    id: int
    task_id: UUID
    path: str
    version: str
    at: datetime
    kind: str
    occurrence: str


def due_signals(
    database: str, bot_id: int, owner_id: int, now: datetime
) -> list[Signal]:
    with psycopg.connect(database) as db:
        return [
            Signal(*row)
            for row in db.execute(
                """
            SELECT id,task_id,path,version,at,kind,occurrence FROM task_signals
            WHERE bot_id=%s AND owner_id=%s AND state='pending' AND at<=%s
            ORDER BY at,id""",
                (bot_id, owner_id, now),
            )
        ]


def current_task(vault: Path, signal: Signal, now: datetime) -> Task | None:
    try:
        task = selected(read_task(vault, Path(signal.path)), signal.occurrence, now)
        if (
            task.id != signal.task_id
            or task.status != "active"
            or task.schedule.version != signal.version
            or (signal.at, signal.kind) not in task.schedule.signals()
        ):
            return None
    except (OSError, InvalidTask):
        return None
    return task


def claim(
    database: str,
    vault: Path,
    bot_id: int,
    owner_id: int,
    signal: Signal,
    now: datetime,
) -> Task | None:
    if current_task(vault, signal, now) is None:
        return None
    # Commit the attempt before the network call. A lost reply must not cause
    # another worker to repeat an uncertain delivery.
    with psycopg.connect(database) as db:
        result = db.execute(
            """UPDATE task_signals SET state='unknown',attempted_at=%s
            WHERE id=%s AND bot_id=%s AND owner_id=%s AND version=%s AND state='pending' AND NOT deferred""",
            (now, signal.id, bot_id, owner_id, signal.version),
        )
        if result.rowcount != 1:
            return None
    # The update may have waited on a lock while the file changed.
    task = current_task(vault, signal, now)
    if task is None:
        finish(database, signal, "pending")
    return task


def finish(database: str, signal: Signal, state: str) -> None:
    with psycopg.connect(database) as db:
        db.execute("UPDATE task_signals SET state=%s WHERE id=%s", (state, signal.id))


def claim_warning(
    database: str,
    vault: Path,
    bot_id: int,
    owner_id: int,
    signal: Signal,
    now: datetime,
) -> Notice | None:
    with psycopg.connect(database) as db:
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (str(signal.task_id),),
        )
        result = db.execute(
            """UPDATE task_signals SET state='unknown',attempted_at=%s
        WHERE id=%s AND bot_id=%s AND owner_id=%s AND version=%s AND state='pending' AND NOT deferred""",
            (now, signal.id, bot_id, owner_id, signal.version),
        )
        if result.rowcount:
            prompt = conflict_notice(
                db, vault, (bot_id, owner_id, signal.task_id), signal.version
            )
            if not prompt:
                db.rollback()
            return prompt
    return None


async def send_due(
    bot: Bot, owner_id: int, vault: Path, database: str, now: datetime
) -> None:
    allowed = await synchronize(bot, owner_id, vault, database, now)
    if allowed is None:
        return
    await asyncio.to_thread(refresh_calendars, database, bot.id, owner_id, vault, now)
    await send_digest(bot, owner_id, vault, database, now, allowed)
    for signal in await asyncio.to_thread(due_signals, database, bot.id, owner_id, now):
        if signal.kind == "conflict":
            if (now - signal.at).total_seconds() >= 60:
                continue
            try:
                warning = await asyncio.to_thread(
                    claim_warning, database, vault, bot.id, owner_id, signal, now
                )
                if not warning:
                    continue
                await bot.send_message(
                    owner_id, warning.text, reply_markup=warning.markup
                )
            except (OSError, TelegramNetworkError):
                continue
            except TelegramAPIError:
                state = "rejected"
            else:
                state = "sent"
            await asyncio.to_thread(finish, database, signal, state)
            continue
        if signal.task_id not in allowed:
            continue
        task = await asyncio.to_thread(
            claim, database, vault, bot.id, owner_id, signal, now
        )
        if task is None:
            continue
        try:
            from second_brain.task_actions import card_buttons

            buttons = await asyncio.to_thread(
                card_buttons, database, bot.id, owner_id, task, signal
            )
            if await asyncio.to_thread(current_task, vault, signal, now) != task:
                await asyncio.to_thread(finish, database, signal, "pending")
                continue
            await bot.send_message(owner_id, task.card(signal.at), reply_markup=buttons)
        except (OSError, TelegramNetworkError):
            continue
        except TelegramAPIError:
            state = "rejected"
        else:
            state = "sent"
        await asyncio.to_thread(finish, database, signal, state)
