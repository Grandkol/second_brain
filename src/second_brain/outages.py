import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain.archive_tasks import scheduled
from second_brain.notifications import notify
from second_brain.preferences import read_preferences
from second_brain.reminders import Signal, current_task
from second_brain.summary_pages import Entry, paginate
from second_brain.task_conflicts import conflict_notice
from second_brain.task_lists import active_tasks, telegram_entry, views
from second_brain.task_versions import TaskSession
from second_brain.task_views import daily_lines


def record_restart(
    database: str, bot_id: int, owner_id: int, vault: Path, now: datetime
) -> None:
    owner = bot_id, owner_id
    with psycopg.connect(database) as db:
        prefs = read_preferences(db, *owner)
        local = now.astimezone(ZoneInfo(prefs.zone))
        morning = datetime.combine(local.date(), prefs.digest_time, local.tzinfo)
        fresh = db.execute(
            """INSERT INTO task_recovery(bot_id,owner_id,checked) VALUES (%s,%s,%s)
            ON CONFLICT DO NOTHING""",
            (*owner, now),
        )
        if fresh.rowcount:
            try:
                missing = bool(scheduled(db, vault, owner))
            except OSError:
                missing = True
        else:
            missing = bool(
                db.execute(
                    """SELECT 1 FROM task_recovery r
                WHERE bot_id=%s AND owner_id=%s AND (
                (last_signal IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM task_signals WHERE id=r.last_signal AND attempted_at IS NOT NULL))
                OR (last_day IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM daily_digests WHERE bot_id=r.bot_id AND owner_id=r.owner_id AND day=r.last_day)))""",
                    owner,
                ).fetchone()
            )
        if missing:
            db.execute(
                """UPDATE task_recovery SET unverified_through=%s, last_signal=NULL,last_day=NULL
                          WHERE bot_id=%s AND owner_id=%s""",
                (now, *owner),
            )
            if local >= morning:
                db.execute(
                    """INSERT INTO daily_digests(bot_id,owner_id,day,attempted_at,state)
                    VALUES(%s,%s,%s,%s,'unverified') ON CONFLICT DO NOTHING""",
                    (*owner, local.date(), now),
                )
        elif local >= morning + timedelta(minutes=1):
            db.execute(
                """INSERT INTO daily_digests(bot_id,owner_id,day,attempted_at,state)
                SELECT bot_id,owner_id,%s,%s,'deferred' FROM task_recovery
                WHERE bot_id=%s AND owner_id=%s AND checked<%s
                ON CONFLICT DO NOTHING""",
                (local.date(), now, *owner, morning),
            )


def delivery_status(database: str, bot_id: int, owner_id: int) -> str:
    with psycopg.connect(database) as db:
        if db.execute(
            """SELECT 1 FROM task_recovery WHERE bot_id=%s AND owner_id=%s
            AND unverified_through IS NOT NULL""",
            (bot_id, owner_id),
        ).fetchone():
            return "Журнал доставки неполон. Сверьте отправки с резервной копией. Старые напоминания приостановлены."
        row = db.execute(
            """SELECT 1 FROM daily_digests WHERE bot_id=%s AND owner_id=%s
            AND state='unknown' UNION ALL
            SELECT 1 FROM task_signals WHERE bot_id=%s AND owner_id=%s
            AND state IN ('missed_unknown','reported_unknown') LIMIT 1""",
            (bot_id, owner_id, bot_id, owner_id),
        ).fetchone()
        return (
            "Доставка сводки не подтверждена. Проверьте сообщения в чате."
            if row
            else ""
        )


def request_retry(
    database: str, bot_id: int, owner_id: int, token: UUID, now: datetime
) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE task_signals SET state='requested',retry_at=%s,retry_token=NULL
            WHERE bot_id=%s AND owner_id=%s AND retry_token=%s
            AND state IN ('reported_sent','reported_unknown')""",
            (now, bot_id, owner_id, token),
        )


class Summary(NamedTuple):
    id: UUID
    text: str
    markup: InlineKeyboardMarkup | None
    local: datetime
    daily: bool


def claim_summary(
    session: TaskSession,
    now: datetime,
    allowed: set[UUID],
) -> Summary | None:
    database, vault, bot_id, owner_id = session
    owner = bot_id, owner_id
    with psycopg.connect(database, autocommit=True) as db:
        # A session lock releases on disconnect, including a crash during the scan.
        lock = db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
            (f"summary:{bot_id}:{owner_id}",),
        ).fetchone()
        if not lock or not lock[0]:
            return None
        prefs = read_preferences(db, *owner)
        local = now.astimezone(ZoneInfo(prefs.zone))
        db.execute(
            """UPDATE task_signals s SET state='unverified' FROM task_recovery r
                WHERE s.bot_id=r.bot_id AND s.owner_id=r.owner_id AND s.bot_id=%s AND s.owner_id=%s
                AND s.state='pending' AND s.at<=r.unverified_through""",
            owner,
        )
        rows = db.execute(
            """SELECT id,task_id,path,version,at,kind,occurrence,
                (SELECT activated FROM archive_tasks a WHERE a.task_id=task_signals.task_id
                 AND a.bot_id=task_signals.bot_id AND a.owner_id=task_signals.owner_id),state FROM task_signals
            WHERE bot_id=%s AND owner_id=%s AND at<=%s
            AND ((state='pending' AND (deferred OR at<=%s)) OR
                 (state='unknown' AND attempted_at<=%s) OR
                 (state IN ('missed_rejected','reported_rejected') AND retry_at<=%s)) ORDER BY at,id""",
            (*owner, now, now - timedelta(minutes=1), now - timedelta(minutes=1), now),
        ).fetchall()
        morning = datetime.combine(local.date(), prefs.digest_time, local.tzinfo)
        if local >= morning + timedelta(minutes=1):
            db.execute(
                """INSERT INTO daily_digests(bot_id,owner_id,day,attempted_at,state)
                SELECT bot_id,owner_id,%s,%s,'deferred' FROM task_recovery
                WHERE bot_id=%s AND owner_id=%s AND checked<%s AND interrupted
                ON CONFLICT DO NOTHING""",
                (local.date(), now, *owner, morning),
            )
        day = (*owner, local.date())
        daily_row = db.execute(
            "SELECT state,retry_at FROM daily_digests WHERE bot_id=%s AND owner_id=%s AND day=%s",
            day,
        ).fetchone()
        deferred = bool(
            daily_row
            and (
                daily_row[0] == "deferred"
                or (daily_row[0] == "summary_rejected" and daily_row[1] <= now)
            )
        )
        include_day = deferred or bool(rows and not daily_row and local >= morning)
        initial = {}
        for candidate in rows:
            signal = Signal(*candidate[:-1])
            if signal.kind != "conflict" and signal.task_id in allowed:
                initial[signal.id] = current_task(vault, signal, now)
        # Re-read the whole set, including UUID collisions and changed versions.
        tasks = active_tasks(vault, database, *owner) if initial or include_day else []
        latest = {t.id: t.raw for t in tasks}
        tokens: dict[int, UUID] = {}
        summary_id = uuid4()
        uncertain: list[Entry] = []
        missed = []
        seen = set()
        ids = []
        for row in rows:
            signal = Signal(*row[:-1])
            unknown = row[-1] in ("unknown", "reported_rejected")
            key = signal.task_id, signal.occurrence
            command = label = ""
            markup = None
            if signal.kind == "conflict":
                notice = conflict_notice(
                    db, vault, (*owner, signal.task_id), signal.version
                )
                if not notice:
                    continue
                entry = notice.text
                if not unknown:
                    markup = notice.markup
            else:
                if signal.task_id not in allowed:
                    continue
                task = initial.get(signal.id)
                if not task or latest.get(task.id) != task.raw:
                    continue
                item = telegram_entry(task, local)
                entry, command, label = item.text, item.command, item.label
            if unknown:
                token = uuid4()
                number = len(uncertain) + 1
                repeat_label = "Повторить" if len(rows) == 1 else f"Повторить №{number}"
                repeat = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=repeat_label, callback_data=f"retry:{token.hex}"
                            )
                        ]
                    ]
                )
                uncertain.append(
                    Entry(
                        f"{entry}\nПовтор №{number}",
                        repeat,
                        command,
                        "Доставка не подтверждена. При повторе возможен дубль.",
                        label,
                    )
                )
                tokens[signal.id] = token
            else:
                if key not in seen:
                    missed.append(
                        Entry(entry, markup, command, "Пропущенные напоминания", label)
                    )
                ids.append(signal.id)
            seen.add(key)
        lines = [*missed, *uncertain]
        daily = deferred or bool(lines and include_day)
        if daily:
            seen.update(
                db.execute(
                    """SELECT task_id,occurrence FROM task_signals WHERE bot_id=%s AND owner_id=%s
                AND state IN ('sent','missed_sent','missed_unknown','unknown','reported_unknown','reported_sent','rejected')""",
                    owner,
                )
            )
            lists = views(tasks, local)
            filtered = {
                key: [
                    t
                    for t in items
                    if t.id in allowed and (t.id, t.occurrence) not in seen
                ]
                for key, items in lists.items()
            }
            lines.extend(daily_lines(filtered, local, morning, recovered=True))
        with db.transaction():
            selected = set(ids) | tokens.keys()
            if selected:
                reserved = db.execute(
                    """SELECT id,task_id,path,version,at,kind,occurrence,
                (SELECT activated FROM archive_tasks a WHERE a.task_id=task_signals.task_id
                 AND a.bot_id=task_signals.bot_id AND a.owner_id=task_signals.owner_id),state FROM task_signals
                    WHERE id=ANY(%s) ORDER BY at,id FOR UPDATE SKIP LOCKED""",
                    (list(selected),),
                ).fetchall()
                if reserved != [row for row in rows if row[0] in selected]:
                    return None
            if daily:
                db.execute(
                    """INSERT INTO daily_digests(bot_id,owner_id,day,attempted_at,state)
                    VALUES(%s,%s,%s,%s,%s)
                    ON CONFLICT(bot_id,owner_id,day) DO UPDATE SET state=excluded.state,attempted_at=excluded.attempted_at""",
                    (*day, now, "unknown" if lines else "empty"),
                )
            db.execute(
                "UPDATE task_recovery SET checked=%s,interrupted=false WHERE bot_id=%s AND owner_id=%s",
                (now, *owner),
            )
            if not lines:
                return None
            if daily:
                db.execute(
                    "UPDATE daily_digests SET outcomes=array_append(outcomes,'unknown') WHERE bot_id=%s AND owner_id=%s AND day=%s",
                    day,
                )
            for identifier, token in tokens.items():
                db.execute(
                    """UPDATE task_signals SET state='reported_unknown',outcomes=array_append(outcomes,'reported_unknown'),summary_id=%s,retry_token=%s WHERE id=%s""",
                    (summary_id, token, identifier),
                )
            db.execute(
                """UPDATE task_signals SET state='missed_unknown',outcomes=array_append(outcomes,'missed_unknown'),summary_id=%s,attempted_at=%s
                   WHERE id=ANY(%s)""",
                (summary_id, now, ids),
            )
            db.execute(
                """UPDATE task_recovery SET last_signal=coalesce(%s,last_signal),
                  last_day=coalesce(%s,last_day) WHERE bot_id=%s AND owner_id=%s""",
                (ids[-1] if ids else None, local.date() if daily else None, *owner),
            )
            page = paginate(db, owner, lines)
            return Summary(summary_id, page.text, page.markup, local, daily)


def finish_summary(
    database: str,
    bot_id: int,
    owner_id: int,
    summary: Summary,
    state: str,
    retry_at: datetime | None,
) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE task_signals SET state=CASE WHEN state='missed_unknown' THEN %s ELSE %s END,retry_at=%s,outcomes[cardinality(outcomes)]=%s
            WHERE summary_id=%s AND state IN ('missed_unknown','reported_unknown')""",
            ("missed_" + state, "reported_" + state, retry_at, state, summary.id),
        )
        if summary.daily:
            db.execute(
                """UPDATE daily_digests SET state=%s,retry_at=%s,outcomes[cardinality(outcomes)]=%s
                WHERE bot_id=%s AND owner_id=%s AND day=%s""",
                (
                    "summary_rejected" if retry_at else state,
                    retry_at,
                    state,
                    bot_id,
                    owner_id,
                    summary.local.date(),
                ),
            )


async def send_missed(
    bot: Bot,
    owner_id: int,
    vault: Path,
    database: str,
    now: datetime,
    allowed: set[UUID],
) -> None:
    summary = await asyncio.to_thread(
        claim_summary, TaskSession(database, vault, bot.id, owner_id), now, allowed
    )
    if not summary:
        return
    state, retry_at = await notify(bot, owner_id, now, summary.text, summary.markup)
    if state != "unknown":
        await asyncio.to_thread(
            finish_summary, database, bot.id, owner_id, summary, state, retry_at
        )
