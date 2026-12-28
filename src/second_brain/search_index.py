"""PostgreSQL index derived from Markdown."""

from uuid import UUID

import psycopg

from second_brain import search_vectors
from second_brain.search_documents import Document, Passage, passages, scan
from second_brain.task_versions import Connection, TaskSession


def initialize_search(db: Connection) -> None:
    search_vectors.initialize(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS search_passages (
            bot_id bigint, owner_id bigint, document_id uuid, version text NOT NULL,
            field text, section text NOT NULL, first_char int, last_char int NOT NULL,
            content text NOT NULL,
            words tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
            PRIMARY KEY(bot_id,owner_id,document_id,field,first_char)
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS search_words ON search_passages USING gin(words)"
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS search_pending (
            bot_id bigint, owner_id bigint, document_id uuid, version text NOT NULL,
            queued_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY(bot_id,owner_id,document_id)
        )
    """)


def indexed_words(db: Connection, session: TaskSession) -> dict[UUID, str]:
    return dict(
        db.execute(
            """SELECT document_id,version FROM search_passages
               WHERE bot_id=%s AND owner_id=%s AND field='title'""",
            (session.bot_id, session.owner_id),
        )
    )


def reconcile(
    db: Connection, session: TaskSession, documents: dict[UUID, Document]
) -> None:
    owner = session.bot_id, session.owner_id
    indexed = indexed_words(db, session)
    missing = list(indexed.keys() - documents.keys())
    if missing:
        db.execute(
            """DELETE FROM search_passages WHERE bot_id=%s AND owner_id=%s
               AND document_id=ANY(%s)""",
            (*owner, missing),
        )
    changes = {
        key: doc.version
        for key, doc in documents.items()
        if indexed.get(key) != doc.version
    }
    # A pending edit may have been deleted, superseded or reverted during downtime.
    db.execute(
        """DELETE FROM search_pending WHERE bot_id=%s AND owner_id=%s
           AND NOT document_id=ANY(%s::uuid[])""",
        (*owner, list(changes)),
    )
    if changes:
        db.execute(
            """INSERT INTO search_pending(bot_id,owner_id,document_id,version)
               SELECT %s,%s,* FROM unnest(%s::uuid[], %s::text[])
               ON CONFLICT(bot_id,owner_id,document_id) DO UPDATE
               SET version=excluded.version,queued_at=now()
               WHERE search_pending.version<>excluded.version""",
            (*owner, list(changes), list(changes.values())),
        )


def publish(
    db: Connection,
    session: TaskSession,
    ready: dict[UUID, list[Passage]],
    documents: dict[UUID, Document],
) -> None:
    owner = session.bot_id, session.owner_id
    rows = [
        (key, documents[key].version, p.field, p.section, p.start, p.end, p.text)
        for key, parts in ready.items()
        for p in parts
    ]
    db.execute(
        """MERGE INTO search_passages p
           USING unnest(%s::uuid[],%s::text[],%s::text[],%s::text[],%s::int[],%s::int[],%s::text[])
               AS n(document_id,version,field,section,first_char,last_char,content)
           ON p.bot_id=%s AND p.owner_id=%s AND p.document_id=n.document_id
               AND p.field=n.field AND p.first_char=n.first_char
           WHEN MATCHED AND p.content=n.content THEN UPDATE SET
               version=n.version, section=n.section, last_char=n.last_char
           WHEN MATCHED THEN UPDATE SET
               version=n.version, section=n.section, last_char=n.last_char,content=n.content
           WHEN NOT MATCHED THEN INSERT
               (bot_id,owner_id,document_id,version,field,section,first_char,last_char,content)
               VALUES (%s,%s,n.document_id,n.version,n.field,n.section,n.first_char,n.last_char,n.content)
           WHEN NOT MATCHED BY SOURCE AND p.bot_id=%s AND p.owner_id=%s
               AND p.document_id=ANY(%s) THEN DELETE""",
        (*map(list, zip(*rows, strict=True)), *owner, *owner, *owner, list(ready)),
    )
    db.execute(
        """DELETE FROM search_pending WHERE bot_id=%s AND owner_id=%s
           AND document_id=ANY(%s)""",
        (*owner, list(ready)),
    )


def refresh(session: TaskSession, *, batch_size: int | None = None) -> None:
    documents = refresh_words(session, batch_size=batch_size)
    if documents is not None:
        search_vectors.embed(session, documents, batch_size)


def lock_key(session: TaskSession) -> str:
    return f"search:{session.bot_id}:{session.owner_id}"


def refresh_words(
    session: TaskSession, *, batch_size: int | None = None
) -> dict[UUID, Document] | None:
    owner = session.bot_id, session.owner_id
    with psycopg.connect(session.database, autocommit=True) as db:
        # A dropped session releases the lock, leaving unfinished work on disk.
        if db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
            (lock_key(session),),
        ).fetchone() != (True,):
            return None
        documents = scan(db, session).documents
        with db.transaction():
            reconcile(db, session, documents)
        pending = db.execute(
            """SELECT document_id FROM search_pending WHERE bot_id=%s AND owner_id=%s
               ORDER BY queued_at,document_id LIMIT %s""",
            (*owner, batch_size),
        ).fetchall()
        if pending:
            prepared = {key: list(passages(documents[key])) for (key,) in pending}
            current = scan(db, session).documents
            ready = {
                k: parts
                for k, parts in prepared.items()
                if k in current
                and current[k].version == documents[k].version
                and current[k].private == documents[k].private
            }
            if ready:
                with db.transaction():
                    publish(db, session, ready, current)
            documents = current
        return documents


def lexical(
    db: Connection, session: TaskSession, query: str, documents: dict[UUID, Document]
) -> list[tuple[Document, Passage]]:
    rows = db.execute(
        """
        SELECT document_id,version,field,section,first_char,last_char,content
        FROM search_passages, plainto_tsquery('simple', %(query)s) q
        WHERE bot_id=%(bot)s AND owner_id=%(owner)s AND (
            words @@ q OR (field IN ('url','repository') AND strpos(lower(content),lower(%(query)s))>0))
        ORDER BY CASE WHEN field='url' AND content=%(query)s THEN 0
                      WHEN field='repository' AND lower(content)=lower(%(query)s) THEN 1
                      WHEN field='url' AND strpos(lower(content),lower(%(query)s))>0 THEN 2
                      ELSE 3 END,
            ts_rank_cd(words,q) DESC, document_id,field,first_char""",
        {"query": query, "bot": session.bot_id, "owner": session.owner_id},
    )
    results: dict[UUID, tuple[Document, Passage]] = {}
    for identifier, version, *data in rows:
        doc = documents.get(identifier)
        if doc and doc.version == version:
            results.setdefault(identifier, (doc, Passage(*data)))
    return list(results.values())
