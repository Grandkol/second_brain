from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID

import psycopg

from second_brain.task_files import documents
from second_brain.tasks import InvalidTask, Task, read_task

type Connection = psycopg.Connection[tuple[Any, ...]]
type TaskKey = tuple[int, int, UUID]


class TaskSession(NamedTuple):
    database: str
    vault: Path
    bot_id: int
    owner_id: int


class Head(NamedTuple):
    path: str
    version: str
    common: str | None
    local_edit: bool
    conflict: str | None


def initialize_versions(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_observations (
            bot_id bigint, owner_id bigint, path text, version text NOT NULL,
            since timestamptz NOT NULL, warning text, assigned uuid,
            PRIMARY KEY(bot_id,owner_id,path)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_versions (
            bot_id bigint, owner_id bigint, task_id uuid, version text, raw bytea NOT NULL,
            PRIMARY KEY (bot_id,owner_id,task_id,version)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_heads (
            bot_id bigint, owner_id bigint, task_id uuid, path text NOT NULL,
            version text NOT NULL, common text, local_edit boolean NOT NULL, conflict text,
            PRIMARY KEY (bot_id,owner_id,task_id)
        )
    """)

    db.execute(
        "ALTER TABLE task_heads ADD COLUMN IF NOT EXISTS prompt_retry timestamptz"
    )


def head(db: Connection, key: TaskKey) -> Head | None:
    row = db.execute(
        """SELECT path,version,common,local_edit,conflict FROM task_heads
        WHERE bot_id=%s AND owner_id=%s AND task_id=%s""",
        key,
    ).fetchone()
    return Head(*row) if row else None


def archive(db: Connection, key: TaskKey, raw: bytes) -> None:
    db.execute(
        """INSERT INTO task_versions VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (*key, sha256(raw).hexdigest(), raw),
    )


def snapshot(db: Connection, key: TaskKey, version: str | None) -> bytes | None:
    if version:
        row = db.execute(
            """SELECT raw FROM task_versions
            WHERE bot_id=%s AND owner_id=%s AND task_id=%s AND version=%s""",
            (*key, version),
        ).fetchone()
        if row and sha256(row[0]).hexdigest() == version:
            return bytes(row[0])
    return None


def remember(
    db: Connection, key: TaskKey, task: Task, *, local_edit: bool = False
) -> None:
    archive(db, key, task.raw)
    db.execute(
        """INSERT INTO task_heads(bot_id,owner_id,task_id,path,version,local_edit)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT(bot_id,owner_id,task_id) DO UPDATE SET
        path=excluded.path,version=excluded.version,local_edit=excluded.local_edit""",
        (*key, str(task.path), task.version, local_edit),
    )


def blocked(current: Head | None, task: Task) -> bool:
    return bool(
        current
        and (current.conflict or current.local_edit and current.version != task.version)
    )


def confirm_common(session: TaskSession, command: str, now: datetime) -> str:
    database, vault, bot_id, owner_id = session
    try:
        _, identifier, *hashes = command.split()
        task_id = UUID(identifier)
    except ValueError:
        return "Пришлите команду /sync с UUID и SHA-256 второй копии."
    key = (bot_id, owner_id, task_id)
    with psycopg.connect(database) as db:
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(task_id),)
        )
        current = head(db, key)
        if not current:
            return "Сначала дождитесь сверки задачи."
        if not hashes:
            common = (
                current.common
                if snapshot(db, key, current.common)
                else "не подтверждена"
            )
            versions = db.execute(
                """SELECT version FROM task_versions WHERE bot_id=%s AND owner_id=%s AND task_id=%s LIMIT 50""",
                key,
            )
            return f"Общая версия — {common}\nСнимки SHA-256\n" + "\n".join(
                row[0] for row in versions
            )
        try:
            task = read_task(vault, Path(current.path))
            if not any(doc.task == task for doc in documents(vault)):
                return "Проверьте UUID и конфликтные копии."
        except (InvalidTask, OSError):
            return "Не удалось проверить задачу. Сверьте обе копии."
        if task.id == task_id and [task.version] == hashes:
            from second_brain.reminders import reconcile

            remember(db, key, task)
            reconcile(db, bot_id, owner_id, task, now)
            db.execute(
                """UPDATE task_heads SET common=version, conflict=NULL
                WHERE bot_id=%s AND owner_id=%s AND task_id=%s""",
                key,
            )
            return "Общая версия подтверждена."
    return "Версии не совпадают. Сверьте обе копии."
