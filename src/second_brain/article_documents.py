import re

"""Publish the confirmed results after verifying the source document."""

import asyncio
import os
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from uuid import UUID

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions
from ruamel.yaml.error import YAMLError

from second_brain.article_access import allowed
from second_brain.article_paths import ARTICLES, NOTES, TASKS

if TYPE_CHECKING:
    from second_brain.delivery import MessageKey
from second_brain.event_choices import event_notices
from second_brain.notes import note_buttons
from second_brain.reminders import reconcile
from second_brain.series import POLICIES, series_hint
from second_brain.task_actions import action_buttons
from second_brain.task_versions import Connection, TaskSession, head, remember
from second_brain.tasks import InvalidTask, Task, frontmatter, read_task
from second_brain.undo import record_attachment, record_creation
from second_brain.vault import (
    publication_directory,
    publish_file,
    read_audio,
    read_document,
    task_markdown,
    walk_active,
)


def material_name(
    vault: Path, identifier: UUID, title: str, fallback: str, folder: Path = ARTICLES
) -> str:
    title = unicodedata.normalize("NFC", title)
    title = re.sub(r'[<>:"/\\|?*#^\[\]\x00-\x1f]', " ", title)
    title = " ".join(title.split())[:55].strip(" .")
    if not title or re.fullmatch(
        r"(?i)(con|aux|prn|nul|com[0-9¹²³]|lpt[0-9¹²³])", title.split(".")[0].strip()
    ):
        title = f"{fallback} {identifier.hex[:8]}"
    try:
        with publication_directory(vault, folder) as directory:
            taken = {
                unicodedata.normalize("NFC", entry).casefold()
                for entry in os.listdir(directory)
            }
    except OSError:
        taken = set()
    name = f"{title}.md"
    counter = 0
    while name.casefold() in taken:
        counter += 1
        suffix = identifier.hex[:8] + (f"-{counter}" if counter > 1 else "")
        name = f"{title} — {suffix}.md"
    return name


def canonical(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def source_link(vault: Path, path: Path) -> str:
    target = path.with_suffix("")
    name = canonical(path.name)
    for folder, _, names in walk_active(vault):
        if any(
            canonical(entry) == name and folder / entry != vault / path
            for entry in names
        ):
            return f"[[{target}|{path.stem}]]"
    return f"[[{target}]]"


def check_name(vault: Path, path: Path) -> None:
    try:
        with publication_directory(vault, path.parent) as folder:
            names = os.listdir(folder)
    except FileNotFoundError:
        return
    blocked = {canonical(path.name), canonical(f".{path.name}.conflict")}
    if any(name != path.name and canonical(name) in blocked for name in names):
        raise OSError("Ambiguous publication name")


def check_identity(vault: Path, expected: Path, identifier: UUID) -> None:
    check_name(vault, expected)
    for folder, _, names in walk_active(vault):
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


@dataclass
class Progress:
    db: Connection
    vault: Path
    identifier: UUID
    verified: list[str] = field(default_factory=list)
    task: tuple[int, int, Task] | None = None
    saved: list[str] = field(default_factory=list)
    pending: str = "Запись материала не подтверждена."

    def publish(self, path: Path, data: bytes) -> None:
        check_name(self.vault, path)
        if str(path) in self.verified:
            with publication_directory(self.vault, path.parent) as folder:
                if read_audio(folder, path.name) != data:
                    raise OSError("Confirmed file changed")
            return
        publish_file(self.vault, path, data)
        self.db.execute(
            "UPDATE article_jobs SET verified=array_append(verified,%s) WHERE note_id=%s",
            (str(path), self.identifier),
        )
        self.verified.append(str(path))

    def record(self, path: Path, raw: bytes) -> None:
        if not self.db.execute(
            """SELECT 1 FROM telegram_captures WHERE note_id=%s AND progress_id IS NOT NULL
            AND coalesce(article_plan->>'decision','')='' AND NOT EXISTS
            (SELECT 1 FROM capture_creations WHERE operation=note_id)""",
            (self.identifier,),
        ).fetchone():
            return
        record_creation(
            self.db, self.identifier, self.identifier, "material", path, raw
        )
        if self.task:
            task = self.task[2]
            record_creation(
                self.db, self.identifier, task.id, "task", task.path, task.raw
            )
        for name, data in self.db.execute(
            "SELECT path,data FROM article_images WHERE note_id=%s", (self.identifier,)
        ):
            media = next(
                Path(p) for p in self.verified if Path(p).name == Path(name).name
            )
            record_attachment(self.db, self.identifier, media, data)

    def schedule(self, now: datetime) -> None:
        if self.task:
            bot_id, owner_id, task = self.task
            remember(self.db, (bot_id, owner_id, task.id), task)
            reconcile(self.db, bot_id, owner_id, task, now)
            self.saved.append(
                f"Задача сохранена · {task.text[:160]}\n{task.schedule.describe()}{series_hint(task.properties)}"
            )


def restrict_prepared(
    progress: Progress, path: Path, fields: dict[str, object], body: str
) -> tuple[Path, bytes]:
    """Close a staged document only while it is still unpublished."""
    if str(path) in progress.verified:
        raise OSError("Access changed after publication")
    try:
        read_document(progress.vault, path)
    except FileNotFoundError:
        pass
    else:
        raise OSError("Cannot replace a published document")
    fields["private"] = True
    content = task_markdown(fields, body)
    label = {"article": "Статья", "forward": "Пересылка"}.get(
        str(fields["type"]), "Закладка"
    )
    path = path.parent / material_name(
        progress.vault, progress.identifier, "", label, path.parent
    )
    check_identity(progress.vault, path, progress.identifier)
    with progress.db.transaction():
        progress.db.execute(
            "UPDATE article_jobs SET path=%s, content=%s WHERE note_id=%s",
            (str(path), content, progress.identifier),
        )
        progress.db.execute(
            "UPDATE telegram_captures SET private=true WHERE note_id=%s",
            (progress.identifier,),
        )
    return path, content.encode()


def publish_results(
    progress: Progress,
    path: Path | None,
    expected: bytes | None = None,
    *,
    source_id: UUID | None = None,
) -> None:
    db, vault, identifier = progress.db, progress.vault, progress.identifier
    row = db.execute(
        "SELECT bot_id,chat_id,created,private,article_plan FROM telegram_captures WHERE note_id=%s AND article_plan IS NOT NULL",
        (identifier,),
    ).fetchone()
    if not row:
        return
    bot_id, owner_id, created, private, plan = row
    source = (
        {
            "source_id": str(source_id or identifier),
            "source_link": source_link(vault, path),
        }
        if path
        else {}
    )
    fields = {
        "created": created.isoformat(),
        "source": "telegram",
        "private": private,
        **source,
    }
    if plan["comment"] and not plan["separate"]:
        progress.saved.append("Комментарий сохранён")
    if plan["separate"]:
        note_id = UUID(plan["separate"])
        note = NOTES / f"Заметка {note_id}.md"
        raw = task_markdown({**fields, "id": str(note_id)}, plan["comment"]).encode()
        progress.pending = "Запись заметки не подтверждена."
        check_identity(vault, note, note_id)
        progress.publish(note, raw)
        progress.saved.append(f"Заметка сохранена · {note.name}")
    if plan["task"]:
        task_id = UUID(plan["task_id"])
        target = TASKS / f"Задача {task_id}.md"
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
        progress.pending = "Задача не подтверждена."
        check_identity(vault, target, task_id)
        if path:
            progress.publish(target, raw)
        else:
            publish_file(vault, target, raw)
        task = read_task(vault, target)
        if task.raw != raw:
            raise OSError("Task changed")
        if path and read_document(vault, path) != expected:
            raise OSError("Source changed during task publication")
        progress.task = bot_id, owner_id, task


class Receipt(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup | None = None
    event: tuple[Path, UUID, datetime] | None = None
    standalone_id: UUID | None = None
    card: "MessageKey | None" = None

    async def send(self, bot: Bot, owner_id: int, database: str) -> int | None:
        message_id = None
        disabled = LinkPreviewOptions(is_disabled=True)
        if self.text and self.card:
            from second_brain.progress import finish

            result = await finish(bot, database, self.card, self.text, self.markup)
            message_id = result if isinstance(result, int) else result.message_id
        elif self.text:
            sent = await bot.send_message(
                owner_id,
                self.text,
                reply_markup=self.markup,
                link_preview_options=disabled,
            )
            message_id = sent.message_id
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

        if self.standalone_id:
            await asyncio.to_thread(mark_sent, database, self.standalone_id)
        return message_id


def mark_sent(database: str, identifier: UUID) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE telegram_captures SET answered=true WHERE note_id=%s", (identifier,)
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
        """SELECT bot_id,chat_id,COALESCE((article_plan->>'task_id')::uuid,note_id),article_plan->>'separate'
           FROM telegram_captures WHERE note_id=%s AND
           ((answered AND (article_plan->>'task'<>'' OR article_plan->>'separate'<>'')) OR article_plan ? 'receipt')""",
        (identifier,),
    ).fetchone()
    if row and row[3]:
        markup = note_buttons(UUID(row[3]), markup)
    if row and (current := head(db, (row[0], row[1], row[2]))) and not current.conflict:
        try:
            task = read_task(vault, Path(current.path))
        except (OSError, InvalidTask):
            return Receipt(text, markup)
        if task.version == current.version and task.status == "active":
            if "series_id" not in task.properties or not task.properties.get(
                "missed_policy"
            ):
                actions = (
                    list(POLICIES.items())
                    if "series_id" in task.properties
                    else [("open", "Открыть задачу")]
                )
                buttons = action_buttons(db, row[0], row[1], task, actions)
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
        with psycopg.connect(database, autocommit=True) as db:
            db.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s,0))", (str(identifier),)
            )
            row = db.execute(
                "SELECT article_plan->>'receipt' FROM telegram_captures WHERE note_id=%s",
                (identifier,),
            ).fetchone()
            if row and row[0]:
                return confirmation(db, vault, identifier, str(row[0]), now)._replace(
                    standalone_id=identifier
                )
            private = not allowed(db, vault, identifier)
            if private:
                db.execute(
                    "UPDATE telegram_captures SET private=true WHERE note_id=%s",
                    (identifier,),
                )
            progress = Progress(db, vault, identifier)
            publish_results(progress, None)
            if not private and not allowed(db, vault, identifier):
                raise OSError("Access changed during task publication")
            with db.transaction():
                progress.schedule(now)
                result = "\n".join(progress.saved)
                if private:
                    result = "🔒 " + result
                db.execute(
                    """UPDATE telegram_captures SET pending_text=NULL,article_plan=jsonb_build_object(
                    'receipt',%s::text,'task_id',note_id::text,'decision',article_plan->>'decision')
                    WHERE note_id=%s""",
                    (result, identifier),
                )
            return confirmation(db, vault, identifier, result, now)._replace(
                standalone_id=identifier
            )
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
