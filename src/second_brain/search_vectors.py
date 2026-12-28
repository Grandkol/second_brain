"""Incremental, model-specific projections of the lexical index."""

from bisect import bisect_right
from collections.abc import Iterator
from hashlib import sha256
from itertools import batched, islice
from typing import NamedTuple
from uuid import UUID

import psycopg

from second_brain import embeddings
from second_brain.search_documents import (
    Document,
    indexed_words,
    passages,
    scan,
    sections,
)
from second_brain.task_versions import Connection, TaskSession


def initialize(db: Connection) -> None:
    db.execute("CREATE EXTENSION IF NOT EXISTS vector")
    db.execute("""
        CREATE TABLE IF NOT EXISTS search_models (
            bot_id bigint, owner_id bigint, active text NOT NULL, previous text,
            PRIMARY KEY (bot_id,owner_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS search_vectors (
            bot_id bigint, owner_id bigint, model text, document_id uuid,
            version text NOT NULL, field text, first_char int, last_char int,
            origin int, heading int, digest bytea, embedding vector(384) NOT NULL,
            PRIMARY KEY (bot_id,owner_id,model,document_id,field,first_char)
        )
    """)


class Chunk(NamedTuple):
    field: str
    first: int
    last: int
    origin: int
    heading: int
    digest: bytes
    text: str


def chunks(doc: Document) -> Iterator[Chunk]:
    headings = [start for start, *_ in sections(doc)]
    for p in passages(doc):
        if p.field in ("repository", "url"):
            continue
        heading = headings[bisect_right(headings, p.start) - 1] if p.section else -1
        left = 0
        while left < len(p.text):
            right = min(left + 240, len(p.text))
            if right < len(p.text):
                split = max(p.text.rfind(c, left + 120, right) for c in (" ", "\n"))
                if split >= 0:
                    right = split + 1
            text = p.text[left:right]
            if text.strip():
                yield Chunk(
                    p.field,
                    p.start + left,
                    p.start + right,
                    p.start,
                    heading,
                    sha256(text.encode()).digest(),
                    text,
                )
            left = right


def indexed(db: Connection, session: TaskSession, model: str) -> dict[UUID, str]:
    return dict(
        db.execute(
            """
       SELECT document_id,version FROM search_vectors
       WHERE bot_id=%s AND owner_id=%s AND model=%s AND field='$document'
    """,
            (session.bot_id, session.owner_id, model),
        )
    )


def embed(
    session: TaskSession, documents: dict[UUID, Document], batch_size: int | None
) -> None:
    try:
        if model := embeddings.configured(session):
            build(session, documents, model, batch_size=batch_size)
    except embeddings.Unavailable:
        return


def build(
    session: TaskSession,
    documents: dict[UUID, Document],
    model: embeddings.Embeddings,
    *,
    batch_size: int | None = None,
) -> bool:
    owner = session.bot_id, session.owner_id, model.key
    with psycopg.connect(session.database, autocommit=True) as db:
        db.execute(
            """
            DELETE FROM search_vectors v WHERE bot_id=%s AND owner_id=%s AND model=%s
            AND NOT EXISTS (SELECT FROM search_passages p WHERE
                (p.bot_id,p.owner_id,p.document_id)=(v.bot_id,v.owner_id,v.document_id))
        """,
            owner,
        )
        ready = indexed(db, session, model.key)
        lexical = indexed_words(db, session)
        pending = (
            d
            for d in documents.values()
            if ready.get(d.id) != d.version and lexical.get(d.id) == d.version
        )
        for group in batched(islice(pending, batch_size), 32):
            # Keep expensive inference outside transactions. Reuse unchanged text
            # within the same model and document, even after a move.
            staged = []
            for doc in group:
                cached: dict[bytes, str] = dict(
                    db.execute(
                        """
                    SELECT digest,embedding::text FROM search_vectors
                    WHERE bot_id=%s AND owner_id=%s AND model=%s AND document_id=%s
                    AND digest IS NOT NULL
                """,
                        (*owner, doc.id),
                    )
                )
                parts = list(chunks(doc))
                missing = {c.digest: c.text for c in parts if c.digest not in cached}
                for batch in batched(missing, 8):
                    values = embeddings.vectors(
                        model, [missing[k] for k in batch], query=False
                    )
                    cached.update(zip(batch, map(str, values), strict=True))
                staged.append((doc, parts, cached))
            current = scan(db, session).documents
            for doc, parts, cached in staged:
                if current.get(doc.id) == doc:
                    publish(db, session, model.key, doc, parts, cached)
        ready = indexed(db, session, model.key)
        return all(ready.get(d.id) == d.version for d in documents.values())


def publish(
    db: Connection,
    session: TaskSession,
    model: str,
    doc: Document,
    parts: list[Chunk],
    cached: dict[bytes, str],
) -> None:
    owner = session.bot_id, session.owner_id, model, doc.id
    with db.transaction(), db.cursor() as cur:
        if not db.execute(
            """
            SELECT FROM search_passages
            WHERE bot_id=%s AND owner_id=%s AND document_id=%s
              AND field='title' AND version=%s FOR UPDATE
        """,
            (session.bot_id, session.owner_id, doc.id, doc.version),
        ).fetchall():
            return
        old = {
            (field, first): (last, origin, heading, digest)
            for field, first, last, origin, heading, digest in db.execute(
                """SELECT field,first_char,last_char,origin,heading,digest
                   FROM search_vectors WHERE bot_id=%s AND owner_id=%s AND model=%s
                   AND document_id=%s AND digest IS NOT NULL""",
                owner,
            )
        }
        changed = [c for c in parts if old.get((c.field, c.first)) != c[2:-1]]
        keep = {(c.field, c.first) for c in parts}
        removed = old.keys() - keep
        affected = {c.heading for c in changed}
        affected.update(old[k][2] for k in removed)
        affected.update(
            old[c.field, c.first][2] for c in changed if (c.field, c.first) in old
        )
        if not affected:
            db.execute(
                """UPDATE search_vectors SET version=%s WHERE bot_id=%s AND owner_id=%s
                   AND model=%s AND document_id=%s AND field='$document'""",
                (doc.version, *owner),
            )
            return
        cur.executemany(
            """DELETE FROM search_vectors WHERE bot_id=%s AND owner_id=%s
               AND model=%s AND document_id=%s AND field=%s AND first_char=%s""",
            [(*owner, *key) for key in removed],
        )
        cur.executemany(
            """INSERT INTO search_vectors VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::vector)
               ON CONFLICT(bot_id,owner_id,model,document_id,field,first_char) DO UPDATE SET
                 version=excluded.version,last_char=excluded.last_char,origin=excluded.origin,
                 heading=excluded.heading,digest=excluded.digest,embedding=excluded.embedding""",
            [(*owner, doc.version, *c[:-1], cached[c.digest]) for c in changed],
        )
        db.execute(
            """DELETE FROM search_vectors WHERE bot_id=%s AND owner_id=%s AND model=%s
               AND document_id=%s AND (field='$document' OR
               (field='$section' AND first_char=ANY(%s)))""",
            (*owner, list(affected)),
        )
        db.execute(
            """
            INSERT INTO search_vectors (bot_id,owner_id,model,document_id,version,field,first_char,last_char,embedding)
            SELECT bot_id,owner_id,model,document_id,%s,'$document',0,max(last_char),avg(embedding)
            FROM search_vectors
            WHERE bot_id=%s AND owner_id=%s AND model=%s AND document_id=%s AND digest IS NOT NULL
            GROUP BY bot_id,owner_id,model,document_id
            UNION ALL
            SELECT bot_id,owner_id,model,document_id,%s,'$section',heading,max(last_char),avg(embedding)
            FROM search_vectors
            WHERE bot_id=%s AND owner_id=%s AND model=%s AND document_id=%s AND heading=ANY(%s)
            GROUP BY bot_id,owner_id,model,document_id,heading
        """,
            (doc.version, *owner, doc.version, *owner, list(affected)),
        )
