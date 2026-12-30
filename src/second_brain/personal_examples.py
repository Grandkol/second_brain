"""Use the local search index to propose labels. Similarity never authorizes a write."""

from collections import defaultdict
from uuid import UUID

import psycopg

from second_brain import embeddings, knowledge, personal_rules
from second_brain.search_documents import Document, scan
from second_brain.search_vectors import indexed
from second_brain.task_versions import Connection, TaskSession


def nearest(
    db: Connection,
    session: TaskSession,
    model: embeddings.Embeddings,
    doc: Document,
    examples: list[Document],
) -> list[UUID]:
    # Use only the text of the material, never its assigned properties.
    rows = db.execute(
        """
        WITH current AS (
            SELECT v.document_id FROM search_vectors v
            JOIN unnest(%s::uuid[],%s::text[]) AS d(id,version)
              ON v.document_id=d.id AND v.version=d.version
            WHERE v.bot_id=%s AND v.owner_id=%s AND v.model=%s AND v.field='$document'
        ), texts AS (
            SELECT document_id, avg(embedding) AS embedding
            FROM search_vectors JOIN current USING(document_id)
            WHERE bot_id=%s AND owner_id=%s AND model=%s
              AND field IN ('body','author','comment','meta.transcript','meta.comment')
            GROUP BY document_id
        )
        SELECT e.document_id FROM texts t JOIN texts e ON t.document_id<>e.document_id
        WHERE t.document_id=%s AND 1-(e.embedding <=> t.embedding) >= %s
        ORDER BY e.embedding <=> t.embedding, e.document_id LIMIT 3
    """,
        (
            [d.id for d in [doc, *examples]],
            [d.version for d in [doc, *examples]],
            *session[2:],
            model.key,
            *session[2:],
            model.key,
            doc.id,
            model.threshold,
        ),
    )
    return [row[0] for row in rows]


type Evidence = dict[UUID, dict[tuple[str, str], UUID]]


def suggest(
    db: Connection,
    session: TaskSession,
    doc: Document,
    ids: list[UUID],
    evidence: Evidence,
    blocked: knowledge.Labels,
    config: knowledge.Settings,
) -> None:
    if len(ids) != 3 or knowledge.settings(db, session).revision != config.revision:
        return
    try:
        current = knowledge.labels(doc)
    except ValueError:
        return
    for field, value in set.intersection(*(set(evidence[i]) for i in ids)):
        decisions = [evidence[i][field, value] for i in ids]
        excluded = set(map(knowledge.normalized, current[field])) | set(
            blocked.get(field, [])
        )
        if field == "tags":
            excluded = config.tags.excluded(list(excluded))
        if len(set(decisions)) == 3 and knowledge.normalized(value) not in excluded:
            knowledge.suggest(
                db,
                session,
                doc,
                field,
                value,
                "Похожие подтверждённые примеры",
                ids,
                decisions,
            )


def process(session: TaskSession) -> None:
    with psycopg.connect(session.database, autocommit=True) as db:
        config = knowledge.settings(db, session)
        if not config.enabled:
            return
        rows = db.execute(
            """SELECT note_id,content,example_scope,blocked FROM knowledge_notes
                            WHERE bot_id=%s AND owner_id=%s AND example_revision=%s AND NOT pending""",
            (*session[2:], config.revision),
        ).fetchall()
        if not rows:
            return
        try:
            model = embeddings.configured(session)
        except embeddings.Unavailable:
            model = None
        if not model:
            db.execute(
                "UPDATE knowledge_notes SET example_revision=NULL WHERE bot_id=%s AND owner_id=%s AND example_revision=%s",
                (*session[2:], config.revision),
            )
            return
        # The independent indexer owns inference and any retries. No classifier lock here.
        ready = indexed(db, session, model.key)
        docs = scan(db, session).documents
        evidence: Evidence = defaultdict(dict)
        for choice in personal_rules.choices(db, session, config.vocabulary, docs):
            if choice.positive:
                evidence[choice.doc.id][choice.field, choice.value] = choice.decision
        archive = knowledge.imported(db, session)
        for identifier, digest, private, blocked in rows:
            doc = docs.get(identifier)
            if (
                doc
                and archive.get(identifier) != digest
                and doc.private == private
                and knowledge.eligible(doc)
                and knowledge.content(doc) == digest
            ):
                examples = [
                    docs[i]
                    for i in evidence
                    if i != identifier and docs[i].private == private
                ]
                if len(examples) >= 3:
                    if ready.get(identifier) != doc.version:
                        continue
                    ids = nearest(db, session, model, doc, examples)
                    suggest(db, session, doc, ids, evidence, blocked, config)
            db.execute(
                """UPDATE knowledge_notes SET example_revision=NULL
                    WHERE bot_id=%s AND owner_id=%s AND note_id=%s AND content=%s AND example_revision=%s""",
                (*session[2:], identifier, digest, config.revision),
            )
