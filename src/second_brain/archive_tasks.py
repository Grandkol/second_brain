"""Archive task enrollment, independent of paths and scheduler restarts."""

from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg

from second_brain.archive_costs import active
from second_brain.occurrences import occurrences
from second_brain.task_files import Document, documents, inspect
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import Task
from second_brain.vault import read_document, walk_active


def enrolled(db: Connection, owner: tuple[int, int], task: Task) -> Task:
    row = db.execute(
        "SELECT activated FROM archive_tasks WHERE bot_id=%s AND owner_id=%s AND task_id=%s",
        (*owner, task.id),
    ).fetchone()
    if not row:
        return task
    if row[0] is None:
        return replace(task, status="skipped")
    return replace(task, active_from=row[0])


def register(db: Connection, session: TaskSession) -> None:
    with db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO archive_tasks(bot_id,owner_id,path,task_id,version) VALUES (%s,%s,%s,%s,%s)",
            [
                (*session[2:], str(d.path), d.identifier, sha256(d.raw).hexdigest())
                for root, _, names in walk_active(session.vault)
                for name in names
                if name.lower().endswith(".md")
                for path in [(root / name).relative_to(session.vault)]
                if (d := inspect(path, read_document(session.vault, path)))
            ],
        )


def scheduled(db: Connection, vault: Path, owner: tuple[int, int]) -> list[Document]:
    files = documents(vault)
    rows = db.execute(
        "SELECT path,task_id,version,activated FROM archive_tasks WHERE bot_id=%s AND owner_id=%s",
        owner,
    ).fetchall()
    if not rows:
        return files
    paths = {path for path, *_ in rows}
    versions = {version for _, _, version, _ in rows}
    starts = {key: at for _, key, _, at in rows if key}
    result = []
    for doc in files:
        if doc.identifier in starts:
            if at := starts[doc.identifier]:
                if doc.task:
                    doc = doc._replace(task=replace(doc.task, active_from=at))
            else:
                continue
        elif str(doc.path) in paths or sha256(doc.raw).hexdigest() in versions:
            continue
        result.append(doc)
    return result


def activate(session: TaskSession, identifier: UUID, now: datetime) -> str:
    from second_brain.reminders import signals

    with psycopg.connect(session.database) as db:
        if not active(db, session):
            raise ValueError("Inactive archive")
        (task,) = [
            d.task
            for d in documents(session.vault)
            if d.identifier == identifier and d.task and d.task.status == "active"
        ]
        candidate = replace(task, active_from=now)
        future = min(
            at
            for item in occurrences(candidate, now)
            if item.status == "active"
            for at, _ in signals(item, now)
            if at > now
        )
        if not db.execute(
            """UPDATE archive_tasks SET activated=%s
               WHERE bot_id=%s AND owner_id=%s AND task_id=%s AND activated IS NULL""",
            (now, *session[2:], identifier),
        ).rowcount:
            raise ValueError("Task not in archive")
        return future.astimezone(ZoneInfo(task.schedule.zone)).isoformat()
