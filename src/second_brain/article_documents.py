"""Publish the confirmed results after verifying the source document."""

import asyncio
from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions
from ruamel.yaml.error import YAMLError

from second_brain.event_choices import event_notices
from second_brain.reminders import reconcile
from second_brain.series import POLICIES, series_hint
from second_brain.task_actions import action_buttons
from second_brain.task_versions import Connection, TaskSession, head, remember
from second_brain.tasks import InvalidTask, frontmatter, read_task
from second_brain.vault import publish_file, read_document, task_markdown


def check_identity(vault: Path, expected: Path, identifier: UUID) -> None:
    def fail(error: OSError) -> None:
        raise error

    for folder, _, names in vault.walk(on_error=fail):
        for name in names:
            relative = (folder / name).relative_to(vault)
            if relative == expected or relative.suffix.lower() != ".md":
                continue
            raw = read_document(vault, relative)
            if identifier.hex.encode() not in raw.lower().replace(b"-", b""):
                continue
            try:
                fields, _ = frontmatter(raw)
                if "id" in fields and UUID(str(fields["id"])) == identifier:
                    raise OSError("Document moved or duplicated")
            except (ValueError, TypeError, YAMLError, OverflowError, RecursionError):
                raise OSError("Ambiguous document") from None


def with_comment(db: Connection, identifier: UUID, body: str) -> str:
    row = db.execute(
        "SELECT article_plan->>'comment' FROM telegram_captures WHERE note_id=%s AND article_plan->>'separate'=''",
        (identifier,),
    ).fetchone()
    if row and row[0]:
        body += f"\n\n## Мой комментарий\n\n{row[0]}"
    return body


def publish_results(
    db: Connection,
    vault: Path,
    identifier: UUID,
    path: Path | None,
    now: datetime,
    expected: bytes | None = None,
) -> str:
    row = db.execute(
        "SELECT bot_id,chat_id,created,private,article_plan FROM telegram_captures WHERE note_id=%s AND article_plan IS NOT NULL",
        (identifier,),
    ).fetchone()
    if not row:
        return ""
    bot_id, owner_id, created, private, plan = row
    source = (
        {"source_id": str(identifier), "source_link": f"[[{path.with_suffix('')}]]"}
        if path
        else {}
    )
    fields = {
        "created": created.isoformat(),
        "source": "telegram",
        "private": private,
        **source,
    }
    result = "\nКомментарий сохранён" if plan["comment"] else ""
    if plan["separate"]:
        note_id = UUID(plan["separate"])
        note = Path("01 Заметки") / f"Заметка {note_id}.md"
        raw = task_markdown({**fields, "id": str(note_id)}, plan["comment"]).encode()
        check_identity(vault, note, note_id)
        publish_file(vault, note, raw)
        result = f"\nЗаметка сохранена · {note.name}"
    if plan["task"]:
        task_id = UUID(plan["task_id"])
        target = Path("04 Задачи") / f"Задача {task_id}.md"
        fields = {
            "id": str(task_id),
            **fields,
            "type": "task",
            "status": "active",
            **plan["timing"],
        }
        raw = task_markdown(
            fields, plan["task"] if path else plan["task"] + "\n\n" + plan["url"]
        ).encode()
        check_identity(vault, target, task_id)
        publish_file(vault, target, raw)
        task = read_task(vault, target)
        if task.raw != raw:
            raise OSError("Task changed")
        if path and read_document(vault, path) != expected:
            raise OSError("Source changed during task publication")
        remember(db, (bot_id, owner_id, task_id), task)
        reconcile(db, bot_id, owner_id, task, now)
        result += f"\nЗадача сохранена · {target.name}\n{task.schedule.describe()}{series_hint(task.properties)}"
    return result


class Receipt(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup | None = None
    event: tuple[Path, UUID, datetime] | None = None

    async def send(self, bot: Bot, owner_id: int, database: str) -> None:
        disabled = LinkPreviewOptions(is_disabled=True)
        await bot.send_message(
            owner_id, self.text, reply_markup=self.markup, link_preview_options=disabled
        )
        if self.event:
            vault, task_id, now = self.event
            session = TaskSession(database, vault, bot.id, owner_id)
            for notice in await asyncio.to_thread(
                event_notices, session, {task_id}, now
            ):
                await bot.send_message(
                    owner_id,
                    notice.text,
                    reply_markup=notice.markup,
                    link_preview_options=disabled,
                )


def confirmation(
    db: Connection,
    vault: Path,
    identifier: UUID,
    text: str,
    now: datetime,
    markup: InlineKeyboardMarkup | None = None,
) -> Receipt:
    row = db.execute(
        """SELECT bot_id,chat_id,COALESCE((article_plan->>'task_id')::uuid,note_id)
           FROM telegram_captures WHERE note_id=%s AND answered AND
           (article_plan->>'task'<>'' OR article_plan ? 'receipt')""",
        (identifier,),
    ).fetchone()
    if row and (current := head(db, (row[0], row[1], row[2]))) and not current.conflict:
        try:
            task = read_task(vault, Path(current.path))
        except (OSError, InvalidTask):
            return Receipt(text, markup)
        if task.version == current.version and task.status == "active":
            if "series_id" in task.properties and not task.properties.get(
                "missed_policy"
            ):
                buttons = action_buttons(
                    db, row[0], row[1], task, list(POLICIES.items())
                )
                if markup:
                    buttons.inline_keyboard.extend(markup.inline_keyboard)
                markup = buttons
            if task.schedule.event_end:
                return Receipt(text, markup, (vault, task.id, now))
    return Receipt(text, markup)


def standalone(
    database: str, vault: Path, identifier: UUID, now: datetime
) -> str | Receipt:
    try:
        with psycopg.connect(database) as db:
            row = db.execute(
                "SELECT article_plan->>'receipt',private FROM telegram_captures WHERE note_id=%s FOR UPDATE",
                (identifier,),
            ).fetchone()
            if row and row[0]:
                return str(row[0])
            result = publish_results(db, vault, identifier, None, now).strip()
            if row and row[1]:
                result = "🔒 " + result
            db.execute(
                """UPDATE telegram_captures SET answered=true,pending_text=NULL,article_plan=jsonb_build_object('receipt',%s::text)
                WHERE note_id=%s""",
                (result, identifier),
            )
            return confirmation(db, vault, identifier, result, now)
    except (OSError, InvalidTask):
        return "Запись задачи не подтверждена. Проверьте хранилище."


def pending_standalone(database: str, bot_id: int, owner_id: int) -> list[UUID]:
    with psycopg.connect(database) as db:
        return [
            row[0]
            for row in db.execute(
                """SELECT note_id FROM telegram_captures
        WHERE bot_id=%s AND chat_id=%s AND article_plan->>'task_id'=note_id::text AND NOT answered""",
                (bot_id, owner_id),
            )
        ]
