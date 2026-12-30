"""Reverse a registered creation only while its published version is intact."""

import os
import re
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote
from uuid import UUID, uuid4, uuid5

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
    conflicts,
    document_directory,
    publication_directory,
    publish_file,
    read_audio,
    read_document,
    walk_active,
)
from second_brain.versions import preserve


def initialize_undo(db: Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS capture_creations (
        operation uuid NOT NULL REFERENCES telegram_captures(note_id),
        item uuid PRIMARY KEY, kind text NOT NULL, path text NOT NULL, version text NOT NULL,
        state text NOT NULL DEFAULT 'created', target text, trash bytea, removed timestamptz
    )""")
    db.execute(
        "ALTER TABLE capture_creations ADD COLUMN IF NOT EXISTS pending_action text"
    )


def record_creation(
    db: Connection, operation: UUID, item: UUID, kind: str, path: Path, raw: bytes
) -> None:
    db.execute(
        """INSERT INTO capture_creations(operation,item,kind,path,version)
        VALUES (%s,%s,%s,%s,%s)""",
        (operation, item, kind, str(path), sha256(raw).hexdigest()),
    )


def record_attachment(db: Connection, operation: UUID, path: Path, raw: bytes) -> None:
    record_creation(db, operation, uuid5(operation, str(path)), "attachment", path, raw)


def file_bytes(vault: Path, path: Path) -> bytes:
    if path.suffix.lower() == ".md":
        return read_document(vault, path)
    with publication_directory(vault, path.parent) as folder:
        return read_audio(folder, path.name)


def remove_note(vault: Path, path: Path, expected: bytes, temporary: str) -> None:
    # The server trash already contains the original. Check the displaced
    # inode before unlinking, including on restart after an interrupted move.
    with document_directory(vault, path.parent / "marker.md") as folder:
        names = os.listdir(folder)
        if path.name.casefold() in conflicts(names):
            raise OSError("Unresolved sync conflict")
        if path.name in names:
            if not matches(folder, path.name, expected):
                raise OSError("Note changed")
            preserve(vault, path, expected)
            atomic_rename(folder, path.name, temporary)
        if temporary in os.listdir(folder):
            with document_directory(vault, path.parent / "marker.md") as current:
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


def verify_links(
    vault: Path, item: UUID, own: set[Path], source: Path | None = None
) -> set[Path]:
    shared: set[Path] = set()
    attachments = [p for p in own if p.suffix.lower() != ".md"]
    # Each new Inbox filename contains its UUID. A link may use the short
    # name, a relative path, or source_id. Include conflict copies.
    marker = item.hex.encode()
    for folder, _, names in walk_active(vault):
        for name in names:
            path = (folder / name).relative_to(vault)
            if path in own or path == DIGEST_PATH or path.suffix.lower() != ".md":
                continue
            text = unquote(read_document(vault, path).decode()).casefold()
            # Compare Markdown paths from the referring document as well as
            # Vault-relative and short Obsidian links.
            for link in re.findall(r"\]\(\s*<?([^>\n#)]+)", text):
                target = re.split(r"""\s+["'(]""", link, maxsplit=1)[0].strip()
                resolved = os.path.normpath(path.parent / target).casefold()
                if source and Path(target).name in (
                    source.name.casefold(),
                    source.stem.casefold(),
                ):
                    raise OSError("New source link")
                for media in attachments:
                    if (
                        str(media).casefold() in (target, resolved)
                        or media.name.casefold() == target
                    ):
                        shared.add(media)
                        text = text.replace(target, "")
            for media in attachments:
                if str(media).casefold() in text or re.search(
                    r"(?:\[\[|\]\()" + re.escape(media.name.casefold()) + r"[|#\])]",
                    text,
                ):
                    shared.add(media)
                    text = text.replace(str(media).casefold(), "").replace(
                        media.name.casefold(), ""
                    )
            if source and re.search(
                r"(?:\[\[|\]\()(?:[^\]\n]*/)?"
                + re.escape(source.stem.casefold())
                + r"(?:\.md)?[|#\])]",
                text,
            ):
                raise OSError("New source link")
            if marker in name.encode().lower().replace(
                b"-", b""
            ) or marker in text.encode().replace(b"-", b""):
                raise OSError("Conflicting identity or reference")
    return shared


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
        raw = file_bytes(vault, path)
        if sha256(raw).hexdigest() != version:
            if creation.kind == "attachment":
                raise OSError("Changed attachment")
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


def begin_action(db: Connection, item: UUID, action: str) -> None:
    db.execute(
        "UPDATE capture_creations SET pending_action=%s WHERE item=%s AND pending_action IS NULL",
        (action, item),
    )


def undo_files(
    db: Connection,
    vault: Path,
    main: Creation,
    items: list[Creation],
    now: datetime,
    restore: bool,
) -> Entry:
    own = {i.path for i in items}
    shared = verify_links(vault, main.item, own, main.path)
    media = [
        i
        for i in items
        if i.kind == "summary"
        or i.kind == "attachment"
        and (restore or i.path not in shared)
    ]
    for item in media:
        if (
            item.state == "created"
            and sha256(file_bytes(vault, item.path)).hexdigest() != item.version
        ):
            raise OSError("Changed attachment")
    if restore and main.state not in ("removed", "restoring"):
        return undo_note(db, vault, main, now, True)
    if restore or main.kind == "note":
        begin_action(db, main.item, "restore" if restore else "undo")
    if restore:
        for item in media:
            if item.state != "created":
                undo_note(db, vault, item, now, True)
    result = undo_note(db, vault, main, now, restore)
    if result.markup and not restore:
        for item in media:
            undo_note(db, vault, item, now, False)
    return result


def undo_task(
    db: Connection, session: TaskSession, creation: Creation, now: datetime
) -> tuple[Entry, bool]:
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
        return Entry(
            task.card(now, feedback="Версия изменилась. Отмена не выполнена.")
        ), False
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
        return Entry(
            task.card(now, feedback="Версия изменилась. Отмена не выполнена.")
        ), False
    if state == "cancelled":
        return Entry(task.card(now)), True
    with document_directory(vault, path) as folder:
        os.fsync(folder)
    with db.transaction():
        remember(db, key, task, local_edit=True)
        reconcile(db, bot_id, owner_id, task, now)
        db.execute(
            "UPDATE capture_creations SET state='cancelled' WHERE item=%s",
            (item,),
        )
    return Entry(task.card(now)), True


def expire_trash(session: TaskSession, now: datetime) -> None:
    with psycopg.connect(session.database) as db:
        db.execute(
            "DELETE FROM chat_deletions WHERE bot_id=%s AND owner_id=%s AND expires<=%s",
            (*session[2:], now),
        )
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


def pending_undo(session: TaskSession, now: datetime) -> list[tuple[UUID, str]]:
    expire_trash(session, now)
    with psycopg.connect(session.database) as db:
        return db.execute(
            """SELECT item,coalesce(pending_action,'undo') FROM capture_creations d
            JOIN telegram_captures c ON operation=c.note_id
            WHERE bot_id=%s AND chat_id=%s AND (pending_action IS NOT NULL
                OR item=operation AND state='cancelling')
            UNION SELECT note_id,'undo' FROM telegram_captures
            WHERE bot_id=%s AND chat_id=%s AND plan->>'undo'='pending'""",
            (session.bot_id, session.owner_id) * 2,
        ).fetchall()


def locked_creations(db: Connection, operation: UUID) -> list[Creation]:
    items = [
        Creation(*row)
        for row in db.execute(
            """SELECT item,kind,path,version,state,target,trash,removed FROM capture_creations
        WHERE operation=%s ORDER BY item""",
            (operation,),
        )
    ]
    for item in items:
        db.execute("SELECT pg_advisory_lock(hashtextextended(%s,0))", (str(item.item),))
    return items


def check_creation(
    db: Connection, session: TaskSession, item: Creation, own: set[Path], now: datetime
) -> str:
    verify_links(session.vault, item.item, own)
    if item.kind == "task":
        task = read_task(session.vault, item.path)
        current = head(db, (session.bot_id, session.owner_id, item.item))
        if (
            task.id != item.item
            or not current
            or current.conflict
            or current.path != item.name
        ):
            raise OSError("Uncertain version")
        if current.version not in (item.version, item.target) or task.version not in (
            item.version,
            item.target,
        ):
            return task.card(now, feedback="Версия изменилась. Сверьте задачу.")
    elif item.state == "created":
        raw = read_document(session.vault, item.path)
        if sha256(raw).hexdigest() != item.version:
            fields, body = frontmatter(raw)
            if str(fields.get("id")) != str(item.item):
                raise OSError("Unexpected identity")
            return "Заметка изменилась. Сверьте текст.\n" + body[:1000]
    return ""


def undo_batch(
    db: Connection,
    session: TaskSession,
    operation: UUID,
    now: datetime,
    message: int,
) -> Entry:
    db.execute(
        """UPDATE telegram_captures SET plan=plan||'{"undo":"pending"}'
                   WHERE note_id=%s AND pending_text IS NOT NULL""",
        (operation,),
    )
    # Wait for the current publisher, then validate the entire saved prefix before
    # changing any version. Telegram retries use the same message lock.
    db.execute(
        "SELECT pg_advisory_lock(hashtextextended(%s,0))",
        (f"{session.bot_id}:{session.owner_id}:{message}",),
    )
    row = db.execute(
        "SELECT plan FROM telegram_captures WHERE note_id=%s", (operation,)
    ).fetchone()
    if not row:
        raise ValueError
    plan = row[0]
    items = locked_creations(db, operation)
    own = {item.path for item in items}
    ids = plan["ids"]
    if (
        not isinstance(ids, list)
        or len(items) != plan["saved"]
        or {str(i.item) for i in items} != set(ids[: len(items)])
    ):
        raise OSError("Unknown batch membership")
    tasks = [item for item in items if item.kind == "task"]
    notes = [item for item in items if item.kind == "note"]
    if (
        len(notes) > 1
        or len(notes) + len(tasks) != len(items)
        or (notes and str(notes[0].item) != plan.get("note"))
    ):
        raise OSError("Unexpected batch composition")
    cancelled = sum(i.state == "cancelled" for i in tasks)

    def report(message: str) -> str:
        return f"Задач отменено · {cancelled} из {len(tasks)}.\n" + message

    if plan.get("undo") != "done":
        for identifier in ids[len(items) :]:
            verify_links(session.vault, UUID(identifier), set())
        for item in items:
            if warning := check_creation(db, session, item, own, now):
                return Entry(report(warning))
        db.execute(
            """UPDATE telegram_captures SET plan=plan||'{"undo":"pending"}',answered=true,
                   pending_text=NULL,batch='true' WHERE note_id=%s""",
            (operation,),
        )
    note = Entry("")
    try:
        for item in tasks:
            if item.state == "cancelled":
                continue
            verify_links(session.vault, item.item, own)
            result, cancelled_ok = undo_task(db, session, item, now)
            if not cancelled_ok:
                return Entry(report(result.text))
            cancelled += 1
        if notes:
            verify_links(session.vault, notes[0].item, own)
            note = undo_note(db, session.vault, notes[0], now, False)
        db.execute(
            """UPDATE telegram_captures SET plan=plan||'{"undo":"done"}' WHERE note_id=%s""",
            (operation,),
        )
        return Entry(report(note.text), note.markup)
    except (OSError, ValueError, YAMLError):
        return Entry(
            report("Не удалось завершить отмену. Сверьте версии в Obsidian и /tasks.")
        )


def stop_summary(db: Connection, operation: UUID) -> bool:
    return bool(
        db.execute(
            """UPDATE source_summaries SET state='cancelled' WHERE origin=%s AND source_id=origin
        AND version=1 AND parent IS NULL AND NOT direct
        AND state IN ('waiting','running','publishing','paused','approval','temporary','budget','key','preview','disk')""",
            (operation,),
        ).rowcount
    )


def undo_material(
    db: Connection,
    session: TaskSession,
    material: Creation,
    now: datetime,
    restore: bool,
    reading: bool,
) -> Entry:
    items = locked_creations(db, material.item)
    own = {i.path for i in items}
    task = next((i for i in items if i.kind == "task"), None)
    if restore or material.state != "created":
        return undo_files(db, session.vault, material, items, now, restore)
    if not reading:
        verify_links(session.vault, material.item, own, material.path)
    for item in items:
        if reading and item != task:
            continue
        if item.kind == "attachment":
            if sha256(file_bytes(session.vault, item.path)).hexdigest() != item.version:
                raise OSError("Changed attachment")
        elif warning := check_creation(db, session, item, own, now):
            return Entry(warning)
    begin_action(db, material.item, "reading" if reading else "undo")
    if not reading:
        stop_summary(db, material.item)
    if task:
        result, cancelled_ok = undo_task(db, session, task, now)
        if not cancelled_ok:
            return result
    if reading:
        return Entry("")
    return undo_files(db, session.vault, material, items, now, False)


def undo(
    session: TaskSession,
    operation: UUID,
    now: datetime,
    *,
    restore: bool = False,
    reading: bool = False,
) -> Entry:
    database, vault, bot_id, owner_id = session
    try:
        with psycopg.connect(database, autocommit=True) as db:
            db.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s,0))", (str(operation),)
            )
            if not restore:
                batch = db.execute(
                    """SELECT message_id FROM telegram_captures c
                    JOIN capture_privacy p ON p.bot_id=c.bot_id AND p.owner_id=c.chat_id
                    WHERE c.bot_id=%s AND c.chat_id=%s AND c.note_id=%s AND batch IS NOT NULL AND plan ? 'ids'
                    AND c.voice_mode=p.enabled""",
                    (bot_id, owner_id, operation),
                ).fetchone()
                if batch:
                    return undo_batch(db, session, operation, now, *batch)
            result = db.execute(
                """SELECT item,d.kind,path,version,state,target,trash,removed,operation,pending_action FROM capture_creations d
                JOIN telegram_captures c ON operation=c.note_id
                JOIN capture_privacy p ON p.bot_id=c.bot_id AND p.owner_id=c.chat_id
                WHERE c.bot_id=%s AND c.chat_id=%s AND item=%s AND (item=operation OR %s OR state='restoring')
                AND c.voice_mode=p.enabled""",
                (bot_id, owner_id, operation, restore),
            ).fetchone()
            if not result:
                return Entry("Отмена недоступна. Проверьте режим приватности.")
            creation = Creation(*result[:8])
            if creation.kind in ("material", "note"):
                action = "restore" if restore else "reading" if reading else "undo"
                if result[9] and result[9] != action:
                    return Entry("Сначала завершите начатую операцию.")
                if creation.kind == "material":
                    receipt = undo_material(
                        db, session, creation, now, restore, reading
                    )
                else:
                    receipt = undo_files(
                        db,
                        vault,
                        creation,
                        locked_creations(db, result[8]),
                        now,
                        restore,
                    )
                db.execute(
                    "UPDATE capture_creations SET pending_action=NULL WHERE item=%s",
                    (operation,),
                )
                return receipt
            if (
                creation.state in ("created", "cancelling", "removing", "restoring")
                or restore
            ):
                own = {
                    Path(row[0])
                    for row in db.execute(
                        """SELECT path FROM capture_creations WHERE operation=
                            (SELECT operation FROM capture_creations WHERE item=%s)""",
                        (creation.item,),
                    )
                }
                verify_links(vault, creation.item, own)
            if restore:
                return Entry("Задача остаётся в истории.")
            return undo_task(db, session, creation, now)[0]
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
