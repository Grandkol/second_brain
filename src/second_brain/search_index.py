"""PostgreSQL index derived from Markdown."""

import re
from uuid import UUID, uuid4

import psycopg

from second_brain import chat_history, graph, search_vectors
from second_brain.search_documents import (
    Document,
    Passage,
    external_excerpt,
    indexed_words,
    passages,
    scan,
)
from second_brain.task_versions import Connection, TaskSession
from second_brain.vocabulary import matches, normalized


def initialize_search(db: Connection) -> None:
    graph.initialize(db)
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

    db.execute("""
        ALTER TABLE search_pending
        ADD COLUMN IF NOT EXISTS lease uuid,
        ADD COLUMN IF NOT EXISTS available_at timestamptz NOT NULL DEFAULT now(),
        ADD COLUMN IF NOT EXISTS attempts int NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS outcomes text[] NOT NULL DEFAULT '{}'
    """)
    db.execute("""CREATE INDEX IF NOT EXISTS search_pending_ready
        ON search_pending(bot_id,owner_id,available_at,queued_at,document_id)""")


def reconcile(
    db: Connection, session: TaskSession, documents: dict[UUID, Document]
) -> None:
    owner = session.bot_id, session.owner_id
    chat_history.invalidate_changed(db, owner, documents)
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
               SET version=excluded.version,queued_at=now(),available_at=now(),
                   lease=NULL,attempts=0,outcomes='{}'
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
        db.execute("SET idle_in_transaction_session_timeout='15s'")
        snapshot = scan(db, session)
        documents = snapshot.documents
        lease = uuid4()
        with db.transaction():
            if db.execute(
                "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0))",
                (lock_key(session),),
            ).fetchone() != (True,):
                return None
            reconcile(db, session, documents)
            graph.relations(
                db, session, snapshot, False, publish=True, batch_size=batch_size
            )
            pending = db.execute(
                """WITH work AS (
                    SELECT document_id FROM search_pending
                    WHERE bot_id=%s AND owner_id=%s AND available_at<=now()
                    ORDER BY available_at,queued_at,document_id LIMIT %s FOR UPDATE SKIP LOCKED
                )
                UPDATE search_pending SET
                    lease=%s, available_at=now()+interval '1 minute', attempts=attempts+1,
                    outcomes=CASE WHEN lease IS NULL THEN outcomes
                                  ELSE array_append(outcomes,'expired') END
                WHERE bot_id=%s AND owner_id=%s AND document_id IN (SELECT * FROM work)
                RETURNING document_id""",
                (*owner, batch_size, lease, *owner),
            ).fetchall()
        if not pending:
            return documents
        prepared = {key: list(passages(documents[key])) for (key,) in pending}
        current = scan(db, session, snapshot).documents
        for key, parts in prepared.items():
            try:
                with db.transaction():
                    db.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                        (lock_key(session),),
                    )
                    if not db.execute(
                        """SELECT 1 FROM search_pending WHERE bot_id=%s AND owner_id=%s
                           AND document_id=%s AND lease=%s AND available_at>now() FOR UPDATE""",
                        (*owner, key, lease),
                    ).fetchone():
                        continue
                    if current.get(key) == documents[key]:
                        publish(db, session, {key: parts}, current)
                        continue
                outcome = "changed"
            except psycopg.Error as error:
                outcome = error.sqlstate or "database"
            db.execute(
                """UPDATE search_pending SET lease=NULL,
                   available_at=now()+interval '5 seconds',
                   outcomes=array_append(outcomes,%s)
                   WHERE bot_id=%s AND owner_id=%s AND document_id=%s AND lease=%s""",
                (outcome, *owner, key, lease),
            )
        return current


def literal_terms(query: str) -> list[str]:
    # The PostgreSQL simple dictionary drops punctuation from language names.
    return re.findall(
        r"(?<![\w.+])(?:[\w]+(?:\+\+|#)|\.\w+|c|net)(?![\w+#])", query, re.IGNORECASE
    )


def lexical(
    db: Connection,
    session: TaskSession,
    query: str,
    documents: dict[UUID, Document],
    terms: list[str] | None = None,
    *,
    external: bool = False,
) -> list[tuple[Document, Passage]]:
    rows = db.execute(
        """
        SELECT document_id,version,field,section,first_char,last_char,content,term
        FROM search_passages, unnest(%(terms)s::text[]) term, plainto_tsquery('simple', term) q,
             LATERAL (SELECT CASE WHEN %(external)s AND strpos(content,'[[')>0
                       THEN to_tsvector('simple',split_part(content,'[[',1))
                       ELSE words END AS visible_words) filtered
        WHERE bot_id=%(bot)s AND owner_id=%(owner)s AND document_id=ANY(%(ids)s::uuid[])
        AND (NOT %(external)s OR field NOT LIKE 'meta.sb_%%') AND (
            visible_words @@ q OR (field IN ('url','repository') AND strpos(lower(content),lower(%(query)s))>0))
        ORDER BY CASE WHEN field='url' AND content=%(query)s THEN 0
                      WHEN field='repository' AND lower(content)=lower(%(query)s) THEN 1
                      WHEN field='url' AND strpos(lower(content),lower(%(query)s))>0 THEN 2
                      ELSE 3 END,
            ts_rank_cd(visible_words,q) DESC, document_id,field,first_char""",
        {
            "external": external,
            "ids": list(documents),
            "query": query,
            "terms": terms or [query],
            "bot": session.bot_id,
            "owner": session.owner_id,
        },
    )
    results: dict[UUID, tuple[Document, Passage]] = {}
    for identifier, version, *data in rows:
        doc = documents.get(identifier)
        if doc and doc.version == version:
            term = data.pop()
            passage = Passage(*data)
            # Ignore continuations before they enter the lexical ranking.
            if external and not external_excerpt(
                doc, passage.field, passage.start, passage.text
            ):
                continue
            if passage.field not in ("url", "repository") or term != passage.text:
                guards = [term] if terms and len(terms) > 1 else literal_terms(term)
                if guards and not all(
                    matches(normalized(passage.text), v) for v in guards
                ):
                    continue
            # A short word such as "ai" must match a whole address component.
            if (
                passage.field in ("url", "repository")
                and len(query) < 4
                and query.isalnum()
            ) and query.casefold() not in re.split(r"[\W_]+", passage.text.casefold()):
                continue
            results.setdefault(identifier, (doc, passage))
    return list(results.values())
