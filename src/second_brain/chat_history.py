"""One durable question per Telegram delivery, separate from Vault captures."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from second_brain.ai import AI
from second_brain.ai_provider import Object
from second_brain.privacy import privacy_mode
from second_brain.search_documents import Document
from second_brain.task_versions import Connection


def initialize(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS chat_turns (
            bot_id bigint, owner_id bigint, message_id bigint,
            id uuid UNIQUE NOT NULL, conversation uuid NOT NULL, created timestamptz NOT NULL,
            question text NOT NULL, private boolean NOT NULL, mode boolean NOT NULL,
            status text NOT NULL DEFAULT 'pending', progress bigint, content jsonb NOT NULL DEFAULT '{}',
            PRIMARY KEY(bot_id,owner_id,message_id)
        );
        CREATE TABLE IF NOT EXISTS chat_prompts (
            bot_id bigint, owner_id bigint, message_id bigint,
            private boolean NOT NULL, expires timestamptz NOT NULL,
            PRIMARY KEY(bot_id,owner_id,message_id)
        );
        CREATE TABLE IF NOT EXISTS chat_buttons (
            token uuid PRIMARY KEY, turn_id uuid REFERENCES chat_turns(id) ON DELETE CASCADE,
            message_id bigint NOT NULL, action text NOT NULL, expires timestamptz NOT NULL
        )
    """)


@dataclass(frozen=True)
class Turn:
    id: UUID
    conversation: UUID
    created: datetime
    message_id: int
    question: str
    private: bool
    mode: bool
    status: str
    progress: int | None
    content: Object


def load(db: Connection, ai: AI, identifier: UUID) -> Turn | None:
    row = db.execute(
        """SELECT id,conversation,created,message_id,question,private,mode,status,progress,content
           FROM chat_turns WHERE bot_id=%s AND owner_id=%s AND id=%s""",
        (*ai.owner[:2], identifier),
    ).fetchone()
    return Turn(*row) if row else None


def register(
    ai: AI,
    message_id: int,
    question: str,
    private: bool,
    kind: str,
    prompt: int | None = None,
) -> Turn | None:
    with psycopg.connect(ai.session.database) as db:
        state = ai.lock(db)
        owner = ai.owner[:2]
        mode, once = privacy_mode(db, *owner)
        if prompt is not None:
            row = db.execute(
                """DELETE FROM chat_prompts WHERE bot_id=%s AND owner_id=%s AND message_id=%s AND expires>%s RETURNING private""",
                (*owner, prompt, ai.clock()),
            ).fetchone()
            if not row:
                return None
            private = private or bool(row[0])
        private = mode or once or private
        previous = db.execute(
            """SELECT conversation FROM chat_turns WHERE bot_id=%s AND owner_id=%s
               AND private=%s ORDER BY message_id DESC LIMIT 1""",
            (*owner, private),
        ).fetchone()
        identifier = uuid4()
        if not db.execute(
            """INSERT INTO chat_turns(bot_id,owner_id,message_id,id,conversation,created,question,private,mode,content)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (
                *owner,
                message_id,
                identifier,
                previous[0] if previous else uuid4(),
                ai.clock(),
                question,
                private,
                mode,
                Jsonb({"revision": state.revision, "test": ai.owner[2], "kind": kind}),
            ),
        ).rowcount:
            return None
        if once:
            db.execute(
                "UPDATE capture_privacy SET once=false WHERE bot_id=%s AND owner_id=%s",
                owner,
            )
        return load(db, ai, identifier)


def stage(ai: AI, turn: Turn, content: Object) -> Turn | None:
    with psycopg.connect(ai.session.database) as db:
        if db.execute(
            "UPDATE chat_turns SET content=%s WHERE id=%s AND status='pending'",
            (Jsonb(turn.content | content), turn.id),
        ).rowcount:
            return load(db, ai, turn.id)
    return None


def finish(ai: AI, turn: Turn, progress: int, content: Object) -> Turn | None:
    with psycopg.connect(ai.session.database) as db:
        if db.execute(
            """UPDATE chat_turns SET progress=%s, content=%s, status=%s
               WHERE bot_id=%s AND owner_id=%s AND id=%s AND status='pending'""",
            (
                progress,
                Jsonb(content),
                "approval" if "approval" in content else "done",
                *ai.owner[:2],
                turn.id,
            ),
        ).rowcount:
            db.execute("DELETE FROM chat_buttons WHERE turn_id=%s", (turn.id,))
            return load(db, ai, turn.id)
    return None


def recover(ai: AI) -> None:
    """Never replay interrupted provider calls or uncertain Telegram deliveries."""
    with psycopg.connect(ai.session.database) as db:
        ai.lock(db)
        db.execute(
            """UPDATE chat_turns SET status='interrupted' WHERE bot_id=%s AND owner_id=%s AND status='pending'""",
            ai.owner[:2],
        )
        db.execute(
            """UPDATE ai_jobs SET state='review' WHERE bot_id=%s AND owner_id=%s AND test=%s
        AND state='running' AND job IN (SELECT id FROM chat_turns WHERE status='interrupted')""",
            ai.owner,
        )
        db.execute(
            """UPDATE ai_jobs SET answer_hold=0,
               state=CASE WHEN state='running' THEN 'review' ELSE state END
               WHERE bot_id=%s AND owner_id=%s AND test=%s AND kind='web'
               AND (state='running' OR answer_hold>0)""",
            ai.owner,
        )
        db.execute("DELETE FROM chat_buttons WHERE expires<=%s", (ai.clock(),))
        db.execute("DELETE FROM chat_prompts WHERE expires<=%s", (ai.clock(),))


def latest(ai: AI) -> Turn | None:
    with psycopg.connect(ai.session.database) as db:
        owner = ai.owner[:2]
        mode, _ = privacy_mode(db, *owner)
        row = db.execute(
            """SELECT id FROM chat_turns WHERE bot_id=%s AND owner_id=%s AND private=%s
                          ORDER BY message_id DESC LIMIT 1""",
            (*owner, mode),
        ).fetchone()
        return load(db, ai, row[0]) if row else None


def invalidate(db: Connection, identifier: UUID) -> None:
    db.execute(
        """UPDATE chat_turns SET status='stale', content=content-'answer'-'quote'-'unknown'
                  WHERE id=%s AND status IN ('approval','done')""",
        (identifier,),
    )
    db.execute("DELETE FROM chat_buttons WHERE turn_id=%s", (identifier,))


def invalidate_changed(
    db: Connection, owner: tuple[int, int], documents: dict[UUID, Document]
) -> None:
    """Remember revocations observed by synchronization, including private ancestors."""
    if not db.execute(
        "SELECT 1 FROM chat_turns WHERE bot_id=%s AND owner_id=%s AND status IN ('approval','done') AND content->'refs'<>'[]' LIMIT 1",
        owner,
    ).fetchone():
        return
    versions = {str(doc.id): [doc.version, doc.private] for doc in documents.values()}
    db.execute(
        """WITH invalid AS (
        UPDATE chat_turns SET status='stale', content=content-'answer'-'quote'-'unknown'
        WHERE bot_id=%s AND owner_id=%s AND status IN ('approval','done') AND EXISTS (
            SELECT FROM jsonb_array_elements(content->'refs') ref
            WHERE NOT (%s::jsonb @> (ref->'versions'))
        ) RETURNING id
    ) DELETE FROM chat_buttons WHERE turn_id IN (SELECT id FROM invalid)""",
        (*owner, Jsonb(versions)),
    )
