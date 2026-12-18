from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from uuid import UUID, uuid4

import psycopg

from second_brain.vault import DocumentKind, save_document


class MessageKey(NamedTuple):
    bot_id: int
    chat_id: int
    message_id: int


class Capture(NamedTuple):
    created: datetime
    text: str
    kind: DocumentKind


def initialize(database: str) -> None:
    with psycopg.connect(database) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS telegram_captures (
                bot_id bigint NOT NULL,
                chat_id bigint NOT NULL,
                message_id bigint NOT NULL,
                note_id uuid NOT NULL UNIQUE,
                created timestamptz NOT NULL,
                pending_text text,
                answered boolean NOT NULL DEFAULT false,
                PRIMARY KEY (bot_id, chat_id, message_id),
                CHECK (NOT answered OR pending_text IS NULL)
            )
        """)
        # Captures registered before /task always represent notes.
        db.execute("""
            ALTER TABLE telegram_captures
            ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'note'
            CHECK (kind IN ('note', 'task'))
        """)


def unanswered(database: str, bot_id: int, owner_id: int) -> list[int]:
    with psycopg.connect(database) as db:
        rows = db.execute(
            """
            SELECT message_id FROM telegram_captures
            WHERE bot_id = %s AND chat_id = %s AND NOT answered
            ORDER BY message_id
            """,
            (bot_id, owner_id),
        )
        return [row[0] for row in rows]


def capture_message(
    database: str,
    vault: Path,
    key: MessageKey,
    payload: Capture | None,
) -> tuple[UUID, DocumentKind, str | None]:
    with psycopg.connect(database, autocommit=True) as db:
        # Session close releases the lock, including on failure. Hash collisions
        # only serialize unrelated messages. The complete key identifies each row.
        db.execute(
            "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
            (f"{key.bot_id}:{key.chat_id}:{key.message_id}",),
        )
        resume = True
        if payload is not None:
            # Commit the original payload before any file operation.
            inserted = db.execute(
                """
                INSERT INTO telegram_captures
                    (bot_id, chat_id, message_id, note_id, created, pending_text, kind)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (bot_id, chat_id, message_id) DO NOTHING
                """,
                (*key, uuid4(), *payload),
            )
            resume = inserted.rowcount == 0
        row = db.execute(
            """
            SELECT note_id, created, pending_text, kind FROM telegram_captures
            WHERE bot_id = %s AND chat_id = %s AND message_id = %s
            """,
            key,
        ).fetchone()
        if row is None:
            raise psycopg.DatabaseError("Missing capture")
        note_id, created, pending, kind = row
        if pending is None:
            return note_id, kind, None
        name = save_document(vault, created, pending, note_id, kind=kind, resume=resume)
        db.execute(
            "UPDATE telegram_captures SET pending_text = NULL WHERE note_id = %s",
            (note_id,),
        )
        return note_id, kind, name


def mark_answered(database: str, note_id: UUID) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE telegram_captures SET answered = true WHERE note_id = %s",
            (note_id,),
        )
