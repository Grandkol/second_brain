import asyncio
from contextlib import suppress
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from second_brain.archive_tasks import scheduled
from second_brain.event_choices import EventNotice, event_notices
from second_brain.notifications import notify
from second_brain.occurrences import occurrences
from second_brain.task_conflicts import (
    Notice,
    dispute,
    notice,
    publish,
    record_prompt_rejection,
    versions,
)
from second_brain.task_files import with_id
from second_brain.task_versions import (
    Connection,
    TaskSession,
    archive,
    blocked,
    head,
    remember,
    snapshot,
)
from second_brain.task_write import replace_document
from second_brain.tasks import InvalidTask, Task
from second_brain.vault import document_directory, read_document


def still_current(vault: Path, task: Task) -> bool:
    """Recheck the enumerated file after acquiring the task lock."""
    try:
        return read_document(vault, task.path) == task.raw
    except FileNotFoundError:
        # A rename can wait for the next scan. A missing directory is an outage.
        with document_directory(vault, task.path):
            return False


def stable(
    db: Connection, owner: tuple[int, int], path: Path, version: str, now: datetime
) -> bool:
    stamp = db.execute(
        """INSERT INTO task_observations AS obs(bot_id,owner_id,path,version,since)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT (bot_id,owner_id,path)
        DO UPDATE SET version=excluded.version,since=excluded.since,warning=NULL,assigned=NULL
        WHERE obs.version<>excluded.version OR obs.since>excluded.since""",
        (*owner, str(path), version, now),
    )
    if stamp.rowcount:
        return False
    row = db.execute(
        """SELECT since FROM task_observations WHERE bot_id=%s AND owner_id=%s AND path=%s""",
        (*owner, str(path)),
    ).fetchone()
    return bool(row and now - row[0] >= timedelta(seconds=2))


def absent(
    db: Connection,
    owner: tuple[int, int],
    task_id: UUID,
    path: Path,
    vault: Path,
    now: datetime,
    warnings: list[str | Notice | EventNotice],
) -> None:
    if not stable(db, owner, path, "missing", now):
        return
    key = (*owner, task_id)
    with db.transaction():
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(task_id),)
        )
        current = head(db, key)
        if not current or current.conflict or current.path != str(path):
            return
        if not (vault / path.parent).is_dir() or (vault / path).exists():
            return
        if current.local_edit:
            warnings.append(
                f"Проверьте удаление и правку. Запись приостановлена. /sync {task_id}"
            )
        db.execute(
            """UPDATE task_heads SET conflict=%s WHERE bot_id=%s AND owner_id=%s AND task_id=%s""",
            ("delete-edit" if current.local_edit else "deleted", *key),
        )
        db.execute(
            "DELETE FROM task_calendars WHERE bot_id=%s AND owner_id=%s AND task_id=%s",
            key,
        )
        db.execute(
            """DELETE FROM task_signals WHERE bot_id=%s AND owner_id=%s AND task_id=%s AND state='pending'""",
            key,
        )


def outage(
    database: str, owner: tuple[int, int], now: datetime
) -> list[str | Notice | EventNotice]:
    with psycopg.connect(database) as db:
        result = db.execute(
            """INSERT INTO task_observations(bot_id,owner_id,path,version,since)
            SELECT %s,%s,'','offline',%s
            WHERE EXISTS (SELECT 1 FROM task_heads WHERE bot_id=%s AND owner_id=%s)
            ON CONFLICT DO NOTHING""",
            (*owner, now, *owner),
        )
        return (
            [
                "Хранилище недоступно или пропало несколько задач. Проверьте папки. Напоминания приостановлены."
            ]
            if result.rowcount
            else []
        )


def scan(
    database: str, vault: Path, bot_id: int, owner_id: int, now: datetime, rebuild: bool
) -> tuple[set[UUID], bool, list[str | Notice | EventNotice]]:
    from second_brain.reading_links import attach_reading_source, reading_sources
    from second_brain.reminders import reconcile

    owner = bot_id, owner_id
    warnings: list[str | Notice | EventNotice] = []
    changed_events: set[UUID] = set()
    allowed: set[UUID] = set()
    settling = False
    with psycopg.connect(database, autocommit=True) as db:
        db.execute(
            "SELECT pg_advisory_lock(hashtextextended(%s,0))",
            (f"scan:{bot_id}:{owner_id}",),
        )
        readings = reading_sources(db, owner)
        files = scheduled(db, vault, owner)
        paths = {
            Path(path): task_id
            for task_id, path in db.execute(
                "SELECT task_id,path FROM task_heads WHERE bot_id=%s AND owner_id=%s AND conflict IS DISTINCT FROM 'deleted'",
                owner,
            )
        }
        # A task file may still be waiting for its paired note to be verified.
        pending = {
            row[0]
            for row in db.execute(
                """SELECT note_id FROM telegram_captures WHERE bot_id=%s AND chat_id=%s AND pending_text IS NOT NULL
                UNION ALL SELECT token FROM note_reminders WHERE bot_id=%s AND owner_id=%s AND state='publishing'
                UNION ALL SELECT (article_plan->>'task_id')::uuid FROM telegram_captures
                WHERE bot_id=%s AND chat_id=%s AND pending_text IS NOT NULL AND article_plan ? 'task_id'
                UNION ALL SELECT id::uuid FROM telegram_captures,
                jsonb_array_elements_text(plan->'ids') WITH ORDINALITY AS items(id, position)
                WHERE bot_id=%s AND chat_id=%s AND batch IS NOT NULL AND pending_text IS NOT NULL
                  AND position > (plan->>'saved')::int""",
                (*owner, *owner, *owner, *owner),
            )
        }
        seen = {doc.identifier for doc in files}
        found = {doc.path for doc in files}
        missing = [
            (path, identity)
            for path, identity in paths.items()
            if identity not in seen
            and path not in found
            and not (vault / path).exists()
        ]
        if len(missing) > 1 or any(
            not (vault / path.parent).is_dir() for path, _ in missing
        ):
            raise OSError("Incomplete Vault")
        for path, identity in missing:
            absent(db, owner, identity, path, vault, now, warnings)
        warned: set[UUID | None] = set()
        for doc in files:
            if doc.identifier in pending:
                continue
            version = sha256(doc.raw).hexdigest()
            ready = stable(db, owner, doc.path, version, now)
            task = doc.task
            previous = paths.get(doc.path)
            problem = doc.problem
            if previous and previous != doc.identifier:
                problem = "изменён или удалён UUID"
            if not task and not problem and ready:
                try:
                    assigned = db.execute(
                        """UPDATE task_observations SET assigned=COALESCE(assigned,%s)
                        WHERE bot_id=%s AND owner_id=%s AND path=%s RETURNING assigned""",
                        (uuid4(), *owner, str(doc.path)),
                    ).fetchone()
                    assert assigned
                    task = with_id(doc, assigned[0])
                    archive(db, (*owner, task.id), doc.raw)
                    replace_document(vault, doc.path, doc.raw, task.raw)
                    if read_document(vault, doc.path) != task.raw:
                        continue
                except ValueError:
                    problem = "повреждены поля задачи"
                except OSError:
                    problem = "не удалось записать UUID, проверьте версию и права"
            if problem:
                identifier = previous or doc.identifier
                if identifier:
                    archive(db, (*owner, identifier), doc.raw)
                if (
                    ready
                    and db.execute(
                        """UPDATE task_observations SET warning=%s
                    WHERE bot_id=%s AND owner_id=%s AND path=%s AND warning IS DISTINCT FROM %s""",
                        (problem, *owner, str(doc.path), problem),
                    ).rowcount
                    and identifier not in warned
                ):
                    warnings.append(
                        f"Проверьте файл {str(doc.path)[:500]}, {problem}. Запись приостановлена."
                    )
                    warned.add(identifier)
                continue
            if not task:
                settling |= not ready
                continue
            key = (*owner, task.id)
            # Keep the received bytes even if a later replacement or transaction fails.
            if not ready:
                archive(db, key, task.raw)
            with db.transaction():
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (str(task.id),),
                )
                current = head(db, key)
                if not ready and (not current or current.version != task.version):
                    settling = True
                if current and blocked(current, task):
                    archive(db, key, task.raw)
                    # A Telegram writer can commit after enumeration but before this lock.
                    # A stale scan is not evidence of an independent desktop edit.
                    if ready and not still_current(vault, task):
                        settling = True
                        continue
                    if ready and (
                        not current.conflict or current.conflict.startswith("choice:")
                    ):
                        pair = versions(db, key, current, task)
                        if pair and pair.disputed_dates():
                            allowed.add(task.id)
                        if pair and pair.fingerprint == current.conflict:
                            if db.execute(
                                """UPDATE task_heads SET prompt_retry=NULL WHERE bot_id=%s AND owner_id=%s AND task_id=%s AND prompt_retry<=%s""",
                                (*key, now),
                            ).rowcount:
                                warnings.append(notice(db, key, pair))
                            continue
                        if pair:
                            try:
                                merged = pair.merge()
                                if merged is None:
                                    if prompt := dispute(db, key, pair, now):
                                        warnings.append(prompt)
                                    continue
                                publish(vault, task, merged)
                                if current.conflict:
                                    db.execute(
                                        "UPDATE task_heads SET conflict=NULL WHERE bot_id=%s AND owner_id=%s AND task_id=%s",
                                        key,
                                    )
                            except (OSError, InvalidTask):
                                if db.execute(
                                    """UPDATE task_observations SET warning='merge'
                                    WHERE bot_id=%s AND owner_id=%s AND path=%s AND warning IS NULL""",
                                    (*owner, str(task.path)),
                                ).rowcount:
                                    warnings.append(
                                        f"Не удалось объединить версии. Проверьте файл и права. /sync {task.id}"
                                    )
                                continue
                            remember(db, key, merged, local_edit=True)
                            reconcile(db, bot_id, owner_id, merged, now)
                            if merged.schedule.event_end:
                                changed_events.add(merged.id)
                            allowed.add(task.id)
                            continue
                    if current.conflict in (None, "deleted") and ready:
                        reason = (
                            "версии расходятся"
                            if snapshot(db, key, current.common)
                            else "нет общей версии"
                        )
                        if current.conflict == "deleted":
                            reason = "после удаления получена копия"
                        db.execute(
                            """UPDATE task_heads SET conflict=%s
                            WHERE bot_id=%s AND owner_id=%s AND task_id=%s""",
                            (reason, *key),
                        )
                        warnings.append(
                            f"Запись приостановлена, {reason}. Сверьте снимки /sync {task.id}"
                        )
                    continue
                if current and current.version == task.version and task.id in readings:
                    task = attach_reading_source(
                        db,
                        TaskSession(database, vault, *owner),
                        task,
                        readings[task.id],
                    )
                    if task.version != current.version:
                        ready = True
                if rebuild and current and current.version == task.version:
                    reconcile(db, bot_id, owner_id, task, now)
                elif ready and (
                    not current
                    or current.path != str(task.path)
                    or current.version != task.version
                ):
                    if not still_current(vault, task):
                        settling = True
                        continue
                    remember(
                        db, key, task, local_edit=bool(current and current.local_edit)
                    )
                    reconcile(db, bot_id, owner_id, task, now)
                    if task.schedule.event_end:
                        changed_events.add(task.id)
                if "series_id" in task.properties and task.status == "active":
                    unclear: list[date] = []
                    occurrences(task, now, unclear)
                    if (
                        unclear
                        and db.execute(
                            """UPDATE task_observations SET warning=%s WHERE bot_id=%s AND owner_id=%s AND path=%s AND warning IS DISTINCT FROM %s""",
                            (str(unclear), *owner, str(task.path), str(unclear)),
                        ).rowcount
                    ):
                        warnings.append(
                            f"Уточните время серии {task.id} в {task.schedule.zone} из-за перевода часов. Добавьте перенос moved в exceptions для дат "
                            + ", ".join(f"{d:%d.%m.%Y}" for d in unclear)[:3500]
                        )
                allowed.add(task.id)
        db.execute(
            "DELETE FROM task_observations WHERE bot_id=%s AND owner_id=%s AND path=''",
            owner,
        )
    if changed_events:
        warnings.extend(
            event_notices(
                TaskSession(database, vault, bot_id, owner_id), changed_events, now
            )
        )
    # A partial scan could split one missed summary across several ticks.
    return allowed, settling, warnings


async def synchronize(
    bot: Bot,
    owner_id: int,
    vault: Path,
    database: str,
    now: datetime,
    *,
    rebuild: bool = False,
) -> tuple[set[UUID], bool] | None:
    try:
        allowed, settling, warnings = await asyncio.to_thread(
            scan, database, vault, bot.id, owner_id, now, rebuild
        )
    except OSError:
        allowed, settling = None, False
        warnings = await asyncio.to_thread(outage, database, (bot.id, owner_id), now)
    for warning in warnings:
        with suppress(TelegramAPIError, OSError):
            if isinstance(warning, EventNotice):
                await bot.send_message(
                    owner_id, warning.text, reply_markup=warning.markup
                )
            elif isinstance(warning, Notice):
                _, retry = await notify(
                    bot, owner_id, now, warning.text, warning.markup
                )
                if retry:
                    await asyncio.to_thread(
                        record_prompt_rejection, database, warning, retry
                    )
            else:
                await bot.send_message(owner_id, warning)
    return (allowed, settling) if allowed is not None else None
