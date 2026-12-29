"""One durable question per Telegram delivery, separate from Vault captures."""

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4, uuid5

import psycopg
from psycopg.types.json import Jsonb

from second_brain import chat_memory, chat_policy, dialogues
from second_brain.ai import AI, Account
from second_brain.ai_provider import Object
from second_brain.privacy import privacy_mode
from second_brain.search_documents import Document
from second_brain.task_versions import Connection


def lock_startup(db: Connection) -> None:
    # Schema changes and recovery touch chat and AI tables in opposite orders.
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('second_brain.startup',0))"
    )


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
        );
        CREATE TABLE IF NOT EXISTS chat_vectors(
          turn_id uuid REFERENCES chat_turns(id) ON DELETE CASCADE,
          model text, embedding vector(384) NOT NULL, PRIMARY KEY(turn_id,model));
        CREATE TABLE IF NOT EXISTS chat_focus(
          conversation uuid PRIMARY KEY, anchor uuid REFERENCES chat_turns(id) ON DELETE CASCADE,
          minutes integer NOT NULL DEFAULT 0, expires timestamptz)
    """)
    dialogues.initialize(db)
    db.execute(
        "ALTER TABLE chat_dialogues ADD COLUMN IF NOT EXISTS brief boolean NOT NULL DEFAULT false"
    )
    chat_policy.initialize(db)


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
    captured: bool | UUID = False,
    reply_to: int | None = None,
) -> Turn | None:
    with psycopg.connect(ai.session.database) as db:
        state = ai.lock(db)
        owner = ai.owner[:2]
        mode, once = privacy_mode(db, *owner)
        progress = None
        original = None
        if captured:
            row = db.execute(
                """UPDATE telegram_captures SET answered=true, pending_text=NULL,chat_choice=NULL
                    WHERE bot_id=%s AND chat_id=%s AND message_id=%s AND voice_mode=%s
                    AND (pending_text='' OR chat_choice=%s) AND NOT answered
                    RETURNING coalesce(chat_private,private),progress_id,chat_dialogue""",
                (
                    *owner,
                    message_id,
                    mode,
                    captured if isinstance(captured, UUID) else None,
                ),
            ).fetchone()
            if not row:
                return None
            private = private or bool(row[0])
            progress, original = row[1:]
            once = False
        if prompt is not None:
            row = db.execute(
                """DELETE FROM chat_prompts WHERE bot_id=%s AND owner_id=%s AND message_id=%s AND expires>%s RETURNING private""",
                (*owner, prompt, ai.clock()),
            ).fetchone()
            if not row:
                return None
            private = private or bool(row[0])
        parent = None
        if (
            not mode
            and not prompt
            and reply_to is None
            and re.match(
                r"(?i)^(?:а |подтверждаю |выбираю |теперь я |принимаю |подробнее\b|почему[?!.]*$|объясни подробнее)",
                question,
            )
        ):
            previous = db.execute(
                """SELECT t.message_id,t.private OR t.content->'refs' @> '[{"private":true}]'
                FROM chat_turns t JOIN capture_privacy p USING(bot_id,owner_id)
                WHERE t.bot_id=%s AND t.owner_id=%s AND NOT t.mode AND t.message_id<%s
                AND t.message_id>p.last_command AND NOT EXISTS (
                    SELECT FROM chat_receipts r WHERE r.bot_id=t.bot_id AND r.owner_id=t.owner_id
                    AND r.turn_id IS NULL AND r.message_id BETWEEN t.message_id AND %s)
                ORDER BY t.message_id DESC LIMIT 1""",
                (*owner, message_id, message_id),
            ).fetchone()
            if previous and previous[1]:
                reply_to = previous[0]
        if reply_to is not None:
            target = db.execute(
                "SELECT turn_id FROM chat_receipts WHERE bot_id=%s AND owner_id=%s AND message_id=%s ORDER BY response DESC LIMIT 1",
                (*owner, reply_to),
            ).fetchone()
            if target:
                if not target[0] or not (parent := load(db, ai, target[0])):
                    return None
                if (
                    chat_policy.excluded(db, parent.id)
                    or parent.content.get("intent") == "memory"
                ):
                    return None
                private = (
                    private
                    or parent.private
                    or parent.status != "done"
                    or any(ref["private"] for ref in parent.content.get("refs", []))
                )
            else:
                private = True
        private = mode or once or private
        from second_brain.chat_sources import SECRET

        if SECRET.search(question):
            question = "🔒 Возможный секрет. Уберите его и пришлите вопрос заново."
        elif chat_memory.PREFERENCE.fullmatch(question) and not chat_memory.describe(
            question
        ):
            question = "Уточните категорию в /memory и пришлите «Запомни» с категорией и предпочтением."
        if db.execute(
            "SELECT 1 FROM chat_receipts WHERE bot_id=%s AND owner_id=%s AND message_id=%s AND NOT response",
            (*owner, message_id),
        ).fetchone():
            return None
        conversation = dialogues.current(db, ai, private)
        content: Object = {
            "revision": state.revision,
            "test": ai.owner[2],
            "kind": kind,
        }
        if parent and parent.private == private:
            content["parent"] = str(parent.id)
            if conversation != parent.conversation:
                conversation = dialogues.activate(db, ai, private, parent.conversation)
                content["switched"] = True
        elif original and not reply_to and not prompt:
            if not db.execute(
                "SELECT id FROM chat_dialogues WHERE id=%s AND bot_id=%s AND owner_id=%s AND private=%s",
                (original, *owner, private),
            ).fetchone():
                return None
            conversation = original
        if not conversation:
            conversation = dialogues.activate(db, ai, private)
        identifier = uuid4()
        if not db.execute(
            """INSERT INTO chat_turns(bot_id,owner_id,message_id,id,conversation,created,question,private,mode,progress,content)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (
                *owner,
                message_id,
                identifier,
                conversation,
                ai.clock(),
                question,
                private,
                mode,
                progress,
                Jsonb(content),
            ),
        ).rowcount:
            return None
        db.execute(
            "INSERT INTO chat_receipts VALUES (%s,%s,%s,%s)",
            (*owner, message_id, identifier),
        )
        db.execute(
            "UPDATE chat_dialogues SET title=coalesce(title,%s),updated=%s,revision=revision+1 WHERE id=%s",
            (" ".join(question.split())[:55], ai.clock(), conversation),
        )
        if once:
            db.execute(
                "UPDATE capture_privacy SET once=false WHERE bot_id=%s AND owner_id=%s",
                owner,
            )
        if chat_policy.ready(db, ai) and (fact := chat_memory.describe(question)):
            chat_memory.record(db, ai, identifier, private, fact)
            if fact.get("observed"):
                db.execute(
                    "UPDATE chat_dialogues SET brief=true WHERE id=%s", (conversation,)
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


def accessible(db: Connection, ai: AI, state: Account, turn: Turn) -> bool:
    # Private mode cancels work in flight. A completed answer keeps its original job epoch.
    epoch = turn.content.get("epoch")
    if not epoch:
        return True
    job = uuid5(turn.id, "web") if turn.content.get("search_only") else turn.id
    return (
        state.chat
        and (not turn.content.get("pages") or state.web)
        and state.chat_epoch == epoch[1]
        and ai.current_locked(db, state._replace(access_epoch=epoch[0]), job)
    )


def finish(ai: AI, turn: Turn, progress: int, content: Object) -> Turn | None:
    for key in ("parent", "switched"):
        if key in turn.content:
            content[key] = turn.content[key]
    with psycopg.connect(ai.session.database) as db:
        state = ai.lock(db)
        if not chat_memory.valid(db, ai, content) or (
            "epoch" in content
            and content["epoch"] != [state.access_epoch, state.chat_epoch]
        ):
            db.execute(
                "UPDATE chat_turns SET status='stale' WHERE id=%s AND status='pending'",
                (turn.id,),
            )
            return None
        if (
            "approval" not in content
            and any(
                content.get(k)
                for k in ("answer", "quote", "refs", "summary", "timeline")
            )
            and db.execute(
                """UPDATE chat_dialogues SET brief=false WHERE id=%s AND brief
               AND EXISTS(SELECT FROM chat_turns WHERE id=%s AND status='pending')""",
                (turn.conversation, turn.id),
            ).rowcount
        ):
            content["brief"] = True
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
        lock_startup(db)
        ai.lock(db)
        chat_policy.recover(db, ai)
        from second_brain import chat_save

        chat_save.recover(db, ai)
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
        db.execute("DELETE FROM chat_controls WHERE expires<=%s", (ai.clock(),))


def invalidate(db: Connection, identifier: UUID) -> None:
    db.execute(
        """UPDATE chat_turns SET status='stale', content=content-'answer'-'quote'-'unknown'
                  WHERE id=%s AND status IN ('approval','done')""",
        (identifier,),
    )
    db.execute("DELETE FROM chat_buttons WHERE turn_id=%s", (identifier,))
    db.execute("DELETE FROM chat_vectors WHERE turn_id=%s", (identifier,))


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
    ), removed AS (DELETE FROM chat_vectors WHERE turn_id IN (SELECT id FROM invalid))
    DELETE FROM chat_buttons WHERE turn_id IN (SELECT id FROM invalid)""",
        (*owner, Jsonb(versions)),
    )


def remember(db: Connection, ai: AI, turn: Turn, message_id: int) -> None:
    db.execute(
        """INSERT INTO chat_receipts SELECT bot_id,owner_id,%s,id,true FROM chat_turns
        WHERE id=%s AND bot_id=%s AND owner_id=%s ON CONFLICT DO NOTHING""",
        (message_id, turn.id, *ai.owner[:2]),
    )


def adjacent(db: Connection, turn: Turn) -> list[tuple[str, int]]:
    row = db.execute(
        """SELECT max(message_id) FILTER(WHERE message_id<%s),min(message_id) FILTER(WHERE message_id>%s)
        FROM chat_turns WHERE conversation=%s""",
        (turn.message_id, turn.message_id, turn.conversation),
    ).fetchone()
    assert row
    return [
        (label, number)
        for label, number in zip(("Предыдущая реплика", "Следующая реплика"), row)
        if number
    ]


def neighbor(ai: AI, turn: Turn, message_id: int) -> Turn | None:
    with psycopg.connect(ai.session.database) as db:
        if privacy_mode(db, *ai.owner[:2])[0] != turn.private:
            return None
        row = db.execute(
            "SELECT id FROM chat_turns WHERE conversation=%s AND message_id=%s",
            (turn.conversation, message_id),
        ).fetchone()
        return load(db, ai, row[0]) if row else None
