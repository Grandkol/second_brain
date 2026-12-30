import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup

from second_brain.archive_tasks import enrolled
from second_brain.dates import Clarify, local_time
from second_brain.digests import initialize_digests, send_digest
from second_brain.notifications import notify
from second_brain.occurrences import occurrences, selected
from second_brain.preferences import preferences, read_preferences
from second_brain.series import paused, within_series
from second_brain.task_conflicts import Notice, conflict_notice
from second_brain.task_display import reminder_text
from second_brain.task_sync import synchronize
from second_brain.task_versions import Connection, TaskSession, initialize_versions
from second_brain.tasks import InvalidTask, Task, read_task, utc_moment


def initialize_queue(db: psycopg.Connection[tuple[object, ...]]) -> None:
    initialize_digests(db)
    initialize_versions(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_recovery (
            bot_id bigint, owner_id bigint, checked timestamptz NOT NULL,
            last_signal bigint, last_day date, unverified_through timestamptz,
            PRIMARY KEY(bot_id,owner_id)
        )
    """)
    db.execute(
        "ALTER TABLE task_recovery ADD COLUMN IF NOT EXISTS interrupted boolean NOT NULL DEFAULT false"
    )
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
    db.execute("ALTER TABLE task_signals ADD COLUMN IF NOT EXISTS summary_id uuid")
    db.execute(
        "ALTER TABLE task_signals ADD COLUMN IF NOT EXISTS outcomes text[] NOT NULL DEFAULT '{}'"
    )
    db.execute("ALTER TABLE task_signals ADD COLUMN IF NOT EXISTS retry_token uuid")
    db.execute("ALTER TABLE task_signals ADD COLUMN IF NOT EXISTS retry_at timestamptz")
    db.execute("""CREATE INDEX IF NOT EXISTS task_signals_due
        ON task_signals(bot_id,owner_id,at,id)
        WHERE state IN ('pending','requested','rejected')""")
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_calendars (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, task_id uuid NOT NULL,
            path text NOT NULL, version text NOT NULL, zone text NOT NULL, day date,
            PRIMARY KEY (bot_id,owner_id,task_id)
        )
    """)


def signals(task: Task, now: datetime | None) -> list[tuple[datetime, str]]:
    if not task.occurrence:
        return task.schedule.signals()
    plan = task.schedule
    result = dict(plan.signals())
    due = plan.due
    if (
        now
        and task.properties.get("repeat") == "until_done"
        and isinstance(due, datetime)
        and "due" in plan.reminders
    ):
        zone = ZoneInfo(plan.zone)
        today = now.astimezone(zone).date()
        for offset in range(-1, 2):
            day = today + timedelta(days=offset)
            if day <= due.date():
                continue
            try:
                at = local_time(datetime.combine(day, due.time()), zone)
            except Clarify:
                continue
            if at != plan.snoozed_from:
                result.setdefault(at, "separate")
    zone = ZoneInfo(plan.zone)
    return sorted(
        (at, kind)
        for at, kind in result.items()
        if not paused(task.properties, at.astimezone(zone))
        and within_series(task.properties, at.astimezone(zone))
    )


def reconcile(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    task: Task,
    now: datetime | None = None,
) -> None:
    key = (bot_id, owner_id, task.id)
    task = enrolled(db, (bot_id, owner_id), task)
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
    try:
        created = utc_moment(task.properties.get("created"))
    except (ValueError, OverflowError):
        created = None
    for item in occurrences(task, now) if now else [task]:
        if item.status != "active":
            continue
        for at, kind in signals(item, now):
            if task.active_from and at <= task.active_from:
                continue
            if created and at < created and kind == "separate":
                continue
            db.execute(
                """INSERT INTO task_signals(bot_id,owner_id,task_id,kind,at,path,version,occurrence)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (bot_id,owner_id,task_id,occurrence,kind,at) DO UPDATE
                SET path=excluded.path,version=excluded.version""",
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
    active_from: datetime | None = None


def due_signals(
    database: str, bot_id: int, owner_id: int, now: datetime
) -> list[Signal]:
    with psycopg.connect(database) as db:
        return [
            Signal(*row)
            for row in db.execute(
                """
            SELECT id,task_id,path,version,at,kind,occurrence,
                (SELECT activated FROM archive_tasks a WHERE a.task_id=task_signals.task_id
                 AND a.bot_id=task_signals.bot_id AND a.owner_id=task_signals.owner_id) FROM task_signals
            WHERE bot_id=%s AND owner_id=%s AND at<=%s
            AND ((state='pending' AND NOT deferred AND at>%s) OR (state IN ('requested','rejected') AND retry_at<=%s))
            ORDER BY at,id""",
                (bot_id, owner_id, now, now - timedelta(minutes=1), now),
            )
        ]


def current_task(vault: Path, signal: Signal, now: datetime) -> Task | None:
    try:
        task = selected(
            replace(
                read_task(vault, Path(signal.path)), active_from=signal.active_from
            ),
            signal.occurrence,
            now,
        )
        if (
            task.id != signal.task_id
            or task.status != "active"
            or task.schedule.version != signal.version
            or (signal.at, signal.kind) not in signals(task, signal.at)
        ):
            return None
    except (OSError, InvalidTask):
        return None
    return task


def reserve(
    db: Connection, bot_id: int, owner_id: int, signal: Signal, now: datetime
) -> bool:
    result = db.execute(
        """UPDATE task_signals SET state='unknown',attempted_at=%s,outcomes=array_append(outcomes,'unknown'),
            retry_token=NULL,summary_id=NULL,retry_at=NULL
        WHERE id=(SELECT id FROM task_signals WHERE id=%s FOR UPDATE SKIP LOCKED) AND bot_id=%s AND owner_id=%s AND version=%s
        AND NOT EXISTS (SELECT 1 FROM task_recovery r
            WHERE r.bot_id=task_signals.bot_id AND r.owner_id=task_signals.owner_id
            AND task_signals.at<=r.unverified_through)
        AND ((state='pending' AND NOT deferred)
             OR (state IN ('requested','rejected') AND retry_at<=%s))""",
        (now, signal.id, bot_id, owner_id, signal.version, now),
    )
    if not result.rowcount:
        return False
    db.execute(
        "UPDATE task_recovery SET last_signal=%s WHERE bot_id=%s AND owner_id=%s",
        (signal.id, bot_id, owner_id),
    )
    return True


def claim(
    session: TaskSession,
    signal: Signal,
    now: datetime,
) -> Task | None:
    database, vault, bot_id, owner_id = session
    if current_task(vault, signal, now) is None:
        return None
    # Commit the attempt before the network call. A lost reply must not cause
    # another worker to repeat an uncertain delivery.
    with psycopg.connect(database) as db:
        if not reserve(db, bot_id, owner_id, signal, now):
            return None
    # The update may have waited on a lock while the file changed.
    task = current_task(vault, signal, now)
    if task is None:
        finish(database, signal, "pending")
    return task


def finish(
    database: str, signal: Signal, state: str, retry_at: datetime | None = None
) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE task_signals SET state=%s, retry_at=%s,outcomes[cardinality(outcomes)]=%s WHERE id=%s",
            (state, retry_at, state, signal.id),
        )


def claim_warning(
    session: TaskSession,
    signal: Signal,
    now: datetime,
) -> Notice | None:
    database, vault, bot_id, owner_id = session
    with psycopg.connect(database, autocommit=True) as db:
        db.execute(
            "SELECT pg_advisory_lock(hashtextextended(%s,0))",
            (str(signal.task_id),),
        )
        prefs = read_preferences(db, bot_id, owner_id, at=now)
        prompt = conflict_notice(
            db,
            vault,
            (bot_id, owner_id, signal.task_id),
            signal.version,
            warning_at=now.astimezone(ZoneInfo(prefs.zone)),
            occurrence=signal.occurrence,
        )
        if prompt:
            with db.transaction():
                if reserve(db, bot_id, owner_id, signal, now):
                    return prompt
    return None


def interrupted(database: str, bot_id: int, owner_id: int) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE task_recovery SET interrupted=true WHERE bot_id=%s AND owner_id=%s",
            (bot_id, owner_id),
        )


async def send_due(
    bot: Bot, owner_id: int, vault: Path, database: str, now: datetime
) -> None:
    scan = await synchronize(bot, owner_id, vault, database, now)
    if scan is None or scan[1]:
        await asyncio.to_thread(interrupted, database, bot.id, owner_id)
    if scan is None:
        return
    allowed, settling = scan
    await asyncio.to_thread(refresh_calendars, database, bot.id, owner_id, vault, now)
    from second_brain.outages import send_missed

    if not settling:
        await send_missed(bot, owner_id, vault, database, now, allowed)
        await send_digest(bot, owner_id, vault, database, now, allowed)
    for signal in await asyncio.to_thread(due_signals, database, bot.id, owner_id, now):
        buttons: InlineKeyboardMarkup | None
        if signal.kind == "conflict":
            try:
                warning = await asyncio.to_thread(
                    claim_warning,
                    TaskSession(database, vault, bot.id, owner_id),
                    signal,
                    now,
                )
            except OSError:
                continue
            if not warning:
                continue
            text, buttons = warning.text, warning.markup
        else:
            if signal.task_id not in allowed:
                continue
            task = await asyncio.to_thread(
                claim, TaskSession(database, vault, bot.id, owner_id), signal, now
            )
            if task is None:
                continue
            from second_brain.task_actions import card_buttons

            buttons = await asyncio.to_thread(
                card_buttons, database, bot.id, owner_id, task, signal
            )
            if await asyncio.to_thread(current_task, vault, signal, now) != task:
                await asyncio.to_thread(finish, database, signal, "pending")
                continue
            prefs = await asyncio.to_thread(
                preferences, database, bot.id, owner_id, task.schedule.zone
            )
            text = reminder_text(
                task,
                now.astimezone(ZoneInfo(prefs.zone)),
                repeat=signal.kind == "snooze",
            )
        state, retry_at = await notify(
            bot, owner_id, now, text, buttons, bold_title=signal.kind != "conflict"
        )
        await asyncio.to_thread(finish, database, signal, state, retry_at)
