"""Publish the confirmed results after verifying the source document."""

import os
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from uuid import UUID

import psycopg
from ruamel.yaml.error import YAMLError

from second_brain.reminders import reconcile
from second_brain.task_versions import Connection, remember
from second_brain.tasks import InvalidTask, Task, frontmatter, read_task
from second_brain.vault import (
    publication_directory,
    publish_file,
    read_audio,
    read_document,
    task_markdown,
)


def check_name(vault: Path, path: Path) -> None:
    def canonical(name: str) -> str:
        return unicodedata.normalize("NFC", name).casefold()

    try:
        with publication_directory(vault, path.parent) as folder:
            names = os.listdir(folder)
    except FileNotFoundError:
        return
    blocked = {canonical(path.name), canonical(f".{path.name}.conflict")}
    if any(name != path.name and canonical(name) in blocked for name in names):
        raise OSError("Ambiguous publication name")


def check_identity(vault: Path, expected: Path, identifier: UUID) -> None:
    def fail(error: OSError) -> None:
        raise error

    check_name(vault, expected)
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

    def schedule(self, now: datetime) -> None:
        if self.task:
            bot_id, owner_id, task = self.task
            remember(self.db, (bot_id, owner_id, task.id), task)
            reconcile(self.db, bot_id, owner_id, task, now)
            self.saved.append(
                f"Задача сохранена · {task.path.name}\n{task.schedule.describe()}"
            )


def publish_results(
    progress: Progress,
    path: Path | None,
    expected: bytes | None = None,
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
    if plan["comment"] and not plan["separate"]:
        progress.saved.append("Комментарий сохранён")
    if plan["separate"]:
        note_id = UUID(plan["separate"])
        note = Path("01 Заметки") / f"Заметка {note_id}.md"
        raw = task_markdown({**fields, "id": str(note_id)}, plan["comment"]).encode()
        progress.pending = "Запись заметки не подтверждена."
        check_identity(vault, note, note_id)
        progress.publish(note, raw)
        progress.saved.append(f"Заметка сохранена · {note.name}")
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


def standalone(database: str, vault: Path, identifier: UUID, now: datetime) -> str:
    try:
        with psycopg.connect(database) as db:
            row = db.execute(
                "SELECT article_plan->>'receipt' FROM telegram_captures WHERE note_id=%s FOR UPDATE",
                (identifier,),
            ).fetchone()
            if row and row[0]:
                return str(row[0])
            progress = Progress(db, vault, identifier)
            publish_results(progress, None)
            progress.schedule(now)
            result = "\n".join(progress.saved)
            db.execute(
                """UPDATE telegram_captures SET answered=true,pending_text=NULL,article_plan=jsonb_build_object('receipt',%s::text)
                WHERE note_id=%s""",
                (result, identifier),
            )
            return result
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
