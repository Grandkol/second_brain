import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain.notifications import notify
from second_brain.preferences import read_preferences
from second_brain.reminders import Signal, current_task
from second_brain.task_conflicts import conflict_notice
from second_brain.task_files import documents
from second_brain.task_lists import active_tasks, line, open_command, views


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
                missing = bool(documents(vault))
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
    database: str,
    vault: Path,
    bot_id: int,
    owner_id: int,
    now: datetime,
    allowed: set[UUID],
) -> Summary | None:
    owner = bot_id, owner_id
    with psycopg.connect(database) as db:
        prefs = read_preferences(db, *owner)
        local = now.astimezone(ZoneInfo(prefs.zone))
        db.execute(
            """UPDATE task_signals s SET state='unverified' FROM task_recovery r
                WHERE s.bot_id=r.bot_id AND s.owner_id=r.owner_id AND s.bot_id=%s AND s.owner_id=%s
                AND s.state='pending' AND s.at<=r.unverified_through""",
            owner,
        )
        rows = db.execute(
            """SELECT id,task_id,path,version,at,kind,occurrence,state FROM task_signals
            WHERE bot_id=%s AND owner_id=%s AND at<=%s
            AND ((state='pending' AND (deferred OR at<=%s)) OR
                 (state='unknown' AND attempted_at<=%s) OR
                 (state IN ('missed_rejected','reported_rejected') AND retry_at<=%s)) ORDER BY at,id FOR UPDATE""",
            (*owner, now, now - timedelta(minutes=1), now - timedelta(minutes=1), now),
        ).fetchall()
        summary_id = uuid4()
        uncertain = []
        missed = []
        buttons = []
        seen = set()
        ids = []
        for row in rows:
            signal = Signal(*row[:-1])
            unknown = row[-1] in ("unknown", "reported_rejected")
            key = signal.task_id, signal.occurrence
            if signal.kind == "conflict":
                notice = conflict_notice(
                    db, vault, (*owner, signal.task_id), signal.version
                )
                if not notice:
                    continue
                entry = notice.text
                if not unknown:
                    buttons.extend(notice.markup.inline_keyboard)
            else:
                if signal.task_id not in allowed:
                    continue
                task = current_task(vault, signal, now)
                if not task:
                    continue
                entry = f"{line(task, local)} {open_command(task)}"
            if unknown:
                token = uuid4()
                uncertain.append(entry)
                label = (
                    "Повторить" if len(rows) == 1 else f"Повторить №{len(uncertain)}"
                )
                buttons.append(
                    [
                        InlineKeyboardButton(
                            text=label, callback_data=f"retry:{token.hex}"
                        )
                    ]
                )
                db.execute(
                    """UPDATE task_signals SET state='reported_unknown',summary_id=%s,retry_token=%s
                    WHERE id=%s""",
                    (summary_id, token, signal.id),
                )
            else:
                if key not in seen:
                    missed.append(entry)
                ids.append(signal.id)
            seen.add(key)
        db.execute(
            "UPDATE task_recovery SET checked=%s WHERE bot_id=%s AND owner_id=%s",
            (now, *owner),
        )
        lines = ["Пропущенные напоминания", *missed] if ids else []
        if uncertain:
            lines.extend(
                [
                    "Доставка не подтверждена. При повторе возможен дубль.",
                    *(f"{num}. {entry}" for num, entry in enumerate(uncertain, 1)),
                ]
            )
        daily = bool(
            db.execute(
                """UPDATE daily_digests SET state='unknown',attempted_at=%s
               WHERE bot_id=%s AND owner_id=%s AND day=%s
               AND (state='deferred' OR (state='summary_rejected' AND retry_at<=%s))""",
                (now, *owner, local.date(), now),
            ).rowcount
        )
        if lines and not daily and local.time() >= prefs.digest_time:
            daily = bool(
                db.execute(
                    """INSERT INTO daily_digests(bot_id,owner_id,day,attempted_at)
                VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (*owner, local.date(), now),
                ).rowcount
            )
        if daily:
            seen.update(
                db.execute(
                    """SELECT task_id,occurrence FROM task_signals WHERE bot_id=%s AND owner_id=%s
                AND state IN ('sent','missed_sent','missed_unknown','unknown','reported_unknown','reported_sent','rejected')""",
                    owner,
                )
            )
            tasks = active_tasks(vault, database, *owner)
            today = [
                f"{line(t, local)} {open_command(t)}"
                for t in views(tasks, local)["/today"]
                if t.id in allowed and (t.id, t.occurrence) not in seen
            ]
            if today:
                lines.extend(["Сегодня", *today])
        if not lines:
            if daily:
                db.execute(
                    "UPDATE daily_digests SET state='empty' WHERE bot_id=%s AND owner_id=%s AND day=%s",
                    (*owner, local.date()),
                )
            return None
        db.execute(
            """UPDATE task_signals SET state='missed_unknown',summary_id=%s,attempted_at=%s
               WHERE id=ANY(%s)""",
            (summary_id, now, ids),
        )
        db.execute(
            """UPDATE task_recovery SET last_signal=coalesce(%s,last_signal),
              last_day=coalesce(%s,last_day) WHERE bot_id=%s AND owner_id=%s""",
            (ids[-1] if ids else None, local.date() if daily else None, *owner),
        )
        markup = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
        text = "\n".join(lines)
        if len(text) > 4000:
            text = text[:3900] + "\nВсе активные задачи — /tasks"
        return Summary(summary_id, text, markup, local, daily)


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
            """UPDATE task_signals SET state=CASE WHEN state='missed_unknown' THEN %s ELSE %s END,retry_at=%s
            WHERE summary_id=%s AND state IN ('missed_unknown','reported_unknown')""",
            ("missed_" + state, "reported_" + state, retry_at, summary.id),
        )
        if summary.daily:
            db.execute(
                """UPDATE daily_digests SET state=%s,retry_at=%s
                WHERE bot_id=%s AND owner_id=%s AND day=%s""",
                (
                    "summary_rejected" if retry_at else state,
                    retry_at,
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
        claim_summary, database, vault, bot.id, owner_id, now, allowed
    )
    if not summary:
        return
    state, retry_at = await notify(bot, owner_id, now, summary.text, summary.markup)
    if state != "unknown":
        await asyncio.to_thread(
            finish_summary, database, bot.id, owner_id, summary, state, retry_at
        )
