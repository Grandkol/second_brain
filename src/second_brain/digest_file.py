import os
import re
from contextlib import suppress
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

import psycopg

from second_brain.task_lists import DIGEST_PATH, VIEWS, line
from second_brain.task_write import replace_document
from second_brain.tasks import Task
from second_brain.vault import document_directory, read_document

WARNING = "Сводка в Obsidian не обновлена. Проверьте права и сохраните ручные правки в отдельном файле."


def initialize_file(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS digest_files (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, id uuid NOT NULL,
            checksum bytea, warned boolean NOT NULL DEFAULT false,
            PRIMARY KEY(bot_id,owner_id)
        )
    """)


def markdown(doc_id: UUID, lists: dict[str, list[Task]], local: datetime) -> bytes:
    lines = [
        f"---\nid: {doc_id}\ntype: digest\nprivate: true\n---",
        f"# Задачи на {local:%d.%m.%Y} · {local.tzinfo}",
        "Сводка обновляется автоматически. Для изменений откройте задачу.",
    ]
    for command, title in VIEWS.items():
        lines.append(f"\n## {title}")
        if not lists[command]:
            lines.append("Нет задач")
        for task in lists[command]:
            label = re.sub(r"([\\\[\]*_~`<>])", r"\\\1", line(task, local))
            lines.append(f"- [{label}](../{quote(task.path.as_posix())})")
    return ("\n".join(lines) + "\n").encode()


def publish(vault: Path, checksum: bytes | None, updated: bytes) -> None:
    with (
        document_directory(vault, Path(DIGEST_PATH.name)) as root,
        suppress(FileExistsError),
    ):
        os.mkdir(DIGEST_PATH.parent, 0o700, dir_fd=root)
        os.fsync(root)
    try:
        existing = read_document(vault, DIGEST_PATH)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if sha256(existing).digest() != checksum:
            raise OSError("Unrecognized digest")
        if existing == updated:
            return
    replace_document(vault, DIGEST_PATH, existing, updated)


def update_file(
    database: str,
    bot_id: int,
    owner_id: int,
    vault: Path,
    lists: dict[str, list[Task]],
    local: datetime,
    *,
    background: bool = False,
) -> str:
    key = (bot_id, owner_id)
    with psycopg.connect(database) as db:
        db.execute(
            """INSERT INTO digest_files(bot_id,owner_id,id) VALUES (%s,%s,%s)
            ON CONFLICT DO NOTHING""",
            (*key, uuid4()),
        )
        row = db.execute(
            """SELECT id,checksum,warned FROM digest_files WHERE bot_id=%s AND owner_id=%s FOR UPDATE""",
            key,
        ).fetchone()
        assert row
        doc_id, checksum, warned = row
        updated = markdown(doc_id, lists, local)
        try:
            publish(vault, checksum, updated)
        except OSError:
            if warned and background:
                return ""
            db.execute(
                "UPDATE digest_files SET warned=true WHERE bot_id=%s AND owner_id=%s",
                key,
            )
            return WARNING
        db.execute(
            "UPDATE digest_files SET checksum=%s,warned=false WHERE bot_id=%s AND owner_id=%s",
            (sha256(updated).digest(), *key),
        )
    return ""
