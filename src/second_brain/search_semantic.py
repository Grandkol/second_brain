"""Fuse scoped lexical and pgvector rankings by document."""

from typing import NamedTuple
from uuid import UUID

from second_brain import embeddings
from second_brain.search_documents import Document, Passage
from second_brain.search_index import lexical, literal_terms
from second_brain.search_vectors import indexed
from second_brain.task_versions import Connection, TaskSession


class Query(NamedTuple):
    model: str
    threshold: float
    heading_threshold: float
    vector: list[float]


def encode_query(
    session: TaskSession, query: str
) -> Query | None | embeddings.Unavailable:
    try:
        model = embeddings.configured(session)
        if not model:
            return None
        (vector,) = embeddings.vectors(model, [query], query=True)
    except embeddings.Unavailable:
        return embeddings.Unavailable()
    return Query(model.key, model.threshold, model.heading_threshold, vector)


def nearest(
    db: Connection, session: TaskSession, documents: dict[UUID, Document], query: Query
) -> dict[UUID, Passage]:
    rows = db.execute(
        """
        WITH scores AS MATERIALIZED (
            SELECT document_id,
                   max(version) FILTER (WHERE field='$document') OVER (PARTITION BY document_id) AS version,
                   field,first_char,last_char,origin,heading,
                   1-(embedding <=> %(query)s::vector) AS score
            FROM search_vectors
            WHERE bot_id=%(bot)s AND owner_id=%(owner)s AND model=%(model)s
              AND document_id = ANY(%(ids)s::uuid[])
        ), context AS (
            SELECT *,
                max(score) FILTER (WHERE field='$document') OVER (PARTITION BY document_id) AS document_score,
                max(score) FILTER (WHERE field='$section')
                  OVER (PARTITION BY document_id, coalesce(heading,first_char)) AS section_score
            FROM scores
        )
        SELECT c.document_id,c.version,c.score,c.field,p.section,c.first_char,c.last_char,
            substring(p.content FROM c.first_char-c.origin+1 FOR c.last_char-c.first_char)
        FROM context c JOIN search_passages p
            ON p.bot_id=%(bot)s AND p.owner_id=%(owner)s
            AND (p.document_id,p.version,p.field,p.first_char)=(c.document_id,c.version,c.field,c.origin)
        WHERE c.score <= 1 AND c.score >= CASE
            WHEN c.field='title' OR (c.heading=c.origin AND strpos(p.content, chr(10))=0)
                THEN %(heading_threshold)s
            ELSE %(threshold)s END
        ORDER BY 0.90*c.score
            + 0.06*coalesce(nullif(c.section_score, 'NaN'), c.score)
            + 0.04*coalesce(nullif(c.document_score, 'NaN'), c.score)
            - CASE WHEN c.field='title' OR c.field LIKE 'meta.%%' THEN 0.04 ELSE 0 END
            DESC NULLS LAST, c.document_id,c.field,c.first_char
    """,
        {
            "query": str(query.vector),
            "model": query.model,
            "threshold": query.threshold,
            "heading_threshold": query.heading_threshold,
            "bot": session.bot_id,
            "owner": session.owner_id,
            "ids": list(documents),
        },
    )
    found: dict[UUID, tuple[float, Passage]] = {}
    for key, version, score, *data in rows:
        if documents[key].version == version:
            found.setdefault(key, (score, Passage(*data)))
    # Apply the relative cutoff only to semantic candidates in the current
    # scope. Exact words and URLs remain independently eligible.
    best = max((score for score, _ in found.values()), default=0.0)
    return {key: p for key, (score, p) in found.items() if score >= best - 0.15}


def matches(
    db: Connection,
    session: TaskSession,
    query: str,
    documents: dict[UUID, Document],
    vector: Query | None | embeddings.Unavailable,
    terms: list[str] | None = None,
    *,
    external: bool = False,
) -> tuple[list[tuple[Document, Passage]], str | None]:
    words = {
        doc.id: p
        for doc, p in lexical(db, session, query, documents, terms, external=external)
    }
    warning = None
    if isinstance(vector, embeddings.Unavailable):
        warning = (
            "Модель недоступна. Работает поиск по словам и адресу. Измените запрос."
        )
        vector = None
    # Local vectors include wiki aliases. Never use them to order public excerpts.
    semantic_docs = (
        {
            k: d
            for k, d in documents.items()
            if "[[" not in d.body and "[[" not in str(d.fields)
        }
        if external
        else documents
    )
    semantic = nearest(db, session, semantic_docs, vector) if vector else {}
    if literal_terms(query):
        semantic = {key: words[key] for key in semantic if key in words}
    if vector:
        ready = indexed(db, session, vector.model)
        if any(ready.get(d.id) != d.version for d in documents.values()):
            warning = "Индекс по смыслу неполный. Доступен поиск по словам."
    scores: dict[UUID, float] = {}
    for ranking in (words, semantic):
        for rank, key in enumerate(ranking, 1):
            scores[key] = scores.get(key, 0) + 1 / (60 + rank)
    for key, p in words.items():
        if (
            p.field == "url"
            and query == p.text
            or p.field == "repository"
            and query.casefold() == p.text.casefold()
        ):
            scores[key] += 1
    hits = []
    for key in sorted(scores, key=lambda k: -scores[k]):
        word = words.get(key)
        meaning = semantic.get(key)
        if meaning and (
            not word
            or (
                word.field == "title"
                and meaning.field in ("body", "author", "comment", "summary")
            )
        ):
            hits.append((documents[key], meaning))
        elif word:
            hits.append((documents[key], word))
    return hits, warning
