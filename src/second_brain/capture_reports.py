import asyncio
import re
from collections import Counter
from datetime import datetime, time
from pathlib import Path
from typing import NamedTuple
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramNetworkError,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain import knowledge, material_policy
from second_brain.ai import dollars
from second_brain.article_access import allowed
from second_brain.article_documents import Receipt
from second_brain.article_retry import controls
from second_brain.bulk import IDLE, close, current, expire, schedule_daily
from second_brain.forwards import forward_controls
from second_brain.notes import button, material_label
from second_brain.preferences import read_preferences
from second_brain.privacy import privacy_mode
from second_brain.source_matches import INVALID
from second_brain.summaries import costs
from second_brain.summary_review import control
from second_brain.summary_source import source
from second_brain.task_versions import Connection, TaskSession


def action(text: str, data: str) -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text=text, callback_data="bulk:" + data)]


class Entry(NamedTuple):
    identifier: UUID
    state: str
    material: UUID
    title: str
    token: UUID | None
    forward: bool


def entries(
    db: Connection, session: TaskSession, period: int, private: bool
) -> list[Entry]:
    result = []
    for (
        identifier,
        receipt,
        state,
        target,
        path,
        url,
        partial,
        scope,
        choice,
        warning,
        bookmark,
        token,
        candidates,
    ) in db.execute(
        """
        SELECT note_id,receipt,state,target,path,url,partial,scope,choice,warning,bookmark,token,candidates FROM article_jobs
        JOIN telegram_captures USING(note_id) LEFT JOIN source_matches USING(note_id)
        WHERE period=%s AND private=%s AND bot_id=%s AND chat_id=%s ORDER BY received_at,COALESCE(
           (SELECT message_id FROM telegram_captures parent WHERE parent.note_id=telegram_captures.collection_id),
           message_id), message_id""",
        (period, private, session.bot_id, session.owner_id),
    ):
        if not private:
            if not allowed(
                db,
                session.vault,
                identifier,
                bookmark=bool(
                    path
                    and receipt
                    and not partial
                    and state not in ("pending", "matched", "updated", "linking")
                ),
                report=True,
            ):
                continue
            if (
                state
                and state != "copy"
                and not any(
                    allowed(db, session.vault, key, bookmark=True, report=True)
                    for key in ([target] if target else candidates)
                )
            ):
                continue
        title = Path(path).name if path else url
        if partial:
            status = "Ошибка"
            title = "Проверьте хранилище и перезапустите бота. UUID " + str(identifier)
        elif state == "matched":
            status = "Совпадение"
        elif state == "pending":
            status = "Нужен выбор"
        elif not receipt:
            status = "В работе"
        elif not path and state != "updated":
            status = "Ошибка"
            title = "Нет доступного содержимого"
        else:
            status = "Сохранено"
            if bookmark:
                title = "Закладка · " + url
            elif warning or (scope == "forward" and choice):
                title = "Неполная запись · " + title
        result.append(
            Entry(
                identifier,
                status,
                target if state in ("updated", "matched") else identifier,
                title,
                token,
                scope == "forward",
            )
        )
    return result


FILTERS = {
    "saved": ("Сохранено", "Показать сохранённые"),
    "matches": ("Совпадение", "Показать совпадения"),
    "errors": ("Ошибка", "Показать ошибки"),
    "pending": ("Нужен выбор", "Нужен выбор"),
    "working": ("В работе", "В работе"),
}


def totals_for_summaries(
    db: Connection, session: TaskSession, rows: list[Entry], private: bool
) -> tuple[str, dict[UUID, UUID]]:
    if not material_policy.SOURCE_SUMMARIES:
        return "", {}
    setting = db.execute(
        """SELECT s.test,s.available AND a.enabled FROM summary_settings s
        JOIN ai_accounts a USING(bot_id,owner_id,test) WHERE bot_id=%s AND owner_id=%s""",
        (session.bot_id, session.owner_id),
    ).fetchone()
    active = setting and setting[1] and not private
    keys = {}
    ready = pending = 0
    attempts = []
    if not private and setting:
        for key, origin, identifier, digest, state, jobs in db.execute(
            """SELECT id,origin,source_id,digest,state,jobs
                FROM source_summaries WHERE bot_id=%s AND owner_id=%s AND test=%s AND origin=ANY(%s)
                ORDER BY position""",
            (
                session.bot_id,
                session.owner_id,
                setting[0],
                [r.identifier for r in rows],
            ),
        ):
            try:
                material = source(db, session, identifier, report=True)
            except INVALID:
                continue
            if material.digest != digest:
                continue
            attempts.extend(jobs)
            keys[origin] = key
            if state == "ready":
                ready += 1
            elif state in (
                "waiting",
                "running",
                "publishing",
                "paused",
                "preview",
                "disk",
                "budget",
                "approval",
                "approved",
                "temporary",
                "key",
                "disabled",
                "unavailable",
                "review",
            ):
                pending += 1
    paid, reserved = costs(db, attempts)
    title = "Конспекты" if active else "Конспекты отключены"
    return (
        (
            f"{title} · Готово — {ready} · Ожидают — {pending}\n"
            f"Расходы на AI — {dollars(paid, exact=True)} · Резерв — {dollars(reserved, exact=True)}"
        ),
        keys,
    )


def annotations(
    db: Connection, session: TaskSession, rows: list[Entry]
) -> dict[UUID, str]:
    if not knowledge.settings(db, session).enabled:
        return {}
    return {
        key: knowledge.caption(values)
        for key, values in db.execute(
            """SELECT note_id,observed FROM knowledge_notes WHERE bot_id=%s AND owner_id=%s
               AND note_id=ANY(%s) AND NOT pending""",
            (*session[2:], [row.material for row in rows if row.state == "Сохранено"]),
        )
    }


def summary(
    db: Connection,
    session: TaskSession,
    rows: list[Entry],
    period: int,
    private: bool,
    title: str,
) -> Receipt:
    count = len(rows)
    digit = count % 10 if count % 100 not in range(11, 15) else 0
    unit = (
        "материал"
        if digit == 1
        else "материала"
        if digit in (2, 3, 4)
        else "материалов"
    )
    totals = Counter(row.state for row in rows)
    lock = "🔒 " if private else ""
    text = (
        f"{lock}{title} · {count} {unit}\n\n"
        f"Сохранено — {totals['Сохранено']} · Совпадений — {totals['Совпадение']}\n"
        f"Ошибок — {totals['Ошибка']} · Нужен выбор — {totals['Нужен выбор']}\n"
        f"В работе — {totals['В работе']}\n\n"
        + totals_for_summaries(db, session, rows, private)[0]
    )
    if captions := annotations(db, session, rows):
        text += f"\nРазмечено — {sum(bool(s) for s in captions.values())}"
    buttons = [action("Открыть материалы", f"all:{period}:{int(private)}:0")]
    for kind, (category, label) in FILTERS.items():
        if totals[category]:
            buttons.append(action(label, f"{kind}:{period}:{int(private)}:0"))
    return Receipt(text.rstrip(), InlineKeyboardMarkup(inline_keyboard=buttons))


def details(
    db: Connection,
    session: TaskSession,
    rows: list[Entry],
    kind: str,
    period: int,
    private: bool,
    start: int,
) -> Receipt:
    items = [
        (i, r)
        for i, r in enumerate(rows, 1)
        if kind == "all" or r.state == FILTERS[kind][0]
    ]
    totals, summaries = totals_for_summaries(db, session, rows, private)
    lines = ["🔒 Материалы" if private else "Материалы"]
    if totals:
        lines.append(totals)
    buttons = []
    captions = annotations(db, session, rows)
    for i, r in items[start : start + 5]:
        lines.append(f"{i}. {r.state} · {r.title[:180]}")
        if caption := captions.get(r.material):
            lines[-1] += "\n" + caption[:180]
        if r.state in ("Сохранено", "Совпадение"):
            label = material_label(r.forward)
            buttons.append([button(f"{i}. {label}", "open", r.material)])
        if r.identifier in summaries:
            buttons.append([control(f"{i}. Конспект", "card", summaries[r.identifier])])
        if r.state == "Нужен выбор" and r.token:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"{i}. Выбрать действие",
                        callback_data=f"match:{r.token.hex}:review",
                    )
                ]
            )
        if r.state in ("Ошибка", "Сохранено"):
            markup = (
                forward_controls(db, r.identifier)
                if r.forward
                else controls(db, r.identifier)
            )
            if markup:
                for row in markup.inline_keyboard:
                    retry = [
                        b
                        for b in row
                        if b.callback_data
                        and b.callback_data.startswith(("fw:", "book:"))
                    ]
                    for b in retry:
                        b.text = f"{i}. {b.text}"
                    if retry:
                        buttons.append(retry)
    if start:
        buttons.append(action("Назад", f"{kind}:{period}:{int(private)}:{start - 5}"))
    if start + 5 < len(items):
        buttons.append(action("Далее", f"{kind}:{period}:{int(private)}:{start + 5}"))
    return Receipt(
        "\n\n".join(lines),
        InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
    )


def panel(
    session: TaskSession,
    now: datetime,
    zone: str,
    command: str = "",
    message_id: int | None = None,
) -> Receipt:
    owner = session.bot_id, session.owner_id
    with psycopg.connect(session.database) as db:
        periods = current(db, owner, now)
        private = privacy_mode(db, *owner)[0]
        if match := re.fullmatch(
            r"(all|saved|matches|errors|working|pending):([0-9]{1,18}):([01]):([0-9]{1,9})",
            command,
        ):
            key = int(match[2])
            if int(match[3]) != private:
                return Receipt(
                    "Проверьте режим приватности. Для закрытых материалов включите /private_on."
                )
            rows = entries(db, session, key, private)
            if not rows:
                return Receipt("Нет доступных материалов.")
            return details(db, session, rows, match[1], key, private, int(match[4]))
        quiet = next((p for p in periods if p.quiet), None)
        manual = next((p for p in periods if not p.quiet), None)
        zone = read_preferences(db, *owner, zone).zone
        if match := re.fullmatch(r"history:([0-9]{1,18})", command):
            return history(db, session, private, zone, int(match[1]))
        if match := re.fullmatch(r"retry:([0-9]{1,18}):([01]):([0-9]{1,9})", command):
            if int(match[2]) == private:
                db.execute(
                    """UPDATE capture_reports SET delivery='ready' FROM capture_periods p
                    WHERE p.period=capture_reports.period AND p.bot_id=%s AND p.owner_id=%s
                    AND p.period=%s AND private=%s AND attempt=%s AND delivery IN ('unknown','rejected')""",
                    (*owner, int(match[1]), private, int(match[3])),
                )
            return Receipt("")
        if (
            command == "quiet"
            or command.startswith("/quiet")
            and not re.fullmatch(r"/quiet ([01][0-9]|2[0-3]):[0-5][0-9]", command)
        ):
            options = (
                [action("Отключить тихий режим", f"off:{quiet.identifier}")]
                if quiet
                else [action("Включить в 21:00", "enable")]
            )
            setting = (
                f"Отчёт в {quiet.quiet:%H:%M}"
                if quiet and quiet.quiet
                else "Предлагаю отчёт в 21:00"
            )
            return Receipt(
                f"{setting} · {zone}\nЗадать время ежедневного отчёта — /quiet 19:45",
                InlineKeyboardMarkup(inline_keyboard=options),
            )
        # A redelivered start or time change must not reopen an old session
        # or revert a newer quiet schedule. Ends already carry the period ID.
        needs_registration = command in ("start", "enable") or command.startswith(
            "/quiet "
        )
        if (
            needs_registration
            and not db.execute(
                """INSERT INTO capture_controls VALUES (%s,%s,%s)
                ON CONFLICT DO NOTHING""",
                (*owner, message_id),
            ).rowcount
        ):
            command = ""
        if command.startswith("/quiet ") or (command == "enable" and not quiet):
            schedule_daily(
                db,
                owner,
                now,
                time.fromisoformat(command[7:])
                if command.startswith("/")
                else time(21),
                zone,
            )
        if quiet and command == f"off:{quiet.identifier}":
            close(db, quiet.identifier, now)
        if command == "start" and not manual:
            db.execute(
                "INSERT INTO capture_periods(bot_id,owner_id,deadline) VALUES(%s,%s,%s)",
                (*owner, now + IDLE),
            )
        if manual and command == f"end:{manual.identifier}":
            close(db, manual.identifier, now)
            return Receipt("")
        periods = current(db, owner, now)
        buttons = [
            action("Начать сбор", "start"),
            action("Тихий режим", "quiet"),
            action("Отчёты", "history:0"),
        ]
        status = "Индивидуальные ответы"
        if periods:
            period = periods[0]
            rows = entries(db, session, period.identifier, private)
            if command == "progress":
                return summary(
                    db, session, rows, period.identifier, private, "Ход работы"
                )
            count = len(rows)
            if period.quiet:
                status = f"Тихий режим · Отчёт в {period.quiet:%H:%M} · {period.zone}"
            else:
                status = "Идёт сбор"
                buttons[0] = action("Завершить сбор", f"end:{period.identifier}")
            status += f" · Материалов — {count}"
            buttons.append(action("Ход работы", "progress"))
        if private:
            status = "🔒 " + status
        return Receipt(status, InlineKeyboardMarkup(inline_keyboard=buttons))


def history(
    db: Connection, session: TaskSession, private: bool, zone: str, before: int
) -> Receipt:
    saved = db.execute(
        """SELECT period,quiet_time,deadline,delivery,attempt FROM capture_reports
        JOIN capture_periods USING(period)
        WHERE bot_id=%s AND owner_id=%s AND private=%s AND delivery NOT IN ('empty','ready')
        AND (%s=0 OR (deadline,period)<(SELECT deadline,period FROM capture_periods WHERE period=%s))
        ORDER BY deadline DESC,period DESC""",
        (session.bot_id, session.owner_id, private, before, before),
    )
    for period, slot, deadline, state, attempt in saved:
        rows = entries(db, session, period, private)
        if not rows:
            continue
        category = "День" if slot else "Сеанс"
        report = summary(
            db,
            session,
            rows,
            period,
            private,
            f"{category} · {deadline.astimezone(ZoneInfo(zone)):%d.%m.%Y %H:%M}",
        )
        assert report.markup
        buttons = report.markup.inline_keyboard
        if state in ("unknown", "rejected"):
            message = (
                "Telegram отклонил отправку."
                if state == "rejected"
                else "Доставка не подтверждена. Возможно, сообщение уже пришло."
            )
            report = report._replace(text=report.text + "\n\n" + message)
            buttons.append(
                action("Отправить повторно", f"retry:{period}:{int(private)}:{attempt}")
            )
        if (saved.rownumber or 0) < saved.rowcount:
            buttons.append(action("Предыдущий отчёт", f"history:{period}"))
        return report
    return Receipt("Нет доступных отчётов в этом режиме.")


class Dispatch(NamedTuple):
    period: int
    private: bool
    attempt: int
    report: Receipt


def reserve(session: TaskSession, now: datetime) -> Dispatch | None:
    owner = session.bot_id, session.owner_id
    with psycopg.connect(session.database) as db:
        expire(db, owner, now)
        for period, slot, private, attempt in db.execute(
            """SELECT period,quiet_time,private,attempt FROM capture_reports JOIN capture_periods USING(period)
            WHERE bot_id=%s AND owner_id=%s AND delivery='ready'
            ORDER BY period,private FOR UPDATE OF capture_reports SKIP LOCKED""",
            owner,
        ):
            rows = entries(db, session, period, private)
            # A crash after this commit is indistinguishable from a lost reply.
            db.execute(
                "UPDATE capture_reports SET delivery=%s,attempt=attempt+1 WHERE period=%s AND private=%s",
                ("unknown" if rows else "empty", period, private),
            )
            if rows:
                report = summary(
                    db,
                    session,
                    rows,
                    period,
                    private,
                    "Итог дня" if slot else "Сбор завершён",
                )
                return Dispatch(period, private, attempt + 1, report)
        return None


def delivered(
    session: TaskSession, pending: Dispatch, status: str, message: int | None
) -> None:
    with psycopg.connect(session.database) as db:
        if not knowledge.settings(db, session).enabled:
            message = None
        db.execute(
            """UPDATE capture_reports SET delivery=%s,knowledge_message=%s,knowledge_text=%s
            WHERE period=%s AND private=%s AND attempt=%s AND delivery='unknown'""",
            (
                status,
                message,
                pending.report.text if message else None,
                pending.period,
                pending.private,
                pending.attempt,
            ),
        )


async def send_reports(bot: Bot, session: TaskSession, now: datetime) -> None:
    while pending := await asyncio.to_thread(reserve, session, now):
        message = None
        try:
            message = await pending.report.send(bot, session.owner_id, session.database)
        except (TelegramNetworkError, TelegramServerError, ClientDecodeError, OSError):
            continue
        except TelegramAPIError:
            status = "rejected"
        else:
            status = "confirmed"
        await asyncio.to_thread(delivered, session, pending, status, message)


def report_updates(db: Connection, session: TaskSession) -> list[tuple[int, Receipt]]:
    results = []
    for period, private, message, previous, quiet in db.execute(
        """SELECT period,private,knowledge_message,knowledge_text,quiet_time
        FROM capture_reports JOIN capture_periods USING(period)
        WHERE bot_id=%s AND owner_id=%s AND delivery='confirmed' AND knowledge_message IS NOT NULL
        FOR UPDATE OF capture_reports SKIP LOCKED""",
        session[2:],
    ):
        rows = entries(db, session, period, private)
        updated = summary(
            db, session, rows, period, private, "Итог дня" if quiet else "Сбор завершён"
        )
        # Claim before editing. A lost Telegram response must never trigger a new report.
        waiting = any(row.state == "В работе" for row in rows)
        db.execute(
            """UPDATE capture_reports SET knowledge_message=%s,knowledge_text=%s
            WHERE period=%s AND private=%s""",
            (
                message if waiting else None,
                updated.text if waiting else None,
                period,
                private,
            ),
        )
        if rows and updated.text != previous:
            results.append((message, updated))
    return results
