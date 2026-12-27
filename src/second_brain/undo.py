"""Reverse a registered creation only while its published version is intact."""

import os
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple
from uuid import UUID, uuid4

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from ruamel.yaml.error import YAMLError

from second_brain.reminders import reconcile
from second_brain.summary_pages import Entry
from second_brain.task_files import DIGEST_PATH
from second_brain.task_versions import Connection, TaskSession, head, remember
from second_brain.task_write import atomic_rename, changed, matches, replace_document
from second_brain.tasks import InvalidTask, frontmatter, read_task
from second_brain.vault import (
    document_directory,
    publish_file,
    read_document,
    walk_active,
)


def initialize_undo(db: Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS capture_creations (
        operation uuid NOT NULL REFERENCES telegram_captures(note_id),
        item uuid PRIMARY KEY, kind text NOT NULL, path text NOT NULL, version text NOT NULL,
        state text NOT NULL DEFAULT 'created', target text, trash bytea, removed timestamptz
    )""")


def record_creation(
    db: Connection, operation: UUID, item: UUID, kind: str, path: Path, raw: bytes
) -> None:
    db.execute(
        """INSERT INTO capture_creations(operation,item,kind,path,version)
        VALUES (%s,%s,%s,%s,%s)""",
        (operation, item, kind, str(path), sha256(raw).hexdigest()),
    )


def remove_note(vault: Path, path: Path, expected: bytes, temporary: str) -> None:
    # The server trash already contains the original. Check the displaced
    # inode before unlinking, including on restart after an interrupted move.
    with document_directory(vault, path) as folder:
        names = os.listdir(folder)
        if path.name in names:
            if read_document(vault, path) != expected:
                raise OSError("Note changed")
            atomic_rename(folder, path.name, temporary)
        if temporary in os.listdir(folder):
            with document_directory(vault, path) as current:
                if not os.path.sameopenfile(current, folder) or not matches(
                    folder, temporary, expected
                ):
                    atomic_rename(folder, temporary, path.name)
                    raise OSError("Concurrent editor")
            os.unlink(temporary, dir_fd=folder)
        os.fsync(folder)
        if path.name in os.listdir(folder):
            raise OSError("Unexpected replacement")


class Creation(NamedTuple):
    item: UUID
    kind: str
    name: str
    version: str
    state: str
    target: str | None
    trash: bytes | None
    removed: datetime | None

    @property
    def path(self) -> Path:
        return Path(self.name)


def verify_links(vault: Path, item: UUID, own: set[Path]) -> None:
    # Each new Inbox filename contains its UUID. A link may use the short
    # name, a relative path, or source_id. Include conflict copies.
    marker = item.hex.encode()
    for folder, _, names in walk_active(vault):
        for name in names:
            path = (folder / name).relative_to(vault)
            if path in own or path == DIGEST_PATH or path.suffix.lower() != ".md":
                continue
            if marker in name.encode().lower().replace(
                b"-", b""
            ) or marker in read_document(vault, path).lower().replace(b"-", b""):
                raise OSError("Conflicting identity or reference")


def undo_note(
    db: Connection, vault: Path, creation: Creation, now: datetime, restore: bool
) -> Entry:
    item, _, _, version, state, target, trash, removed = creation
    path = creation.path
    if state == "restored":
        return Entry("Заметка уже восстановлена.")
    if state == "created":
        if restore:
            return Entry("Заметка не в корзине.")
        raw = read_document(vault, path)
        if sha256(raw).hexdigest() != version:
            fields, body = frontmatter(raw)
            if str(fields.get("id")) != str(item):
                raise OSError("Unexpected identity")
            return Entry("Заметка изменилась. Отмена не выполнена.\n\n" + body[:1000])
        target = f".{uuid4().hex}.removing"
        db.execute(
            """UPDATE capture_creations SET state='removing',target=%s,trash=%s,removed=%s WHERE item=%s""",
            (target, raw, now, item),
        )
        trash = raw
        state = "removing"
    if not trash or not target or sha256(trash).hexdigest() != version:
        return Entry("Заметка недоступна в корзине.")
    if state == "removing":
        remove_note(vault, path, trash, target)
        db.execute(
            "UPDATE capture_creations SET state='removed' WHERE item=%s", (item,)
        )
    if restore or state == "restoring":
        if removed and now >= removed + timedelta(days=90):
            return Entry("Срок восстановления истёк.")
        db.execute(
            "UPDATE capture_creations SET state='restoring' WHERE item=%s", (item,)
        )
        publish_file(vault, path, trash)
        db.execute(
            "UPDATE capture_creations SET state='restored',trash=NULL WHERE item=%s",
            (item,),
        )
        return Entry("Заметка восстановлена.")
    button = InlineKeyboardButton(
        text="Восстановить", callback_data=f"restore:{item.hex}"
    )
    return Entry(
        "Заметка в серверной корзине. Восстановление доступно 90 дней.",
        InlineKeyboardMarkup(inline_keyboard=[[button]]),
    )


def undo_task(
    db: Connection, session: TaskSession, creation: Creation, now: datetime
) -> Entry:
    _, vault, bot_id, owner_id = session
    item, _, _, version, state, target, _, _ = creation
    path = creation.path
    task = read_task(vault, path)
    key = bot_id, owner_id, item
    current = head(db, key)
    if task.id != item or not current or current.conflict:
        raise OSError("Uncertain version")
    if current.version not in (version, target) or task.version not in (
        version,
        target,
    ):
        return Entry(task.card(now, feedback="Версия изменилась. Отмена не выполнена."))
    if task.version == version and state != "cancelled":
        updated = changed(task, {"status": "cancelled"})
        db.execute(
            "UPDATE capture_creations SET state='cancelling',target=%s WHERE item=%s",
            (updated.version, item),
        )
        replace_document(vault, path, task.raw, updated.raw)
        target = updated.version
        task = read_task(vault, path)
    if task.version != target or task.status != "cancelled":
        return Entry(task.card(now, feedback="Версия изменилась. Отмена не выполнена."))
    if state == "cancelled":
        return Entry(task.card(now))
    with document_directory(vault, path) as folder:
        os.fsync(folder)
    with db.transaction():
        remember(db, key, task, local_edit=True)
        reconcile(db, bot_id, owner_id, task, now)
        db.execute(
            "UPDATE capture_creations SET state='cancelled' WHERE item=%s",
            (item,),
        )
    return Entry(task.card(now))


def expire_trash(session: TaskSession, now: datetime) -> None:
    with psycopg.connect(session.database) as db:
        db.execute(
            """UPDATE capture_creations SET trash=NULL
            FROM telegram_captures c WHERE operation=c.note_id AND c.bot_id=%s AND c.chat_id=%s
            AND state='removed' AND trash IS NOT NULL AND removed<=%s""",
            (
                session.bot_id,
                session.owner_id,
                now - timedelta(days=90),
            ),
        )


def pending_undo(session: TaskSession, now: datetime) -> list[UUID]:
    expire_trash(session, now)
    with psycopg.connect(session.database) as db:
        return [
            row[0]
            for row in db.execute(
                """SELECT item FROM capture_creations
            JOIN telegram_captures c ON operation=c.note_id
            WHERE bot_id=%s AND chat_id=%s AND item=operation
            AND state IN ('removing','restoring','cancelling')""",
                (session.bot_id, session.owner_id),
            )
        ]


def undo(
    session: TaskSession, operation: UUID, now: datetime, *, restore: bool = False
) -> Entry:
    database, vault, bot_id, owner_id = session
    try:
        with psycopg.connect(database, autocommit=True) as db:
            db.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s,0))", (str(operation),)
            )
            result = db.execute(
                """SELECT item,d.kind,path,version,state,target,trash,removed FROM capture_creations d
                JOIN telegram_captures c ON operation=c.note_id
                JOIN capture_privacy p ON p.bot_id=c.bot_id AND p.owner_id=c.chat_id
                WHERE c.bot_id=%s AND c.chat_id=%s AND item=%s AND (item=operation OR %s)
                AND c.voice_mode=p.enabled""",
                (bot_id, owner_id, operation, restore),
            ).fetchone()
            if not result:
                return Entry("Отмена недоступна. Проверьте режим приватности.")
            creation = Creation(*result)
            if (
                creation.state in ("created", "cancelling", "removing", "restoring")
                or restore
            ):
                verify_links(vault, creation.item, {creation.path})
            if creation.kind == "note":
                return undo_note(db, vault, creation, now, restore)
            if restore:
                return Entry("Задача остаётся в истории.")
            return undo_task(db, session, creation, now)
    except (
        OSError,
        InvalidTask,
        psycopg.Error,
        ValueError,
        YAMLError,
        TypeError,
        RecursionError,
    ):
        if restore:
            return Entry(
                "Не удалось восстановить заметку. Сверьте путь и версии в Obsidian."
            )
        return Entry(
            "Не удалось подтвердить отмену. Сверьте связи и версии в Obsidian и /tasks."
        )
