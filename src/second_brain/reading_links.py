"""Pair a Telegram forwarding comment with one source during task reconciliation."""

import re
from uuid import UUID

from ruamel.yaml.error import YAMLError

from second_brain.article_documents import source_link
from second_brain.notes import read_note
from second_brain.privacy import open_folder
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_write import changed, replace_document
from second_brain.tasks import Task, frontmatter
from second_brain.vault import read_document

_ACTION = r"(?:это )?(?:прочитать|почитать|изучить|разобрать|посмотреть)"
_WHEN = r"(?:сегодня|завтра|послезавтра|на выходных|в выходные)(?: (?:утром|днём|вечером|в \d{1,2}(?::\d{2})?))?"


def reading_comment(text: str) -> bool:
    # A specific subject, condition or second instruction makes the pairing unsafe.
    return bool(
        re.fullmatch(
            rf"(?:{_ACTION} {_WHEN}|{_WHEN} {_ACTION})[.!]?",
            " ".join(text.casefold().split()),
        )
    )


def reading_sources(
    db: Connection, owner: tuple[int, int]
) -> dict[UUID, tuple[UUID, str, str]]:
    """Only newly registered comments qualify. Never infer links from file times."""
    rows = db.execute(
        """SELECT t.note_id, CASE WHEN m.state IN ('matched','updated') THEN m.target
                                     ELSE s.note_id END, j.url, c.version
           FROM telegram_captures t
           JOIN telegram_captures s ON s.bot_id=t.bot_id AND s.chat_id=t.chat_id
                AND s.message_id=t.message_id+1 AND s.created=t.created
           JOIN article_jobs j ON j.note_id=s.note_id
           LEFT JOIN source_matches m ON m.note_id=s.note_id
           JOIN capture_creations c ON c.operation=t.note_id AND c.item=t.note_id
           WHERE t.bot_id=%s AND t.chat_id=%s AND t.reading_comment
             AND t.kind='task' AND t.pending_text IS NULL AND t.batch IS NULL
             AND NOT t.private AND NOT s.private AND s.reply_to IS NULL
             AND s.media_group_id IS NULL AND s.pending_text IS NULL AND s.answered
             AND s.collection_id IS NULL AND NOT j.partial AND j.previous IS NULL
             AND coalesce(s.article_plan->>'task','')=''
             AND c.state='created' AND c.pending_action IS NULL
             AND ((j.path IS NOT NULL AND (m.state IS NULL OR m.state='copy'))
                  OR m.state IN ('matched','updated'))
             AND NOT EXISTS (SELECT FROM telegram_captures extra
                 WHERE extra.bot_id=t.bot_id AND extra.chat_id=t.chat_id
                 AND extra.message_id=s.message_id+1 AND extra.created=t.created)""",
        owner,
    )
    return {
        task: (source, url, version) for task, source, url, version in rows if source
    }


def attach_reading_source(
    db: Connection, session: TaskSession, task: Task, pair: tuple[UUID, str, str]
) -> Task:
    """Consume the comment once. An inaccessible or changed source must stay unlinked."""
    db.execute(
        "UPDATE telegram_captures SET reading_comment=false WHERE note_id=%s",
        (task.id,),
    )
    try:
        with db.transaction():
            return _complete(db, session, task, *pair)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        YAMLError,
        OverflowError,
        RecursionError,
    ):
        return task


def _complete(
    db: Connection,
    session: TaskSession,
    task: Task,
    identifier: UUID,
    url: str,
    version: str,
) -> Task:
    """Called under the task lock. Only complete a pristine creation once."""
    if (
        task.version != version
        or task.status != "active"
        or "source_id" in task.properties
        or "source_link" in task.properties
        or task.properties.get("private")
        or not open_folder(session.vault, task.path.parent)
    ):
        return task
    note = read_note(db, session, identifier, article=True, match_private=False)
    fields, _ = frontmatter(note.raw)
    if url and fields.get("url") != url:
        return task
    updated = changed(
        task,
        {
            "source_id": str(identifier),
            "source_link": source_link(session.vault, note.path),
        },
    )
    if read_document(session.vault, note.path) != note.raw:
        return task
    if not db.execute(
        """UPDATE capture_creations SET version=%s WHERE item=%s AND version=%s
                        AND state='created' AND pending_action IS NULL""",
        (updated.version, task.id, task.version),
    ).rowcount:
        return task
    replace_document(session.vault, task.path, task.raw, updated.raw)
    if read_document(session.vault, task.path) != updated.raw:
        raise OSError("Unverified reading link")
    return updated
