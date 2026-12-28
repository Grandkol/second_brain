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


def refresh(session: TaskSession) -> None:
    owner = session.bot_id, session.owner_id
    with psycopg.connect(session.database) as db:
        documents = scan(db, session).documents
        db.execute("DELETE FROM search_passages WHERE bot_id=%s AND owner_id=%s", owner)
        with db.cursor() as cursor:
            cursor.executemany(
                """INSERT INTO search_passages
                   (bot_id,owner_id,document_id,version,field,section,first_char,last_char,content)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                [
                    (
                        *owner,
                        doc.id,
                        doc.version,
                        p.field,
                        p.section,
                        p.start,
                        p.end,
                        p.text,
                    )
                    for doc in documents.values()
                    for p in passages(doc)
                ],
            )

    search_vectors.embed(session, documents)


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
